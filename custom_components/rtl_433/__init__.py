"""The rtl_433 integration.

This module wires the integration's config-entry lifecycle. There is one kind of
config entry: a **receiver** entry that owns one rtl_433 server's WebSocket
connection. :func:`async_setup_entry` sets one up, in these steps:

1. Load the shipped mapping library, which is cached once on
   ``hass.data[DOMAIN][DATA_LIBRARY]``.
2. Merge this receiver's stored ``entry.data[CONF_USER_MAPPINGS]`` over it, and
   cache the merged ``(registry, skip_keys)`` on
   ``hass.data[DOMAIN][DATA_ENTRY_LIBRARY][entry_id]`` for the entity platforms.
3. Register the receiver device.
4. Build the push
   :class:`~custom_components.rtl_433.coordinator.Rtl433Coordinator`, wire its
   callbacks and resolvers, and start it.
5. Register the update listener, so that a changed availability timeout takes
   effect live.
6. Forward the entity platforms once on the receiver entry.

RF devices are represented as **device-registry devices nested under the receiver
entry** (rfxtrx-style), not as their own config entries. They are recreated on
startup from ``entry.data[CONF_DEVICES]`` — the restart-safe record of the
devices the user has adopted — and added at runtime via the new-device
dispatcher signal when the user approves one from the coordinator's pending
list. A device the user has not adopted is only ever *heard*; it never reaches
the device registry. A single nested device can be removed from its device page
via :func:`async_remove_config_entry_device`, which returns it to the pending
list; deleting the receiver entry removes all nested devices and entities
automatically.

Setting up the first receiver also registers the discovery WebSocket commands
(:mod:`.websocket_api`), which back the approval panel and are equally usable
from a script, and the **discovery panel** itself — the shipped
``frontend/rtl_433-panel.js`` served as a static path and registered with
``panel_custom``. Both are per Home Assistant *run*, not per entry, so both are
guarded to happen once rather than once per receiver.

The library loading lives in :mod:`.library`, the receiver-setting resolvers in
:mod:`.receiver_settings`, the shared adopt / ignore / un-ignore service in
:mod:`.adoption`, and the config-entry migration / one-time legacy cleanups in
:mod:`.migration`; this module keeps only the steady-state lifecycle.
"""

from __future__ import annotations

from functools import partial
from pathlib import Path
from typing import Final

from pyrtl_433.library import Registry, event_driven_field_keys

from homeassistant.components import panel_custom
from homeassistant.components.http import StaticPathConfig
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.helpers.device_registry import DeviceEntry
from homeassistant.helpers.dispatcher import async_dispatcher_send

from . import id_change, repairs
from .const import (
    CONF_DEVICES,
    CONF_HOST,
    CONF_INITIAL_FREQUENCY,
    CONF_PATH,
    CONF_PORT,
    CONF_USER_MAPPINGS,
    DATA_ENTRY_LIBRARY,
    DATA_SESSION,
    DEFAULT_MOTION_CLEAR_DELAY,
    DEVICE_TIMEOUT_OVERRIDE,
    DOMAIN,
    LOGGER,
    MANUFACTURER,
    PLATFORMS,
    is_reserved_device_key,
    signal_new_device,
)
from .coordinator import ReceiverSession, Rtl433Coordinator
from .library import _async_load_library, _merge_entry_library
from .migration import (
    _cleanup_phantom_unknown_device,
    _migrate_motion_event_to_binary_sensor,
    async_migrate_entry,
)
from .receiver_settings import (
    _calibration_map,
    _explicit_receiver_timeout,
    _receiver_availability_timeout,
    _receiver_connection,
    _receiver_ignored_devices,
    _receiver_manage_settings,
    _receiver_secure,
)
from .settings import device_clear_delay
from .websocket_api import async_preload_entity_metadata, async_register_commands

# Where the shipped ``frontend/`` directory is served from. Its own path rather
# than something under ``/api`` because it is a plain static directory, and a
# distinct one rather than the domain so the served assets can never be confused
# with the panel's own front-end route (``/rtl_433``, from ``frontend_url_path``
# below).
PANEL_URL_BASE = "/rtl_433_panel"

