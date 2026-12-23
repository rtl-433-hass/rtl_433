"""Merge one location into another, keeping its receivers, devices and history.

The upgrade to locations never merges: each existing entry becomes a location of
its own. Someone whose servers cover the same place combines them afterwards by
adding the server of one location to the other (``config_flow.py``, the
``merge`` step). This module works out what that will do, does it, and finishes
it at the next start if Home Assistant stopped part-way.

**The location the user started from is the target, and its entities win.** Two
locations that recorded the same sensor each have an entity for it, and Home
Assistant allows one row per ``unique_id``, so the other location's copy is
removed with its history. That is the only loss, and
:func:`plan_location_merge` lists it before anything happens. The merge writes
the plan's own data and finds the duplicates with the same function
(:func:`_split_rows`), so what is shown and what is done cannot differ.

**A merge is finished, never undone.** Config entries and registries are saved
to different files at different times, so a power cut can leave any mix of old
and new. The merge therefore starts with a single write to the target: the
combined settings, and a note of which location is being merged and which
receivers it had (``CONF_MERGED_LOCATIONS``). Everything after that can be
repeated, and :func:`async_finish_merges` repeats it on every start, before any
entity is created:

* The note is missing: nothing happened, and both locations are as they were.
* The note is there and the other location still exists: its own setup is refused
  (:func:`merge_target`), and the target moves what is left and removes it.
* The note is there but the registries are from before the merge: the old rows
  are still stored under the other location's id, which the note names, and are
  moved then.

The note is never removed. It costs a dictionary lookup per start, and there is
no way to know that the registries have reached the disk.

Rows are changed in place, never removed and created again, because recorder
history, dashboards and automations follow the ``entity_id``. No identity
template is defined here: every id starts with the entry id of the location that
owns it, and only that part is swapped (:func:`_retarget`).
"""

from __future__ import annotations

import asyncio
from copy import deepcopy
from dataclasses import dataclass, field
from typing import Any

from pyrtl_433.library import (
    MODELS_FIELD,
    SKIP_KEYS_FIELD,
    Registry,
    lookup,
    should_skip,
)

from homeassistant.config_entries import ConfigEntry, ConfigEntryState, ConfigSubentry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import (
    device_registry as dr,
    entity_registry as er,
    issue_registry as ir,
)
from homeassistant.helpers.typing import UNDEFINED

from .const import (
    CONF_DEVICES,
    CONF_IGNORED_DEVICES,
    CONF_MANAGE_SETTINGS,
    CONF_MERGED_LOCATIONS,
    CONF_MODEL,
    CONF_USER_MAPPINGS,
    DATA_MERGE_LOCK,
    DEVICE_EVENT_TYPES,
    DEVICE_FIELDS,
    DEVICE_TIMEOUT_OVERRIDE,
    DOMAIN,
    LOGGER,
)
from .library import _async_load_library, _merge_entry_library, merge_user_mappings
from .migration import _recover_unsaved_rekey
from .receiver_settings import (
    _explicit_receiver_timeout,
    _location_adopted_devices,
    _receiver_ignored_devices,
    async_retire_shared_manage_settings,
    merged_locations,
    receiver_subentries,
    with_own_manage_settings,
)


class LocationMergeError(Exception):
    """The locations were not merged, and nothing was changed."""


class LocationMergeChanged(LocationMergeError):
    """The merge would no longer do what the user agreed to.

    Carries the plan as it is now, so it can be shown again.
    """

    def __init__(self, plan: LocationMergePlan) -> None:
        """Store the current plan."""
        super().__init__("The locations have changed since the merge was confirmed")
        self.plan = plan


