"""Tests for merging one location into another (``location_merge``).

Most of these go through the "Add a receiver" flow in Home Assistant's own flow
manager, because that is the only way a user gets here: the merge unloads and
reloads the location whose flow is still open.

What they protect is recorder history. It follows the ``entity_id``, which only
survives if the registry *row* does, so rows are compared by their immutable id.
The tests at the end write the registries and config entries to storage and load
some of them back from before the merge, which is what a power cut leaves behind.
"""

from __future__ import annotations

import asyncio
from copy import deepcopy
from datetime import timedelta
from unittest.mock import patch

from pyrtl_433.library import load_library
import pytest
from pytest_homeassistant_custom_component.common import async_fire_time_changed

from custom_components.rtl_433 import location_merge, repairs
from custom_components.rtl_433.const import (
    CONF_AVAILABILITY_TIMEOUT,
    CONF_DEVICES,
    CONF_IGNORED_DEVICES,
    CONF_MANAGE_SETTINGS,
    CONF_MERGED_LOCATIONS,
    CONF_MODEL,
    CONF_USER_MAPPINGS,
    DEVICE_CALIBRATION,
    DEVICE_EVENT_TYPES,
    DEVICE_FIELDS,
    DEVICE_MOTION_CLEAR_DELAY,
    DEVICE_TIMEOUT_OVERRIDE,
    DOMAIN,
    receiver_identity,
    sdr_store_key,
)
from custom_components.rtl_433.location_merge import (
    LocationMergeChanged,
    LocationMergeError,
    _fold_devices,
    _fold_mappings,
    async_consolidate_location,
    plan_location_merge,
)
from custom_components.rtl_433.migration import migrated_receiver_id
from custom_components.rtl_433.receiver_settings import (
    _location_adopted_devices,
    _receiver_manage_settings,
    receiver_coordinators,
    receiver_subentries,
)
from custom_components.rtl_433.settings import device_clear_delay
from homeassistant.config_entries import (
    SOURCE_USER,
    ConfigEntries,
    ConfigEntryDisabler,
    ConfigEntryState,
    ConfigSubentry,
)
from homeassistant.const import (
    CONF_HOST,
    CONF_PATH,
    CONF_PORT,
    EVENT_HOMEASSISTANT_STARTED,
)
from homeassistant.core import CoreState, callback
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import (
    device_registry as dr,
    entity_registry as er,
    issue_registry as ir,
)
from homeassistant.util import dt as dt_util

from .conftest import build_receiver_subentry, receiver_id as first_receiver_id
from .test_migration_roundtrip import _seed_v2_registry, _v2_entry

VALIDATE = "custom_components.rtl_433.config_flow.Rtl433Coordinator.validate_connection"

MODEL = "Acurite-986"
SHARED_KEY = f"{MODEL}-5e7d"
SOLO_KEY = f"{MODEL}-0c11"
# ``object_suffix`` tails, as the shipped library spells them: the unique_id
# carries the descriptor's suffix, not the raw rtl_433 field key.
TEMP_SUFFIX = "T"
HUMIDITY_SUFFIX = "H"

SHARED = {SHARED_KEY: {CONF_MODEL: MODEL, DEVICE_FIELDS: ["temperature_C"]}}
SOLO = {SOLO_KEY: {CONF_MODEL: MODEL, DEVICE_FIELDS: ["humidity"]}}


# --------------------------------------------------------------------------- #
# Helpers.                                                                     #
# --------------------------------------------------------------------------- #
async def _location(hass, builder, host, devices=None, *, data=None, **kwargs):
    """Set up a location and return it."""
    entry = builder(host=host, devices=deepcopy(devices), version=3, **kwargs)
    entry.add_to_hass(hass)
    if data:
        hass.config_entries.async_update_entry(entry, data={**entry.data, **data})
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


async def _two_locations(hass, builder):
    """Return ``(source, target)``, the source being the older of the two.

    Both have ``SHARED_KEY``; only the source has ``SOLO_KEY``. The target is the
    newer so that no test passes because of which one was added first.
    """
    source = await _location(hass, builder, "garage.local", {**SHARED, **SOLO})
    target = await _location(hass, builder, "attic.local", SHARED)
    return source, target


async def _enter_server(hass, target, host="garage.local"):
    """Enter a server in the target's "Add a receiver" form."""
    result = await hass.config_entries.subentries.async_init(
        (target.entry_id, "receiver"), context={"source": SOURCE_USER}
    )
    return await hass.config_entries.subentries.async_configure(
        result["flow_id"],
        {
            CONF_HOST: host,
            CONF_PORT: 8433,
            CONF_PATH: "/ws",
            "secure": False,
            CONF_MANAGE_SETTINGS: True,
        },
    )


async def _submit(hass, result):
    """Submit the confirmation and let everything it starts finish."""
    result = await hass.config_entries.subentries.async_configure(result["flow_id"], {})
    await hass.async_block_till_done()
    return result


async def _merge(hass, target, host="garage.local"):
    """Go through the whole flow and return how it ended."""
    result = await _enter_server(hass, target, host)
    assert result["step_id"] == "merge"
    return await _submit(hass, result)


def _entity(hass, entry, tail, domain="sensor"):
    """Return the registry row for ``{entry}:{tail}``, or ``None``."""
    ent_reg = er.async_get(hass)
    entity_id = ent_reg.async_get_entity_id(domain, DOMAIN, f"{entry.entry_id}:{tail}")
    return None if entity_id is None else ent_reg.async_get(entity_id)


def _device(hass, entry, tail=None):
    """Return the device for ``{entry}:{tail}``, or the location's own."""
    identifier = entry.entry_id if tail is None else f"{entry.entry_id}:{tail}"
    return dr.async_get(hass).async_get_device_by_identifier(
        (DOMAIN, identifier), entry.entry_id
    )


def _snapshot(hass, *entries):
    """Everything about these locations a merge could change."""
    return (
        [entry.as_dict() for entry in entries],
        {
            (row.id, row.entity_id, row.unique_id, row.device_id, row.disabled_by)
            for entry in entries
            for row in er.async_entries_for_config_entry(
                er.async_get(hass), entry.entry_id
            )
        },
        {
            (device.id, frozenset(device.identifiers))
            for entry in entries
            for device in dr.async_entries_for_config_entry(
                dr.async_get(hass), entry.entry_id
            )
        },
    )


def _assert_merged(hass, source, target, rows):
    """The source is gone and ``rows`` (row ids) all belong to the target."""
    assert hass.config_entries.async_get_entry(source.entry_id) is None
    assert target.state is ConfigEntryState.LOADED
    owned = {
        row.id: row
        for row in er.async_entries_for_config_entry(
            er.async_get(hass), target.entry_id
        )
    }
    assert rows <= owned.keys()
    # Nothing was created a second time beside a row that had not moved yet. The
    # one new kind is "Last seen", which a device gets for each receiver.
    assert {
        row.unique_id.rsplit(":", 1)[1] for row in owned.values() if row.id not in rows
    } <= {"last_seen"}
    for row in owned.values():
        assert row.unique_id.startswith(f"{target.entry_id}:")
        assert dr.async_get(hass).async_get(row.device_id) is not None
    # The registry rebuilds an entity under its row's id, so every row that is
    # enabled has a state again.
    for row in owned.values():
        if row.disabled_by is None:
            assert hass.states.get(row.entity_id) is not None


def _surviving_rows(hass, source, target):
    """The row ids that have to be there after a merge: all but the duplicates."""
    ent_reg = er.async_get(hass)
    duplicates, survivors = location_merge._split_rows(
        ent_reg, source.entry_id, target.entry_id
    )
    assert duplicates and survivors
    return {row.id for row in survivors} | {
        row.id for row in er.async_entries_for_config_entry(ent_reg, target.entry_id)
    }


# --------------------------------------------------------------------------- #
# The flow.                                                                    #
# --------------------------------------------------------------------------- #
async def test_entering_another_locations_server_merges_that_location(
    hass, receiver_entry_builder, caplog
):
    """The whole path: enter the server, read the warning, submit, done.

    The server is off throughout. Its location can still be merged, so nothing
    may try to connect to it.
    """
    source, target = await _two_locations(hass, receiver_entry_builder)
    rows = _surviving_rows(hass, source, target)
    copy = _entity(hass, source, f"{SHARED_KEY}:{TEMP_SUFFIX}")
    kept = _entity(hass, target, f"{SHARED_KEY}:{TEMP_SUFFIX}")
    moved_receiver = first_receiver_id(source)

    with patch(VALIDATE, side_effect=AssertionError("must not connect")):
        result = await _enter_server(hass, target)

        assert result["type"] is FlowResultType.FORM
        assert result["step_id"] == "merge"
        assert not result["errors"]
        text = result["description_placeholders"]
        assert text["source"] == "rtl_433 (garage.local)"
        assert text["target"] == "rtl_433 (attic.local)"
        assert text["receivers"] == "rtl_433 (garage.local)"
        assert (text["moved"], text["shared"]) == ("1", "1")
        assert text["removed"].startswith("**Entities that will be removed (1)**\n\n")
        assert text["removed"].endswith(f"\n\n- `{copy.entity_id}`")
        # Nothing happens before the confirmation is submitted.
        assert source.state is ConfigEntryState.LOADED

        result = await _submit(hass, result)

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "locations_merged"
    _assert_merged(hass, source, target, rows)
    ent_reg = er.async_get(hass)
    assert ent_reg.async_get(copy.entity_id) is None
    assert ent_reg.async_get(kept.entity_id).id == kept.id
    assert [item.subentry_id for item in receiver_subentries(target)] == [
        first_receiver_id(target),
        moved_receiver,
    ]
    assert set(receiver_coordinators(hass, target)) == {
        first_receiver_id(target),
        moved_receiver,
    }
    assert target.data[CONF_MERGED_LOCATIONS] == {source.entry_id: [moved_receiver]}
    assert not hass.config_entries.subentries.async_progress()
    # It worked the first time, and not because setting up the target repeated it.
    assert "was interrupted" not in caplog.text