# The custom element the module defines, and the module that defines it. Both
# have to agree with ``frontend/rtl_433-panel.js`` exactly: Home Assistant loads
# the module and then instantiates this tag name, so a mismatch is a blank page
# with nothing in the log.
PANEL_ELEMENT_NAME = "rtl-433-panel"
PANEL_MODULE_NAME = "rtl_433-panel.js"

# Key under ``hass.data[DOMAIN]`` claimed synchronously by whichever receiver setup
# gets to the panel registration first. An "is the panel already there?" check
# is not enough: the registration awaits (the static-path helper hops to the
# executor), and Home Assistant sets a domain's config entries up with
# ``asyncio.gather``, so two receivers both pass a check that only becomes true
# *after* the await. This flag is set before the first await, which is what
# makes the guard hold across it.
DATA_PANEL_CLAIMED = "_panel_claimed"


async def _async_register_panel(hass: HomeAssistant) -> None:
    """Serve and register the discovery panel, once per Home Assistant run.

    Registration is per Home Assistant *run* while this is called from
    per-entry setup, so a second receiver must not try to register a second
    panel: ``async_register_built_in_panel`` raises rather than tolerating the
    duplicate.

    The guard is :data:`DATA_PANEL_CLAIMED`, claimed synchronously — before any
    await — because the obvious guard does not hold. Home Assistant sets a
    domain's entries up concurrently (``asyncio.gather`` in ``setup.py``) and
    the registration below awaits before the panel exists, so an "is it already
    registered?" check would be passed by both receivers and the second would
    die on ``Overwriting panel``. A flag taken before the first await is what
    survives that, and it covers the sequential cases (a receiver added later, an
    entry reloading) as well.

    ``config_panel_domain`` puts the panel behind this integration's entry in
    Settings → Devices & services, and no ``sidebar_title``/``sidebar_icon`` are
    passed, so it takes no top-level sidebar slot. A custom integration cannot
    join the Settings list that Bluetooth, Tags and Z-Wave appear in: those are
    hard-coded routes inside the ``config`` panel, which core's frontend ships
    compiled (``zwave_js`` registers no panel of its own at all). Behind the
    integration's own entry is as close to "in Settings" as a custom panel gets.

    Two arguments are the whole reason this works the way it does:

    - ``embed_iframe=False`` is what gets ``hass`` handed to the element as a
      property. An iframe would isolate the panel from the frontend's connection
      *and* its theme, and then the panel would need its own authentication and
      its own colours. Unlike ``knx`` and ``dynalite``, which embed large
      pre-built SPAs with their own routing, this is one screen and belongs in
      the page.
    - ``cache_headers=False`` because the file ships *inside* the integration
      and changes on upgrade. There is no content hash in its URL to bust a
      cache with, and a browser serving yesterday's panel against today's
      WebSocket API is a miserable bug to be handed.
    """
    domain_data = hass.data.setdefault(DOMAIN, {})
    if domain_data.get(DATA_PANEL_CLAIMED):
        return
    domain_data[DATA_PANEL_CLAIMED] = True

    # The claim is released again if registration fails, so Home Assistant's
    # retry of a receiver that went ``ConfigEntryNotReady`` here (or the user's next
    # receiver) tries once more rather than quietly setting up a receiver whose panel
    # nobody can reach.
    try:
        await hass.http.async_register_static_paths(
            [
                StaticPathConfig(
                    PANEL_URL_BASE,
                    str(Path(__file__).parent / "frontend"),
                    cache_headers=False,
                )
            ]
        )
        await panel_custom.async_register_panel(
            hass=hass,
            frontend_url_path=DOMAIN,
            webcomponent_name=PANEL_ELEMENT_NAME,
            module_url=f"{PANEL_URL_BASE}/{PANEL_MODULE_NAME}",
            embed_iframe=False,
            require_admin=True,
            config_panel_domain=DOMAIN,
        )
    except Exception:
        domain_data.pop(DATA_PANEL_CLAIMED, None)
        raise


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up an rtl_433 receiver config entry.

    Loads the library, registers the receiver device, builds and starts the
    coordinator, wires the reachability watcher and options-update listener, and
    forwards the entity platforms once on the receiver entry.
    """
    hass.data.setdefault(DOMAIN, {})
    await _async_setup_once(hass)
    registry, skip_keys = await _async_load_entry_library(hass, entry)

    _register_receiver_device(hass, entry)
    _cleanup_phantom_unknown_device(hass, entry, dr.async_get(hass))
    _migrate_motion_event_to_binary_sensor(hass, entry, er.async_get(hass))

    coordinator = _build_coordinator(hass, entry, registry, skip_keys)
    hass.data[DOMAIN][entry.entry_id] = coordinator
    await coordinator.async_start()

    _track_repairs(hass, entry, coordinator)
    entry.async_on_unload(entry.add_update_listener(_async_update_listener))

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def _async_setup_once(hass: HomeAssistant) -> None:
    """Set up what exists once per Home Assistant run, not once per receiver.

    This integration has no ``async_setup``, so every receiver's setup calls
    this. Each call below is idempotent, which is what keeps a second receiver
    from failing on a duplicate registration.
    """
    async_register_commands(hass)
    # Core's own icon and string tables, read once so the discovery payload can
    # preview a field's entity without file I/O on the event loop.
    await async_preload_entity_metadata(hass)
    # Awaited before the receiver itself is set up, because a failure here is a
    # failure to set the receiver up at all. That should be loud, not a working
    # receiver with a panel nobody can reach.
    await _async_register_panel(hass)


async def _async_load_entry_library(
    hass: HomeAssistant, entry: ConfigEntry
) -> tuple[Registry, set[str]]:
    """Return the device library for a receiver, and cache it for its platforms.

    This is the shipped library with the receiver's own user mappings merged
    over it.
    """
    shipped_registry, shipped_skip_keys = await _async_load_library(hass)
    entry_library = _merge_entry_library(
        hass, entry, shipped_registry, shipped_skip_keys
    )
    hass.data[DOMAIN].setdefault(DATA_ENTRY_LIBRARY, {})[entry.entry_id] = entry_library
    return entry_library


def _register_receiver_device(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Register the receiver device that nested devices link to.

    The manufacturer and model start generic. They are refined to the real
    SDR's vendor, product and serial once the coordinator connects. See
    :func:`_refresh_receiver_identity`.
    """
    dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, entry.entry_id)},
        manufacturer=MANUFACTURER,
        name=entry.title,
        model="rtl_433 server",
    )