@dataclass(frozen=True)
class LocationMergePlan:
    """What merging ``source`` into ``target`` does, worked out in advance.

    Two plans are equal when the user would be told the same thing.
    """

    source_title: str
    target_title: str
    # The titles of the receivers that move.
    receivers: tuple[str, ...]
    # How many devices only the source uses, and how many both do.
    moved_devices: int
    shared_devices: int
    # The source's entities that the target already has. These are removed.
    removed_entities: tuple[str, ...]
    # The source's and the target's default availability timeout, if a device
    # that moves relies on it and they differ. ``None`` is the per-type default.
    timeout: tuple[int | None, int | None] | None
    # Fields whose mapping in the source is not the one the target will use.
    mappings: tuple[str, ...]
    # Devices one location ignores but the other uses. They stay in use.
    kept_in_use: tuple[str, ...]
    # A disabled source's receivers and devices become active.
    source_disabled: bool
    # What the target will store.
    data: dict[str, Any] = field(compare=False, repr=False)
    options: dict[str, Any] = field(compare=False, repr=False)


def _retarget(value: str, source_entry_id: str, target_entry_id: str) -> str | None:
    """Swap a leading location entry id in an identity string, or return ``None``.

    Every rtl_433 identity string -- entity ``unique_id`` and device-registry
    identifier alike -- starts with the entry id of the location that owns it,
    either alone (the location device, ``f"{entry_id}"``) or followed by a colon.
    The ``device_key``, the receiver subentry id and the ``object_suffix`` are
    re-emitted byte-for-byte.

    Returns ``None`` for a string that is not in the source location's scope. The
    colon test matters: a bare ``startswith(source_entry_id)`` would also match
    an unrelated id that merely began with the same characters.
    """
    if value == source_entry_id:
        return target_entry_id
    if value.startswith(f"{source_entry_id}:"):
        return f"{target_entry_id}{value[len(source_entry_id) :]}"
    return None


def _split_rows(
    ent_reg: er.EntityRegistry, source_id: str, target_id: str
) -> tuple[list[er.RegistryEntry], list[er.RegistryEntry]]:
    """Return the source's entities as ``(duplicates, survivors)``.

    A duplicate is one whose id under the target is already taken.
    """
    duplicates: list[er.RegistryEntry] = []
    survivors: list[er.RegistryEntry] = []
    for row in er.async_entries_for_config_entry(ent_reg, source_id):
        unique_id = _retarget(row.unique_id, source_id, target_id)
        taken = unique_id is not None and ent_reg.async_get_entity_id(
            row.domain, DOMAIN, unique_id
        )
        (duplicates if taken else survivors).append(row)
    return duplicates, survivors


def _fold_devices(
    source: dict[str, Any], target: dict[str, Any]
) -> dict[str, dict[str, Any]]:
    """Union two locations' adopted-device maps, the target's record winning.

    A device both locations adopted keeps the target's entities, so it keeps the
    settings that go with them: timeout, calibration and motion clear delay, set
    or not. What the devices were seen to send is combined instead. That is
    ``fields``, and the known ``event_types`` of each field, which automations
    may already be using. ``model`` falls back to the source's when the target
    never learned one.
    """
    merged: dict[str, dict[str, Any]] = deepcopy(dict(source))
    for device_key, target_record in target.items():
        record = deepcopy(target_record)
        source_record = merged.get(device_key, {})
        record[DEVICE_FIELDS] = sorted(
            set(source_record.get(DEVICE_FIELDS, []))
            | set(record.get(DEVICE_FIELDS, []))
        )
        if not record.get(CONF_MODEL):
            record[CONF_MODEL] = source_record.get(CONF_MODEL, "")
        event_types = dict(record.get(DEVICE_EVENT_TYPES, {}))
        for field_key, types in source_record.get(DEVICE_EVENT_TYPES, {}).items():
            event_types[field_key] = sorted({*types, *event_types.get(field_key, [])})
        if event_types:
            record[DEVICE_EVENT_TYPES] = event_types
        merged[device_key] = record
    return merged