async def test_locations_with_the_same_name_are_told_apart(
    hass, receiver_entry_builder
):
    """Two servers on one computer get equal titles, so addresses are added."""
    source, target = await _two_locations(hass, receiver_entry_builder)
    for entry in (source, target):
        hass.config_entries.async_update_entry(entry, title="rtl_433 (pi)")
    hass.config_entries.async_add_subentry(
        source,
        ConfigSubentry(**build_receiver_subentry(host="garage.local", port=8434)),
    )
    await hass.async_block_till_done()

    text = (await _enter_server(hass, target))["description_placeholders"]

    source_name = "rtl_433 (pi) [garage.local:8433, garage.local:8434]"
    assert text["source"] == source_name
    assert text["target"] == "rtl_433 (pi) [attic.local:8433]"
    assert f"The copies in {source_name} are removed" in text["removed"]


async def test_a_server_this_location_already_has_is_refused(
    hass, receiver_entry_builder
):
    """A location is not merged into itself, and an offline server says so too."""
    _, target = await _two_locations(hass, receiver_entry_builder)

    with patch(VALIDATE, side_effect=AssertionError("must not connect")):
        result = await _enter_server(hass, target, "attic.local")

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"


@pytest.mark.parametrize("identity", ["hub:garage.local:8433", "serial:0001"])
async def test_the_server_is_recognized_by_address_or_by_identity(
    hass, receiver_entry_builder, identity
):
    """A receiver found by discovery is keyed by its radio; one that moved, by host."""
    target = await _location(hass, receiver_entry_builder, "attic.local")
    source = receiver_entry_builder(
        receivers=[
            build_receiver_subentry(
                host="garage.local" if identity.startswith("serial") else "10.0.0.9",
                unique_id=identity,
            )
        ]
    )
    source.add_to_hass(hass)

    result = await _enter_server(hass, target)

    assert result["step_id"] == "merge"


async def test_closing_the_confirmation_changes_nothing(hass, receiver_entry_builder):
    """The way out of the form is to close it."""
    source, target = await _two_locations(hass, receiver_entry_builder)
    before = _snapshot(hass, source, target)

    result = await _enter_server(hass, target)
    hass.config_entries.subentries.async_abort(result["flow_id"])
    await hass.async_block_till_done()

    assert _snapshot(hass, source, target) == before
    assert source.state is target.state is ConfigEntryState.LOADED
    assert not ir.async_get(hass).issues


async def test_closing_the_browser_does_not_stop_a_merge(hass, receiver_entry_builder):
    """Home Assistant cancels the request; what it started has to finish."""
    source, target = await _two_locations(hass, receiver_entry_builder)
    rows = _surviving_rows(hass, source, target)
    result = await _enter_server(hass, target)
    original = hass.config_entries.async_unload
    unloading, go_on = asyncio.Event(), asyncio.Event()

    async def _unload(entry_id, **kwargs):
        unloading.set()
        await go_on.wait()
        return await original(entry_id, **kwargs)

    with patch.object(hass.config_entries, "async_unload", _unload):
        request = hass.async_create_task(
            hass.config_entries.subentries.async_configure(result["flow_id"], {})
        )
        await unloading.wait()
        request.cancel()
        with pytest.raises(asyncio.CancelledError):
            await request
        go_on.set()
        await hass.async_block_till_done()

    _assert_merged(hass, source, target, rows)


async def test_a_changed_location_is_confirmed_again(hass, receiver_entry_builder):
    """More to lose than the form said means asking again, not going ahead."""
    source, target = await _two_locations(hass, receiver_entry_builder)
    result = await _enter_server(hass, target)

    # Someone adds the source's other device to the target in the meantime.
    hass.config_entries.async_update_entry(
        target, data={**target.data, CONF_DEVICES: {**SHARED, **SOLO}}
    )
    await hass.config_entries.async_reload(target.entry_id)
    await hass.async_block_till_done()
    before = _snapshot(hass, source, target)
    lost = _entity(hass, source, f"{SOLO_KEY}:{HUMIDITY_SUFFIX}").entity_id

    result = await _submit(hass, result)

    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "merge"
    assert result["errors"] == {"base": "merge_changed"}
    assert f"- `{lost}`" in result["description_placeholders"]["removed"]
    assert result["description_placeholders"]["shared"] == "2"
    assert _snapshot(hass, source, target) == before
    assert source.state is target.state is ConfigEntryState.LOADED

    result = await _submit(hass, result)
    assert result["reason"] == "locations_merged"
    assert er.async_get(hass).async_get(lost) is None


async def test_a_change_while_unloading_loads_both_again(hass, receiver_entry_builder):
    """The last check is made once nothing can change any more."""
    source, target = await _two_locations(hass, receiver_entry_builder)
    expected = await plan_location_merge(hass, source, target)
    before = _snapshot(hass, source, target)
    original = hass.config_entries.async_unload

    async def _unload(entry_id):
        result = await original(entry_id)
        if entry_id == target.entry_id:
            hass.config_entries.async_update_entry(source, title="Garage")
        return result

    with (
        patch.object(hass.config_entries, "async_unload", _unload),
        pytest.raises(LocationMergeChanged) as raised,
    ):
        await async_consolidate_location(hass, source, target, expected)
    await hass.async_block_till_done()

    assert raised.value.plan.source_title == "Garage"
    assert source.state is target.state is ConfigEntryState.LOADED
    assert _snapshot(hass, source, target)[1:] == before[1:]


async def test_a_location_merged_meanwhile_ends_the_flow(hass, receiver_entry_builder):
    """Two open forms for the same merge: the second finds the server here."""
    _, target = await _two_locations(hass, receiver_entry_builder)
    first = await _enter_server(hass, target)
    second = await _enter_server(hass, target)

    assert (await _submit(hass, first))["reason"] == "locations_merged"
    assert (await _submit(hass, second))["reason"] == "already_configured"


async def test_two_opposite_merges_at_once_do_one(hass, receiver_entry_builder):
    """Merging A into B and B into A together must not empty both."""
    one, two = await _two_locations(hass, receiver_entry_builder)
    first = hass.async_create_task(async_consolidate_location(hass, one, two))
    second = hass.async_create_task(async_consolidate_location(hass, two, one))

    await first
    with pytest.raises(LocationMergeError):
        await second
    await hass.async_block_till_done()

    assert hass.config_entries.async_entries(DOMAIN) == [two]
    assert two.state is ConfigEntryState.LOADED
    assert len(receiver_subentries(two)) == 2


async def test_a_long_list_of_entities_is_cut_short(hass, receiver_entry_builder):
    """Twenty by name, and the number of the rest. The repair has them all."""
    devices = {
        f"{MODEL}-{number}": {CONF_MODEL: MODEL, DEVICE_FIELDS: ["temperature_C"]}
        for number in range(23)
    }
    source = await _location(hass, receiver_entry_builder, "garage.local", devices)
    target = await _location(hass, receiver_entry_builder, "attic.local", devices)

    result = await _enter_server(hass, target)
    removed = result["description_placeholders"]["removed"]
    assert "removed (23)" in removed
    assert removed.count("\n- `") == 20
    assert removed.endswith("\n- and 3 more")

    await _submit(hass, result)
    issue = ir.async_get(hass).async_get_issue(
        DOMAIN, f"history_merged_on_consolidation_{target.entry_id}_{source.entry_id}"
    )
    assert issue.translation_placeholders["entities"].count(", ") == 22


async def test_a_list_that_just_fits_is_not_cut(hass, receiver_entry_builder):
    """There is no "and 0 more"."""
    devices = {
        f"{MODEL}-{number}": {CONF_MODEL: MODEL, DEVICE_FIELDS: ["temperature_C"]}
        for number in range(20)
    }
    await _location(hass, receiver_entry_builder, "garage.local", devices)
    target = await _location(hass, receiver_entry_builder, "attic.local", devices)

    result = await _enter_server(hass, target)
    removed = result["description_placeholders"]["removed"]
    assert removed.count("\n- ") == 20
    assert "more" not in removed.splitlines()[-1]
    assert result["description_placeholders"]["changes"].startswith(
        "**What else changes**\n\n- Devices that are in both locations keep"
    )