def _build_coordinator(
    hass: HomeAssistant, entry: ConfigEntry, registry: Registry, skip_keys: set[str]
) -> Rtl433Coordinator:
    """Build the coordinator for a receiver and wire it to Home Assistant."""

    def event_driven_keys_for_model(model: str | None) -> frozenset[str]:
        """Return the field keys that make a device of ``model`` event-driven.

        Resolved per model because a ``models:`` entry can make a key event-driven
        for its own model only, or exempt that model from a global one. Reads this
        entry's merged library (shipped plus user mappings); a mapping change
        reloads the entry, which rebuilds this closure over the new library.
        """
        return event_driven_field_keys(registry, model=model)

    coordinator = Rtl433Coordinator(
        hass,
        entry,
        host=entry.data[CONF_HOST],
        port=entry.data[CONF_PORT],
        path=entry.data[CONF_PATH],
        secure=_receiver_secure(entry),
        manage_settings=_receiver_manage_settings(entry),
        availability_timeout=_receiver_availability_timeout(entry),
        initial_center_frequency=entry.data.get(CONF_INITIAL_FREQUENCY),
        skip_keys=skip_keys,
        event_driven_keys_for_model=event_driven_keys_for_model,
        # The persisted devices map is the restart-safe record of what the user
        # has approved, so it is what tells the coordinator which frames may
        # reach Home Assistant; everything else is heard into the pending list.
        adopted_keys=set(entry.data.get(CONF_DEVICES, {})),
        ignored_keys=set(_receiver_ignored_devices(entry)),
        session=hass.data[DOMAIN]
        .setdefault(DATA_SESSION, {})
        .setdefault(entry.entry_id, ReceiverSession()),
    )

    coordinator.new_device_callback = partial(_send_new_device, hass, entry)
    coordinator.receiver_info_callback = partial(
        _refresh_receiver_identity, hass, entry, coordinator
    )
    coordinator.effective_timeout_resolver = partial(_explicit_timeout, entry)
    coordinator.effective_clear_delay_resolver = partial(_clear_delay, entry)
    # Global descriptor keys from the merged library, so the coordinator can flag
    # observed fields with no mapping at DEBUG (matches the diagnostics
    # ``unmatched_field_keys`` semantics, which resolve against the flat table).
    coordinator.known_field_keys = frozenset(registry.flat)

    # The update listener reloads the receiver only when one of these differs
    # from the entry's current value. Routine writes to the devices map change
    # none of them, so they never cause a reload. See ``_async_update_listener``.
    coordinator.calibration_snapshot = _calibration_map(entry)
    coordinator.user_mappings_snapshot = entry.data.get(CONF_USER_MAPPINGS) or {}
    coordinator.connection_snapshot = _receiver_connection(entry)
    return coordinator