def _fold_mappings(
    source: dict[str, Any], target: dict[str, Any], target_devices: dict[str, Any]
) -> tuple[dict[str, Any], set[str]]:
    """Return the target's mapping overrides with the source's added.

    An override of the source is added only where it cannot change an entity the
    target already has: the target has no override of its own for that field, and
    none of its devices report the field. Also returns the fields of those that
    were left out because of that.
    """
    merged: dict[str, Any] = deepcopy(dict(target))
    left_out: set[str] = set()
    reported = {
        (record.get(CONF_MODEL, ""), field_key)
        for record in target_devices.values()
        for field_key in record.get(DEVICE_FIELDS, [])
    }
    reported_fields = {field_key for _, field_key in reported}

    def _add(into: dict[str, Any], field_key: str, entry: Any, in_use: bool) -> None:
        if into.get(field_key) == entry:
            return
        if field_key in into or in_use:
            left_out.add(field_key)
        else:
            into[field_key] = deepcopy(entry)

    for key, value in source.items():
        if key == MODELS_FIELD:
            for model, entries in (value or {}).items():
                fields = dict((merged.get(MODELS_FIELD) or {}).get(model) or {})
                for field_key, entry in (entries or {}).items():
                    _add(fields, field_key, entry, (model, field_key) in reported)
                if fields:
                    merged[MODELS_FIELD] = {
                        **(merged.get(MODELS_FIELD) or {}),
                        model: fields,
                    }
        elif key == SKIP_KEYS_FIELD:
            skipped = set(value or []) - set(merged.get(key) or [])
            left_out |= skipped & reported_fields
            if skipped - reported_fields:
                merged[key] = [
                    *(merged.get(key) or []),
                    *sorted(skipped - reported_fields),
                ]
        else:
            _add(merged, key, value, key in reported_fields)
    return merged, left_out


def _changed_fields(
    devices: dict[str, Any],
    before: tuple[Registry, set[str]],
    after: tuple[Registry, set[str]],
) -> set[str]:
    """Return the fields of ``devices`` that two libraries map differently."""

    def _mapped(field_key: str, model: str, library: tuple[Registry, set[str]]) -> Any:
        registry, skip_keys = library
        if should_skip(field_key, skip_keys):
            return None
        return lookup(field_key, model, registry)

    return {
        field_key
        for record in devices.values()
        for field_key in record.get(DEVICE_FIELDS, [])
        if _mapped(field_key, record.get(CONF_MODEL, ""), before)
        != _mapped(field_key, record.get(CONF_MODEL, ""), after)
    }


def _check(source: ConfigEntry, target: ConfigEntry) -> None:
    """Raise if these two locations cannot be merged as they are."""
    if source.entry_id == target.entry_id:
        raise LocationMergeError("A location cannot be merged into itself")
    if target.disabled_by:
        raise LocationMergeError(f"{target.title} is disabled")
    for entry in (source, target):
        if not receiver_subentries(entry):
            raise LocationMergeError(f"{entry.title} holds no receiver")
        # Home Assistant refuses to unload these until it restarts, or while
        # they are still being set up.
        if not entry.state.recoverable:
            raise LocationMergeError(f"{entry.title} cannot be unloaded now")
    ids = {item.unique_id for item in receiver_subentries(target)} - {None}
    if ids & {item.unique_id for item in receiver_subentries(source)}:
        raise LocationMergeError("Both locations hold the same receiver")