async def test_nothing_lost_says_so_and_raises_no_repair(hass, receiver_entry_builder):
    """Two locations with no device in common merge without losing anything."""
    await _location(hass, receiver_entry_builder, "garage.local", SOLO)
    target = await _location(hass, receiver_entry_builder, "attic.local", SHARED)

    result = await _enter_server(hass, target)
    text = result["description_placeholders"]
    assert text["removed"] == (
        "No entities will be removed. They all keep their names and history."
    )
    assert text["changes"] == ""

    assert (await _submit(hass, result))["reason"] == "locations_merged"
    assert not ir.async_get(hass).issues


async def test_the_removed_entities_are_listed_in_a_repair(
    hass, receiver_entry_builder
):
    """The confirmation is gone by the time an automation is found not to work."""
    source, target = await _two_locations(hass, receiver_entry_builder)
    lost = _entity(hass, source, f"{SHARED_KEY}:{TEMP_SUFFIX}").entity_id

    await _merge(hass, target)

    issue = ir.async_get(hass).async_get_issue(
        DOMAIN, f"history_merged_on_consolidation_{target.entry_id}_{source.entry_id}"
    )
    assert issue.translation_key == "history_merged_on_consolidation"
    assert issue.translation_placeholders == {
        "location": target.title,
        "entities": lost,
    }
    assert issue.is_fixable is False
    assert issue.is_persistent is True
    assert issue.severity is ir.IssueSeverity.WARNING


# --------------------------------------------------------------------------- #
# Locations that are not simply loaded.                                        #
# --------------------------------------------------------------------------- #
async def test_a_disabled_location_is_merged_and_enabled(hass, receiver_entry_builder):
    """Its receivers and entities work again, and the form says they will.

    Something the user disabled by itself stays disabled.
    """
    source, target = await _two_locations(hass, receiver_entry_builder)
    own = _entity(hass, source, f"{SOLO_KEY}:{HUMIDITY_SUFFIX}")
    link = _entity(
        hass, source, f"{SOLO_KEY}:{first_receiver_id(source)}:last_seen"
    ).entity_id
    assert er.async_get(hass).async_get(link).disabled_by is not None
    await hass.config_entries.async_set_disabled_by(
        source.entry_id, ConfigEntryDisabler.USER
    )
    await hass.async_block_till_done()
    ent_reg = er.async_get(hass)
    assert ent_reg.async_get(own.entity_id).disabled_by is not None

    result = await _enter_server(hass, target)
    assert (
        "- rtl_433 (garage.local) is disabled. Its receivers and devices are turned "
        "on again."
    ) in result["description_placeholders"]["changes"]
    assert (await _submit(hass, result))["reason"] == "locations_merged"

    assert ent_reg.async_get(own.entity_id).disabled_by is None
    assert hass.states.get(own.entity_id) is not None
    assert _device(hass, target, SOLO_KEY).disabled_by is None
    assert ent_reg.async_get(link).disabled_by is er.RegistryEntryDisabler.INTEGRATION
    # It is still on its device, though Home Assistant leaves disabled entities
    # out of a device's unless asked.
    assert ent_reg.async_get(link).device_id == _device(hass, target, SOLO_KEY).id


async def test_a_disabled_entity_of_a_shared_device_keeps_a_device(
    hass, receiver_entry_builder
):
    """The source's copy of a shared device goes; its disabled entities may not.

    Loading the target gives an entity its device again, if something still creates
    that entity, so this looks before it does.
    """
    source, target = await _two_locations(hass, receiver_entry_builder)
    link = _entity(hass, source, f"{SHARED_KEY}:{first_receiver_id(source)}:last_seen")
    assert link.disabled_by is not None

    with patch(
        "custom_components.rtl_433._async_setup_receiver", side_effect=RuntimeError
    ):
        await _merge(hass, target)

    assert target.state is ConfigEntryState.SETUP_ERROR
    moved = er.async_get(hass).async_get(link.entity_id)
    assert moved.id == link.id
    assert moved.device_id == _device(hass, target, SHARED_KEY).id
    # Likewise a receiver's own entities, which have to stay with it.
    receiver_id = first_receiver_id(source)
    row = _entity(hass, target, f"receiver:{receiver_id}:connectivity", "binary_sensor")
    assert row.config_subentry_id == receiver_id


async def test_a_disabled_location_cannot_take_another_in(hass, receiver_entry_builder):
    """It could not load afterwards, so every device would stop."""
    source, target = await _two_locations(hass, receiver_entry_builder)
    await hass.config_entries.async_set_disabled_by(
        target.entry_id, ConfigEntryDisabler.USER
    )
    before = _snapshot(hass, source, target)

    result = await _enter_server(hass, target)
    assert result["reason"] == "merge_location_disabled"
    with pytest.raises(LocationMergeError, match="is disabled"):
        await async_consolidate_location(hass, source, target)
    assert _snapshot(hass, source, target) == before


@pytest.mark.parametrize("which", ["source", "target"])
async def test_a_location_that_is_not_loaded_can_be_merged(
    hass, receiver_entry_builder, which
):
    """The merge works from what is stored, on both sides."""
    source, target = await _two_locations(hass, receiver_entry_builder)
    rows = _surviving_rows(hass, source, target)
    entry = source if which == "source" else target
    assert await hass.config_entries.async_unload(entry.entry_id)

    assert (await _merge(hass, target))["reason"] == "locations_merged"

    _assert_merged(hass, source, target, rows)


async def test_a_location_waiting_to_retry_can_be_merged(hass, receiver_entry_builder):
    """One that failed to start is a likely reason to want to merge it."""
    source, target = await _two_locations(hass, receiver_entry_builder)
    rows = _surviving_rows(hass, source, target)
    with patch(
        "custom_components.rtl_433._async_setup_receiver",
        side_effect=repairs.CannotConnect("off"),
    ):
        await hass.config_entries.async_reload(source.entry_id)
    assert source.state is ConfigEntryState.SETUP_ERROR

    assert (await _merge(hass, target))["reason"] == "locations_merged"

    _assert_merged(hass, source, target, rows)


@pytest.mark.parametrize("which", ["source", "target"])
@pytest.mark.parametrize(
    "state",
    [
        ConfigEntryState.MIGRATION_ERROR,
        ConfigEntryState.FAILED_UNLOAD,
        ConfigEntryState.SETUP_IN_PROGRESS,
    ],
)
async def test_a_location_that_cannot_be_unloaded_is_refused(
    hass, receiver_entry_builder, which, state
):
    """Home Assistant will not unload these, so nothing is started."""
    source, target = await _two_locations(hass, receiver_entry_builder)
    entry = source if which == "source" else target
    before = _snapshot(hass, source, target)
    entry.mock_state(hass, state)

    result = await _enter_server(hass, target)

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "merge_unavailable"
    assert _snapshot(hass, source, target) == before
    entry.mock_state(hass, ConfigEntryState.LOADED)


async def test_the_guards_say_what_is_wrong(hass, receiver_entry_builder):
    """Each combination that has no meaningful result is refused."""
    source, target = await _two_locations(hass, receiver_entry_builder)
    with pytest.raises(
        LocationMergeError, match="A location cannot be merged into itself"
    ):
        await async_consolidate_location(hass, target, target)

    empty = receiver_entry_builder(receivers=[])
    empty.add_to_hass(hass)
    for wrong in ((empty, target), (source, empty)):
        with pytest.raises(LocationMergeError, match="holds no receiver"):
            await async_consolidate_location(hass, *wrong)

    twin = receiver_entry_builder(host="attic.local")
    twin.add_to_hass(hass)
    with pytest.raises(
        LocationMergeError, match="Both locations hold the same receiver"
    ):
        await async_consolidate_location(hass, twin, target)

    await hass.config_entries.async_remove(source.entry_id)
    with pytest.raises(LocationMergeError, match="no longer exists"):
        await async_consolidate_location(hass, source, target)


async def test_receivers_without_an_identity_are_not_the_same_one(
    hass, receiver_entry_builder
):
    """A receiver upgraded from an entry with no unique_id has none either."""
    source, target = await _two_locations(hass, receiver_entry_builder)
    for entry in (source, target):
        hass.config_entries.async_update_subentry(
            entry, receiver_subentries(entry)[0], unique_id=None
        )
    await hass.async_block_till_done()

    assert (await _merge(hass, target))["reason"] == "locations_merged"
    assert len(receiver_subentries(target)) == 2