def _explicit_timeout(entry: ConfigEntry, device_key: str) -> int | None:
    """Return a device's *explicit* availability timeout, or ``None``.

    A per-device ``timeout_override`` wins over an explicit receiver timeout.
    ``None`` means neither is set, which tells the coordinator to apply the
    default for the kind of device. An explicit ``0`` at either level means
    never expire, and is returned as ``0``.
    """
    override = (
        entry.data.get(CONF_DEVICES, {})
        .get(device_key, {})
        .get(DEVICE_TIMEOUT_OVERRIDE)
    )
    if override is not None:
        return int(override)
    return _explicit_receiver_timeout(entry)


def _clear_delay(entry: ConfigEntry, device_key: str) -> int:
    """Return a device's motion clear-delay, or the default when it has none.

    The per-device value is read through :func:`.settings.device_clear_delay`,
    which checks ``entry.options`` before ``entry.data``. Both have to be
    checked: the migration from per-device entries wrote it to ``data``, while
    the settings UI writes it to ``options``. Reading only ``data`` made a
    delay set by hand do nothing.
    """
    override = device_clear_delay(entry, device_key)
    if override is not None:
        return override
    return DEFAULT_MOTION_CLEAR_DELAY


def _send_new_device(
    hass: HomeAssistant,
    entry: ConfigEntry,
    device_key: str,
    model: str,
    is_replay: bool,
) -> None:
    """Tell the platforms to create the entities of a newly adopted device.

    The coordinator calls this only for devices the user has adopted: on an
    adopted device's first frame this process, or the moment the user approves
    a pending one. There is no notification, because the device exists only
    because the user asked for it.

    ``is_replay`` says the frame the entities are seeded from is a reconnect
    re-broadcast. The platforms do not need it, so it is not sent on.
    """
    async_dispatcher_send(hass, signal_new_device(entry.entry_id), device_key, model)


# The device registry field each part of the SDR's USB label is stored in.
_RECEIVER_IDENTITY_FIELDS: Final = {
    "vendor": "manufacturer",
    "product": "model",
    "serial": "serial_number",
}


def _refresh_receiver_identity(
    hass: HomeAssistant, entry: ConfigEntry, coordinator: Rtl433Coordinator
) -> None:
    """Show which physical SDR a receiver is on its device page.

    The coordinator calls this, in the event loop, when the SDR's identity is
    first learned or changes.

    ``coordinator.dev_info`` is the librtlsdr USB label. A part it does not
    report (as with ``-D manual``, where no SDR is open) leaves the existing
    value untouched.
    """
    info = coordinator.dev_info
    updates = {
        field: info[label]
        for label, field in _RECEIVER_IDENTITY_FIELDS.items()
        if info.get(label)
    }
    if not updates:
        return
    device_registry = dr.async_get(hass)
    device = device_registry.async_get_device_by_identifier(
        (DOMAIN, entry.entry_id), entry.entry_id
    )
    if device is not None:
        device_registry.async_update_device(device.id, **updates)