def _plan(
    hass: HomeAssistant,
    source: ConfigEntry,
    target: ConfigEntry,
    shipped: tuple[Registry, set[str]],
) -> LocationMergePlan:
    """Work out the merge from what is stored now, changing nothing.

    What becomes of each stored setting is decided here:

    ==================  =====================================================
    devices             Combined; a shared device keeps the target's settings
                        (:func:`_fold_devices`).
    ignored devices     Combined, except that a device either location uses is
                        not ignored: nothing that works may stop.
    mapping overrides   Combined where the target is unaffected
                        (:func:`_fold_mappings`).
    motion clear delay  Follows the device: the source's for one only it has.
    default timeout     The target's.
    manage settings     Kept per receiver. A setting stored for a whole
                        location is written onto its receivers first.
    merged locations    Combined, with the source added.
    ==================  =====================================================
    """
    source_devices = source.data.get(CONF_DEVICES, {})
    target_devices = target.data.get(CONF_DEVICES, {})
    moved = source_devices.keys() - target_devices.keys()

    source_mappings = source.data.get(CONF_USER_MAPPINGS) or {}
    mappings, left_out = _fold_mappings(
        source_mappings, target.data.get(CONF_USER_MAPPINGS) or {}, target_devices
    )
    changed = left_out | _changed_fields(
        source_devices,
        merge_user_mappings(source.title, source_mappings, *shipped),
        merge_user_mappings(target.title, mappings, *shipped),
    )

    in_use = _location_adopted_devices(source) | _location_adopted_devices(target)
    ignored = {*_receiver_ignored_devices(source), *_receiver_ignored_devices(target)}

    timeout = _explicit_receiver_timeout(source), _explicit_receiver_timeout(target)
    relies_on_default = any(
        source_devices[device_key].get(DEVICE_TIMEOUT_OVERRIDE) is None
        for device_key in moved
    )

    earlier = merged_locations(source)
    earlier_receivers = {item for receivers in earlier.values() for item in receivers}

    options = {k: v for k, v in target.options.items() if k != CONF_MANAGE_SETTINGS}
    option_devices = {
        **{
            device_key: record
            for device_key, record in source.options.get(CONF_DEVICES, {}).items()
            if device_key in moved
        },
        # The target may still hold a delay for a device deleted from it, which
        # is no reason to give it to the source's.
        **{
            device_key: record
            for device_key, record in target.options.get(CONF_DEVICES, {}).items()
            if device_key not in moved
        },
    }
    if option_devices:
        options[CONF_DEVICES] = option_devices

    duplicates, _ = _split_rows(er.async_get(hass), source.entry_id, target.entry_id)
    return LocationMergePlan(
        source_title=source.title,
        target_title=target.title,
        receivers=tuple(item.title for item in receiver_subentries(source)),
        moved_devices=len(moved),
        shared_devices=len(source_devices) - len(moved),
        removed_entities=tuple(sorted(row.entity_id for row in duplicates)),
        timeout=timeout if relies_on_default and timeout[0] != timeout[1] else None,
        mappings=tuple(sorted(changed)),
        kept_in_use=tuple(sorted(ignored & in_use)),
        source_disabled=source.disabled_by is not None,
        data={
            **target.data,
            CONF_DEVICES: _fold_devices(source_devices, target_devices),
            CONF_IGNORED_DEVICES: sorted(ignored - in_use),
            CONF_USER_MAPPINGS: mappings,
            CONF_MERGED_LOCATIONS: {
                **merged_locations(target),
                **earlier,
                source.entry_id: [
                    item.subentry_id
                    for item in receiver_subentries(source)
                    if item.subentry_id not in earlier_receivers
                ],
            },
        },
        options=options,
    )


async def plan_location_merge(
    hass: HomeAssistant, source: ConfigEntry, target: ConfigEntry
) -> LocationMergePlan:
    """Return what merging ``source`` into ``target`` would do now.

    Works from stored state alone, so either location may be offline, disabled or
    not loaded. Raises :class:`LocationMergeError` if they cannot be merged.
    """
    shipped = await _async_load_library(hass)
    _check(source, target)
    return _plan(hass, source, target, shipped)


async def async_consolidate_location(
    hass: HomeAssistant,
    source: ConfigEntry,
    target: ConfigEntry,
    expected: LocationMergePlan | None = None,
) -> list[str]:
    """Merge ``source`` into ``target`` and return the entities that were removed.

    ``target`` is the location the user is keeping, whichever of the two is
    older. See the module docstring for which entities win and for what happens
    when Home Assistant stops part-way.

    ``expected`` is the plan the user agreed to. If the merge would do anything
    else by the time both locations are unloaded, they are loaded again as they
    were and :class:`LocationMergeChanged` is raised.

    If the target does not load afterwards a repair says so; the caller can tell
    from ``target.state``.

    Raises:
        LocationMergeError: when the locations were not merged. Nothing has been
            changed in that case.
    """
    lock: asyncio.Lock = hass.data.setdefault(DOMAIN, {}).setdefault(
        DATA_MERGE_LOCK, asyncio.Lock()
    )
    async with lock:
        return await _async_merge(hass, source, target, expected)