# --------------------------------------------------------------------------- #
# Several receivers, and several merges.                                       #
# --------------------------------------------------------------------------- #
async def test_both_locations_may_have_several_receivers(hass, receiver_entry_builder):
    """All of the source's move, each with its device and controls."""
    source = await _location(
        hass,
        receiver_entry_builder,
        "garage.local",
        {**SHARED, **SOLO},
        receivers=[
            build_receiver_subentry(host="garage.local"),
            build_receiver_subentry(host="shed.local"),
        ],
    )
    target = await _location(
        hass,
        receiver_entry_builder,
        "attic.local",
        SHARED,
        receivers=[
            build_receiver_subentry(host="attic.local"),
            build_receiver_subentry(host="hall.local"),
        ],
    )
    rows = _surviving_rows(hass, source, target)
    moved = [item.subentry_id for item in receiver_subentries(source)]
    controls = {
        item: _entity(hass, source, f"receiver:{item}:center_frequency", "number")
        for item in moved
    }
    devices = {item: _device(hass, source, f"receiver:{item}") for item in moved}

    # Any of the source's servers finds it, not only the first.
    result = await _enter_server(hass, target, "shed.local")
    assert result["description_placeholders"]["receivers"] == (
        "rtl_433 (garage.local), rtl_433 (shed.local)"
    )
    assert (await _submit(hass, result))["reason"] == "locations_merged"

    _assert_merged(hass, source, target, rows)
    assert [item.data[CONF_HOST] for item in receiver_subentries(target)] == [
        "attic.local",
        "hall.local",
        "garage.local",
        "shed.local",
    ]
    for item in moved:
        device = _device(hass, target, f"receiver:{item}")
        assert device.id == devices[item].id
        assert device.config_subentry_id == item
        control = _entity(hass, target, f"receiver:{item}:center_frequency", "number")
        assert control.id == controls[item].id
        assert control.config_subentry_id == item
        assert control.device_id == device.id


async def test_a_merged_location_can_be_merged_again(hass, receiver_entry_builder):
    """Rows may be restored from before either merge, so both notes are kept."""
    first = await _location(hass, receiver_entry_builder, "garage.local", SOLO)
    second = await _location(hass, receiver_entry_builder, "attic.local", SHARED)
    third = await _location(hass, receiver_entry_builder, "hall.local")
    first_receiver, second_receiver = map(first_receiver_id, (first, second))
    row = _entity(hass, first, f"{SOLO_KEY}:{HUMIDITY_SUFFIX}")

    assert (await _merge(hass, second))["reason"] == "locations_merged"
    assert (await _merge(hass, third, "attic.local"))["reason"] == "locations_merged"

    assert third.data[CONF_MERGED_LOCATIONS] == {
        first.entry_id: [first_receiver],
        second.entry_id: [second_receiver],
    }
    assert _entity(hass, third, f"{SOLO_KEY}:{HUMIDITY_SUFFIX}").id == row.id
    assert len(receiver_subentries(third)) == 3


# --------------------------------------------------------------------------- #
# Names, areas, devices.                                                       #
# --------------------------------------------------------------------------- #
async def test_only_the_duplicates_are_removed(hass, receiver_entry_builder):
    """Everything else is the same row before and after, customizations included.

    A merge that deleted rows and let the reload create them again would look the
    same until the history graph was opened. So this watches what the registries
    themselves say was removed.
    """
    source, target = await _two_locations(hass, receiver_entry_builder)
    rows = _surviving_rows(hass, source, target)
    ent_reg = er.async_get(hass)
    dev_reg = dr.async_get(hass)
    removed_entities: list[str] = []
    removed_devices: list[str] = []

    @callback
    def _entity_event(event):
        if event.data["action"] == "remove":
            removed_entities.append(event.data["entity_id"])

    @callback
    def _device_event(event):
        if event.data["action"] == "remove":
            removed_devices.append(event.data["device_id"])

    hass.bus.async_listen(er.EVENT_ENTITY_REGISTRY_UPDATED, _entity_event)
    hass.bus.async_listen(dr.EVENT_DEVICE_REGISTRY_UPDATED, _device_event)

    solo_device = _device(hass, source, SOLO_KEY)
    solo = _entity(hass, source, f"{SOLO_KEY}:{HUMIDITY_SUFFIX}")
    copy = _entity(hass, source, f"{SHARED_KEY}:{TEMP_SUFFIX}")
    kept = _entity(hass, target, f"{SHARED_KEY}:{TEMP_SUFFIX}")
    dev_reg.async_update_device(solo_device.id, name_by_user="The shed", area_id="yard")
    ent_reg.async_update_entity(solo.entity_id, name="Damp", icon="mdi:water")
    ent_reg.async_update_entity(kept.entity_id, name="Kept")
    ent_reg.async_update_entity(copy.entity_id, name="Lost")
    gone = {_device(hass, source, SHARED_KEY).id, _device(hass, source).id}

    await _merge(hass, target)

    _assert_merged(hass, source, target, rows)
    assert removed_entities == [copy.entity_id]
    # The copy of the shared device, and the source's own device.
    assert sorted(removed_devices) == sorted(gone)
    device = _device(hass, target, SOLO_KEY)
    # Automations that name the device go on working: its id has not changed.
    assert device.id == solo_device.id
    assert (device.name_by_user, device.area_id) == ("The shed", "yard")
    assert device.config_subentry_id is None
    moved = ent_reg.async_get(solo.entity_id)
    assert (moved.name, moved.icon) == ("Damp", "mdi:water")
    assert moved.device_id == solo_device.id
    assert ent_reg.async_get(kept.entity_id).name == "Kept"


async def test_an_unrecognizable_row_moves_as_it_is(
    hass, receiver_entry_builder, caplog
):
    """An id that does not start with the location's is not rewritten or lost."""
    source, target = await _two_locations(hass, receiver_entry_builder)
    ent_reg = er.async_get(hass)
    odd = ent_reg.async_get_or_create(
        "sensor", DOMAIN, f"{source.entry_id}x:odd", config_entry=source
    )
    dr.async_get(hass).async_get_or_create(
        config_entry_id=source.entry_id, identifiers={("other", "thing")}
    )

    await _merge(hass, target)

    assert "was interrupted" not in caplog.text

    moved = ent_reg.async_get(odd.entity_id)
    assert (moved.id, moved.unique_id) == (odd.id, odd.unique_id)
    assert moved.config_entry_id == target.entry_id


# --------------------------------------------------------------------------- #
# Settings.                                                                    #
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize(
    ("source_shared", "source_own", "target_shared", "target_own"),
    [
        (False, True, None, True),
        (False, None, True, True),
        (None, False, True, None),
        (None, None, False, True),
        (True, False, False, True),
    ],
)
async def test_no_receivers_radio_setting_changes(
    hass,
    receiver_entry_builder,
    source_shared,
    source_own,
    target_shared,
    target_own,
):
    """A radio the user kept Home Assistant away from stays that way.

    An older version stored the setting for a whole location, where it overrides
    each receiver's own. Leaving one in either location would decide for the
    receivers of the other.
    """

    def _options(shared):
        return {} if shared is None else {CONF_MANAGE_SETTINGS: shared}

    source = await _location(
        hass,
        receiver_entry_builder,
        "garage.local",
        manage_settings=source_own,
        options=_options(source_shared),
    )
    target = await _location(
        hass,
        receiver_entry_builder,
        "attic.local",
        manage_settings=target_own,
        options=_options(target_shared),
    )
    before = {
        item.subentry_id: _receiver_manage_settings(entry, item)
        for entry in (source, target)
        for item in receiver_subentries(entry)
    }

    await _merge(hass, target)

    assert CONF_MANAGE_SETTINGS not in target.options
    assert {
        item.subentry_id: _receiver_manage_settings(target, item)
        for item in receiver_subentries(target)
    } == before
    assert {
        key: coordinator.manage_settings
        for key, coordinator in receiver_coordinators(hass, target).items()
    } == before


async def test_the_managed_radio_settings_move_with_the_receiver(
    hass, hass_storage, receiver_entry_builder
):
    """They are stored under the receiver's id, which does not change."""
    source, target = await _two_locations(hass, receiver_entry_builder)
    moved = first_receiver_id(source)
    await receiver_coordinators(hass, source)[moved].set_sdr("ppm_error", 7)
    on_disk = deepcopy(hass_storage[sdr_store_key(moved)]["data"])
    assert on_disk["values"]["ppm_error"] == 7

    await _merge(hass, target)

    coordinator = receiver_coordinators(hass, target)[moved]
    assert coordinator.get_desired("ppm_error") == 7
    assert hass_storage[sdr_store_key(moved)]["data"] == on_disk


@pytest.mark.parametrize(
    ("old", "new", "text"),
    [
        (600, None, "a time that depends on the type of device|after 600 seconds"),
        (None, 0, "never|a time that depends on the type of device"),
        (900, 60, "after 60 seconds|after 900 seconds"),
        (600, 600, None),
        (None, None, None),
    ],
)
async def test_the_targets_default_timeout_is_used_and_announced(
    hass, receiver_entry_builder, old, new, text
):
    """Said only when it changes how a device that moves behaves."""
    source = await _location(
        hass, receiver_entry_builder, "garage.local", {**SHARED, **SOLO}
    )
    target = await _location(hass, receiver_entry_builder, "attic.local", SHARED)
    for entry, value in ((source, old), (target, new)):
        if value is not None:
            hass.config_entries.async_update_entry(
                entry, options={CONF_AVAILABILITY_TIMEOUT: value}
            )

    result = await _enter_server(hass, target)
    changes = result["description_placeholders"]["changes"]
    if text is None:
        assert "unavailable" not in changes
    else:
        new_text, old_text = text.split("|")
        assert (
            "\n- Devices that move use the setting of rtl_433 (attic.local) for when "
            f"to mark a device unavailable: {new_text}. In rtl_433 (garage.local) it "
            f"was: {old_text}."
        ) in changes
    await _submit(hass, result)

    assert target.options.get(CONF_AVAILABILITY_TIMEOUT) == new
    assert CONF_AVAILABILITY_TIMEOUT not in target.data