def _track_repairs(
    hass: HomeAssistant, entry: ConfigEntry, coordinator: Rtl433Coordinator
) -> None:
    """Start the watchers that raise and clear this receiver's repair issues."""
    # Whether the server can be reached.
    entry.async_on_unload(
        repairs.async_track_receiver_reachability(hass, entry, coordinator)
    )
    # A single high-band frequency left at the default sample rate.
    entry.async_on_unload(repairs.async_track_sample_rate(hass, entry, coordinator))
    # Event times that cannot be parsed, which switches off the library's
    # reconnect-replay suppression.
    entry.async_on_unload(
        repairs.async_track_event_time_precision(hass, entry, coordinator)
    )
    # An added device that may have changed its id. The user confirms it.
    entry.async_on_unload(id_change.async_track_id_changes(hass, entry, coordinator))


async def _async_update_listener(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Push changed receiver options into the running coordinator.

    The manage-settings toggle changes the entity set (the SDR control entities
    appear / disappear) and the coordinator's adoption/enforcement behaviour, so
    a change there requires a full reload to rebuild everything. The running
    coordinator holds the *previous* effective value as
    ``coordinator.manage_settings``; comparing it against the new effective value
    detects the change without persisting extra bookkeeping.

    A per-device calibration change is detected the same way: the options device
    step writes the calibration into ``entry.data[CONF_DEVICES]`` (firing this
    listener), and a consumption sensor's ``device_class`` / unit / ``state_class``
    are construction-time, so the affected entity must be rebuilt by reloading the
    receiver. The new calibration map is compared against ``coordinator.calibration_
    snapshot`` (captured at setup) so the *frequent* idempotent devices-map upserts
    (``async_upsert_device`` / ``async_upsert_event_types``), which leave the
    calibration sub-record untouched, never trigger a reload.

    A changed connection target (host / port / path / secure) or stable radio
    unique_id is detected the same way, against ``coordinator.connection_
    snapshot``. Home Assistant forbids an integration from combining a
    config-entry update listener with the reloading config-flow helpers
    (``async_update_reload_and_abort`` / ``_abort_if_unique_id_configured(
    reload_on_update=True)``) — that pair double-reloads and races — so the
    reconfigure, Supervisor-discovery and rebind paths only *write* the new
    target and this listener is the single place that reloads the receiver.

    An availability-timeout change is applied live instead (the coordinator
    reads ``availability_timeout`` on every watchdog tick), so no reload is
    required for it and we avoid the disruption of tearing the socket down.

    The receiver's ignore list is applied live too, and *first*: ignoring or
    un-ignoring a device changes nothing about the devices and entities that
    exist, so tearing the WebSocket down for it would be gratuitous. Pushing it
    before the reload comparisons also means the options flow's ignore-only write
    can never fall through to one of them, and a change that does reload simply
    re-seeds the set from ``entry.data`` at setup.
    """
    coordinator: Rtl433Coordinator | None = hass.data.get(DOMAIN, {}).get(
        entry.entry_id
    )
    if coordinator is None:
        return

    # Applied first, and unconditionally: ignoring a device must take effect on
    # its very next transmission, and it is the one change here that never needs
    # a reload, so it must not sit behind an early return below.
    coordinator.ignored = set(_receiver_ignored_devices(entry))

    if _receiver_connection(entry) != coordinator.connection_snapshot:
        # A reconfigure / re-advertised discovery / rebind re-pointed the receiver at a
        # new server (or a new stable radio id); the socket is built at setup, so
        # reload to reconnect against the new target.
        await hass.config_entries.async_reload(entry.entry_id)
        return

    new_manage = _receiver_manage_settings(entry)
    if new_manage != coordinator.manage_settings:
        # The entity set changes (SDR controls appear / disappear) and the
        # coordinator's adoption/enforcement flips, so reload to rebuild.
        await hass.config_entries.async_reload(entry.entry_id)
        return

    if _calibration_map(entry) != coordinator.calibration_snapshot:
        # A consumption sensor's device_class / unit / state_class are
        # construction-time, so rebuild the affected entity by reloading the receiver.
        await hass.config_entries.async_reload(entry.entry_id)
        return

    if (entry.data.get(CONF_USER_MAPPINGS) or {}) != coordinator.user_mappings_snapshot:
        # The user mappings drive the merged library (descriptors + skip_keys),
        # which is consumed at construction time, so reload to rebuild the merged
        # library and the affected entities.
        await hass.config_entries.async_reload(entry.entry_id)
        return

    coordinator.availability_timeout = _receiver_availability_timeout(entry)
    LOGGER.debug(
        "rtl_433 receiver %s options updated (timeout=%ss)",
        entry.title,
        coordinator.availability_timeout,
    )


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload the receiver config entry.

    Stops the coordinator, drops its runtime state, clears any reachability
    repair issue, and unloads the forwarded entity platforms.
    """
    coordinator: Rtl433Coordinator | None = hass.data.get(DOMAIN, {}).get(
        entry.entry_id
    )
    if coordinator is not None:
        await coordinator.async_stop()
    hass.data.get(DOMAIN, {}).pop(entry.entry_id, None)
    hass.data.get(DOMAIN, {}).get(DATA_ENTRY_LIBRARY, {}).pop(entry.entry_id, None)
    repairs.async_clear_receiver_unreachable(hass, entry)
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)