async def _async_merge(
    hass: HomeAssistant,
    source: ConfigEntry,
    target: ConfigEntry,
    expected: LocationMergePlan | None,
) -> list[str]:
    """Do the work of :func:`async_consolidate_location`, one merge at a time."""
    # Imported here because ``repairs`` imports the config flow, which imports
    # this module.
    from . import repairs

    shipped = await _async_load_library(hass)
    if hass.config_entries.async_get_entry(source.entry_id) is not source:
        raise LocationMergeError(f"{source.title} no longer exists")

    def _checked_plan() -> LocationMergePlan:
        _check(source, target)
        plan = _plan(hass, source, target, shipped)
        if expected is not None and plan != expected:
            raise LocationMergeChanged(plan)
        return plan

    # Checked before anything is unloaded so that the usual reasons to stop do
    # not interrupt either location.
    _checked_plan()
    try:
        # A loaded location would create entities under the ids being freed, and
        # its receivers could not be stopped once they belong to the other one.
        for entry in (source, target):
            if not await hass.config_entries.async_unload(entry.entry_id):
                raise LocationMergeError(f"{entry.title} could not be unloaded")
        for entry in (source, target):
            if entry.state is not ConfigEntryState.NOT_LOADED:
                raise LocationMergeError(f"{entry.title} was loaded again")
        plan = _checked_plan()
    except Exception as err:
        for entry in (source, target):
            if entry.state is ConfigEntryState.NOT_LOADED and not entry.disabled_by:
                await hass.config_entries.async_setup(entry.entry_id)
        if isinstance(err, LocationMergeError):
            raise
        raise LocationMergeError(str(err)) from err

    # Nothing is awaited from here until the registries are done, so no save can
    # catch them half-way.
    async_retire_shared_manage_settings(hass, target)
    hass.config_entries.async_update_entry(target, data=plan.data, options=plan.options)
    try:
        registry, _ = _merge_entry_library(hass, target, *shipped)
        async_finish_merges(hass, target, registry)
        await async_remove_merged_location(hass, source.entry_id)
    except Exception:
        # Not undone: setting up the target, now or later, does the same again.
        LOGGER.exception(
            "Merging %s into %s was interrupted; trying again",
            source.title,
            target.title,
        )

    await hass.config_entries.async_setup(target.entry_id)
    if target.state is not ConfigEntryState.LOADED:
        repairs.async_raise_merged_location_not_loaded(hass, target)
    return list(plan.removed_entities)


@callback
def merge_target(hass: HomeAssistant, entry: ConfigEntry) -> ConfigEntry | None:
    """Return the location ``entry`` is being merged into, if that has begun."""
    for other in hass.config_entries.async_entries(DOMAIN):
        if entry.entry_id in merged_locations(other):
            return other
    return None


@callback
def async_finish_merges(
    hass: HomeAssistant, entry: ConfigEntry, registry: Registry
) -> list[str]:
    """Complete every merge into ``entry`` that is not complete yet.

    Runs on every setup, before any entity is created, and has nothing to do
    after an undisturbed merge. ``registry`` is the location's merged device
    library. Returns the merged locations that still exist and can be removed.
    """
    remaining: list[str] = []
    # Rows from before the upgrade to locations have to get their current ids
    # while it still shows which location they came from.
    _recover_unsaved_rekey(entry, er.async_get(hass), registry)
    for source_id in merged_locations(entry):
        source = hass.config_entries.async_get_entry(source_id)
        if source is not None:
            _add_receivers(hass, source, entry)
            remaining.append(source_id)
        _move_entities(hass, source_id, entry)
        _move_devices(hass, source_id, entry)
        # Repairs about a receiver the source had. They are raised again under
        # its new location if they still apply.
        for issue in list(ir.async_get(hass).issues.values()):
            if issue.domain == DOMAIN and f"_{source_id}:" in issue.issue_id:
                ir.async_delete_issue(hass, DOMAIN, issue.issue_id)
    return remaining