async def test_a_default_timeout_no_moved_device_uses_is_not_announced(
    hass, receiver_entry_builder
):
    """A device with a timeout of its own keeps it, whatever the default is."""
    own = {SOLO_KEY: {**SOLO[SOLO_KEY], DEVICE_TIMEOUT_OVERRIDE: 0}}
    source = await _location(
        hass,
        receiver_entry_builder,
        "garage.local",
        {**SHARED, **own},
        availability_timeout=900,
    )
    target = await _location(hass, receiver_entry_builder, "attic.local", SHARED)

    plan = await plan_location_merge(hass, source, target)
    assert plan.timeout is None
    await _merge(hass, target)
    assert target.data[CONF_DEVICES][SOLO_KEY][DEVICE_TIMEOUT_OVERRIDE] == 0


async def test_device_settings_follow_the_device_that_stays(
    hass, receiver_entry_builder
):
    """The source's for a device only it has, the target's for a shared one."""
    gas = {"commodity": "gas", "unit": "m³", "scale": 1.0}
    await _location(
        hass,
        receiver_entry_builder,
        "garage.local",
        {
            SHARED_KEY: {**SHARED[SHARED_KEY], DEVICE_TIMEOUT_OVERRIDE: 111},
            SOLO_KEY: {
                **SOLO[SOLO_KEY],
                DEVICE_TIMEOUT_OVERRIDE: 222,
                DEVICE_CALIBRATION: gas,
                # Left here by an older version.
                DEVICE_MOTION_CLEAR_DELAY: 33,
            },
            "Motion-1": {CONF_MODEL: "Motion", DEVICE_FIELDS: ["motion"]},
        },
        options={
            CONF_DEVICES: {
                SHARED_KEY: {DEVICE_MOTION_CLEAR_DELAY: 11},
                "Motion-1": {DEVICE_MOTION_CLEAR_DELAY: 44},
            }
        },
    )
    target = await _location(
        hass,
        receiver_entry_builder,
        "attic.local",
        {
            SHARED_KEY: SHARED[SHARED_KEY],
            "Motion-2": {CONF_MODEL: "Motion", DEVICE_FIELDS: ["motion"]},
        },
        options={
            CONF_DEVICES: {
                "Motion-2": {DEVICE_MOTION_CLEAR_DELAY: 55},
                # From a device that has since been deleted here.
                SOLO_KEY: {DEVICE_MOTION_CLEAR_DELAY: 99},
            }
        },
    )

    result = await _enter_server(hass, target)
    assert (
        "\n- Devices that are in both locations keep the name, area and settings "
        "they have in rtl_433 (attic.local)."
    ) in result["description_placeholders"]["changes"]
    await _submit(hass, result)

    devices = target.data[CONF_DEVICES]
    assert DEVICE_TIMEOUT_OVERRIDE not in devices[SHARED_KEY]
    assert devices[SOLO_KEY][DEVICE_TIMEOUT_OVERRIDE] == 222
    assert devices[SOLO_KEY][DEVICE_CALIBRATION] == gas
    assert {key: device_clear_delay(target, key) for key in devices} == {
        SHARED_KEY: None,
        SOLO_KEY: 33,
        "Motion-1": 44,
        "Motion-2": 55,
    }


@pytest.mark.parametrize("ignored_by", ["source", "target"])
async def test_a_device_one_location_uses_stays_in_use(
    hass, receiver_entry_builder, ignored_by
):
    """Ignored in one, added in the other: it must not go quiet.

    The ignore list wins over the devices a location has, so combining the lists
    would leave a working device with no updates and nothing to say why.
    """
    used = {SHARED_KEY: SHARED[SHARED_KEY]}
    kwargs = {"ignored_devices": [SHARED_KEY, "Neighbour-1"]}
    source = await _location(
        hass,
        receiver_entry_builder,
        "garage.local",
        *([None] if ignored_by == "source" else [used]),
        **(kwargs if ignored_by == "source" else {}),
    )
    target = await _location(
        hass,
        receiver_entry_builder,
        "attic.local",
        *([None] if ignored_by == "target" else [used]),
        **(kwargs if ignored_by == "target" else {}),
    )
    assert source.entry_id != target.entry_id

    result = await _enter_server(hass, target)
    assert (
        "\n- These devices are ignored in one location and used in the other. They "
        f"stay in use: {SHARED_KEY}"
    ) in result["description_placeholders"]["changes"]
    await _submit(hass, result)

    assert target.data[CONF_IGNORED_DEVICES] == ["Neighbour-1"]
    assert _location_adopted_devices(target) == {SHARED_KEY}
    for coordinator in receiver_coordinators(hass, target).values():
        assert coordinator.adopted == {SHARED_KEY}
        assert coordinator.ignored == {"Neighbour-1"}


async def test_a_device_a_location_both_has_and_ignores_stays_ignored(
    hass, receiver_entry_builder
):
    """There it was not in use before, so nothing stops working."""
    source, target = await _two_locations(hass, receiver_entry_builder)
    hass.config_entries.async_update_entry(
        source, data={**source.data, CONF_IGNORED_DEVICES: [SOLO_KEY]}
    )

    await _merge(hass, target)

    assert target.data[CONF_IGNORED_DEVICES] == [SOLO_KEY]


async def test_two_locations_with_nothing_stored(hass, receiver_entry_builder):
    """None of the keys has to be there."""
    source = await _location(hass, receiver_entry_builder, "garage.local")
    target = await _location(hass, receiver_entry_builder, "attic.local")

    assert (await _merge(hass, target))["reason"] == "locations_merged"

    assert dict(target.data) == {
        CONF_DEVICES: {},
        CONF_IGNORED_DEVICES: [],
        CONF_USER_MAPPINGS: {},
        CONF_MERGED_LOCATIONS: {source.entry_id: [first_receiver_id(target, 1)]},
    }
    assert dict(target.options) == {}


# --------------------------------------------------------------------------- #
# Folding devices and mappings.                                                #
# --------------------------------------------------------------------------- #
def test_fold_devices_keeps_the_targets_record_and_adds_what_was_seen():
    """Settings are the target's; fields and event types come from both."""
    source = {
        SHARED_KEY: {
            CONF_MODEL: "Old-Model",
            DEVICE_FIELDS: ["humidity", "temperature_C"],
            DEVICE_TIMEOUT_OVERRIDE: 111,
            DEVICE_CALIBRATION: {"commodity": "gas"},
            DEVICE_EVENT_TYPES: {"button": ["2", "3"], "cmd": ["on"]},
        },
        SOLO_KEY: {CONF_MODEL: MODEL, DEVICE_FIELDS: ["humidity"]},
        "Nameless-1": {CONF_MODEL: "Acurite-606TX"},
    }
    target = {
        SHARED_KEY: {
            CONF_MODEL: MODEL,
            DEVICE_FIELDS: ["battery_ok", "temperature_C"],
            DEVICE_TIMEOUT_OVERRIDE: 900,
            DEVICE_EVENT_TYPES: {"button": ["1", "2"]},
        },
        "Nameless-1": {CONF_MODEL: "", DEVICE_FIELDS: ["rssi"]},
        "Bare-1": {},
    }
    originals = deepcopy((source, target))

    merged = _fold_devices(source, target)

    assert merged == {
        SHARED_KEY: {
            CONF_MODEL: MODEL,
            DEVICE_FIELDS: ["battery_ok", "humidity", "temperature_C"],
            DEVICE_TIMEOUT_OVERRIDE: 900,
            DEVICE_EVENT_TYPES: {"button": ["1", "2", "3"], "cmd": ["on"]},
        },
        SOLO_KEY: {CONF_MODEL: MODEL, DEVICE_FIELDS: ["humidity"]},
        "Nameless-1": {CONF_MODEL: "Acurite-606TX", DEVICE_FIELDS: ["rssi"]},
        "Bare-1": {CONF_MODEL: "", DEVICE_FIELDS: []},
    }
    # Copies, never shared with what either entry stores.
    merged[SOLO_KEY][DEVICE_FIELDS].append("tampered")
    merged[SHARED_KEY][DEVICE_EVENT_TYPES]["button"].append("tampered")
    assert (source, target) == originals


ONE = {"platform": "sensor", "object_suffix": "one"}
TWO = {"platform": "sensor", "object_suffix": "two"}