async def async_remove_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Drop what the deleted receiver heard, which an unload keeps on purpose."""
    hass.data.get(DOMAIN, {}).get(DATA_SESSION, {}).pop(entry.entry_id, None)


async def async_remove_config_entry_device(
    hass: HomeAssistant, config_entry: ConfigEntry, device_entry: DeviceEntry
) -> bool:
    """Allow removing a single nested RF device from its device page.

    Refuses to remove the receiver device itself (identifier
    ``(DOMAIN, entry.entry_id)``) so the receiver cannot be deleted out from under its
    config entry. For a nested device, drops it from the receiver's devices map and
    un-adopts its ``device_key`` in the coordinator, so the device's next
    transmission makes it a pending candidate the user can choose to add again
    rather than silently re-creating the device they just deleted.

    A nested RF device's identifier is ``(DOMAIN, f"{entry_id}:{device_key}")``,
    but the same prefix also carries receiver-scoped identifiers of the form
    ``f"{location_entry_id}:receiver:{receiver_subentry_id}"``. Those name a
    *receiver*, not an RF device, so they are classified by the reserved
    ``receiver`` marker and refused alongside the entry-level device rather than
    being decoded into a bogus ``device_key``.
    """
    if (DOMAIN, config_entry.entry_id) in device_entry.identifiers:
        return False

    # Find this device's device_key from its identifier
    # ``(DOMAIN, f"{entry_id}:{device_key}")``. ``device_key`` never contains a
    # colon (``pyrtl_433.naming.safe_token``), so the first segment after the
    # entry prefix is the whole key -- and any further segment means this is a
    # receiver-scoped identifier, not a device one.
    prefix = f"{config_entry.entry_id}:"
    device_key: str | None = None
    for domain, ident in device_entry.identifiers:
        if domain != DOMAIN or not ident.startswith(prefix):
            continue
        head = ident.removeprefix(prefix).split(":", 1)[0]
        if is_reserved_device_key(head):
            # A receiver device. Removing one is subentry surgery, not the
            # "forget this RF device" this handler implements.
            return False
        device_key = head
        break

    if device_key is not None:
        devices = {
            k: v
            for k, v in config_entry.data.get(CONF_DEVICES, {}).items()
            if k != device_key
        }
        hass.config_entries.async_update_entry(
            config_entry, data={**config_entry.data, CONF_DEVICES: devices}
        )
        coordinator: Rtl433Coordinator | None = hass.data.get(DOMAIN, {}).get(
            config_entry.entry_id
        )
        if coordinator is not None:
            coordinator.forget_device(device_key)
            # Drop the entity platforms' per-device dedup cache and field
            # listeners so the device re-appears cleanly if the user later adds
            # it back from the pending list.
            for remover in list(coordinator.device_removers):
                remover(device_key)

    return True


__all__: list[str] = [
    "async_migrate_entry",
    "async_remove_config_entry_device",
    "async_setup_entry",
    "async_unload_entry",
]