async def async_remove_merged_location(hass: HomeAssistant, entry_id: str) -> None:
    """Remove a location that has nothing left in it."""
    if hass.config_entries.async_get_entry(entry_id) is not None:
        await hass.config_entries.async_remove(entry_id)


def _add_receivers(
    hass: HomeAssistant, source: ConfigEntry, target: ConfigEntry
) -> None:
    """Give ``target`` the source's receivers, under the ids they have.

    The id is what the receiver's entities, its device and the file with its
    managed radio settings are stored under.
    """
    data = with_own_manage_settings(source)
    for item in receiver_subentries(source):
        if item.subentry_id in target.subentries:
            continue
        hass.config_entries.async_add_subentry(
            target,
            ConfigSubentry(
                data=data[item.subentry_id],
                subentry_id=item.subentry_id,
                subentry_type=item.subentry_type,
                title=item.title,
                unique_id=item.unique_id,
            ),
        )


def _move_entities(hass: HomeAssistant, source_id: str, target: ConfigEntry) -> None:
    """Move the source's entities to ``target``, removing the duplicates first.

    First, because an id has to be free before another row can take it.
    """
    from . import repairs

    ent_reg = er.async_get(hass)
    duplicates, survivors = _split_rows(ent_reg, source_id, target.entry_id)
    if duplicates:
        repairs.async_raise_history_merged(
            hass, target, source_id, [row.entity_id for row in duplicates]
        )
    for row in duplicates:
        ent_reg.async_remove(row.entity_id)
    deleted = set(merged_locations(target)[source_id]) - target.subentries.keys()
    for row in survivors:
        if row.config_subentry_id not in {
            None,
            *target.subentries,
        } or deleted.intersection(row.unique_id.split(":")):
            # Its receiver was deleted after the merge, by a Home Assistant that
            # stopped before saving that the row was deleted too. A signal entity
            # names its receiver only in its id.
            ent_reg.async_remove(row.entity_id)
            continue
        unique_id = _retarget(row.unique_id, source_id, target.entry_id)
        ent_reg.async_update_entity(
            row.entity_id,
            new_unique_id=UNDEFINED if unique_id is None else unique_id,
            config_entry_id=target.entry_id,
            # The registry requires this one to be passed, even unchanged.
            config_subentry_id=row.config_subentry_id,
        )


def _move_devices(hass: HomeAssistant, source_id: str, target: ConfigEntry) -> None:
    """Move the source's devices to ``target``, after their entities.

    After, because Home Assistant deletes the entities of a device that leaves
    their config entry. A device that moves keeps its id, name and area. One the
    target already has is removed once its entities are on the target's.
    """
    ent_reg = er.async_get(hass)
    dev_reg = dr.async_get(hass)
    for device in list(dr.async_entries_for_config_entry(dev_reg, source_id)):
        identifier = next(
            (
                moved
                for domain, value in device.identifiers
                if domain == DOMAIN
                and (moved := _retarget(value, source_id, target.entry_id))
            ),
            None,
        )
        if identifier is None:
            continue
        duplicate = dev_reg.async_get_device_by_identifier(
            (DOMAIN, identifier), target.entry_id
        )
        if duplicate is None and device.config_subentry_id not in {
            None,
            *target.subentries,
        }:
            dev_reg.async_remove_device(device.id)
        elif duplicate is None:
            dev_reg.async_update_device(
                device.id,
                new_identifiers={(DOMAIN, identifier)},
                new_config_entry_id=target.entry_id,
                new_config_subentry_id=device.config_subentry_id,
            )
        else:
            for row in er.async_entries_for_device(
                ent_reg, device.id, include_disabled_entities=True
            ):
                ent_reg.async_update_entity(row.entity_id, device_id=duplicate.id)
            dev_reg.async_remove_device(device.id)