@pytest.mark.parametrize(
    ("source", "target", "merged", "left_out"),
    [
        # Each side's own overrides, kept side by side.
        ({"a": ONE}, {"b": TWO}, {"a": ONE, "b": TWO}, set()),
        ({"a": ONE}, {"a": ONE}, {"a": ONE}, set()),
        ({"a": ONE}, {"a": TWO}, {"a": TWO}, {"a"}),
        # The target has devices that report this one with the shipped mapping.
        ({"used": ONE}, {}, {}, {"used"}),
        # The same model on both sides: neither loses its fields.
        (
            {"models": {"M": {"a": ONE}, "N": {"a": ONE}}},
            {"models": {"M": {"b": TWO}}},
            {"models": {"M": {"a": ONE, "b": TWO}, "N": {"a": ONE}}},
            set(),
        ),
        (
            {"models": {"M": {"a": ONE, "b": TWO}}},
            {"models": {"M": {"a": TWO}}},
            {"models": {"M": {"a": TWO, "b": TWO}}},
            {"a"},
        ),
        # A model override only counts as in use for a device of that model.
        (
            {"models": {"T": {"used": ONE}, "M": {"used": ONE}}},
            {},
            {"models": {"M": {"used": ONE}}},
            {"used"},
        ),
        ({"skip_keys": ["x", "y"]}, {}, {"skip_keys": ["x", "y"]}, set()),
        (
            {"skip_keys": ["x", "used"]},
            {"skip_keys": ["z", "x"]},
            {"skip_keys": ["z", "x"]},
            {"used"},
        ),
        ({"skip_keys": ["y"]}, {"skip_keys": ["z"]}, {"skip_keys": ["z", "y"]}, set()),
        ({"a": ONE, "skip_keys": ["used"]}, {"a": TWO}, {"a": TWO}, {"a", "used"}),
        # What an old mappings file may have left behind.
        ({"models": None, "skip_keys": None}, {}, {}, set()),
        (
            {"models": {"M": None, "N": {"a": ONE}}, "skip_keys": ["y"]},
            {"models": None, "skip_keys": None},
            {"models": {"N": {"a": ONE}}, "skip_keys": ["y"]},
            set(),
        ),
    ],
)
def test_fold_mappings(source, target, merged, left_out):
    """The source's overrides are added unless they would change the target's."""
    originals = deepcopy((source, target))
    devices = {"T-1": {CONF_MODEL: "T", DEVICE_FIELDS: ["used"]}, "bare": {}}

    result = _fold_mappings(source, target, devices)

    assert result == (merged, left_out)
    for key in ("a", "models"):
        if isinstance(result[0].get(key), dict):
            result[0][key]["tampered"] = {}
    assert (source, target) == originals


@pytest.mark.parametrize(
    ("source_mappings", "target_mappings", "announced"),
    [
        # Only the source has one, and it moves along with the device.
        ({"humidity": ONE}, {}, ()),
        ({"models": {MODEL: {"humidity": ONE}}}, {}, ()),
        # Only the target has one, and it applies to the source's device.
        ({}, {"humidity": ONE}, ("humidity",)),
        ({}, {"models": {MODEL: {"humidity": ONE}}}, ("humidity",)),
        # One for another model does not.
        ({}, {"models": {"Other": {"humidity": ONE}}}, ()),
    ],
)
async def test_only_mappings_that_change_a_moved_device_are_announced(
    hass, receiver_entry_builder, source_mappings, target_mappings, announced
):
    """What counts is how the source's own devices are mapped before and after."""
    devices = {**SOLO, "Quiet-1": {CONF_MODEL: "Quiet"}}
    source = await _location(
        hass,
        receiver_entry_builder,
        "garage.local",
        devices,
        data={CONF_USER_MAPPINGS: source_mappings},
    )
    target = await _location(
        hass,
        receiver_entry_builder,
        "attic.local",
        data={CONF_USER_MAPPINGS: target_mappings},
    )

    assert (await plan_location_merge(hass, source, target)).mappings == announced


async def test_differing_mappings_are_announced(hass, receiver_entry_builder):
    """A moved device whose mapping changes is named by the field it is for."""
    custom = {
        "platform": "sensor",
        "object_suffix": "damp",
        "unit_of_measurement": "%",
    }
    source = await _location(
        hass,
        receiver_entry_builder,
        "garage.local",
        {**SHARED, **SOLO},
        data={CONF_USER_MAPPINGS: {"humidity": custom, "only_source": ONE}},
    )
    target = await _location(
        hass,
        receiver_entry_builder,
        "attic.local",
        {SHARED_KEY: {CONF_MODEL: MODEL, DEVICE_FIELDS: ["humidity"]}},
        data={CONF_USER_MAPPINGS: {"skip_keys": ["temperature_C"]}},
    )
    damp = _entity(hass, source, f"{SOLO_KEY}:damp")

    result = await _enter_server(hass, target)
    # ``temperature_C`` is one the source has no override for: it is the target's
    # that changes what happens to the source's devices.
    assert (
        "\n- The device mappings of the two locations differ for these fields, and "
        "those of rtl_433 (attic.local) are used: humidity, temperature_C. Entities "
        "from rtl_433 (garage.local) for these fields may change or stop updating."
    ) in result["description_placeholders"]["changes"]
    await _submit(hass, result)

    assert target.data[CONF_USER_MAPPINGS] == {
        "skip_keys": ["temperature_C"],
        "only_source": ONE,
    }
    # Its history is not deleted, though nothing updates it any more.
    assert er.async_get(hass).async_get(damp.entity_id).id == damp.id


# --------------------------------------------------------------------------- #
# Failures.                                                                    #
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("which", ["source", "target"])
@pytest.mark.parametrize("how", [False, RuntimeError("boom")])
async def test_a_location_that_will_not_unload_stops_the_merge(
    hass, receiver_entry_builder, which, how
):
    """Nothing is changed, and what was unloaded is loaded again."""
    source, target = await _two_locations(hass, receiver_entry_builder)
    before = _snapshot(hass, source, target)
    stuck = source if which == "source" else target
    original = hass.config_entries.async_unload

    async def _unload(entry_id):
        if entry_id != stuck.entry_id:
            return await original(entry_id)
        if isinstance(how, Exception):
            raise how
        return how

    with patch.object(hass.config_entries, "async_unload", _unload):
        result = await _merge(hass, target)

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "merge_failed"
    assert _snapshot(hass, source, target) == before
    assert source.state is target.state is ConfigEntryState.LOADED

    # And it can be tried again.
    assert (await _merge(hass, target))["reason"] == "locations_merged"


async def test_a_location_loaded_again_behind_its_back_stops_the_merge(
    hass, receiver_entry_builder
):
    """A reload from elsewhere while the other is unloading."""
    source, target = await _two_locations(hass, receiver_entry_builder)
    original = hass.config_entries.async_unload

    async def _unload(entry_id):
        result = await original(entry_id)
        if entry_id == target.entry_id:
            await hass.config_entries.async_setup(source.entry_id)
        return result

    with (
        patch.object(hass.config_entries, "async_unload", _unload),
        pytest.raises(LocationMergeError, match="was loaded again"),
    ):
        await async_consolidate_location(hass, source, target)

    assert source.state is target.state is ConfigEntryState.LOADED
    assert len(hass.config_entries.async_entries(DOMAIN)) == 2


async def test_a_disabled_source_is_not_started_by_a_failed_merge(
    hass, receiver_entry_builder
):
    """Putting things back does not mean loading what was not loaded."""
    source, target = await _two_locations(hass, receiver_entry_builder)
    await hass.config_entries.async_set_disabled_by(
        source.entry_id, ConfigEntryDisabler.USER
    )
    original = hass.config_entries.async_unload

    async def _unload(entry_id):
        return entry_id != target.entry_id and await original(entry_id)

    with patch.object(hass.config_entries, "async_unload", _unload):
        assert (await _merge(hass, target))["reason"] == "merge_failed"

    assert source.state is ConfigEntryState.NOT_LOADED


# Every call that changes something once the merge has begun.
_STEPS = [
    (ConfigEntries, "async_add_subentry"),
    (er.EntityRegistry, "async_remove"),
    (er.EntityRegistry, "async_update_entity"),
    (dr.DeviceRegistry, "async_update_device"),
    (dr.DeviceRegistry, "async_remove_device"),
    (ConfigEntries, "async_remove"),
]


@pytest.mark.parametrize("nth", [1, 2])
@pytest.mark.parametrize(("owner", "method"), _STEPS)
async def test_a_failed_step_is_repeated_at_once(
    hass, receiver_entry_builder, owner, method, nth
):
    """An exception part-way costs nothing: loading the target finishes the job."""
    source, target = await _two_locations(hass, receiver_entry_builder)
    rows = _surviving_rows(hass, source, target)
    original = getattr(owner, method)
    calls = 0

    def _fail_once(self, *args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == nth:
            raise RuntimeError("boom")
        return original(self, *args, **kwargs)

    with patch.object(owner, method, _fail_once):
        result = await _merge(hass, target)

    assert calls >= 1
    assert result["reason"] == "locations_merged"
    _assert_merged(hass, source, target, rows)


async def test_a_merge_that_moved_only_some_receivers_moves_the_rest(
    hass, receiver_entry_builder
):
    """The ones that are there already must not end the search for the others."""
    source = await _location(
        hass,
        receiver_entry_builder,
        "garage.local",
        SOLO,
        receivers=[
            build_receiver_subentry(host="garage.local"),
            build_receiver_subentry(host="shed.local"),
        ],
    )
    target = await _location(hass, receiver_entry_builder, "attic.local", SHARED)
    receivers = [item.subentry_id for item in receiver_subentries(source)]
    original = ConfigEntries.async_add_subentry

    def _refuse_the_second(self, entry, subentry):
        if subentry.subentry_id == receivers[1]:
            raise RuntimeError("boom")
        return original(self, entry, subentry)

    with patch.object(ConfigEntries, "async_add_subentry", _refuse_the_second):
        result = await _merge(hass, target)
    assert result["reason"] == "locations_merged_not_loaded"
    assert receivers[0] in target.subentries
    assert receivers[1] not in target.subentries

    assert await hass.config_entries.async_reload(target.entry_id)
    await hass.async_block_till_done()
    assert set(receivers) < set(target.subentries)
    assert hass.config_entries.async_get_entry(source.entry_id) is None


@pytest.mark.parametrize(("owner", "method"), _STEPS[:-1])
async def test_a_step_that_keeps_failing_is_finished_later(
    hass, receiver_entry_builder, owner, method
):
    """The user is told, nothing is created twice, and the next load finishes.

    The source must not load in the meantime. It would create its entities again
    under ids that are about to move.
    """
    source, target = await _two_locations(hass, receiver_entry_builder)
    rows = _surviving_rows(hass, source, target)

    with patch.object(owner, method, side_effect=RuntimeError("boom")):
        result = await _merge(hass, target)

        assert result["type"] is FlowResultType.ABORT
        assert result["reason"] == "locations_merged_not_loaded"
        assert target.state is ConfigEntryState.SETUP_RETRY
        assert "Could not finish merging" in target.reason
        issue = ir.async_get(hass).async_get_issue(
            DOMAIN, f"merged_location_not_loaded_{target.entry_id}"
        )
        assert issue.severity is ir.IssueSeverity.ERROR
        assert issue.translation_key == "merged_location_not_loaded"
        assert issue.translation_placeholders == {"location": target.title}
        assert issue.is_fixable is False

        assert not await hass.config_entries.async_setup(source.entry_id)
        assert source.state is ConfigEntryState.SETUP_ERROR
        assert source.reason == (
            "rtl_433 (garage.local) is being merged into rtl_433 (attic.local), which "
            "removes it the next time it loads"
        )

    assert await hass.config_entries.async_reload(target.entry_id)
    await hass.async_block_till_done()

    _assert_merged(hass, source, target, rows)
    assert {issue.translation_key for issue in ir.async_get(hass).issues.values()} == {
        "history_merged_on_consolidation"
    }


async def test_a_target_that_does_not_load_is_reported(hass, receiver_entry_builder):
    """The merge itself worked, so the source is gone and nothing is undone."""
    source, target = await _two_locations(hass, receiver_entry_builder)
    rows = _surviving_rows(hass, source, target)

    with patch(
        "custom_components.rtl_433._async_setup_receiver", side_effect=RuntimeError
    ):
        result = await _merge(hass, target)
    assert result["reason"] == "locations_merged_not_loaded"
    assert hass.config_entries.async_get_entry(source.entry_id) is None
    issue_id = f"merged_location_not_loaded_{target.entry_id}"
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is not None

    assert await hass.config_entries.async_reload(target.entry_id)
    await hass.async_block_till_done()
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is None
    _assert_merged(hass, source, target, rows)


def test_a_repair_raised_in_two_goes_lists_everything(hass, receiver_entry_builder):
    """The second half of an interrupted merge does not hide the first."""
    entry = receiver_entry_builder(host="attic.local")
    for entity_ids in (["sensor.b", "sensor.c"], ["sensor.a", "sensor.c"]):
        repairs.async_raise_history_merged(hass, entry, "source", entity_ids)
    repairs.async_raise_history_merged(hass, entry, "another", ["sensor.z"])

    assert {
        issue.issue_id: issue.translation_placeholders["entities"]
        for issue in ir.async_get(hass).issues.values()
    } == {
        f"history_merged_on_consolidation_{entry.entry_id}_source": (
            "sensor.a, sensor.b, sensor.c"
        ),
        f"history_merged_on_consolidation_{entry.entry_id}_another": "sensor.z",
    }


async def test_repairs_about_the_merged_location_are_cleared(
    hass, receiver_entry_builder
):
    """They link to a location that is gone, and nothing else would clear them."""
    source, target = await _two_locations(hass, receiver_entry_builder)
    stale = f"sample_rate_low_{source.entry_id}:{first_receiver_id(source)}"
    other = f"sample_rate_low_{target.entry_id}:{first_receiver_id(target)}"
    for domain, issue_id in ((DOMAIN, stale), (DOMAIN, other), ("else", stale)):
        ir.async_create_issue(
            hass,
            domain,
            issue_id,
            is_fixable=False,
            is_persistent=True,
            severity=ir.IssueSeverity.WARNING,
            translation_key="sample_rate_low",
        )
    with patch.object(repairs, "async_track_sample_rate", return_value=lambda: None):
        await _merge(hass, target)

    issues = ir.async_get(hass)
    assert issues.async_get_issue(DOMAIN, stale) is None
    assert issues.async_get_issue(DOMAIN, other) is not None
    assert issues.async_get_issue("else", stale) is not None


# --------------------------------------------------------------------------- #
# Power cuts.                                                                  #
# --------------------------------------------------------------------------- #
_CONFIG = "core.config_entries"
_REGISTRIES = {"core.entity_registry", "core.device_registry"}


async def _save(hass, hass_storage):
    """Write everything to disk and return a copy of it."""
    # The registries the test harness starts with have no real store of their own.
    await hass.config_entries._store.async_save(hass.config_entries._data_to_save())
    for module, store in (
        (er, er.EntityRegistryStore),
        (dr, dr.DeviceRegistryStore),
    ):
        await store(
            hass,
            module.STORAGE_VERSION_MAJOR,
            module.STORAGE_KEY,
            minor_version=module.STORAGE_VERSION_MINOR,
        ).async_save(module.async_get(hass)._data_to_save())
    return {key: deepcopy(hass_storage[key]) for key in {_CONFIG, *_REGISTRIES}}


async def _power_cut(hass, hass_storage, saved):
    """Start again from ``saved``, and set up every location in it.

    In the order Home Assistant does it: once it has started, it deletes devices
    whose config entry is gone, so everything has to have moved by then.
    """
    for entry in hass.config_entries.async_entries(DOMAIN):
        await hass.config_entries.async_unload(entry.entry_id)
    for entity_id in hass.states.async_entity_ids():
        hass.states.async_remove(entity_id)
    hass.set_state(CoreState.starting)
    hass_storage.update(deepcopy(saved))
    hass.config_entries = ConfigEntries(hass, {})
    await hass.config_entries.async_initialize()
    # The old registries go on listening. Empty, they have nothing to say.
    dr.async_get(hass)._devices.clear()
    er.async_get(hass).entities.clear()
    for module in (er, dr):
        del hass.data[module.DATA_REGISTRY]
    er.async_get.cache_clear()
    dr.async_setup(hass)
    await dr.async_load(hass)
    await er.async_load(hass)
    for entry in hass.config_entries.async_entries(DOMAIN):
        await hass.config_entries.async_setup(entry.entry_id)
    hass.set_state(CoreState.running)
    hass.bus.async_fire(EVENT_HOMEASSISTANT_STARTED)
    await hass.async_block_till_done()
    await _let_registries_clean_up(hass)


async def _let_registries_clean_up(hass):
    """Pass the seconds that they wait after a change before they do."""
    for seconds in (11, 22, 33):
        async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=seconds))
        await hass.async_block_till_done()


@pytest.mark.parametrize(
    "lost",
    [
        set(),
        _REGISTRIES,
        {"core.entity_registry"},
        {"core.device_registry"},
    ],
    ids=["nothing", "registries", "entity registry", "device registry"],
)
async def test_the_next_start_finishes_what_was_not_saved(
    hass, hass_storage, receiver_entry_builder, lost
):
    """Config entries are saved within a second; a registry can take minutes."""
    source, target = await _two_locations(hass, receiver_entry_builder)
    rows = _surviving_rows(hass, source, target)
    solo_device = _device(hass, source, SOLO_KEY).id
    before = await _save(hass, hass_storage)
    await _merge(hass, target)
    after = await _save(hass, hass_storage)

    await _power_cut(
        hass, hass_storage, {**after, **{key: before[key] for key in lost}}
    )

    target = hass.config_entries.async_get_entry(target.entry_id)
    _assert_merged(hass, source, target, rows)
    assert _device(hass, target, SOLO_KEY).id == solo_device
    assert len(target.subentries) == 2
    assert not dr.async_entries_for_config_entry(dr.async_get(hass), source.entry_id)
    assert not er.async_entries_for_config_entry(er.async_get(hass), source.entry_id)


@pytest.mark.parametrize("lost", [set(), _REGISTRIES], ids=["nothing", "registries"])
@pytest.mark.parametrize("receivers_moved", [True, False])
async def test_the_next_start_finishes_a_merge_that_only_just_began(
    hass, hass_storage, receiver_entry_builder, lost, receivers_moved
):
    """Both locations are on disk, and the target says it is taking the other in.

    Whichever of the two Home Assistant sets up first.
    """
    source, target = await _two_locations(hass, receiver_entry_builder)
    rows = _surviving_rows(hass, source, target)
    before = await _save(hass, hass_storage)
    failing = "_move_entities" if receivers_moved else "_add_receivers"
    with patch.object(location_merge, failing, side_effect=RuntimeError):
        await _merge(hass, target)
    after = await _save(hass, hass_storage)
    assert len(after[_CONFIG]["data"]["entries"]) == 2

    await _power_cut(
        hass, hass_storage, {**after, **{key: before[key] for key in lost}}
    )

    target = hass.config_entries.async_get_entry(target.entry_id)
    _assert_merged(hass, source, target, rows)
    assert len(target.subentries) == 2


async def test_a_merge_that_was_not_saved_at_all_did_not_happen(
    hass, hass_storage, receiver_entry_builder
):
    """Both locations are back exactly as they were."""
    source, target = await _two_locations(hass, receiver_entry_builder)
    before = await _save(hass, hass_storage)
    expected = _snapshot(hass, source, target)[1:]
    await _merge(hass, target)

    await _power_cut(hass, hass_storage, before)

    entries = [
        hass.config_entries.async_get_entry(entry.entry_id)
        for entry in (source, target)
    ]
    assert all(entry.state is ConfigEntryState.LOADED for entry in entries)
    assert _snapshot(hass, *entries)[1:] == expected


async def test_merging_again_recovers_when_only_the_registries_were_saved(
    hass, hass_storage, receiver_entry_builder
):
    """The one mix that cannot be put right without the user.

    Config entries are written first, so this takes a failed write of that file
    and then a power cut. Both locations are back, but the source's entities
    already belong to the target, and the source starts new ones. The originals
    are still there with their history, and merging again puts them to use.
    """
    source, target = await _two_locations(hass, receiver_entry_builder)
    solo = _entity(hass, source, f"{SOLO_KEY}:{HUMIDITY_SUFFIX}")
    before = await _save(hass, hass_storage)
    await _merge(hass, target)
    after = await _save(hass, hass_storage)

    await _power_cut(hass, hass_storage, {**after, _CONFIG: before[_CONFIG]})
    source, target = (
        hass.config_entries.async_get_entry(entry.entry_id)
        for entry in (source, target)
    )
    assert source.state is target.state is ConfigEntryState.LOADED
    replacement = _entity(hass, source, f"{SOLO_KEY}:{HUMIDITY_SUFFIX}")
    assert replacement.entity_id == f"{solo.entity_id}_2"
    assert er.async_get(hass).async_get(solo.entity_id).id == solo.id

    result = await _enter_server(hass, target)
    assert (
        f"- `{replacement.entity_id}`"
        in (result["description_placeholders"]["removed"])
    )
    assert (await _submit(hass, result))["reason"] == "locations_merged"

    assert _entity(hass, target, f"{SOLO_KEY}:{HUMIDITY_SUFFIX}").id == solo.id
    assert hass.states.get(solo.entity_id) is not None
    assert er.async_get(hass).async_get(replacement.entity_id) is None
    await _let_registries_clean_up(hass)
    assert _entity(hass, target, f"{SOLO_KEY}:{HUMIDITY_SUFFIX}").id == solo.id


async def test_the_receiver_deleted_after_an_unsaved_merge_stays_deleted(
    hass, hass_storage, receiver_entry_builder
):
    """Its rows come back with the old registries and have nowhere to go."""
    source, target = await _two_locations(hass, receiver_entry_builder)
    moved = first_receiver_id(source)
    before = await _save(hass, hass_storage)
    await _merge(hass, target)
    hass.config_entries.async_remove_subentry(target, moved)
    await hass.async_block_till_done()
    after = await _save(hass, hass_storage)

    await _power_cut(hass, hass_storage, {**before, _CONFIG: after[_CONFIG]})

    target = hass.config_entries.async_get_entry(target.entry_id)
    assert target.state is ConfigEntryState.LOADED
    assert _entity(hass, target, f"{SOLO_KEY}:{HUMIDITY_SUFFIX}") is not None
    assert _device(hass, target, f"receiver:{moved}") is None
    assert not [
        row
        for row in er.async_entries_for_config_entry(
            er.async_get(hass), target.entry_id
        )
        if moved in row.unique_id.split(":")
    ]
    assert not er.async_entries_for_config_entry(er.async_get(hass), source.entry_id)
    assert not dr.async_entries_for_config_entry(dr.async_get(hass), source.entry_id)


async def test_an_upgrade_and_a_merge_can_both_be_unsaved(hass, hass_storage):
    """Power goes minutes after upgrading and merging at once.

    The registries are then the ones the old version wrote. Each location's rows
    must get the id of the receiver they came from, which is only recognizable
    while they are still stored under their own location.
    """
    entries, seeded = [], []
    for number, host in enumerate(("garage.local", "attic.local")):
        entry = _v2_entry(hass, host=host, device_key=f"Acurite-Tower-{number}")
        entries.append(entry)
        seeded.append(_seed_v2_registry(hass, entry, f"Acurite-Tower-{number}"))
    before = await _save(hass, hass_storage)
    # Setting up the first loads the integration, and with it the second.
    assert await hass.config_entries.async_setup(entries[0].entry_id)
    await hass.async_block_till_done()
    source, target = entries
    assert target.state is ConfigEntryState.LOADED
    await _merge(hass, target)
    after = await _save(hass, hass_storage)

    for saved in (after, {**before, _CONFIG: after[_CONFIG]}, after):
        await _power_cut(hass, hass_storage, saved)
        rows = {
            row.entity_id: row.unique_id
            for row in er.async_entries_for_config_entry(
                er.async_get(hass), target.entry_id
            )
        }
        for number, (entry, ids) in enumerate(zip(entries, seeded, strict=True)):
            receiver = migrated_receiver_id(entry.entry_id)
            device_key = f"Acurite-Tower-{number}"
            for unique_id, entity_id in ids.items():
                _, middle, suffix = unique_id.split(":")
                if middle == "hub":
                    expected = (
                        f"{receiver_identity(target.entry_id, receiver)}:{suffix}"
                    )
                elif suffix in ("rssi", "snr", "last_seen"):
                    expected = f"{target.entry_id}:{device_key}:{receiver}:{suffix}"
                else:
                    expected = f"{target.entry_id}:{device_key}:{suffix}"
                assert rows[entity_id] == expected
    assert hass.config_entries.async_get_entry(source.entry_id) is None


async def test_a_leftover_from_the_other_location_is_not_mistaken_for_ours(
    hass, receiver_entry_builder
):
    """A retired v2 row that moved in must not take over this location's entity.

    Recovering the upgrade looks for rows with a v2 id, and gives the older of
    two the id in use. A row the source had already retired still has one, and
    after the merge it looks like one of the target's own.
    """
    ent_reg = er.async_get(hass)
    target_id = "01TARGET0000000000000000AA"
    ours = migrated_receiver_id(target_id)
    source = await _location(hass, receiver_entry_builder, "garage.local", SHARED)
    leftover = ent_reg.async_get_or_create(
        "sensor", DOMAIN, f"{source.entry_id}:{SHARED_KEY}:rssi", config_entry=source
    )
    devices = {SHARED_KEY: {CONF_MODEL: MODEL, DEVICE_FIELDS: ["rssi"]}}
    target = await _location(
        hass,
        receiver_entry_builder,
        "attic.local",
        devices,
        entry_id=target_id,
        receivers=[
            {**build_receiver_subentry(host="attic.local"), "subentry_id": ours}
        ],
    )
    assert first_receiver_id(target) == ours
    link = _entity(hass, target, f"{SHARED_KEY}:{ours}:rssi")
    assert leftover.created_at < link.created_at

    await _merge(hass, target)
    await hass.config_entries.async_reload(target.entry_id)
    await hass.async_block_till_done()

    assert _entity(hass, target, f"{SHARED_KEY}:{ours}:rssi").id == link.id
    assert (
        ent_reg.async_get(leftover.entity_id).unique_id
        == f"{target.entry_id}:{SHARED_KEY}:rssi"
    )


def test_the_shipped_library_has_no_mapping_for_the_made_up_fields():
    """Guard for the tests above, which rely on these being unknown."""
    registry, _ = load_library()
    assert not {"only_source", "a", "b", "used"} & registry.flat.keys()
