"""End-to-end lifecycle tests for the rtl_433 integration (single-receiver model).

These are the heaviest, most valuable tests: a single receiver ``ConfigEntry`` is set
up through ``async_setup_entry``, events are fed through the live coordinator,
and assertions are made against the entity / device registries. The transport
now lives in ``pyrtl_433.Rtl433Client``; its ``start`` is stubbed to a no-op so
no socket is opened, and events are injected through the client's own
``_process_event`` seam (which normalizes + replay-classifies and invokes the
coordinator's ``on_event`` callback), exactly as an incoming frame would.

Covered:
* nested-device + entity creation from a seeded devices map, with the right
  unique_ids / device_class / unit / state_class and ``via_device`` linkage;
* a brand-new device staying out of Home Assistant until it is adopted, and
  the nested device + entities appearing the moment it is;
* a dynamic late field that creates a new entity and persists across a reload;
* ``RestoreEntity`` restore of a previous measurement, held but not published;
* remove a nested device via ``async_remove_config_entry_device`` -> entities
  gone + ``device_key`` gone from the map + coordinator runtime state evicted ->
  feed the device again -> it returns to the pending list rather than silently
  re-appearing (Clarification #4);
* an adopted device matching, entity for entity, the device a pre-seeded
  ``entry.data[CONF_DEVICES]`` map produces;
* the pending list clearing on reload while a persisted ignore is honoured at
  setup;
* the 0.1.0 -> nested migration: a v1 receiver + two v1 device entries with
  pre-seeded registry devices/entities fold into the single receiver with unchanged
  unique_ids / entity_ids and a populated devices map.
"""

from __future__ import annotations

from datetime import timedelta
import logging
from unittest.mock import patch

from freezegun import freeze_time
from pyrtl_433.normalizer import NormalizedEvent
import pytest
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_capture_events,
    async_fire_time_changed,
    mock_restore_cache,
    mock_restore_cache_with_extra_data,
)

from custom_components.rtl_433 import async_remove_entry
from custom_components.rtl_433.const import (
    AVAILABILITY_TIMEOUT_NEVER,
    CALIBRATION_COMMODITY,
    CALIBRATION_SCALE,
    CALIBRATION_UNIT,
    COMMODITY_WATER,
    CONF_AVAILABILITY_TIMEOUT,
    CONF_DEVICE_KEY,
    CONF_DEVICES,
    CONF_ENTRY_TYPE,
    CONF_HOST,
    CONF_MANAGE_SETTINGS,
    CONF_MODEL,
    CONF_PATH,
    CONF_PORT,
    CONF_RECEIVER_ENTRY_ID,
    DATA_SESSION,
    DEVICE_CALIBRATION,
    DEVICE_EVENT_TYPES,
    DEVICE_FIELDS,
    DEVICE_TIMEOUT_OVERRIDE,
    DOMAIN,
    ENTRY_TYPE_DEVICE,
    ENTRY_TYPE_RECEIVER,
    LEGACY_DEFAULT_AVAILABILITY_TIMEOUT,
    NOISE_PUBLISH_INTERVAL,
    signal_device_update,
    signal_receiver_update,
)
from custom_components.rtl_433.coordinator import Rtl433Coordinator
from custom_components.rtl_433.coordinator.base import Rtl433Client
from homeassistant.const import ATTR_UNIT_OF_MEASUREMENT, EVENT_STATE_CHANGED, MATCH_ALL
from homeassistant.core import HomeAssistant, State, callback
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.helpers.dispatcher import (
    async_dispatcher_connect,
    async_dispatcher_send,
)
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.event import async_track_state_change_event
from homeassistant.util import dt as dt_util
from homeassistant.util.unit_system import US_CUSTOMARY_SYSTEM

from .conftest import link_unique_id, receiver_id, receiver_scope, receiver_subentry

LEGACY_OBSERVED_FIELDS = "observed_fields"


@pytest.fixture(autouse=True)
def _no_socket():
    """Stub the client's connect loop so no real WebSocket is ever opened.

    The transport now lives in :class:`pyrtl_433.Rtl433Client`; patching its
    ``start`` to a no-op keeps ``coordinator.async_start`` (desired-state load +
    watchdog arm) intact while preventing any socket connect or refresh loop.
    """

    async def _noop(self) -> None:
        return None

    with patch.object(Rtl433Client, "start", _noop):
        yield


def _coordinator(
    hass: HomeAssistant, receiver_entry: MockConfigEntry
) -> Rtl433Coordinator:
    """Return the live coordinator created for a loaded receiver entry."""
    return hass.data[DOMAIN][receiver_entry.entry_id]


def _feed(coordinator: Rtl433Coordinator, event: dict) -> None:
    """Inject a single event through the client's own normalize+classify seam.

    Drives ``coordinator._client._process_event`` exactly as an incoming
    WebSocket frame would: the client normalizes, classifies the frame against
    the reconnect replay, and invokes the ``on_event`` callback wired to the
    coordinator (``_on_client_event``) -- the same path production uses.
    """
    coordinator._client._process_event(event)


def _live(event: dict) -> dict:
    """Return a copy of ``event`` with no ``time`` so it classifies as live.

    A frame with no usable timestamp is treated as a genuine live transmission
    (never a reconnect replay), which is what a new device transmitting while HA
    is connected looks like — the fixture's fixed (stale) ``time`` would instead
    classify as a stale-gap replay, which never makes a device a pending
    candidate.
    """
    return {k: v for k, v in event.items() if k != "time"}


async def _setup_receiver(hass, receiver_entry_builder, *, devices=None, **kwargs):
    """Set up a single receiver entry (optionally pre-seeded) and return it.

    The coordinator comes back connected: the autouse
    ``receiver_connected_by_default`` fixture in ``tests/conftest.py`` leaves every
    started coordinator on a live connection, because tests feed events straight
    into the client's frame handler rather than over a socket and the
    connection-backed availability gate would otherwise read the whole run as one
    long outage. Modules that exercise the disconnected side opt out with
    ``@pytest.mark.receiver_disconnected``.
    """
    receiver = receiver_entry_builder(
        availability_timeout=600, devices=devices, **kwargs
    )
    receiver.add_to_hass(hass)
    assert await hass.config_entries.async_setup(receiver.entry_id)
    await hass.async_block_till_done()
    return receiver


async def _enable_entity(hass, receiver, entity_id):
    """Clear a default-disabled entity's ``disabled_by`` and reload the receiver.

    The "Last seen" sensor ships disabled-by-default, so the tests that exercise
    its live state must first re-enable it (as a user would) so the platform
    instantiates it. Clearing ``disabled_by`` schedules a debounced reload; fire
    that single reload (rather than adding a second, explicit one) so no stale
    reload is left pending to fire when a later test step advances time.
    """
    from homeassistant.config_entries import RELOAD_AFTER_UPDATE_DELAY

    er.async_get(hass).async_update_entity(entity_id, disabled_by=None)
    async_fire_time_changed(
        hass, dt_util.utcnow() + timedelta(seconds=RELOAD_AFTER_UPDATE_DELAY + 1)
    )
    await hass.async_block_till_done()
    # The reload built a fresh coordinator, so re-assert the connected receiver.


def _ts(value):
    """Drop sub-second precision for timestamp comparisons.

    A ``device_class=timestamp`` sensor renders its state at whole-second ISO
    precision, while ``coordinator.last_seen`` keeps the microseconds from
    ``dt_util.utcnow()``. Comparing both sides truncated to the second keeps the
    assertions about *which* timestamp is shown without depending on HA's
    sub-second rendering.
    """
    return value.replace(microsecond=0)


# --------------------------------------------------------------------------- #
# Seeded devices map -> entities recreated on the receiver entry.                   #
# --------------------------------------------------------------------------- #
async def test_seeded_device_creates_entities_with_metadata(
    hass, receiver_entry_builder
):
    """Seeding the devices map recreates entities with the right metadata."""
    device_key = "EnergyMeter-2000-1234"
    receiver = await _setup_receiver(
        hass,
        receiver_entry_builder,
        devices={
            device_key: {
                CONF_MODEL: "EnergyMeter-2000",
                DEVICE_FIELDS: ["power_W", "energy_kWh"],
            }
        },
    )

    ent_reg = er.async_get(hass)
    prefix = f"{receiver.entry_id}:{device_key}"

    # Entities exist for the seeded fields with the correct unique_ids, even
    # before any live event arrives.
    power = ent_reg.async_get_entity_id("sensor", DOMAIN, f"{prefix}:watts")
    energy = ent_reg.async_get_entity_id("sensor", DOMAIN, f"{prefix}:kwh")
    assert power is not None
    assert energy is not None

    # Now feed a live event and assert classes / units / state_class.
    _feed(
        _coordinator(hass, receiver),
        {
            "model": "EnergyMeter-2000",
            "id": 1234,
            "power_W": 1450.5,
            "energy_kWh": 88.21,
        },
    )
    await hass.async_block_till_done()

    state = hass.states.get(power)
    assert state.state == "1450.5"
    assert state.attributes["device_class"] == "power"
    assert state.attributes["unit_of_measurement"] == "W"
    assert state.attributes["state_class"] == "measurement"
    assert hass.states.get(energy).attributes["state_class"] == "total_increasing"

    # The nested device is registered under the receiver via via_device_id.
    dev_reg = dr.async_get(hass)
    device_entry = dev_reg.async_get_device_by_identifier(
        (DOMAIN, prefix), receiver.entry_id
    )
    assert device_entry is not None
    assert device_entry.via_device_id is not None
    # The via device is the receiver device.
    receiver_device = dev_reg.async_get_device_by_identifier(
        (DOMAIN, receiver.entry_id), receiver.entry_id
    )
    assert device_entry.via_device_id == receiver_device.id


async def test_seeded_binary_sensor_created(hass, receiver_entry_builder):
    """A contact device's seeded field yields an inverted opening binary sensor."""
    device_key = "GenericDoor-X1-88"
    receiver = await _setup_receiver(
        hass,
        receiver_entry_builder,
        devices={device_key: {CONF_MODEL: "GenericDoor-X1", DEVICE_FIELDS: ["closed"]}},
    )

    ent_reg = er.async_get(hass)
    prefix = f"{receiver.entry_id}:{device_key}"
    opening = ent_reg.async_get_entity_id("binary_sensor", DOMAIN, f"{prefix}:opening")
    assert opening is not None

    _feed(
        _coordinator(hass, receiver),
        {"model": "GenericDoor-X1", "id": 88, "closed": 0},
    )
    await hass.async_block_till_done()

    state = hass.states.get(opening)
    # closed == 0 inverts to "on" (open).
    assert state.state == "on"
    assert state.attributes["device_class"] == "opening"


# --------------------------------------------------------------------------- #
# Receiver connectivity binary_sensor follows coordinator.connected.                #
# --------------------------------------------------------------------------- #
async def test_receiver_connectivity_sensor(hass, receiver_entry_builder):
    """The receiver connectivity binary_sensor tracks ``coordinator.connected``."""
    receiver = await _setup_receiver(hass, receiver_entry_builder)
    coordinator = _coordinator(hass, receiver)

    ent_reg = er.async_get(hass)
    entity_id = ent_reg.async_get_entity_id(
        "binary_sensor", DOMAIN, f"{receiver_scope(receiver)}:connectivity"
    )
    assert entity_id is not None

    # Mark connected and notify -> state on.
    coordinator._client.connected = True
    async_dispatcher_send(hass, signal_receiver_update(receiver.entry_id))
    await hass.async_block_till_done()
    assert hass.states.get(entity_id).state == "on"

    # A shutdown frame flips connectivity off (client-owned frame routing).
    coordinator._client._handle_shutdown()
    await hass.async_block_till_done()
    assert hass.states.get(entity_id).state == "off"

    # The entity belongs to the receiver device.
    dev_reg = dr.async_get(hass)
    receiver_device = dev_reg.async_get_device_by_identifier(
        (DOMAIN, receiver_scope(receiver)), receiver.entry_id
    )
    assert ent_reg.async_get(entity_id).device_id == receiver_device.id


# --------------------------------------------------------------------------- #
# Receiver meta/SDR + server-stats diagnostic sensors render coordinator state.     #
# --------------------------------------------------------------------------- #
# The five SDR sensors whose concept is folded into a Plan 6 control while
# management is on, so their diagnostic sensor is suppressed (each concept keeps
# exactly one entity). Center frequency is intentionally NOT folded, and the
# server-stats sensors are never folded.
_FOLDED_SDR_SUFFIXES = (
    "sample_rate",
    "ppm_error",
    "gain",
    "conversion_mode",
    "hop_interval",
)


async def test_receiver_diagnostic_sensors_managed(hass, receiver_entry_builder):
    """In managed mode (default) the folded SDR sensors are suppressed.

    Only the center-frequency SDR sensor + the four server-stats sensors remain
    on the receiver device; the five folded concepts (sample rate, ppm, gain,
    conversion mode, hop interval) are now number/select/switch controls, so
    their diagnostic sensors must be absent.
    """
    receiver = await _setup_receiver(hass, receiver_entry_builder)
    coordinator = _coordinator(hass, receiver)
    assert coordinator.manage_settings is True
    coordinator._client.meta = {
        "center_frequency": 433920000,
        "samp_rate": 250000,
        "conversion_mode": 1,
        "hop_interval": 600,
        "frequencies": [433920000],
        "hop_times": [600],
        "gain": "",  # empty string -> rendered as "auto"
        "ppm_error": 0,
    }
    coordinator._client.stats = {
        "enabled": 5,
        "since": "2026-05-26T10:00:00",
        "frames": {"count": 12, "fsk": 3, "events": 40},
        "stats": [{"name": "Acurite", "events": 40}],
    }
    async_dispatcher_send(hass, signal_receiver_update(receiver.entry_id))
    await hass.async_block_till_done()

    ent_reg = er.async_get(hass)

    def sensor_id(suffix):
        return ent_reg.async_get_entity_id(
            "sensor", DOMAIN, f"{receiver_scope(receiver)}:{suffix}"
        )

    # --- The five folded SDR sensors are suppressed in managed mode ------- #
    for suffix in _FOLDED_SDR_SUFFIXES:
        assert sensor_id(suffix) is None, suffix

    # --- The center-frequency SDR sensor still renders -------------------- #
    cf = hass.states.get(sensor_id("center_frequency"))
    assert cf.state == "433.92"
    assert cf.attributes["device_class"] == "frequency"
    assert cf.attributes["unit_of_measurement"] == "MHz"
    assert cf.attributes["frequencies"] == [433920000]
    assert cf.attributes["hop_times"] == [600]

    # --- Server-stats sensors are never folded ---------------------------- #
    events_state = hass.states.get(sensor_id("decoded_events"))
    assert events_state.state == "40"
    assert events_state.attributes["state_class"] == "total_increasing"
    # Frame counters are cumulative -> TOTAL_INCREASING (records statistics);
    # enabled decoders is a gauge -> MEASUREMENT.
    ook_state = hass.states.get(sensor_id("ook_frames"))
    assert ook_state.state == "12"
    assert ook_state.attributes["state_class"] == "total_increasing"
    fsk_state = hass.states.get(sensor_id("fsk_frames"))
    assert fsk_state.state == "3"
    assert fsk_state.attributes["state_class"] == "total_increasing"
    enabled_state = hass.states.get(sensor_id("enabled_decoders"))
    assert enabled_state.state == "5"
    assert enabled_state.attributes["state_class"] == "measurement"
    assert events_state.attributes["stats"] == [{"name": "Acurite", "events": 40}]
    assert events_state.attributes["since"] == "2026-05-26T10:00:00"

    # The per-protocol ``stats`` array (one entry per enabled decoder, hundreds
    # of them) and the ``frequencies``/``hop_times`` lists overflow the recorder's
    # 16 KiB attribute limit, so every receiver sensor opts its attributes out of the
    # recorder via ``_unrecorded_attributes = {MATCH_ALL}``. The live state still
    # exposes them (asserted above); only persistence is suppressed.
    assert MATCH_ALL in events_state.state_info["unrecorded_attributes"]
    assert MATCH_ALL in cf.state_info["unrecorded_attributes"]

    # The surviving receiver sensors are diagnostic and live on the receiver device.
    dev_reg = dr.async_get(hass)
    receiver_device = dev_reg.async_get_device_by_identifier(
        (DOMAIN, receiver_scope(receiver)), receiver.entry_id
    )
    cf_entry = ent_reg.async_get(sensor_id("center_frequency"))
    assert cf_entry.device_id == receiver_device.id
    assert cf_entry.entity_category == "diagnostic"


class _NoiseClock:
    """Stands in for the coordinator's monotonic noise clock, in seconds."""

    def __init__(self) -> None:
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t


def _noise_clock(coordinator) -> _NoiseClock:
    clock = _NoiseClock()
    coordinator._noise_clock = clock
    return clock


async def _publish_at(
    hass, clock: _NoiseClock, seconds: float, interval: int = 1
) -> None:
    """Run the scheduled noise publish with the noise clock at ``seconds``.

    ``interval`` picks which scheduled run fires (1 = the first after setup).
    """
    clock.t = 1000.0 + seconds
    async_fire_time_changed(hass, dt_util.utcnow() + NOISE_PUBLISH_INTERVAL * interval)
    await hass.async_block_till_done()


async def test_receiver_noise_sensors_track_autolevel_log_frames(
    hass, receiver_entry_builder
):
    """The noise sensors update from real "Auto Level" log frames on the socket.

    Drives the full pipeline: the client's own frame handler classifies the log
    frame, parses the message, and fires ``on_hub_update`` -> the coordinator's
    dispatcher fan-out repaints the receiver sensors. No ``/cmd`` involved.
    """
    receiver = await _setup_receiver(hass, receiver_entry_builder)
    coordinator = _coordinator(hass, receiver)
    clock = _noise_clock(coordinator)

    ent_reg = er.async_get(hass)

    def sensor_id(suffix):
        return ent_reg.async_get_entity_id(
            "sensor", DOMAIN, f"{receiver_scope(receiver)}:{suffix}"
        )

    # Unknown until the server reports (requires -Y autolevel / -M noise).
    assert hass.states.get(sensor_id("noise_level")).state == "unknown"
    assert hass.states.get(sensor_id("min_level")).state == "unknown"

    # A -Y autolevel adjustment frame, exactly as broadcast by rtl_433 >= 23.11.
    coordinator._client._handle_text_frame(
        '{"time": "2026-05-26 10:00:00", "src": "Auto Level", "lvl": 4, '
        '"msg": "Estimated noise level is -38.4 dB, '
        'adjusting minimum detection level to -35.4 dB"}'
    )
    await hass.async_block_till_done()

    noise_state = hass.states.get(sensor_id("noise_level"))
    assert noise_state.state == "-38.4"
    assert noise_state.attributes["device_class"] == "signal_strength"
    assert noise_state.attributes["unit_of_measurement"] == "dB"
    assert noise_state.attributes["state_class"] == "measurement"
    min_state = hass.states.get(sensor_id("min_level"))
    assert min_state.state == "-35.4"
    assert min_state.attributes["state_class"] == "measurement"

    # A periodic -M noise report 20 s later moves the estimate; min level is
    # untouched. Only the first reading is shown at once; later ones wait for the
    # scheduled publish, which shows the time-weighted mean of the minute.
    clock.t = 1020.0
    coordinator._client._handle_text_frame(
        '{"time": "2026-05-26 10:00:30", "src": "Auto Level", "lvl": 4, '
        '"msg": "Current noise level -37.9 dB, estimated noise -39.1 dB"}'
    )
    await hass.async_block_till_done()
    assert hass.states.get(sensor_id("noise_level")).state == "-38.4"

    await _publish_at(hass, clock, 60)

    # -38.4 for 20 s, -39.1 for 40 s
    assert hass.states.get(sensor_id("noise_level")).state == "-38.9"
    assert hass.states.get(sensor_id("min_level")).state == "-35.4"

    # The log frame never became a phantom device: only the receiver device exists.
    dev_reg = dr.async_get(hass)
    receiver_device = dev_reg.async_get_device_by_identifier(
        (DOMAIN, receiver_scope(receiver)), receiver.entry_id
    )
    noise_entry = ent_reg.async_get(sensor_id("noise_level"))
    assert noise_entry.device_id == receiver_device.id
    assert noise_entry.entity_category == "diagnostic"


def _auto_level_frame(noise: float) -> str:
    """A ``-Y autolevel`` adjustment line for ``noise`` dB, as rtl_433 sends it."""
    return (
        '{"time": "2026-09-29 06:00:00", "src": "Auto Level", "lvl": 4, '
        f'"msg": "Estimated noise level is {noise:.1f} dB, '
        f'adjusting minimum detection level to {noise + 3:.1f} dB"}}'
    )


async def test_a_burst_of_noise_lines_writes_once_per_interval(
    hass, receiver_entry_builder
):
    """Noise lines several times a second become one write a minute: the mean.

    Neither the receiver-wide update (every other receiver entity, the repair checks) nor
    the recorder sees the burst; the two noise sensors change once, each to the
    time-weighted mean of the minute.
    """
    receiver = await _setup_receiver(hass, receiver_entry_builder)
    coordinator = _coordinator(hass, receiver)
    clock = _noise_clock(coordinator)
    ent_reg = er.async_get(hass)
    noise_id = ent_reg.async_get_entity_id(
        "sensor", DOMAIN, f"{receiver_scope(receiver)}:noise_level"
    )
    min_id = ent_reg.async_get_entity_id(
        "sensor", DOMAIN, f"{receiver_scope(receiver)}:min_level"
    )
    changes: list[str] = []
    async_track_state_change_event(
        hass, [noise_id, min_id], lambda event: changes.append(event.data["entity_id"])
    )
    receiver_updates: list[None] = []
    async_dispatcher_connect(
        hass,
        signal_receiver_update(receiver.entry_id),
        lambda: receiver_updates.append(None),
    )

    coordinator._client._handle_text_frame(_auto_level_frame(-21.0))
    await hass.async_block_till_done()
    # The first reading is published at once, so the sensors are not unknown.
    assert hass.states.get(noise_id).state == "-21.0"
    assert sorted(changes) == sorted([noise_id, min_id])
    changes.clear()

    for seconds, noise in ((10, -20.0), (20, -22.0), (30, -24.0), (40, -26.0)):
        clock.t = 1000.0 + seconds
        coordinator._client._handle_text_frame(_auto_level_frame(noise))
    await hass.async_block_till_done()
    assert changes == []
    assert receiver_updates == []

    await _publish_at(hass, clock, 60)

    # -21, -20, -22 and -24 for 10 s each, then -26 for the last 20 s
    assert hass.states.get(noise_id).state == "-23.2"
    # The threshold is averaged too: a snapshot of it jitters like the estimate.
    assert hass.states.get(min_id).state == "-20.2"
    assert sorted(changes) == sorted([noise_id, min_id])
    assert receiver_updates == []

    # The next minute held -26 throughout, so it reads -26; a minute after that
    # with still nothing new writes nothing at all.
    changes.clear()
    await _publish_at(hass, clock, 120, interval=2)
    assert hass.states.get(noise_id).state == "-26.0"
    changes.clear()
    await _publish_at(hass, clock, 180, interval=3)
    assert changes == []


async def test_a_value_held_counts_for_as_long_as_it_held(hass, receiver_entry_builder):
    """Repeated identical lines add nothing; the time a value held is its weight.

    The client drops repeats of an unchanged reading, so a floor that sits at
    -21 dB for 50 s arrives as one line. Weighted per line it would count the
    same as the -27 dB that lasted 10 s (-24); weighted by time it is -22.
    """
    receiver = await _setup_receiver(hass, receiver_entry_builder)
    coordinator = _coordinator(hass, receiver)
    clock = _noise_clock(coordinator)
    client = coordinator._client

    client._handle_text_frame(_auto_level_frame(-21.0))
    for seconds in range(5, 15):  # ten identical lines
        clock.t = 1000.0 + seconds
        client._handle_text_frame(_auto_level_frame(-21.0))
    clock.t = 1050.0
    client._handle_text_frame(_auto_level_frame(-27.0))
    await _publish_at(hass, clock, 60)

    assert coordinator.noise_level == -22.0
    assert coordinator.min_level == -19.0


async def test_noise_only_reports_do_not_re_weight_the_threshold(
    hass, receiver_entry_builder
):
    """A ``-M noise`` line leaves the threshold as it was; it must not count again.

    With ``-Y autolevel`` and ``-M noise`` both on, the threshold is -18 for 10 s
    (re-stated by four noise reports in that time) and -24 for 50 s: -23, where
    counting it once per line would give about -19.
    """
    receiver = await _setup_receiver(hass, receiver_entry_builder)
    coordinator = _coordinator(hass, receiver)
    clock = _noise_clock(coordinator)
    client = coordinator._client

    client._handle_text_frame(_auto_level_frame(-21.0))
    for seconds, noise in ((2, -22.0), (4, -23.0), (6, -22.0), (8, -23.0)):
        clock.t = 1000.0 + seconds
        client._handle_text_frame(_noise_report_frame(noise))
    clock.t = 1010.0
    client._handle_text_frame(_auto_level_frame(-27.0))
    await _publish_at(hass, clock, 60)

    assert coordinator.min_level == -23.0
    # Noise: -21, -22, -23, -22, -23 for 2 s each, then -27 for 50 s
    assert coordinator.noise_level == -26.2


def _noise_report_frame(noise: float) -> str:
    """A periodic ``-M noise`` report: a noise estimate and no threshold."""
    return (
        '{"time": "2026-09-29 06:00:00", "src": "Auto Level", "lvl": 4, '
        f'"msg": "Current noise level {noise - 1:.1f} dB, '
        f'estimated noise {noise:.1f} dB"}}'
    )


async def test_a_noise_report_alone_leaves_the_threshold_unknown(
    hass, receiver_entry_builder
):
    """``-M noise`` without autolevel carries no threshold; it is not invented.

    The first report is shown at once, but a threshold that has never been
    reported keeps later reports waiting for the scheduled publish too: only the
    very first reading of a connection skips the wait.
    """
    receiver = await _setup_receiver(hass, receiver_entry_builder)
    coordinator = _coordinator(hass, receiver)
    clock = _noise_clock(coordinator)
    client = coordinator._client

    client._handle_text_frame(_noise_report_frame(-21.0))
    await hass.async_block_till_done()
    assert coordinator.noise_level == -21.0
    assert coordinator.min_level is None

    clock.t = 1030.0
    client._handle_text_frame(_noise_report_frame(-25.0))
    await hass.async_block_till_done()
    assert coordinator.noise_level == -21.0  # waits for the publish

    await _publish_at(hass, clock, 60)
    assert coordinator.noise_level == -23.0  # -21 and -25 for 30 s each
    assert coordinator.min_level is None


async def test_a_receiver_refresh_after_a_noise_line_still_reaches_every_receiver_entity(
    hass, receiver_entry_builder
):
    """Only the noise line itself skips the receiver-wide update, nothing after it.

    The client fires the same callback for a meta/stats refresh; one that lands
    after a noise line (with the noise reading unchanged) is a real receiver change
    and must repaint the receiver entities as before.
    """
    receiver = await _setup_receiver(hass, receiver_entry_builder)
    coordinator = _coordinator(hass, receiver)
    receiver_updates: list[None] = []
    async_dispatcher_connect(
        hass,
        signal_receiver_update(receiver.entry_id),
        lambda: receiver_updates.append(None),
    )

    coordinator._client._handle_text_frame(_auto_level_frame(-21.0))
    await hass.async_block_till_done()
    assert receiver_updates == []

    coordinator._emit_receiver_update()  # what a meta/stats refresh does
    await hass.async_block_till_done()
    assert receiver_updates == [None]
    assert coordinator.noise_level == -21.0


async def test_noise_readings_start_afresh_after_a_drop(hass, receiver_entry_builder):
    """A drop clears the readings; the next connection shows its first at once."""
    receiver = await _setup_receiver(hass, receiver_entry_builder)
    coordinator = _coordinator(hass, receiver)
    client = coordinator._client

    client._handle_text_frame(_auto_level_frame(-21.0))
    client._handle_text_frame(_auto_level_frame(-25.0))  # waiting for the publish
    await hass.async_block_till_done()
    assert coordinator.noise_level == -21.0

    # What the client does when the socket drops.
    client.connected = False
    client.noise_level = None
    client.min_level = None
    coordinator._emit_receiver_update()
    assert coordinator.noise_level is None
    assert coordinator.min_level is None

    # Back up (the connect edge itself is not what is under test here). The
    # server now sends only periodic reports, so there is no threshold.
    client.connected = True
    coordinator._was_connected = True
    client._handle_text_frame(_noise_report_frame(-30.0))
    await hass.async_block_till_done()

    # The readings held over from before the drop are gone, not carried over.
    assert coordinator.noise_level == -30.0
    assert coordinator.min_level is None


async def test_receiver_diagnostic_sensors_unmanaged(hass, receiver_entry_builder):
    """With management off, all six SDR sensors render and no controls exist."""
    receiver = await _setup_receiver(
        hass, receiver_entry_builder, options={CONF_MANAGE_SETTINGS: False}
    )
    coordinator = _coordinator(hass, receiver)
    assert coordinator.manage_settings is False
    coordinator._client.meta = {
        "center_frequency": 433920000,
        "samp_rate": 250000,
        "conversion_mode": 1,
        "hop_interval": 600,
        "frequencies": [433920000],
        "hop_times": [600],
        "gain": "",  # empty string -> rendered as "auto"
        "ppm_error": 0,
    }
    async_dispatcher_send(hass, signal_receiver_update(receiver.entry_id))
    await hass.async_block_till_done()

    ent_reg = er.async_get(hass)

    def state(suffix):
        eid = ent_reg.async_get_entity_id(
            "sensor", DOMAIN, f"{receiver_scope(receiver)}:{suffix}"
        )
        assert eid is not None, suffix
        return hass.states.get(eid)

    # All six SDR sensors are present (nothing folded away).
    assert state("center_frequency").state == "433.92"
    assert state("sample_rate").state == "250000"
    assert state("conversion_mode").state == "1"
    assert state("hop_interval").state == "600"
    assert state("gain").state == "auto"  # empty string -> auto
    assert state("ppm_error").state == "0"

    # No SDR control entities exist when management is off.
    for platform in ("number", "select", "switch"):
        for suffix in _FOLDED_SDR_SUFFIXES + ("center_frequency", "gain_auto"):
            assert (
                ent_reg.async_get_entity_id(
                    platform, DOMAIN, f"{receiver_scope(receiver)}:{suffix}"
                )
                is None
            )


# --------------------------------------------------------------------------- #
# Dynamic add of a brand-new device, gated by explicit adoption.               #
# --------------------------------------------------------------------------- #
async def test_new_device_added_when_adopted(hass, receiver_entry_builder, events):
    """An unseen device is only heard; adopting it creates the nested device."""
    power_event = _live(events("power_sensor.json")[0])
    device_key = "EnergyMeter-2000-1234"

    receiver = await _setup_receiver(hass, receiver_entry_builder)
    coordinator = _coordinator(hass, receiver)

    _feed(coordinator, power_event)
    await hass.async_block_till_done()

    ent_reg = er.async_get(hass)
    dev_reg = dr.async_get(hass)
    prefix = f"{receiver.entry_id}:{device_key}"

    # Heard, but nothing exists in Home Assistant until the user asks for it.
    assert device_key in coordinator.pending
    assert ent_reg.async_get_entity_id("sensor", DOMAIN, f"{prefix}:watts") is None
    assert (
        dev_reg.async_get_device_by_identifier((DOMAIN, prefix), receiver.entry_id)
        is None
    )
    assert device_key not in receiver.data.get(CONF_DEVICES, {})

    coordinator.adopt_device(device_key)
    await hass.async_block_till_done()

    assert ent_reg.async_get_entity_id("sensor", DOMAIN, f"{prefix}:watts") is not None
    assert (
        dev_reg.async_get_device_by_identifier((DOMAIN, prefix), receiver.entry_id)
        is not None
    )
    # The adopted device was folded into the receiver's devices map.
    assert device_key in receiver.data.get(CONF_DEVICES, {})
    assert "power_W" in receiver.data[CONF_DEVICES][device_key][DEVICE_FIELDS]


# --------------------------------------------------------------------------- #
# Dynamic late field creates an entity that persists across a reload.          #
# --------------------------------------------------------------------------- #
async def test_late_field_creates_entity_and_persists_across_reload(
    hass, receiver_entry_builder, events
):
    """A field that appears only in a later event creates a surviving entity."""
    first, second = events("acurite_temp_humidity.json")  # battery_ok only in #2
    first, second = _live(first), _live(second)
    device_key = "Acurite-606TX-42"

    receiver = await _setup_receiver(hass, receiver_entry_builder)
    coordinator = _coordinator(hass, receiver)

    ent_reg = er.async_get(hass)
    prefix = f"{receiver.entry_id}:{device_key}"

    # First event: temperature + humidity (new device), but no battery. The
    # device has to be adopted before it exists in Home Assistant at all.
    _feed(coordinator, first)
    coordinator.adopt_device(device_key)
    await hass.async_block_till_done()
    assert ent_reg.async_get_entity_id("sensor", DOMAIN, f"{prefix}:T") is not None
    assert ent_reg.async_get_entity_id("sensor", DOMAIN, f"{prefix}:H") is not None
    assert ent_reg.async_get_entity_id("sensor", DOMAIN, f"{prefix}:B") is None

    # Later event introduces battery_ok -> a new Battery entity appears.
    _feed(coordinator, second)
    await hass.async_block_till_done()
    battery = ent_reg.async_get_entity_id("sensor", DOMAIN, f"{prefix}:B")
    assert battery is not None
    # battery_ok=1 maps to the 100% battery sensor.
    assert hass.states.get(battery).state == "100"

    # The observed field set was persisted to the receiver devices map.
    assert "battery_ok" in receiver.data[CONF_DEVICES][device_key][DEVICE_FIELDS]

    # Reload the receiver: the battery entity must be recreated from the persisted
    # devices map, even before any new event arrives.
    assert await hass.config_entries.async_reload(receiver.entry_id)
    await hass.async_block_till_done()
    assert ent_reg.async_get_entity_id("sensor", DOMAIN, f"{prefix}:B") is not None


# --------------------------------------------------------------------------- #
# RestoreEntity restore.                                                       #
# --------------------------------------------------------------------------- #
async def test_restore_entity_restores_last_state(hass, receiver_entry_builder):
    """A restored measurement is held, but not published, before any live event."""
    device_key = "Acurite-606TX-42"
    restore_entity_id = "sensor.acurite_606tx_42_temperature"

    mock_restore_cache(hass, (State(restore_entity_id, "19.9"),))

    receiver = await _setup_receiver(
        hass,
        receiver_entry_builder,
        devices={
            device_key: {
                CONF_MODEL: "Acurite-606TX",
                DEVICE_FIELDS: ["temperature_C"],
            }
        },
    )

    ent_reg = er.async_get(hass)
    prefix = f"{receiver.entry_id}:{device_key}"
    temp = ent_reg.async_get_entity_id("sensor", DOMAIN, f"{prefix}:T")
    assert temp is not None
    # Held for the backlog comparison. Not written at the restart clock.
    entity = hass.data["entity_components"]["sensor"].get_entity(temp)
    assert float(entity.native_value) == 19.9
    assert hass.states.get(temp).state == "unavailable"


async def test_restore_state_string_converts_from_the_displayed_unit(
    hass, receiver_entry_builder
):
    """Issue #135: a °F *displayed* value must not restore as a native °C value.

    ``state.state`` is the value as displayed, so on a US-customary install a
    native-°C temperature is persisted in °F. Restoring it verbatim re-injected
    a 37 °F fridge reading as 37 °C -- an ~98.7 °F phantom spike on every reload
    until the next live event corrected it. Only the state string is seeded here
    (no extra data), which is the shape every build up to 0.19.3 left behind.
    """
    hass.config.units = US_CUSTOMARY_SYSTEM
    device_key = "Acurite-606TX-42"
    restore_entity_id = "sensor.acurite_606tx_42_temperature"

    mock_restore_cache(
        hass, (State(restore_entity_id, "37.0", {ATTR_UNIT_OF_MEASUREMENT: "°F"}),)
    )

    receiver = await _setup_receiver(
        hass,
        receiver_entry_builder,
        devices={
            device_key: {
                CONF_MODEL: "Acurite-606TX",
                DEVICE_FIELDS: ["temperature_C"],
            }
        },
    )

    ent_reg = er.async_get(hass)
    temp = ent_reg.async_get_entity_id(
        "sensor", DOMAIN, f"{receiver.entry_id}:{device_key}:T"
    )
    assert temp is not None
    # 37 °F is held as ~2.78 °C, not reinterpreted as 37 °C. It is not published.
    entity = hass.data["entity_components"]["sensor"].get_entity(temp)
    assert entity.native_value == pytest.approx(2.78, abs=0.05)
    assert hass.states.get(temp).state == "unavailable"


async def test_reload_keeps_the_displayed_temperature(hass, receiver_entry_builder):
    """Issue #135 end to end: reloading the entry must not move a °F reading.

    The reporter's trigger was enabling a diagnostic entity, which reloads the
    config entry and so tears every entity down and restores it.
    """
    hass.config.units = US_CUSTOMARY_SYSTEM
    device_key = "Acurite-606TX-42"
    receiver = await _setup_receiver(
        hass,
        receiver_entry_builder,
        devices={
            device_key: {
                CONF_MODEL: "Acurite-606TX",
                DEVICE_FIELDS: ["temperature_C"],
            }
        },
    )
    _feed(
        _coordinator(hass, receiver),
        {"model": "Acurite-606TX", "id": 42, "temperature_C": 2.77778},
    )
    await hass.async_block_till_done()

    ent_reg = er.async_get(hass)
    temp = ent_reg.async_get_entity_id(
        "sensor", DOMAIN, f"{receiver.entry_id}:{device_key}:T"
    )
    before = hass.states.get(temp).state
    assert before == "37.04"

    assert await hass.config_entries.async_reload(receiver.entry_id)
    await hass.async_block_till_done()
    assert hass.states.get(temp).state == before


# --------------------------------------------------------------------------- #
# Remove a nested device -> evicted -> returns to pending -> re-addable.       #
# --------------------------------------------------------------------------- #
async def test_remove_device_then_re_add_after_adoption(
    hass, receiver_entry_builder, events
):
    """Removing a nested device clears it; re-adopting it brings it back."""
    from custom_components.rtl_433 import async_remove_config_entry_device

    power_event = _live(events("power_sensor.json")[0])
    device_key = "EnergyMeter-2000-1234"

    receiver = await _setup_receiver(hass, receiver_entry_builder)
    coordinator = _coordinator(hass, receiver)

    _feed(coordinator, power_event)
    coordinator.adopt_device(device_key)
    await hass.async_block_till_done()

    ent_reg = er.async_get(hass)
    dev_reg = dr.async_get(hass)
    prefix = f"{receiver.entry_id}:{device_key}"

    device_entry = dev_reg.async_get_device_by_identifier(
        (DOMAIN, prefix), receiver.entry_id
    )
    assert device_entry is not None
    assert device_key in coordinator.devices

    # async_remove_config_entry_device refuses the receiver device.
    receiver_device = dev_reg.async_get_device_by_identifier(
        (DOMAIN, receiver.entry_id), receiver.entry_id
    )
    assert (
        await async_remove_config_entry_device(hass, receiver, receiver_device) is False
    )

    # Removing the nested device returns True; map + coordinator state cleared.
    assert await async_remove_config_entry_device(hass, receiver, device_entry) is True
    assert device_key not in receiver.data.get(CONF_DEVICES, {})
    assert device_key not in coordinator.devices
    assert device_key not in coordinator.last_seen
    assert device_key not in coordinator.device_fields

    # Let HA actually drop the registry device + entities (as the device page
    # delete would), then confirm they are gone.
    dev_reg.async_remove_device(device_entry.id)
    await hass.async_block_till_done()
    assert (
        dev_reg.async_get_device_by_identifier((DOMAIN, prefix), receiver.entry_id)
        is None
    )
    assert ent_reg.async_get_entity_id("sensor", DOMAIN, f"{prefix}:watts") is None

    # The device transmits again: deletion un-adopted it, so it comes back as a
    # pending candidate rather than silently re-creating itself.
    _feed(coordinator, power_event)
    await hass.async_block_till_done()
    assert device_key in coordinator.pending
    assert (
        dev_reg.async_get_device_by_identifier((DOMAIN, prefix), receiver.entry_id)
        is None
    )

    # Adopting it again re-creates it WITHOUT a reload. This exercises the full
    # eviction path: async_remove_config_entry_device evicts the coordinator
    # runtime state AND calls the entity platforms' per-device removers, which
    # drop the stale ``created`` dedup entries and tear down the per-device field
    # listener, so re-adoption recreates the device and its entities cleanly.
    coordinator.adopt_device(device_key)
    await hass.async_block_till_done()
    assert (
        dev_reg.async_get_device_by_identifier((DOMAIN, prefix), receiver.entry_id)
        is not None
    )
    assert ent_reg.async_get_entity_id("sensor", DOMAIN, f"{prefix}:watts") is not None
    assert device_key in receiver.data.get(CONF_DEVICES, {})


# --------------------------------------------------------------------------- #
# Entity setup uses the cached merged registry (no event-loop YAML load).      #
# --------------------------------------------------------------------------- #
async def test_entity_setup_uses_cached_registry_not_event_loop_load(
    hass, receiver_entry_builder
):
    """Entity setup must resolve descriptors via the receiver's cached merged registry.

    Regression: the platform previously called ``lookup(field_key)`` with no
    registry, which triggered the lazy module-level ``load_library`` and opened
    YAML files on the event loop (Home Assistant flags this as a blocking call).
    The descriptor lookups during setup and dynamic add must use the per-entry
    merged registry cached on
    ``hass.data[DOMAIN][DATA_ENTRY_LIBRARY][entry_id]`` instead.
    """
    from custom_components.rtl_433 import entity as entity_mod
    from custom_components.rtl_433.const import DATA_ENTRY_LIBRARY

    real_lookup = entity_mod.lookup
    seen_registries: list = []

    def _recording_lookup(field_key, model=None, registry=None):
        seen_registries.append(registry)
        return real_lookup(field_key, model, registry)

    with patch.object(entity_mod, "lookup", _recording_lookup):
        receiver = await _setup_receiver(
            hass,
            receiver_entry_builder,
            devices={
                "Acurite-606TX-42": {
                    CONF_MODEL: "Acurite-606TX",
                    DEVICE_FIELDS: ["temperature_C"],
                }
            },
        )
        # A live event drives dynamic field creation, exercising the lookup path.
        _feed(
            _coordinator(hass, receiver),
            {"model": "Acurite-606TX", "id": 42, "temperature_C": 21.0},
        )
        await hass.async_block_till_done()

    cached_registry = hass.data[DOMAIN][DATA_ENTRY_LIBRARY][receiver.entry_id][0]
    assert cached_registry is not None
    assert seen_registries, "expected descriptor lookups during entity setup"
    # Every lookup used the cached registry object — never None (the lazy,
    # event-loop file-loading path).
    assert all(reg is cached_registry for reg in seen_registries)


# --------------------------------------------------------------------------- #
# Phantom "unknown" device cleanup on receiver setup.                               #
# --------------------------------------------------------------------------- #
async def test_phantom_unknown_device_cleaned_up(hass, receiver_entry_builder):
    """A pre-fix phantom ``unknown`` device is dropped from the map + registry."""
    real_key = "Acurite-606TX-42"
    receiver = receiver_entry_builder(
        availability_timeout=600,
        devices={
            "unknown": {CONF_MODEL: "", DEVICE_FIELDS: ["frequencies"]},
            real_key: {CONF_MODEL: "Acurite-606TX", DEVICE_FIELDS: ["temperature_C"]},
        },
    )
    receiver.add_to_hass(hass)

    dev_reg = dr.async_get(hass)
    # Pre-seed a stale phantom registry device as a prior version would have.
    dev_reg.async_get_or_create(
        config_entry_id=receiver.entry_id,
        identifiers={(DOMAIN, f"{receiver.entry_id}:unknown")},
    )

    assert await hass.config_entries.async_setup(receiver.entry_id)
    await hass.async_block_till_done()

    # The phantom record + registry device are gone; the real device remains.
    assert "unknown" not in receiver.data.get(CONF_DEVICES, {})
    assert real_key in receiver.data[CONF_DEVICES]
    assert (
        dev_reg.async_get_device_by_identifier(
            (DOMAIN, f"{receiver.entry_id}:unknown"), receiver.entry_id
        )
        is None
    )
    # The receiver device itself is untouched.
    assert (
        dev_reg.async_get_device_by_identifier(
            (DOMAIN, receiver.entry_id), receiver.entry_id
        )
        is not None
    )

    # Re-running setup is a no-op (reload) — nothing left to clean.
    assert await hass.config_entries.async_reload(receiver.entry_id)
    await hass.async_block_till_done()
    assert "unknown" not in receiver.data.get(CONF_DEVICES, {})
    assert real_key in receiver.data[CONF_DEVICES]
    assert (
        dev_reg.async_get_device_by_identifier(
            (DOMAIN, f"{receiver.entry_id}:unknown"), receiver.entry_id
        )
        is None
    )


# --------------------------------------------------------------------------- #
# 0.1.0 -> nested migration.                                                   #
# --------------------------------------------------------------------------- #
async def test_migration_folds_legacy_device_entries_into_receiver(hass):
    """A v1 receiver + two v1 device entries migrate to one receiver with devices map."""
    receiver_entry_id = "huboldid01"
    key_a = "Acurite-606TX-42"
    key_b = "EnergyMeter-2000-1234"

    # Legacy v1 receiver entry.
    receiver = MockConfigEntry(
        domain=DOMAIN,
        title="rtl_433 (rtl433.local)",
        version=1,
        unique_id="hub:rtl433.local:8433",
        entry_id=receiver_entry_id,
        data={
            CONF_ENTRY_TYPE: ENTRY_TYPE_RECEIVER,
            CONF_HOST: "rtl433.local",
            CONF_PORT: 8433,
            CONF_PATH: "/ws",
        },
    )
    # Legacy v1 device entries, each recording its parent receiver.
    device_a = MockConfigEntry(
        domain=DOMAIN,
        title="Acurite-606TX",
        version=1,
        unique_id=f"{receiver_entry_id}:{key_a}",
        data={
            CONF_ENTRY_TYPE: ENTRY_TYPE_DEVICE,
            CONF_RECEIVER_ENTRY_ID: receiver_entry_id,
            CONF_DEVICE_KEY: key_a,
            CONF_MODEL: "Acurite-606TX",
        },
        options={LEGACY_OBSERVED_FIELDS: ["temperature_C", "humidity"]},
    )
    device_b = MockConfigEntry(
        domain=DOMAIN,
        title="EnergyMeter-2000",
        version=1,
        unique_id=f"{receiver_entry_id}:{key_b}",
        data={
            CONF_ENTRY_TYPE: ENTRY_TYPE_DEVICE,
            CONF_RECEIVER_ENTRY_ID: receiver_entry_id,
            CONF_DEVICE_KEY: key_b,
            CONF_MODEL: "EnergyMeter-2000",
        },
        # This device carried a per-device timeout override in 0.1.0.
        options={
            LEGACY_OBSERVED_FIELDS: ["power_W"],
            CONF_AVAILABILITY_TIMEOUT: 120,
        },
    )
    for entry in (receiver, device_a, device_b):
        entry.add_to_hass(hass)

    dev_reg = dr.async_get(hass)
    ent_reg = er.async_get(hass)

    # Pre-seed the registry devices owned by the legacy child entries, plus a
    # couple of entities each — keyed exactly as 0.1.0 created them.
    device_a_dev = dev_reg.async_get_or_create(
        config_entry_id=device_a.entry_id,
        identifiers={(DOMAIN, f"{receiver_entry_id}:{key_a}")},
    )
    device_b_dev = dev_reg.async_get_or_create(
        config_entry_id=device_b.entry_id,
        identifiers={(DOMAIN, f"{receiver_entry_id}:{key_b}")},
    )
    temp_entry = ent_reg.async_get_or_create(
        "sensor",
        DOMAIN,
        f"{receiver_entry_id}:{key_a}:T",
        config_entry=device_a,
        device_id=device_a_dev.id,
    )
    hum_entry = ent_reg.async_get_or_create(
        "sensor",
        DOMAIN,
        f"{receiver_entry_id}:{key_a}:H",
        config_entry=device_a,
        device_id=device_a_dev.id,
    )
    watts_entry = ent_reg.async_get_or_create(
        "sensor",
        DOMAIN,
        f"{receiver_entry_id}:{key_b}:watts",
        config_entry=device_b,
        device_id=device_b_dev.id,
    )
    # Capture the pre-migration entity_ids/unique_ids to assert they are stable.
    pre = {e.unique_id: e.entity_id for e in (temp_entry, hum_entry, watts_entry)}

    # Run setup -> async_migrate_entry executes for the receiver (and children).
    assert await hass.config_entries.async_setup(receiver.entry_id)
    await hass.async_block_till_done()

    # Only the receiver config entry remains.
    entries = hass.config_entries.async_entries(DOMAIN)
    assert len(entries) == 1
    assert entries[0].entry_id == receiver.entry_id

    # Both devices are now associated with the receiver config entry.
    for key in (key_a, key_b):
        device = dev_reg.async_get_device_by_identifier(
            (DOMAIN, f"{receiver_entry_id}:{key}"), receiver_entry_id
        )
        assert device is not None
        # One owner per device, so this also says neither legacy entry owns it.
        assert device.config_entry_id == receiver.entry_id

    # The seeded entities still exist, unchanged, and now owned by the receiver.
    for unique_id, entity_id in pre.items():
        new_entity_id = ent_reg.async_get_entity_id("sensor", DOMAIN, unique_id)
        assert new_entity_id == entity_id  # entity_id preserved
        entity = ent_reg.async_get(new_entity_id)
        assert entity.config_entry_id == receiver.entry_id

    # The receiver's devices map carries both keys with folded fields + override.
    devices = receiver.data[CONF_DEVICES]
    assert set(devices) == {key_a, key_b}
    assert devices[key_a][DEVICE_FIELDS] == ["humidity", "temperature_C"]
    assert devices[key_a][CONF_MODEL] == "Acurite-606TX"
    assert devices[key_b][DEVICE_FIELDS] == ["power_W"]
    assert devices[key_b][DEVICE_TIMEOUT_OVERRIDE] == 120


# --------------------------------------------------------------------------- #
# Per-device synthetic "Last seen" sensor.                                     #
# --------------------------------------------------------------------------- #
async def test_last_seen_created_for_every_device(hass, receiver_entry_builder):
    """Every device gets exactly one diagnostic timestamp Last-seen, disabled.

    The Last-seen sensor ships disabled-by-default, so each registry entry is
    created ``disabled_by`` the integration. Covers both the seeded-map setup
    path (including a device with no mapped fields) and the heard-then-adopted
    path.
    """
    mapped_key = "EnergyMeter-2000-1234"
    bare_key = "MysteryThing-7"  # no library-mapped fields
    receiver = await _setup_receiver(
        hass,
        receiver_entry_builder,
        devices={
            mapped_key: {CONF_MODEL: "EnergyMeter-2000", DEVICE_FIELDS: ["power_W"]},
            bare_key: {CONF_MODEL: "MysteryThing", DEVICE_FIELDS: []},
        },
    )

    ent_reg = er.async_get(hass)

    def last_seen_ids(key: str) -> list[str]:
        """All sensor-platform entity entries whose unique_id ends in :last_seen."""
        suffix = link_unique_id(receiver, key, "last_seen")
        return [
            e.entity_id
            for e in ent_reg.entities.values()
            if e.platform == DOMAIN and e.domain == "sensor" and e.unique_id == suffix
        ]

    # Exactly one Last-seen sensor per seeded device — even the no-field one —
    # and each is created disabled-by-default.
    for key in (mapped_key, bare_key):
        ids = last_seen_ids(key)
        assert len(ids) == 1, (key, ids)
        entry = ent_reg.async_get(ids[0])
        assert entry.entity_category is EntityCategory.DIAGNOSTIC
        assert entry.disabled_by is er.RegistryEntryDisabler.INTEGRATION

    # Disabled-by-default means no state object is created until enabled; once
    # re-enabled the state exposes the timestamp device_class (seeded with a
    # baseline "now" by the base entity even before any live event).
    mapped_eid = last_seen_ids(mapped_key)[0]
    assert hass.states.get(mapped_eid) is None
    await _enable_entity(hass, receiver, mapped_eid)
    assert hass.states.get(mapped_eid).attributes["device_class"] == "timestamp"

    # A brand-new device heard live and then adopted also gets exactly one
    # Last-seen sensor.
    new_key = "Acurite-606TX-42"
    coordinator = _coordinator(hass, receiver)
    _feed(coordinator, {"model": "Acurite-606TX", "id": 42, "temperature_C": 21.4})
    coordinator.adopt_device(new_key)
    await hass.async_block_till_done()
    assert len(last_seen_ids(new_key)) == 1


async def test_last_seen_updates_and_stays_available(hass, receiver_entry_builder):
    """A live event sets Last-seen, and it survives the silence-timeout watchdog.

    After the device falls silent past the 600s timeout, its measurement sensor
    reads ``unavailable`` while the Last-seen sensor stays available with the
    unchanged prior timestamp (the always-available override).
    """
    device_key = "EnergyMeter-2000-1234"
    receiver = await _setup_receiver(
        hass,
        receiver_entry_builder,
        devices={
            device_key: {CONF_MODEL: "EnergyMeter-2000", DEVICE_FIELDS: ["power_W"]}
        },
    )
    ent_reg = er.async_get(hass)
    last_seen_eid = ent_reg.async_get_entity_id(
        "sensor", DOMAIN, link_unique_id(receiver, device_key, "last_seen")
    )
    watts_eid = ent_reg.async_get_entity_id(
        "sensor", DOMAIN, f"{receiver.entry_id}:{device_key}:watts"
    )
    assert last_seen_eid is not None
    assert watts_eid is not None

    # Ships disabled-by-default; re-enable it to exercise its live state. The
    # reload rebuilds the coordinator, so capture it after enabling.
    await _enable_entity(hass, receiver, last_seen_eid)
    coordinator = _coordinator(hass, receiver)

    start = dt_util.utcnow()
    with freeze_time(start):
        _feed(coordinator, {"model": "EnergyMeter-2000", "id": 1234, "power_W": 5.0})
        await hass.async_block_till_done()

    # Value equals the coordinator's last_seen (compare parsed tz-aware datetimes).
    state = hass.states.get(last_seen_eid)
    assert _ts(dt_util.parse_datetime(state.state)) == _ts(
        coordinator.last_seen[device_key]
    )
    assert state.attributes["device_class"] == "timestamp"
    seen_at = coordinator.last_seen[device_key]

    # Advance past the 600s timeout and run the watchdog.
    with freeze_time(start + timedelta(seconds=601)):
        await coordinator._async_watchdog(dt_util.utcnow())
        await hass.async_block_till_done()

    # The measurement sensor flips unavailable; Last-seen stays available with
    # the unchanged timestamp.
    assert hass.states.get(watts_eid).state == "unavailable"
    last_seen_state = hass.states.get(last_seen_eid)
    assert last_seen_state.state != "unavailable"
    assert _ts(dt_util.parse_datetime(last_seen_state.state)) == _ts(seen_at)
    assert coordinator.last_seen[device_key] == seen_at


async def test_last_seen_restores_prior_not_baseline(hass, receiver_entry_builder):
    """A restored Last-seen shows the prior timestamp, not "now"/the baseline.

    Then a real event overwrites it with the fresh ``coordinator.last_seen``.
    """
    device_key = "Acurite-606TX-42"
    restore_eid = "sensor.acurite_606tx_42_last_seen"
    prior = "2026-05-20T08:30:00+00:00"
    mock_restore_cache(hass, (State(restore_eid, prior),))

    receiver = await _setup_receiver(
        hass,
        receiver_entry_builder,
        devices={
            device_key: {CONF_MODEL: "Acurite-606TX", DEVICE_FIELDS: ["temperature_C"]}
        },
    )
    ent_reg = er.async_get(hass)
    eid = ent_reg.async_get_entity_id(
        "sensor", DOMAIN, link_unique_id(receiver, device_key, "last_seen")
    )
    assert eid is not None
    # The hardcoded restore entity_id must match the registry-assigned one, or
    # the restore cache would not be picked up.
    assert eid == restore_eid

    # Ships disabled-by-default; re-enable it so it loads and restores. The
    # restore cache survives the reload, so the prior state is still applied.
    # The reload rebuilds the coordinator, so capture it after enabling.
    await _enable_entity(hass, receiver, eid)
    coordinator = _coordinator(hass, receiver)

    # No live event yet: the sensor shows the restored prior time, NOT a fresh
    # baseline "now". Comparing parsed datetimes guards against ISO formatting.
    restored_state = hass.states.get(eid)
    assert dt_util.parse_datetime(restored_state.state) == dt_util.parse_datetime(prior)

    # A real event updates it to the fresh coordinator.last_seen value.
    _feed(coordinator, {"model": "Acurite-606TX", "id": 42, "temperature_C": 21.4})
    await hass.async_block_till_done()
    updated_state = hass.states.get(eid)
    assert _ts(dt_util.parse_datetime(updated_state.state)) == _ts(
        coordinator.last_seen[device_key]
    )
    assert dt_util.parse_datetime(updated_state.state) != dt_util.parse_datetime(prior)


async def test_no_last_seen_on_binary_sensor(hass, receiver_entry_builder):
    """No Last-seen on the binary_sensor platform; the sensor one still exists."""
    device_key = "GenericDoor-X1-88"
    receiver = await _setup_receiver(
        hass,
        receiver_entry_builder,
        devices={device_key: {CONF_MODEL: "GenericDoor-X1", DEVICE_FIELDS: ["closed"]}},
    )
    ent_reg = er.async_get(hass)
    assert (
        ent_reg.async_get_entity_id(
            "binary_sensor", DOMAIN, link_unique_id(receiver, device_key, "last_seen")
        )
        is None
    )
    # But the sensor-platform Last-seen still exists for the device.
    assert (
        ent_reg.async_get_entity_id(
            "sensor", DOMAIN, link_unique_id(receiver, device_key, "last_seen")
        )
        is not None
    )


# --------------------------------------------------------------------------- #
# Event platform: value-as-type firing, auto-populate, persistence, restore.   #
# --------------------------------------------------------------------------- #
async def test_event_fires_value_as_type_and_auto_populates(
    hass, receiver_entry_builder
):
    """A multi-value event field fires each value as its type and grows the set.

    Delivering ``A``, ``B``, ``A`` fires those event types in order, auto-populates
    ``event_types`` to include both, persists the sorted set to the devices map,
    and exposes no attributes on the fired event beyond the standard event_type
    (no custom payload).
    """
    device_key = "Acurite-606TX-42"
    receiver = await _setup_receiver(
        hass,
        receiver_entry_builder,
        devices={device_key: {CONF_MODEL: "Acurite-606TX", DEVICE_FIELDS: ["button"]}},
    )
    coordinator = _coordinator(hass, receiver)
    ent_reg = er.async_get(hass)
    button_eid = ent_reg.async_get_entity_id(
        "event", DOMAIN, f"{receiver.entry_id}:{device_key}:button"
    )
    assert button_eid is not None

    # No event yet -> the event entity reads "unknown" with an empty type set.
    initial = hass.states.get(button_eid)
    assert initial.state == "unknown"
    assert initial.attributes["event_types"] == []

    fired: list[str] = []
    for code in ("A", "B", "A"):
        _feed(coordinator, {"model": "Acurite-606TX", "id": 42, "button": code})
        await hass.async_block_till_done()
        fired.append(hass.states.get(button_eid).attributes["event_type"])

    # The fired event_type tracked each value in order (including the repeat).
    assert fired == ["A", "B", "A"]

    state = hass.states.get(button_eid)
    # event_types grew to include both observed values.
    assert state.attributes["event_types"] == ["A", "B"]
    # The fired event exposes only the standard event_type beyond the type set;
    # no custom payload attributes were attached.
    standard = {"event_types", "event_type", "device_class", "friendly_name"}
    assert set(state.attributes) <= standard
    assert state.attributes["device_class"] == "button"

    # Observed types persisted to the devices map (sorted union).
    entry = hass.config_entries.async_get_entry(receiver.entry_id)
    persisted = entry.data[CONF_DEVICES][device_key][DEVICE_EVENT_TYPES]
    assert persisted["button"] == ["A", "B"]


async def test_event_first_press_of_new_field_fires(hass, receiver_entry_builder):
    """The first press of a never-before-seen event field fires, not just adds it.

    The device has already been heard this session, so the press is what creates
    the entity; without this the user's first press is silently lost and the
    entity reads "unknown" until they press again.
    """
    device_key = "Acurite-606TX-42"
    receiver = await _setup_receiver(
        hass,
        receiver_entry_builder,
        devices={
            device_key: {CONF_MODEL: "Acurite-606TX", DEVICE_FIELDS: ["temperature_C"]}
        },
    )
    coordinator = _coordinator(hass, receiver)
    ent_reg = er.async_get(hass)
    unique_id = f"{receiver.entry_id}:{device_key}:button"

    # An ordinary frame first: a field in the session's first frame takes a
    # different path (entities are built before the frame is dispatched).
    _feed(
        coordinator,
        {"model": "Acurite-606TX", "id": 42, "temperature_C": 20.5},
    )
    await hass.async_block_till_done()
    assert ent_reg.async_get_entity_id("event", DOMAIN, unique_id) is None

    changes = async_capture_events(hass, EVENT_STATE_CHANGED)
    _feed(coordinator, {"model": "Acurite-606TX", "id": 42, "button": "A"})
    await hass.async_block_till_done()
    button_eid = ent_reg.async_get_entity_id("event", DOMAIN, unique_id)
    assert button_eid is not None

    state = hass.states.get(button_eid)
    assert state.attributes["event_type"] == "A"

    # Added as ``unknown``, then fired exactly once: an automation sees a press,
    # not an entity that appeared already pressed, and does not see it twice.
    written = [
        change.data["new_state"].state
        for change in changes
        if change.data["entity_id"] == button_eid
    ]
    assert written == ["unknown", state.state]


async def test_event_new_field_in_a_replay_does_not_fire(hass, receiver_entry_builder):
    """A replayed press that creates the event entity must not fire it.

    The reconnect backlog can carry a press the user made while Home Assistant
    was away; acting on it now would ring a doorbell nobody is standing at.
    """
    device_key = "Acurite-606TX-42"
    receiver = await _setup_receiver(
        hass,
        receiver_entry_builder,
        devices={
            device_key: {CONF_MODEL: "Acurite-606TX", DEVICE_FIELDS: ["temperature_C"]}
        },
    )
    coordinator = _coordinator(hass, receiver)
    base = {"model": "Acurite-606TX", "id": 42}

    _feed(coordinator, {**base, "temperature_C": 20.5})
    await hass.async_block_till_done()
    _feed(coordinator, {**base, "button": "A", "time": "2020-01-01T00:00:00Z"})
    await hass.async_block_till_done()

    button_eid = er.async_get(hass).async_get_entity_id(
        "event", DOMAIN, f"{receiver.entry_id}:{device_key}:button"
    )
    assert button_eid is not None
    assert hass.states.get(button_eid).state == "unknown"

    # The next live press fires as usual.
    _feed(coordinator, {**base, "button": "A"})
    await hass.async_block_till_done()
    assert hass.states.get(button_eid).attributes["event_type"] == "A"


async def test_event_single_value_momentary_fires_each_transmission(
    hass, receiver_entry_builder
):
    """A single-value momentary event fires its one type on every transmission."""
    device_key = "Honeywell-Doorbell-7"
    receiver = await _setup_receiver(
        hass,
        receiver_entry_builder,
        devices={
            device_key: {
                CONF_MODEL: "Honeywell-Doorbell",
                DEVICE_FIELDS: ["secret_knock"],
            }
        },
    )
    coordinator = _coordinator(hass, receiver)
    ent_reg = er.async_get(hass)
    doorbell_eid = ent_reg.async_get_entity_id(
        "event", DOMAIN, f"{receiver.entry_id}:{device_key}:secret_knock"
    )
    assert doorbell_eid is not None

    # Two genuine transmissions of the same value each fire. Freeze the clock at
    # two distinct instants so the fire timestamp advances on the second one
    # (neither frame is ``is_repaint``/``is_replay``, and firing never keys off
    # value-equality — a doorbell pressed twice fires twice).
    start = dt_util.utcnow()
    timestamps: list[str] = []
    for offset in (0, 5):
        with freeze_time(start + timedelta(seconds=offset)):
            _feed(
                coordinator,
                {"model": "Honeywell-Doorbell", "id": 7, "secret_knock": 1},
            )
            await hass.async_block_till_done()
        state = hass.states.get(doorbell_eid)
        # A secret-knock press (raw ``1``) maps to the ``secret_knock`` type.
        assert state.attributes["event_type"] == "secret_knock"
        timestamps.append(state.state)

    # The second transmission fired again (a later, distinct timestamp).
    assert timestamps[1] != timestamps[0]
    assert dt_util.parse_datetime(timestamps[1]) > dt_util.parse_datetime(timestamps[0])
    state = hass.states.get(doorbell_eid)
    # The doorbell advertises both declared map types (``ring`` first so the
    # HA doorbell-standard check passes), regardless of which one fired.
    assert state.attributes["event_types"] == ["ring", "secret_knock"]
    assert state.attributes["device_class"] == "doorbell"


async def test_doorbell_maps_raw_values_to_named_event_types(
    hass, receiver_entry_builder, caplog
):
    """The doorbell maps raw ``0``/``1`` presses to ``ring``/``secret_knock``.

    A regular press (``secret_knock=0``) fires ``ring``; a secret-knock press
    (``secret_knock=1``) fires ``secret_knock``. Distinct ``time`` values keep
    both frames genuine live transmissions (not a watchdog re-dispatch), and HA
    logs no doorbell ``ring`` deprecation warning because the entity advertises
    ``ring`` from construction.
    """
    from homeassistant.components.event.const import ATTR_EVENT_TYPE

    device_key = "Honeywell-Doorbell-7"
    with caplog.at_level(logging.WARNING):
        receiver = await _setup_receiver(
            hass,
            receiver_entry_builder,
            devices={
                device_key: {
                    CONF_MODEL: "Honeywell-Doorbell",
                    DEVICE_FIELDS: ["secret_knock"],
                }
            },
        )
    coordinator = _coordinator(hass, receiver)
    ent_reg = er.async_get(hass)
    eid = ent_reg.async_get_entity_id(
        "event", DOMAIN, f"{receiver.entry_id}:{device_key}:secret_knock"
    )
    assert eid is not None

    # Adding the entity to hass emitted no doorbell ``ring`` deprecation warning.
    assert "does not support the 'ring' event type" not in caplog.text

    # A regular press (raw ``0``) maps to ``ring``.
    with freeze_time("2026-05-25T10:00:00+00:00"):
        _feed(coordinator, {"model": "Honeywell-Doorbell", "id": 7, "secret_knock": 0})
        await hass.async_block_till_done()
    assert hass.states.get(eid).attributes[ATTR_EVENT_TYPE] == "ring"

    # A fresh secret-knock press (raw ``1``, distinct ``time``) maps to
    # ``secret_knock``.
    with freeze_time("2026-05-25T10:00:05+00:00"):
        _feed(coordinator, {"model": "Honeywell-Doorbell", "id": 7, "secret_knock": 1})
        await hass.async_block_till_done()
    assert hass.states.get(eid).attributes[ATTR_EVENT_TYPE] == "secret_knock"


async def test_doorbell_advertises_ring_before_any_press(hass, receiver_entry_builder):
    """The shipped doorbell advertises ``ring`` immediately on add (RING invariant).

    Before any transmission, the entity's ``event_types`` already contains
    ``ring`` (declared first), so Home Assistant's doorbell-standard deprecation
    check passes. ``secret_knock`` is also declared from the descriptor map.
    """
    device_key = "Honeywell-Doorbell-7"
    receiver = await _setup_receiver(
        hass,
        receiver_entry_builder,
        devices={
            device_key: {
                CONF_MODEL: "Honeywell-Doorbell",
                DEVICE_FIELDS: ["secret_knock"],
            }
        },
    )
    ent_reg = er.async_get(hass)
    eid = ent_reg.async_get_entity_id(
        "event", DOMAIN, f"{receiver.entry_id}:{device_key}:secret_knock"
    )
    assert eid is not None

    # No press has fired yet, but the declared map types are already advertised
    # with ``ring`` present (and first), satisfying the doorbell standard.
    state = hass.states.get(eid)
    assert state.state == "unknown"
    assert "ring" in state.attributes["event_types"]
    assert state.attributes["event_types"] == ["ring", "secret_knock"]
    assert state.attributes["device_class"] == "doorbell"


async def test_non_doorbell_button_fires_stringified_raw_value(
    hass, receiver_entry_builder
):
    """A non-doorbell ``button`` field (no ``event_map``) fires ``str(value)``.

    Regression guard: the value-mapping path is doorbell-specific. A button with
    no declared map must still fire the stringified raw value verbatim.
    """
    from homeassistant.components.event.const import ATTR_EVENT_TYPE

    device_key = "Acurite-606TX-42"
    receiver = await _setup_receiver(
        hass,
        receiver_entry_builder,
        devices={device_key: {CONF_MODEL: "Acurite-606TX", DEVICE_FIELDS: ["button"]}},
    )
    coordinator = _coordinator(hass, receiver)
    ent_reg = er.async_get(hass)
    eid = ent_reg.async_get_entity_id(
        "event", DOMAIN, f"{receiver.entry_id}:{device_key}:button"
    )
    assert eid is not None

    _feed(coordinator, {"model": "Acurite-606TX", "id": 42, "button": 14})
    await hass.async_block_till_done()
    assert hass.states.get(eid).attributes[ATTR_EVENT_TYPE] == "14"


async def test_event_rebuilds_event_types_from_persisted(hass, receiver_entry_builder):
    """A pre-seeded device exposes its persisted event_types before any event.

    Seeding ``DEVICE_EVENT_TYPES`` in the device record makes the rebuilt entity
    advertise those valid types immediately (HA validates ``_trigger_event``
    against the list), even though no event has fired yet.
    """
    device_key = "Acurite-606TX-42"
    receiver = await _setup_receiver(
        hass,
        receiver_entry_builder,
        devices={
            device_key: {
                CONF_MODEL: "Acurite-606TX",
                DEVICE_FIELDS: ["button"],
                DEVICE_EVENT_TYPES: {"button": ["A", "B"]},
            }
        },
    )
    ent_reg = er.async_get(hass)
    button_eid = ent_reg.async_get_entity_id(
        "event", DOMAIN, f"{receiver.entry_id}:{device_key}:button"
    )
    assert button_eid is not None

    # Before any event arrives, the entity already advertises the persisted types
    # and has not fired (state "unknown", event_type None).
    state = hass.states.get(button_eid)
    assert state.attributes["event_types"] == ["A", "B"]
    assert state.state == "unknown"
    assert state.attributes["event_type"] is None


async def test_event_expires_with_its_device_and_no_double_fire_on_watchdog(
    hass, receiver_entry_builder
):
    """An event entity expires with its device and never re-fires on the way out.

    The event entity takes the base availability gate unmodified, so it goes
    ``unavailable`` alongside its sibling measurement sensor once the silence
    timeout elapses (the same thing zigbee2mqtt's event entities do). The
    watchdog re-dispatches the cached last event to make entities re-read
    availability; ``is_repaint`` must stop that stale value being re-fired, so
    the only state the entity writes across the tick is the outage marker — the
    last-fire timestamp never advances. A genuine transmission afterwards brings
    it back and fires normally.
    """
    device_key = "Acurite-606TX-42"
    receiver = await _setup_receiver(
        hass,
        receiver_entry_builder,
        devices={
            device_key: {
                CONF_MODEL: "Acurite-606TX",
                # A measurement field (temperature) plus the event field, so the
                # device has a sibling that *can* time out. The ``button`` field
                # makes the device event-driven (never-expire) by default, so pin
                # an explicit finite override to exercise the watchdog stale path.
                DEVICE_FIELDS: ["temperature_C", "button"],
                DEVICE_TIMEOUT_OVERRIDE: 600,
            }
        },
    )
    coordinator = _coordinator(hass, receiver)
    ent_reg = er.async_get(hass)
    button_eid = ent_reg.async_get_entity_id(
        "event", DOMAIN, f"{receiver.entry_id}:{device_key}:button"
    )
    temp_eid = ent_reg.async_get_entity_id(
        "sensor", DOMAIN, f"{receiver.entry_id}:{device_key}:T"
    )
    assert button_eid is not None
    assert temp_eid is not None

    start = dt_util.utcnow()
    with freeze_time(start):
        _feed(
            coordinator,
            {"model": "Acurite-606TX", "id": 42, "temperature_C": 21.0, "button": "A"},
        )
        await hass.async_block_till_done()

    fired = hass.states.get(button_eid)
    assert fired.attributes["event_type"] == "A"
    fired_at = fired.state  # ISO timestamp of the fire

    seen_states: list[str | None] = []

    @callback
    def _spy(event):
        new_state = event.data["new_state"]
        seen_states.append(None if new_state is None else new_state.state)

    unsub_spy = async_track_state_change_event(hass, [button_eid], _spy)

    # Advance past the 600s timeout and run the watchdog, which re-dispatches the
    # cached last event (flagged ``is_repaint``) for the now-stale device.
    with freeze_time(start + timedelta(seconds=601)):
        await coordinator._async_watchdog(dt_util.utcnow())
        await hass.async_block_till_done()
    unsub_spy()

    # Both flip unavailable -- the event entity is gated like every other one.
    assert hass.states.get(temp_eid).state == "unavailable"
    assert hass.states.get(button_eid).state == "unavailable"
    # The re-paint wrote nothing but the outage marker: no fresh timestamp, so
    # the stale cached "A" was never re-fired.
    assert set(seen_states) <= {"unavailable", fired_at}

    # A genuine transmission brings it back and fires for real.
    with freeze_time(start + timedelta(seconds=602)):
        _feed(
            coordinator,
            {"model": "Acurite-606TX", "id": 42, "temperature_C": 21.0, "button": "A"},
        )
        await hass.async_block_till_done()
    back = hass.states.get(button_eid)
    assert back.state not in ("unavailable", fired_at)
    assert back.attributes["event_type"] == "A"


async def test_event_restores_last_fire_across_reload(hass, receiver_entry_builder):
    """A reload restores the last fired event without firing a new one.

    After firing an event and reloading the entry, the rebuilt entity's state
    reflects the last fired event (HA restores it) and reload did not itself fire
    a fresh event (same timestamp / type, no construction-time replay).
    """
    device_key = "Acurite-606TX-42"
    receiver = await _setup_receiver(
        hass,
        receiver_entry_builder,
        devices={device_key: {CONF_MODEL: "Acurite-606TX", DEVICE_FIELDS: ["button"]}},
    )
    coordinator = _coordinator(hass, receiver)
    ent_reg = er.async_get(hass)
    button_eid = ent_reg.async_get_entity_id(
        "event", DOMAIN, f"{receiver.entry_id}:{device_key}:button"
    )
    assert button_eid is not None

    _feed(coordinator, {"model": "Acurite-606TX", "id": 42, "button": "A"})
    await hass.async_block_till_done()
    before = hass.states.get(button_eid)
    assert before.attributes["event_type"] == "A"
    fired_at = before.state

    # Reload the entry: the entity is rebuilt and HA restores the last fired
    # event. Construction must NOT replay the coordinator's cached event.
    assert await hass.config_entries.async_reload(receiver.entry_id)
    await hass.async_block_till_done()

    after = hass.states.get(button_eid)
    # State reflects the last fire, restored verbatim (no new fire on reload).
    assert after.state == fired_at
    assert after.attributes["event_type"] == "A"
    # The persisted event_types survived the reload (seed the rebuilt entity).
    assert after.attributes["event_types"] == ["A"]


# --------------------------------------------------------------------------- #
# Replay suppression: event entities don't re-fire on reconnect replay, while  #
# sensors still seed; a genuinely-fresh event at reconnect still fires.        #
# --------------------------------------------------------------------------- #
async def _doorbell_receiver(hass, receiver_entry_builder):
    """Set up a receiver with a seeded Honeywell doorbell event device + its eid."""
    device_key = "Honeywell-Doorbell-7"
    receiver = await _setup_receiver(
        hass,
        receiver_entry_builder,
        devices={
            device_key: {
                CONF_MODEL: "Honeywell-Doorbell",
                DEVICE_FIELDS: ["secret_knock"],
            }
        },
    )
    ent_reg = er.async_get(hass)
    eid = ent_reg.async_get_entity_id(
        "event", DOMAIN, f"{receiver.entry_id}:{device_key}:secret_knock"
    )
    assert eid is not None
    return receiver, _coordinator(hass, receiver), eid


def _doorbell_press(events, event_time: str) -> dict:
    """Return the recorded doorbell-press fixture frame with ``time`` overridden.

    Uses the project event fixture (a real Honeywell-Doorbell ``secret_knock``
    frame) so the replay tests exercise a genuine event-device shape; the per-frame
    ``time`` is the only thing each scenario varies.
    """
    frame = dict(events("doorbell_event.json")[0])
    frame["time"] = event_time
    return frame


async def test_gap_event_is_suppressed_and_logged(
    hass, receiver_entry_builder, events, caplog
):
    """A stale gap event after reconnect does NOT fire and is logged at DEBUG.

    Feed a live press (advances the mark, fires once), then — as a reconnect would
    — feed a frame whose ``time`` is newer than the mark but older than
    ``REPLAY_STALE_THRESHOLD`` (a transmission missed during the disconnect). The
    event entity must NOT fire (its last-fire state/timestamp are unchanged) yet
    the suppression is recorded at DEBUG.
    """
    receiver, coordinator, eid = await _doorbell_receiver(hass, receiver_entry_builder)

    # Live press at 10:00:00 UTC fires once (use ``Z`` so age is tz-independent).
    with freeze_time("2026-05-25T10:00:00+00:00"):
        _feed(coordinator, _doorbell_press(events, "2026-05-25T10:00:00Z"))
        await hass.async_block_till_done()
    fired = hass.states.get(eid)
    # The fixture press (raw ``1``) maps to the ``secret_knock`` doorbell type.
    assert fired.attributes["event_type"] == "secret_knock"
    fired_at = fired.state

    # Reconnect: a gap event at 10:01:00 arrives at 10:05:00 -> 240s old -> stale.
    with (
        freeze_time("2026-05-25T10:05:00+00:00"),
        caplog.at_level(logging.DEBUG, logger="custom_components.rtl_433"),
    ):
        _feed(coordinator, _doorbell_press(events, "2026-05-25T10:01:00Z"))
        await hass.async_block_till_done()

    # The event entity did NOT fire again: last-fire state/timestamp unchanged.
    after = hass.states.get(eid)
    assert after.state == fired_at
    assert after.attributes["event_type"] == "secret_knock"
    # The suppression was logged at DEBUG (mentions the ignored transmission).
    assert any(
        "ignored an old/duplicate" in r.message and r.levelno == logging.DEBUG
        for r in caplog.records
    )


async def test_no_double_fire_on_blip_replay(hass, receiver_entry_builder, events):
    """Replaying the same frame (``time <= mark``) does NOT re-fire the event.

    A brief blip re-sends the recently-fired buffer tail; the high-water mark
    recognises it as already-seen so the event entity does not fire again.
    """
    receiver, coordinator, eid = await _doorbell_receiver(hass, receiver_entry_builder)

    with freeze_time("2026-05-25T10:00:00+00:00"):
        _feed(coordinator, _doorbell_press(events, "2026-05-25T10:00:00Z"))
        await hass.async_block_till_done()
    fired_at = hass.states.get(eid).state

    # Reconnect replays the exact same frame (time == mark) -> no re-fire.
    with freeze_time("2026-05-25T10:00:03+00:00"):
        _feed(coordinator, _doorbell_press(events, "2026-05-25T10:00:00Z"))
        await hass.async_block_till_done()

    after = hass.states.get(eid)
    assert after.state == fired_at  # unchanged -> did not re-fire
    assert after.attributes["event_type"] == "secret_knock"


async def test_fresh_event_at_reconnect_still_fires(
    hass, receiver_entry_builder, events
):
    """A genuinely-fresh event at reconnect fires ("never drop a real one").

    With the mark already set by a prior live press, a frame whose ``time`` is
    within ``REPLAY_STALE_THRESHOLD`` of ``now`` is live and must fire even though
    it arrives right after a reconnect — there is no fixed suppression window.
    """
    receiver, coordinator, eid = await _doorbell_receiver(hass, receiver_entry_builder)

    with freeze_time("2026-05-25T10:00:00+00:00"):
        _feed(coordinator, _doorbell_press(events, "2026-05-25T10:00:00Z"))
        await hass.async_block_till_done()
    first_fired_at = hass.states.get(eid).state

    # Fresh press 10s later (time ~ now) -> live -> fires (new, later timestamp).
    with freeze_time("2026-05-25T10:00:10+00:00"):
        _feed(coordinator, _doorbell_press(events, "2026-05-25T10:00:10Z"))
        await hass.async_block_till_done()

    after = hass.states.get(eid)
    assert after.attributes["event_type"] == "secret_knock"
    assert after.state != first_fired_at
    assert dt_util.parse_datetime(after.state) > dt_util.parse_datetime(first_fired_at)


async def test_sensor_seeds_newest_replay_once_and_event_does_not_fire(
    hass, receiver_entry_builder, caplog
):
    """A replay burst seeds an empty sensor once, with its newest value.

    A device with both a measurement field (temperature) and an event field
    (button) is fed only stale replayed frames (no prior live frame, nothing
    restored). The sensor has no value to protect, so the backlog is the best
    reading there is -- but it is written once, after the burst settles, and
    only as its newest value: writing each frame would record a run of
    historical readings all stamped "now". The event entity never fires and
    ``last_seen`` is not stamped. A later live frame still updates at once.
    """
    device_key = "Acurite-606TX-42"
    receiver = await _setup_receiver(
        hass,
        receiver_entry_builder,
        devices={
            device_key: {
                CONF_MODEL: "Acurite-606TX",
                DEVICE_FIELDS: ["temperature_C", "button"],
            }
        },
    )
    coordinator = _coordinator(hass, receiver)
    ent_reg = er.async_get(hass)
    temp_eid = ent_reg.async_get_entity_id(
        "sensor", DOMAIN, f"{receiver.entry_id}:{device_key}:T"
    )
    button_eid = ent_reg.async_get_entity_id(
        "event", DOMAIN, f"{receiver.entry_id}:{device_key}:button"
    )
    assert temp_eid is not None
    assert button_eid is not None

    # The base entity baselines ``last_seen`` to "now" at setup (so a restored
    # value shows until the timeout). A replay must not *advance* it, so capture
    # the baseline and assert the replayed frame leaves it untouched.
    baseline_seen = coordinator.last_seen[device_key]
    # No restore cache and no prior live reading: a measurement stays unavailable.
    assert hass.states.get(temp_eid).state == "unavailable"

    # Stale then live, under a fixed wall clock so classification is deterministic.
    with (
        freeze_time("2026-05-25T10:30:00+00:00"),
        caplog.at_level(logging.DEBUG, logger="custom_components.rtl_433"),
    ):
        # Frame times far behind now -> replays: a burst of three readings.
        for minute, temp in ((22, 21.0), (23, 21.2), (24, 21.4)):
            _feed(
                coordinator,
                {
                    "model": "Acurite-606TX",
                    "id": 42,
                    "temperature_C": temp,
                    "button": "A",
                    "time": f"2026-05-25T10:{minute}:00Z",
                },
            )
        await hass.async_block_till_done()

        # Nothing is written while the burst may still be arriving ...
        assert coordinator.devices[device_key].fields["temperature_C"] == 21.4
        assert hass.states.get(temp_eid).state == "unavailable"
        # ... then the newest value is written once.
        async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=2))
        await hass.async_block_till_done()
        assert hass.states.get(temp_eid).state == "21.4"
        # The event entity never fired (still unknown, no event_type).
        button_state = hass.states.get(button_eid)
        assert button_state.state == "unknown"
        assert button_state.attributes["event_type"] is None
        # Liveness was NOT refreshed by the replay: last_seen unchanged from the
        # setup baseline (the replay must not stamp it to the frame/now time).
        assert coordinator.last_seen[device_key] == baseline_seen
        # The ignored event-field transmission was logged at DEBUG.
        assert any(
            "ignored an old/duplicate" in r.message and r.levelno == logging.DEBUG
            for r in caplog.records
        )

        # A subsequent live frame (time ≈ frozen now) publishes the measurement.
        _feed(
            coordinator,
            {
                "model": "Acurite-606TX",
                "id": 42,
                "temperature_C": 22.0,
                "button": "A",
                "time": "2026-05-25T10:30:00Z",
            },
        )
        await hass.async_block_till_done()
        assert hass.states.get(temp_eid).state == "22.0"


@pytest.mark.parametrize(
    ("replay_temp", "replay_time", "expected"),
    [
        # Older than the restored reading: already-recorded history, ignored.
        # The restored number is held, not published.
        (19.0, "2026-05-25T09:50:00Z", "unavailable"),
        # Newer: sent while Home Assistant was down, so it is the current value.
        (23.5, "2026-05-25T10:20:00Z", "23.5"),
    ],
    ids=["older-replay-ignored", "newer-replay-adopted"],
)
async def test_restart_replay_compared_with_restored_value_time(
    hass, receiver_entry_builder, replay_temp, replay_time, expected
):
    """After a restart a replay wins only when newer than the restored value.

    The restore data carries the server timestamp of the restored reading, and
    the backlog arrives before the entity exists (``async_start`` runs before the
    platforms are set up), so the decision is made from the coordinator's cached
    frame while the entity is added.
    """
    device_key = "Acurite-606TX-42"
    receiver = receiver_entry_builder(
        availability_timeout=600,
        devices={
            device_key: {
                CONF_MODEL: "Acurite-606TX",
                DEVICE_FIELDS: ["temperature_C"],
            }
        },
    )
    receiver.add_to_hass(hass)
    temp_eid = "sensor.acurite_606tx_42_temperature"
    er.async_get(hass).async_get_or_create(
        "sensor",
        DOMAIN,
        f"{receiver.entry_id}:{device_key}:T",
        config_entry=receiver,
        suggested_object_id="acurite_606tx_42_temperature",
    )
    mock_restore_cache_with_extra_data(
        hass,
        [
            (
                State(temp_eid, "20.5"),
                {
                    "native_value": 20.5,
                    "native_unit_of_measurement": "°C",
                    "event_time": "2026-05-25T10:00:00+00:00",
                },
            )
        ],
    )

    replay = {
        "model": "Acurite-606TX",
        "id": 42,
        "temperature_C": replay_temp,
        "time": replay_time,
    }
    with freeze_time("2026-05-25T10:30:00+00:00"):
        original_start = Rtl433Coordinator.async_start

        async def start_then_replay(self):
            await original_start(self)
            _feed(self, dict(replay))

        with patch.object(Rtl433Coordinator, "async_start", start_then_replay):
            assert await hass.config_entries.async_setup(receiver.entry_id)
            await hass.async_block_till_done()

        assert hass.states.get(temp_eid).state == expected
        if expected == "unavailable":
            entity = hass.data["entity_components"]["sensor"].get_entity(temp_eid)
            assert entity.native_value == 20.5


# --------------------------------------------------------------------------- #
# Component B — per-device calibration: reload gating + sensor wiring.         #
# --------------------------------------------------------------------------- #
async def test_calibration_change_reloads_receiver_unrelated_upsert_does_not(
    hass, receiver_entry_builder
):
    """A calibration change reloads the receiver; an unrelated upsert does not.

    Writing a calibration into the devices map flips the coordinator's snapshot,
    so ``_async_update_listener`` reloads the receiver. A routine devices-map upsert
    (a new field) leaves the calibration sub-record untouched, so the snapshot is
    unchanged and no reload fires.
    """
    from custom_components.rtl_433.entity import async_upsert_device

    device_key = "ERT-SCM-9001"
    receiver = await _setup_receiver(
        hass,
        receiver_entry_builder,
        devices={
            device_key: {CONF_MODEL: "ERT-SCM", DEVICE_FIELDS: ["consumption_data"]}
        },
    )

    calibration = {
        CALIBRATION_COMMODITY: COMMODITY_WATER,
        CALIBRATION_UNIT: "L",
        CALIBRATION_SCALE: 0.1,
    }

    with patch.object(
        hass.config_entries, "async_reload", wraps=hass.config_entries.async_reload
    ) as reload_spy:
        # Unrelated devices-map upsert (a newly observed field) must NOT reload.
        await async_upsert_device(
            hass, receiver, device_key, model="ERT-SCM", fields=["battery_ok"]
        )
        await hass.async_block_till_done()
        assert reload_spy.call_count == 0

        # Writing a calibration into the record DOES reload (snapshot differs).
        devices = {k: dict(v) for k, v in receiver.data[CONF_DEVICES].items()}
        devices[device_key][DEVICE_CALIBRATION] = calibration
        hass.config_entries.async_update_entry(
            receiver, data={**receiver.data, CONF_DEVICES: devices}
        )
        await hass.async_block_till_done()
        assert reload_spy.call_count == 1
        reload_spy.assert_called_with(receiver.entry_id)


async def test_calibrated_consumption_sensor_is_energy_eligible(
    hass, receiver_entry_builder
):
    """A water calibration rebuilds the consumption sensor as Energy-eligible.

    Seeding a ``{water, L, 0.1}`` calibration on a ``consumption_data`` device and
    setting the receiver up makes the consumption ``Rtl433Sensor`` report
    ``device_class == water``, the chosen native unit, ``state_class ==
    total_increasing``, and a value of ``raw * 0.1``.
    """
    device_key = "ERT-SCM-9001"
    receiver = await _setup_receiver(
        hass,
        receiver_entry_builder,
        devices={
            device_key: {
                CONF_MODEL: "ERT-SCM",
                DEVICE_FIELDS: ["consumption_data"],
                DEVICE_CALIBRATION: {
                    CALIBRATION_COMMODITY: COMMODITY_WATER,
                    CALIBRATION_UNIT: "L",
                    CALIBRATION_SCALE: 0.1,
                },
            }
        },
    )

    ent_reg = er.async_get(hass)
    prefix = f"{receiver.entry_id}:{device_key}"
    consumption = ent_reg.async_get_entity_id("sensor", DOMAIN, f"{prefix}:consumption")
    assert consumption is not None

    # Feed a raw counter; the calibration scale (0.1) is applied to the value.
    _feed(
        _coordinator(hass, receiver),
        {"model": "ERT-SCM", "id": 9001, "consumption_data": 1000},
    )
    await hass.async_block_till_done()

    state = hass.states.get(consumption)
    assert state.attributes["device_class"] == COMMODITY_WATER
    assert state.attributes["unit_of_measurement"] == "L"
    assert state.attributes["state_class"] == "total_increasing"
    # 1000 (raw) * 0.1 (scale) == 100.0.
    assert float(state.state) == 100.0


# --------------------------------------------------------------------------- #
# No persistent notification: a device exists only because the user added it.  #
# --------------------------------------------------------------------------- #
# The integration used to raise one persistent notification per newly heard
# device, which in a noisy location meant dozens of un-actionable alerts a day
# (issue #128). Adoption replaced it: a device now reaches Home Assistant only
# because the user asked for it, so there is nothing left to alert them to.
# ``async_create`` is patched on the ``persistent_notification`` component
# itself, so these tests fail if *any* code path in the integration revives it.
_NOTIFY_TARGET = "homeassistant.components.persistent_notification.async_create"


async def test_newly_heard_device_raises_no_notification(
    hass, receiver_entry_builder, events
):
    """A device heard for the first time raises no notification at all.

    Neither the first sighting nor the adoption that follows may notify: the
    pending list is the only surface a new device appears on, and the user is
    already looking at it when they adopt.
    """
    power_event = _live(events("power_sensor.json")[0])
    device_key = "EnergyMeter-2000-1234"

    receiver = await _setup_receiver(hass, receiver_entry_builder)
    coordinator = _coordinator(hass, receiver)

    with patch(_NOTIFY_TARGET) as notify:
        _feed(coordinator, power_event)
        await hass.async_block_till_done()
        assert device_key in coordinator.pending
        notify.assert_not_called()

        coordinator.adopt_device(device_key)
        await hass.async_block_till_done()
        assert device_key in receiver.data.get(CONF_DEVICES, {})
        notify.assert_not_called()


async def test_known_device_wired_up_on_restart_without_notification(
    hass, receiver_entry_builder
):
    """An already-adopted device is rebuilt on its first frame, silently.

    Seed the receiver with the device already present in ``entry.data[CONF_DEVICES]``
    (the restart-safe "ever-adopted" record) and set the receiver up:
    ``coordinator.devices`` starts empty while ``coordinator.adopted`` is seeded
    from the map, so the device's frame takes the adopted path and wires its
    entities back up -- without notifying. The reload variant re-confirms it.
    """
    device_key = "EnergyMeter-2000-1234"
    frame = {"model": "EnergyMeter-2000", "id": 1234, "power_W": 1450.5}

    receiver = await _setup_receiver(
        hass,
        receiver_entry_builder,
        devices={
            device_key: {
                CONF_MODEL: "EnergyMeter-2000",
                DEVICE_FIELDS: ["power_W"],
            }
        },
    )
    coordinator = _coordinator(hass, receiver)
    # The in-memory runtime state starts empty; adoption is what carries over.
    assert device_key not in coordinator.devices
    assert device_key in coordinator.adopted

    with patch(_NOTIFY_TARGET) as notify:
        _feed(coordinator, frame)
        await hass.async_block_till_done()
        assert device_key in coordinator.devices
        assert device_key not in coordinator.pending
        notify.assert_not_called()

    # Reload variant: the reload rebuilds the coordinator with an empty
    # ``devices`` again, and the known device must still take the adopted path
    # and still raise nothing.
    with patch(_NOTIFY_TARGET) as notify:
        assert await hass.config_entries.async_reload(receiver.entry_id)
        await hass.async_block_till_done()
        coordinator = _coordinator(hass, receiver)
        assert device_key not in coordinator.devices

        _feed(coordinator, frame)
        await hass.async_block_till_done()
        assert device_key in coordinator.devices
        notify.assert_not_called()


async def test_reconnect_replay_frame_creates_nothing_for_unadopted_device(
    hass, receiver_entry_builder
):
    """A reconnect-replay frame never makes an unadopted device a candidate.

    On every new websocket connection the rtl_433 server replays its recent
    event buffer. Those frames are re-broadcasts of already-transmitted events,
    never a device's first live transmission, so letting one create a pending
    candidate would repopulate the list with stale entries on every reconnect --
    exactly the noise the pending list exists to remove.
    """
    device_key = "EnergyMeter-2000-1234"
    # An old timestamp -> the replay classifier marks this a stale-gap replay.
    replay_frame = {
        "time": "2020-01-01T00:00:00Z",
        "model": "EnergyMeter-2000",
        "id": 1234,
        "power_W": 1450.5,
    }

    receiver = await _setup_receiver(hass, receiver_entry_builder)
    coordinator = _coordinator(hass, receiver)
    assert device_key not in coordinator.devices
    assert device_key not in receiver.data.get(CONF_DEVICES, {})

    with patch(_NOTIFY_TARGET) as notify:
        _feed(coordinator, replay_frame)
        await hass.async_block_till_done()
        notify.assert_not_called()

    assert device_key not in coordinator.pending
    assert device_key not in coordinator.devices
    ent_reg = er.async_get(hass)
    prefix = f"{receiver.entry_id}:{device_key}"
    assert ent_reg.async_get_entity_id("sensor", DOMAIN, f"{prefix}:watts") is None


async def test_replay_frame_still_wires_up_an_adopted_device(
    hass, receiver_entry_builder
):
    """An adopted device seen only via a replay still gets its entities.

    The replay is how an adopted device's entities seed after a reconnect, so the
    adopted path must accept it rather than diverting it to the pending list.
    """
    device_key = "EnergyMeter-2000-1234"
    replay_frame = {
        "time": "2020-01-01T00:00:00Z",
        "model": "EnergyMeter-2000",
        "id": 1234,
        "power_W": 1450.5,
    }

    receiver = await _setup_receiver(
        hass,
        receiver_entry_builder,
        devices={
            device_key: {
                CONF_MODEL: "EnergyMeter-2000",
                DEVICE_FIELDS: ["power_W"],
            }
        },
    )
    coordinator = _coordinator(hass, receiver)

    _feed(coordinator, replay_frame)
    await hass.async_block_till_done()

    assert device_key in coordinator.devices
    assert device_key not in coordinator.pending
    ent_reg = er.async_get(hass)
    prefix = f"{receiver.entry_id}:{device_key}"
    assert ent_reg.async_get_entity_id("sensor", DOMAIN, f"{prefix}:watts") is not None


async def test_delete_then_re_transmit_returns_device_to_pending(
    hass, receiver_entry_builder, events
):
    """A deleted device that re-transmits becomes a pending candidate again.

    Deletion that silently undoes itself is the complaint behind issue #131: the
    device used to re-register on its very next frame. Now
    ``async_remove_config_entry_device`` un-adopts it, so it drops back to
    pending and returns only if the user adds it a second time.
    """
    from custom_components.rtl_433 import async_remove_config_entry_device

    power_event = _live(events("power_sensor.json")[0])
    device_key = "EnergyMeter-2000-1234"

    receiver = await _setup_receiver(hass, receiver_entry_builder)
    coordinator = _coordinator(hass, receiver)
    dev_reg = dr.async_get(hass)
    prefix = f"{receiver.entry_id}:{device_key}"

    _feed(coordinator, power_event)
    coordinator.adopt_device(device_key)
    await hass.async_block_till_done()

    # Remove the nested device: drops it from the map + un-adopts it.
    device_entry = dev_reg.async_get_device_by_identifier(
        (DOMAIN, prefix), receiver.entry_id
    )
    assert device_entry is not None
    assert await async_remove_config_entry_device(hass, receiver, device_entry) is True
    dev_reg.async_remove_device(device_entry.id)
    await hass.async_block_till_done()
    assert device_key not in receiver.data.get(CONF_DEVICES, {})
    assert device_key not in coordinator.adopted

    # Re-transmitting makes it pending again -- not a device.
    _feed(coordinator, power_event)
    await hass.async_block_till_done()
    assert device_key in coordinator.pending
    assert device_key not in receiver.data.get(CONF_DEVICES, {})
    assert (
        dev_reg.async_get_device_by_identifier((DOMAIN, prefix), receiver.entry_id)
        is None
    )


# --------------------------------------------------------------------------- #
# Adoption produces the same device the pre-change auto-add path produced.     #
# --------------------------------------------------------------------------- #
async def test_adopted_device_matches_a_seeded_device(
    hass, receiver_entry_builder, events
):
    """Adopting a pending device yields exactly the device a seeded map yields.

    The highest-value guard in this area. Adoption runs from the options flow,
    outside the event callback that used to be the only way a device was ever
    created, so it would be easy for it to seed a subtly different device — a
    missing field, no ``via_device`` link, a different model string — and for
    nobody to notice until a user's automations broke after upgrading.

    Two receivers are set up in the same Home Assistant: one hears the device and has
    it adopted, the other is pre-seeded with it in ``entry.data[CONF_DEVICES]``
    (the restart path, which is behaviourally what auto-add used to leave
    behind). The device-registry entries and the entity sets they produce must
    match. Entity *ids* are deliberately not compared: the second receiver's collide
    with the first's and get a suffix, which says nothing about the contract.
    """
    power_event = _live(events("power_sensor.json")[0])
    device_key = "EnergyMeter-2000-1234"
    fields = ["power_W", "energy_kWh", "voltage_V", "current_A"]

    # Receiver 1: heard, then explicitly adopted.
    adopted_receiver = await _setup_receiver(hass, receiver_entry_builder)
    coordinator = _coordinator(hass, adopted_receiver)
    _feed(coordinator, power_event)
    assert coordinator.adopt_device(device_key) is not None
    await hass.async_block_till_done()

    # Receiver 2: already in the devices map at setup, then fed the same frame.
    seeded_receiver = await _setup_receiver(
        hass,
        receiver_entry_builder,
        host="rtl433-seeded.local",
        devices={device_key: {CONF_MODEL: "EnergyMeter-2000", DEVICE_FIELDS: fields}},
    )
    _feed(_coordinator(hass, seeded_receiver), power_event)
    await hass.async_block_till_done()

    # Adoption recorded the same observed field set the seeded receiver was given.
    recorded = adopted_receiver.data[CONF_DEVICES][device_key][DEVICE_FIELDS]
    assert sorted(recorded) == sorted(fields)

    ent_reg = er.async_get(hass)
    dev_reg = dr.async_get(hass)

    def _entities(receiver):
        """Map each of the device's entities to its comparable identity."""
        prefix = f"{receiver.entry_id}:{device_key}:"
        result = {}
        for entry in er.async_entries_for_config_entry(ent_reg, receiver.entry_id):
            if not entry.unique_id.startswith(prefix):
                continue
            state = hass.states.get(entry.entity_id)
            attrs = {} if state is None else state.attributes
            # A Last seen id also names the receiver, which differs between the two.
            tail = entry.unique_id.removeprefix(prefix)
            tail = tail.removeprefix(f"{receiver_id(receiver)}:")
            result[(entry.domain, tail)] = (
                entry.disabled_by is not None,
                attrs.get("device_class"),
                attrs.get("unit_of_measurement"),
                attrs.get("state_class"),
                # A timestamp entity holds a wall-clock reading that
                # legitimately differs between the two receivers; only its metadata
                # is comparable.
                None
                if state is None or attrs.get("device_class") == "timestamp"
                else state.state,
            )
        return result

    adopted_entities = _entities(adopted_receiver)
    assert adopted_entities  # a comparison of two empty sets proves nothing
    assert adopted_entities == _entities(seeded_receiver)

    def _device(receiver):
        return dev_reg.async_get_device_by_identifier(
            (DOMAIN, f"{receiver.entry_id}:{device_key}"), receiver.entry_id
        )

    adopted_device, seeded_device = _device(adopted_receiver), _device(seeded_receiver)
    assert adopted_device is not None
    assert seeded_device is not None
    assert (adopted_device.name, adopted_device.model, adopted_device.manufacturer) == (
        seeded_device.name,
        seeded_device.model,
        seeded_device.manufacturer,
    )
    # Each nests under its own receiver, so an adopted device is not left orphaned.
    for receiver, device in (
        (adopted_receiver, adopted_device),
        (seeded_receiver, seeded_device),
    ):
        receiver_device = dev_reg.async_get_device_by_identifier(
            (DOMAIN, receiver.entry_id), receiver.entry_id
        )
        assert device.via_device_id == receiver_device.id


# --------------------------------------------------------------------------- #
# The pending list is in-memory: a reload wipes it, the ignore list survives.  #
# --------------------------------------------------------------------------- #
async def test_pending_list_is_empty_after_a_reload(
    hass, receiver_entry_builder, events
):
    """Reloading the receiver clears every unapproved candidate.

    Pending state is deliberately held only in coordinator memory: a device the
    user never approved must not outlive the session that heard it, which is what
    keeps the list free of yesterday's bad decodes without any eviction policy or
    TTL. This test is the guard against someone later "improving" that by
    persisting it — the list is rebuilt from live traffic, and nothing that was
    merely heard is carried across.
    """
    receiver = await _setup_receiver(hass, receiver_entry_builder)
    coordinator = _coordinator(hass, receiver)

    _feed(coordinator, _live(events("power_sensor.json")[0]))
    _feed(coordinator, _live(events("acurite_temp_humidity.json")[0]))
    await hass.async_block_till_done()
    keys = {"EnergyMeter-2000-1234", "Acurite-606TX-42"}
    assert set(coordinator.pending) == keys

    assert await hass.config_entries.async_reload(receiver.entry_id)
    await hass.async_block_till_done()

    reloaded = _coordinator(hass, receiver)
    assert reloaded is not coordinator
    assert reloaded.pending == {}
    # Nothing was quietly promoted on the way out, either.
    assert receiver.data.get(CONF_DEVICES, {}) == {}
    dev_reg = dr.async_get(hass)
    for key in keys:
        prefix = f"{receiver.entry_id}:{key}"
        assert (
            dev_reg.async_get_device_by_identifier((DOMAIN, prefix), receiver.entry_id)
            is None
        )


async def test_ignored_key_from_entry_data_never_becomes_pending(
    hass, receiver_entry_builder, events
):
    """A key stored in ``entry.data[CONF_IGNORED_DEVICES]`` is dropped at setup.

    Unlike the pending list, the ignore list *is* persistent — that is the whole
    point of ignoring a neighbour's sensor rather than deleting its device. This
    covers the wiring that carries the stored list into the coordinator on setup
    (``ignored_keys``), which is what makes an ignore survive the restart it was
    made to survive.
    """
    device_key = "EnergyMeter-2000-1234"
    receiver = await _setup_receiver(
        hass, receiver_entry_builder, ignored_devices=[device_key]
    )
    coordinator = _coordinator(hass, receiver)
    assert coordinator.ignored == {device_key}

    _feed(coordinator, _live(events("power_sensor.json")[0]))
    await hass.async_block_till_done()

    assert coordinator.pending == {}
    assert device_key not in coordinator.devices
    assert device_key not in receiver.data.get(CONF_DEVICES, {})
    dev_reg = dr.async_get(hass)
    prefix = f"{receiver.entry_id}:{device_key}"
    assert (
        dev_reg.async_get_device_by_identifier((DOMAIN, prefix), receiver.entry_id)
        is None
    )


# --------------------------------------------------------------------------- #
# Per-receiver user-mapping overrides: each receiver caches its own merged registry.     #
# --------------------------------------------------------------------------- #
async def test_per_receiver_user_mappings_isolated_in_entry_library(
    hass, receiver_entry_builder
):
    """Two receivers with different ``CONF_USER_MAPPINGS`` cache distinct registries.

    Each receiver is set up through the real lifecycle, so ``async_setup_entry`` merges
    that receiver's own ``entry.data[CONF_USER_MAPPINGS]`` over the shipped library and
    caches the result under ``hass.data[DOMAIN][DATA_ENTRY_LIBRARY][entry_id]``.
    Receiver A overrides ``temperature_C`` to Kelvin; receiver B leaves it shipped and adds a
    private field. The two cached registries must resolve independently — an
    override on receiver A does not affect receiver B's lookups, and vice versa.
    """
    from pyrtl_433.library import lookup

    from custom_components.rtl_433.const import CONF_USER_MAPPINGS, DATA_ENTRY_LIBRARY

    async def _receiver_with_mappings(host, port, mappings):
        entry = receiver_entry_builder(host=host, port=port)
        # Seed CONF_USER_MAPPINGS into the entry data *before* setup so the merge
        # happens during async_setup_entry (no post-setup update -> no reload).
        entry = MockConfigEntry(
            domain=DOMAIN,
            title=entry.title,
            data={**entry.data, CONF_USER_MAPPINGS: mappings},
            version=3,
            minor_version=1,
            subentries_data=[receiver_subentry(entry).as_dict()],
        )
        entry.add_to_hass(hass)
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        return entry

    receiver_a = await _receiver_with_mappings(
        "a.local",
        8433,
        {
            "temperature_C": {
                "platform": "sensor",
                "name": "A Kelvin",
                "object_suffix": "K",
                "unit_of_measurement": "K",
            }
        },
    )
    receiver_b = await _receiver_with_mappings(
        "b.local",
        9000,
        {
            "receiver_b_only_field": {
                "platform": "sensor",
                "name": "B Only",
                "object_suffix": "BO",
            }
        },
    )

    library = hass.data[DOMAIN][DATA_ENTRY_LIBRARY]
    registry_a = library[receiver_a.entry_id][0]
    registry_b = library[receiver_b.entry_id][0]
    assert registry_a is not registry_b

    # Receiver A's Kelvin override is visible only on receiver A.
    assert lookup("temperature_C", registry=registry_a).unit_of_measurement == "K"
    assert lookup("temperature_C", registry=registry_b).unit_of_measurement == "°C"

    # Receiver B's private field is visible only on receiver B.
    assert lookup("receiver_b_only_field", registry=registry_a) is None
    assert lookup("receiver_b_only_field", registry=registry_b) is not None


# --------------------------------------------------------------------------- #
# minor_version 1 -> 2 mappings seed migration (file import).                  #
# --------------------------------------------------------------------------- #
def _patch_config_path(hass, monkeypatch, mappings_path):
    """Point ``hass.config.path(rtl_433_mappings.yaml)`` at a test-owned file.

    The shared ``testing_config`` dir is reused across tests, so the migration
    must not read/write the real config dir. This redirects only the mappings
    filename to ``mappings_path`` (a ``pathlib.Path``), delegating any other path
    to the real implementation.
    """
    real_path = hass.config.path

    def _fake_path(*parts):
        if parts == ("rtl_433_mappings.yaml",):
            return str(mappings_path)
        return real_path(*parts)

    monkeypatch.setattr(hass.config, "path", _fake_path)


async def test_migration_seeds_user_mappings_from_legacy_file(
    hass, tmp_path, monkeypatch
):
    """The minor-version migration imports the legacy mappings file into entries.

    A temp ``rtl_433_mappings.yaml`` (redirected via ``hass.config.path``) holds a
    binary override whose payload uses bare ``on``/``off`` (YAML booleans). Two
    v2/minor-1 receivers are migrated: each gets its own normalized copy in
    ``entry.data[CONF_USER_MAPPINGS]`` (payload keys canonicalised to strings), the
    minor_version bumps to 2, the file is left on disk, and a second migrate call
    is a no-op.
    """
    import os

    from custom_components.rtl_433 import async_migrate_entry
    from custom_components.rtl_433.const import CONF_USER_MAPPINGS

    legacy = (
        "battery_low:\n"
        "  platform: binary_sensor\n"
        "  device_class: battery\n"
        "  name: Battery Low\n"
        "  object_suffix: BL\n"
        "  payload:\n"
        "    on: '0'\n"
        "    off: '1'\n"
    )
    mappings_path = tmp_path / "rtl_433_mappings.yaml"
    mappings_path.write_text(legacy, encoding="utf-8")
    _patch_config_path(hass, monkeypatch, mappings_path)

    def _make_receiver(host, port):
        entry = MockConfigEntry(
            domain=DOMAIN,
            title=f"rtl_433 ({host})",
            data={CONF_HOST: host, CONF_PORT: port, CONF_PATH: "/ws"},
            unique_id=f"hub:{host}:{port}",
            version=2,
            minor_version=1,
        )
        entry.add_to_hass(hass)
        return entry

    receiver_a = _make_receiver("a.local", 8433)
    receiver_b = _make_receiver("b.local", 9000)

    for receiver in (receiver_a, receiver_b):
        assert await async_migrate_entry(hass, receiver) is True
        assert (receiver.version, receiver.minor_version) == (3, 1)
        overrides = receiver.data[CONF_USER_MAPPINGS]
        # Each receiver got its own normalized copy: payload bare on/off -> string keys.
        assert overrides["battery_low"]["payload"] == {"on": "0", "off": "1"}

    # The legacy file is left on disk (never deleted by the migration).
    assert os.path.exists(mappings_path)

    # A second migrate call is a no-op: already at minor 8, mappings unchanged.
    snapshot = dict(receiver_a.data[CONF_USER_MAPPINGS])
    assert await async_migrate_entry(hass, receiver_a) is True
    assert (receiver_a.version, receiver_a.minor_version) == (3, 1)
    assert receiver_a.data[CONF_USER_MAPPINGS] == snapshot


async def test_migration_seeds_empty_mappings_when_file_missing(
    hass, tmp_path, monkeypatch
):
    """With no legacy file present, the migration seeds an empty mappings dict."""
    from custom_components.rtl_433 import async_migrate_entry
    from custom_components.rtl_433.const import CONF_USER_MAPPINGS

    # Point at a non-existent path in the tmp dir (no file written).
    _patch_config_path(hass, monkeypatch, tmp_path / "rtl_433_mappings.yaml")

    entry = MockConfigEntry(
        domain=DOMAIN,
        title="rtl_433 (c.local)",
        data={CONF_HOST: "c.local", CONF_PORT: 8433, CONF_PATH: "/ws"},
        unique_id="hub:c.local:8433",
        version=2,
        minor_version=1,
    )
    entry.add_to_hass(hass)

    assert await async_migrate_entry(hass, entry) is True
    assert (entry.version, entry.minor_version) == (3, 1)
    assert entry.data[CONF_USER_MAPPINGS] == {}


# --------------------------------------------------------------------------- #
# minor_version 2 -> 3 disables already-created "Last seen" sensors.           #
# --------------------------------------------------------------------------- #
async def test_migration_disables_existing_last_seen_sensors(
    hass, tmp_path, monkeypatch
):
    """The minor 2 -> 3 migration disables already-created Last-seen sensors.

    A pre-existing, user-enabled Last-seen sensor is disabled by the integration;
    a non-Last-seen sensor is untouched; a Last-seen sensor the user had already
    disabled (e.g. manually) keeps its existing disabler. The minor_version bumps
    to the current value and a second migrate call is a no-op.
    """
    from custom_components.rtl_433 import async_migrate_entry
    from custom_components.rtl_433.const import CONF_USER_MAPPINGS

    # The seed step also runs; point it at a missing file so it no-ops to {}.
    _patch_config_path(hass, monkeypatch, tmp_path / "rtl_433_mappings.yaml")

    entry = MockConfigEntry(
        domain=DOMAIN,
        title="rtl_433 (d.local)",
        data={
            CONF_HOST: "d.local",
            CONF_PORT: 8433,
            CONF_PATH: "/ws",
            CONF_USER_MAPPINGS: {},
        },
        unique_id="hub:d.local:8433",
        version=2,
        minor_version=2,
    )
    entry.add_to_hass(hass)

    ent_reg = er.async_get(hass)

    def _register(object_suffix, *, disabled_by=None):
        """Register one entity owned by the receiver entry; return its entity_id."""
        return ent_reg.async_get_or_create(
            "sensor",
            DOMAIN,
            f"{entry.entry_id}:Acurite-606TX-42:{object_suffix}",
            config_entry=entry,
            disabled_by=disabled_by,
        ).entity_id

    enabled_last_seen = _register("last_seen")
    other_sensor = _register("temperature")
    # A user-disabled Last-seen on a second device (distinct unique_id).
    already_disabled = ent_reg.async_get_or_create(
        "sensor",
        DOMAIN,
        f"{entry.entry_id}:Acurite-606TX-99:last_seen",
        config_entry=entry,
        disabled_by=er.RegistryEntryDisabler.USER,
    ).entity_id

    assert await async_migrate_entry(hass, entry) is True
    assert (entry.version, entry.minor_version) == (3, 1)

    # The enabled Last-seen sensor is now disabled by the integration.
    assert (
        ent_reg.async_get(enabled_last_seen).disabled_by
        is er.RegistryEntryDisabler.INTEGRATION
    )
    # The non-Last-seen sensor is untouched.
    assert ent_reg.async_get(other_sensor).disabled_by is None
    # The already user-disabled Last-seen keeps its existing disabler.
    assert (
        ent_reg.async_get(already_disabled).disabled_by is er.RegistryEntryDisabler.USER
    )

    # A second migrate call is a no-op: already at minor 8.
    assert await async_migrate_entry(hass, entry) is True
    assert (entry.version, entry.minor_version) == (3, 1)


# --------------------------------------------------------------------------- #
# minor_version 3 -> 4 drops a legacy default receiver availability timeout.        #
# --------------------------------------------------------------------------- #
def _timeout_receiver(options, *, minor_version=3):
    """Build a v2 receiver entry (minor 3 by default) carrying the given options."""
    return MockConfigEntry(
        domain=DOMAIN,
        title="rtl_433 (rtl433.local)",
        version=2,
        minor_version=minor_version,
        unique_id="hub:rtl433.local:8433",
        data={
            CONF_ENTRY_TYPE: ENTRY_TYPE_RECEIVER,
            CONF_HOST: "rtl433.local",
            CONF_PORT: 8433,
            CONF_PATH: "/ws",
        },
        options=options,
    )


async def test_migration_drops_legacy_default_timeout(hass):
    """A receiver pinned to the legacy 600s default has that option dropped.

    Plan 7 made the timeout device-class-aware; an explicit receiver option still
    equal to the old global default (600s) would mask the per-class defaults, so
    the minor 3 -> 4 migration drops exactly that value and lets resolution fall
    through to the device-class default.
    """
    from custom_components.rtl_433 import async_migrate_entry

    entry = _timeout_receiver(
        {CONF_AVAILABILITY_TIMEOUT: LEGACY_DEFAULT_AVAILABILITY_TIMEOUT}
    )
    entry.add_to_hass(hass)

    assert await async_migrate_entry(hass, entry) is True
    assert (entry.version, entry.minor_version) == (3, 1)
    assert CONF_AVAILABILITY_TIMEOUT not in entry.options

    # A second migrate call is a no-op: already at minor 8.
    assert await async_migrate_entry(hass, entry) is True
    assert (entry.version, entry.minor_version) == (3, 1)
    assert CONF_AVAILABILITY_TIMEOUT not in entry.options


async def test_migration_minor6_drops_resaved_default_timeout(hass):
    """An entry re-polluted at minor 6 has the re-saved default dropped at minor 7.

    The options flow used to write the plain default (600s) back into options on
    every save, re-masking the device-class defaults that minor 4 had cleared (so
    event-driven doorbells/motion/contacts wrongly expired again). The minor 6 -> 7
    migration drops exactly that sentinel so those devices return to never-expire.
    """
    from custom_components.rtl_433 import async_migrate_entry

    entry = _timeout_receiver(
        {CONF_AVAILABILITY_TIMEOUT: LEGACY_DEFAULT_AVAILABILITY_TIMEOUT},
        minor_version=6,
    )
    entry.add_to_hass(hass)

    assert await async_migrate_entry(hass, entry) is True
    assert (entry.version, entry.minor_version) == (3, 1)
    assert CONF_AVAILABILITY_TIMEOUT not in entry.options


@pytest.mark.parametrize(
    "configured", [1234, AVAILABILITY_TIMEOUT_NEVER], ids=["custom", "never"]
)
async def test_migration_keeps_deliberate_timeout(hass, configured):
    """A deliberately-set receiver timeout (not the legacy default) is preserved.

    Includes the never-expire sentinel (0): a real, intentional choice that must
    survive the migration untouched.
    """
    from custom_components.rtl_433 import async_migrate_entry

    entry = _timeout_receiver({CONF_AVAILABILITY_TIMEOUT: configured})
    entry.add_to_hass(hass)

    assert await async_migrate_entry(hass, entry) is True
    assert (entry.version, entry.minor_version) == (3, 1)
    assert entry.options[CONF_AVAILABILITY_TIMEOUT] == configured


async def test_migration_timeout_no_option_just_bumps_version(hass):
    """A receiver with no stored timeout migrates cleanly (only the version bumps)."""
    from custom_components.rtl_433 import async_migrate_entry

    entry = _timeout_receiver({})
    entry.add_to_hass(hass)

    assert await async_migrate_entry(hass, entry) is True
    assert (entry.version, entry.minor_version) == (3, 1)
    assert CONF_AVAILABILITY_TIMEOUT not in entry.options


async def test_migration_timeout_minor2_through_to_current(hass):
    """An entry at minor 2 walks each minor bump in one call, ending at current."""
    from custom_components.rtl_433 import async_migrate_entry

    entry = _timeout_receiver(
        {CONF_AVAILABILITY_TIMEOUT: LEGACY_DEFAULT_AVAILABILITY_TIMEOUT},
        minor_version=2,
    )
    entry.add_to_hass(hass)

    assert await async_migrate_entry(hass, entry) is True
    assert (entry.version, entry.minor_version) == (3, 1)
    assert CONF_AVAILABILITY_TIMEOUT not in entry.options

    assert await async_migrate_entry(hass, entry) is True
    assert (entry.version, entry.minor_version) == (3, 1)


# --------------------------------------------------------------------------- #
# minor_version 4 -> 5 rewrites persisted doorbell event_types to mapped types.#
# --------------------------------------------------------------------------- #
async def test_migration_rewrites_persisted_doorbell_event_types(hass):
    """The minor 4 -> 5 migration maps raw doorbell ``event_types`` and is idempotent.

    A v2/minor-4 receiver persisting the doorbell ``secret_knock`` ``event_types`` as
    the raw ``["0", "1"]`` is rewritten to the standardized
    ``["ring", "secret_knock"]`` and the minor_version bumps to the current value.
    Re-running the migration leaves the value unchanged (idempotent).
    """
    from custom_components.rtl_433 import async_migrate_entry

    device_key = "Honeywell-Doorbell-7"
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="rtl_433 (rtl433.local)",
        version=2,
        minor_version=4,
        unique_id="hub:rtl433.local:8433",
        data={
            CONF_HOST: "rtl433.local",
            CONF_PORT: 8433,
            CONF_PATH: "/ws",
            CONF_DEVICES: {
                device_key: {
                    CONF_MODEL: "Honeywell-Doorbell",
                    DEVICE_FIELDS: ["secret_knock"],
                    DEVICE_EVENT_TYPES: {"secret_knock": ["0", "1"]},
                }
            },
        },
    )
    entry.add_to_hass(hass)

    assert await async_migrate_entry(hass, entry) is True
    assert (entry.version, entry.minor_version) == (3, 1)
    persisted = entry.data[CONF_DEVICES][device_key][DEVICE_EVENT_TYPES]
    assert persisted["secret_knock"] == ["ring", "secret_knock"]

    # Re-running is a no-op: already-mapped values pass through unchanged.
    snapshot = persisted["secret_knock"]
    assert await async_migrate_entry(hass, entry) is True
    assert (entry.version, entry.minor_version) == (3, 1)
    assert (
        entry.data[CONF_DEVICES][device_key][DEVICE_EVENT_TYPES]["secret_knock"]
        == snapshot
    )


# --------------------------------------------------------------------------- #
# minor_version 5 -> 6 re-enables Last-seen for event-driven devices.          #
# --------------------------------------------------------------------------- #
async def test_migration_reenables_last_seen_for_event_driven_devices(hass):
    """The minor 5 -> 6 migration re-enables Last-seen for event-driven devices.

    An integration-disabled Last-seen on an event-driven device (motion) is
    re-enabled; a periodic device (temperature) keeps its integration-disabled
    Last-seen; a user-disabled one is left untouched. minor_version bumps to 6
    and a second migrate call is a no-op.
    """
    from custom_components.rtl_433 import async_migrate_entry

    motion_key = "GS-kw9c-5"
    temp_key = "Acurite-606TX-42"
    user_key = "PIR-2-9"
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="rtl_433 (rtl433.local)",
        version=2,
        minor_version=5,
        unique_id="hub:rtl433.local:8433",
        data={
            CONF_HOST: "rtl433.local",
            CONF_PORT: 8433,
            CONF_PATH: "/ws",
            CONF_DEVICES: {
                motion_key: {CONF_MODEL: "GS-kw9c", DEVICE_FIELDS: ["motion"]},
                temp_key: {
                    CONF_MODEL: "Acurite-606TX",
                    DEVICE_FIELDS: ["temperature_C"],
                },
                user_key: {CONF_MODEL: "PIR-2", DEVICE_FIELDS: ["motion"]},
            },
        },
    )
    entry.add_to_hass(hass)

    ent_reg = er.async_get(hass)

    def _register_last_seen(device_key, disabled_by):
        return ent_reg.async_get_or_create(
            "sensor",
            DOMAIN,
            f"{entry.entry_id}:{device_key}:last_seen",
            config_entry=entry,
            disabled_by=disabled_by,
        ).entity_id

    motion_ls = _register_last_seen(motion_key, er.RegistryEntryDisabler.INTEGRATION)
    temp_ls = _register_last_seen(temp_key, er.RegistryEntryDisabler.INTEGRATION)
    user_ls = _register_last_seen(user_key, er.RegistryEntryDisabler.USER)

    assert await async_migrate_entry(hass, entry) is True
    assert (entry.version, entry.minor_version) == (3, 1)

    # Event-driven + integration-disabled -> re-enabled.
    assert ent_reg.async_get(motion_ls).disabled_by is None
    # Periodic -> left integration-disabled.
    assert (
        ent_reg.async_get(temp_ls).disabled_by is er.RegistryEntryDisabler.INTEGRATION
    )
    # User-disabled event-driven -> untouched.
    assert ent_reg.async_get(user_ls).disabled_by is er.RegistryEntryDisabler.USER

    # Idempotent: a second run leaves the re-enabled sensor enabled.
    assert await async_migrate_entry(hass, entry) is True
    assert ent_reg.async_get(motion_ls).disabled_by is None


# --------------------------------------------------------------------------- #
# Repairs wiring: the event-time advisory is connected by entry setup.         #
# --------------------------------------------------------------------------- #
async def test_setup_wires_the_event_time_advisory(hass, receiver_entry_builder):
    """A loaded receiver raises the advisory on its own, with nothing wired by hand.

    The tracker's behaviour is covered in test_diagnostics_repairs; what this
    pins is that ``async_setup_entry`` actually connects it, which is only
    observable end to end.
    """
    from pyrtl_433 import TimePrecision

    from custom_components.rtl_433 import repairs
    from homeassistant.helpers import issue_registry as ir

    receiver = await _setup_receiver(hass, receiver_entry_builder)
    issue_reg = ir.async_get(hass)
    issue_id = repairs._event_time_issue_id(receiver)
    assert issue_reg.async_get_issue(DOMAIN, issue_id) is None

    # The first event frame tells the client the server stamps nothing readable.
    _coordinator(hass, receiver)._client.time_precision = TimePrecision.UNUSABLE
    async_dispatcher_send(hass, signal_receiver_update(receiver.entry_id))
    await hass.async_block_till_done()

    assert issue_reg.async_get_issue(DOMAIN, issue_id) is not None


# --------------------------------------------------------------------------- #
# Restored values after a restart or a reload                                  #
# --------------------------------------------------------------------------- #
_RESTORE_KEY = "Acurite-606TX-42"
_RESTORE_EID = "sensor.acurite_606tx_42_temperature"


def _backlog_before_platforms(messages):
    """Deliver ``messages`` as they usually arrive: before the platforms exist.

    A context manager, so it is undone before the autouse fixture that patches the
    same method; undoing them in the other order would leak that fixture's patch.
    """
    start = Rtl433Coordinator.async_start

    async def _start(self) -> None:
        await start(self)
        for message in messages:
            _feed(self, message)

    return patch.object(Rtl433Coordinator, "async_start", _start)


async def test_event_entity_is_created_when_the_backlog_holds_a_press(
    hass, receiver_entry_builder
):
    """A replayed press cached before setup must not stop the entity loading."""
    sent = (dt_util.utcnow() - timedelta(minutes=2)).isoformat()
    with _backlog_before_platforms(
        [{"model": "Acurite-606TX", "id": 42, "button": "A", "time": sent}]
    ):
        await _setup_receiver(
            hass,
            receiver_entry_builder,
            devices={
                _RESTORE_KEY: {CONF_MODEL: "Acurite-606TX", DEVICE_FIELDS: ["button"]}
            },
        )

    assert hass.states.get("event.acurite_606tx_42_button").state == "unknown"


@pytest.mark.parametrize("before_platforms", [True, False])
@pytest.mark.parametrize(
    ("stored_age", "messages", "shown"),
    [
        # Minutes since the restored value was sent (``None``: saved without a
        # time), then ``(minutes ago, value)`` for each replayed message.
        pytest.param(5, [], "unavailable", id="nothing"),
        pytest.param(5, [(6, 19.0)], "unavailable", id="older"),
        pytest.param(5, [(5, 20.5)], "20.5", id="same-time"),
        pytest.param(5, [(4, 20.5)], "20.5", id="newer-same-value"),
        pytest.param(5, [(4, 21.0)], "21.0", id="newer"),
        pytest.param(5, [(5, 20.5), (4, 21.0)], "21.0", id="crash-snapshot"),
        pytest.param(None, [(5, 20.5)], "20.5", id="no-time-same-value"),
        pytest.param(None, [(5, 21.0)], "21.0", id="no-time"),
        pytest.param(30, [(30, 20.5)], "unavailable", id="past-timeout-same-time"),
        pytest.param(30, [(20, 21.0)], "unavailable", id="past-timeout-newer"),
        pytest.param(5, [(0, 20.5)], "20.5", id="live"),
    ],
)
async def test_restored_sensor_after_a_restart(
    hass,
    receiver_entry_builder,
    before_platforms,
    stored_age,
    messages,
    shown,
):
    """A restored measurement shows only once a recent message confirms it."""
    now = dt_util.utcnow().replace(microsecond=0)
    stored = {"native_value": 20.5, "native_unit_of_measurement": "°C"}
    if stored_age is not None:
        stored["event_time"] = (now - timedelta(minutes=stored_age)).isoformat()
    mock_restore_cache_with_extra_data(hass, [(State(_RESTORE_EID, "20.5"), stored)])
    frames = [
        {
            "model": "Acurite-606TX",
            "id": 42,
            "temperature_C": value,
            "time": (now - timedelta(minutes=age)).isoformat(),
        }
        for age, value in messages
    ]
    with _backlog_before_platforms(frames if before_platforms else []):
        receiver = await _setup_receiver(
            hass,
            receiver_entry_builder,
            devices={
                _RESTORE_KEY: {
                    CONF_MODEL: "Acurite-606TX",
                    DEVICE_FIELDS: ["temperature_C"],
                }
            },
        )
    if not before_platforms:
        assert hass.states.get(_RESTORE_EID).state == "unavailable"
        for frame in frames:
            _feed(_coordinator(hass, receiver), frame)
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=5))
    await hass.async_block_till_done()

    assert hass.states.get(_RESTORE_EID).state == shown


async def test_silent_contact_goes_unavailable_without_a_message_since_startup(
    hass, receiver_entry_builder
):
    """The silence check rewrites entities even with no cached message to resend."""
    eid = "binary_sensor.acurite_606tx_42_opening"
    mock_restore_cache_with_extra_data(hass, [(State(eid, "off"), {"is_on": False})])
    receiver = await _setup_receiver(
        hass,
        receiver_entry_builder,
        devices={
            _RESTORE_KEY: {
                CONF_MODEL: "Acurite-606TX",
                DEVICE_FIELDS: ["closed"],
                DEVICE_TIMEOUT_OVERRIDE: 600,
            }
        },
    )
    assert hass.states.get(eid).state == "off"

    with freeze_time(dt_util.utcnow() + timedelta(seconds=601)):
        await _coordinator(hass, receiver)._async_watchdog(dt_util.utcnow())
        await hass.async_block_till_done()

    assert hass.states.get(eid).state == "unavailable"


async def _reload_after_live_reading(hass, receiver_entry_builder, *, minutes_later):
    """Hear 20.5 live, then reload the receiver ``minutes_later``."""
    receiver = await _setup_receiver(
        hass,
        receiver_entry_builder,
        devices={
            _RESTORE_KEY: {
                CONF_MODEL: "Acurite-606TX",
                DEVICE_FIELDS: ["temperature_C"],
            }
        },
    )
    _feed(
        _coordinator(hass, receiver),
        {"model": "Acurite-606TX", "id": 42, "temperature_C": 20.5},
    )
    await hass.async_block_till_done()
    assert hass.states.get(_RESTORE_EID).state == "20.5"
    heard_at = _coordinator(hass, receiver).last_seen[_RESTORE_KEY]

    with freeze_time(heard_at + timedelta(minutes=minutes_later)):
        assert await hass.config_entries.async_reload(receiver.entry_id)
        await hass.async_block_till_done()
    return receiver, heard_at


async def test_reload_keeps_a_current_value_and_its_timeout(
    hass, receiver_entry_builder
):
    """A reload neither hides a current value nor gives it a fresh timeout."""
    receiver, heard_at = await _reload_after_live_reading(
        hass, receiver_entry_builder, minutes_later=9
    )
    coordinator = _coordinator(hass, receiver)
    assert hass.states.get(_RESTORE_EID).state == "20.5"
    assert coordinator.last_seen[_RESTORE_KEY] == heard_at

    # Still nothing new by the original deadline: unavailable, as without a reload.
    with freeze_time(heard_at + timedelta(minutes=10, seconds=1)):
        await coordinator._async_watchdog(dt_util.utcnow())
        await hass.async_block_till_done()
    assert hass.states.get(_RESTORE_EID).state == "unavailable"


async def test_reload_does_not_bring_back_a_silent_device(hass, receiver_entry_builder):
    """A device past its timeout stays unavailable through a reload."""
    with freeze_time(dt_util.utcnow()):
        await _reload_after_live_reading(hass, receiver_entry_builder, minutes_later=11)
    # Written during setup, under the later clock.
    assert hass.states.get(_RESTORE_EID).state == "unavailable"


async def test_reload_does_not_confirm_an_unheard_restored_value(
    hass, receiver_entry_builder
):
    """Restart, then reload before any message: still unconfirmed."""
    stored = {"native_value": 20.5, "native_unit_of_measurement": "°C"}
    mock_restore_cache_with_extra_data(hass, [(State(_RESTORE_EID, "20.5"), stored)])
    receiver = await _setup_receiver(
        hass,
        receiver_entry_builder,
        devices={
            _RESTORE_KEY: {
                CONF_MODEL: "Acurite-606TX",
                DEVICE_FIELDS: ["temperature_C"],
            }
        },
    )
    assert await hass.config_entries.async_reload(receiver.entry_id)
    await hass.async_block_till_done()

    assert hass.states.get(_RESTORE_EID).state == "unavailable"


async def test_session_forgets_removed_devices_and_receivers(
    hass, receiver_entry_builder
):
    """Nothing heard outlives the device, or the receiver, it belongs to."""
    receiver, _ = await _reload_after_live_reading(
        hass, receiver_entry_builder, minutes_later=1
    )
    session = _coordinator(hass, receiver).session
    assert session.heard == {_RESTORE_KEY: {"T"}}

    session.last_seen["Gone-1"] = dt_util.utcnow()
    session.heard["Gone-1"] = {"T"}
    session.forget_all_but({_RESTORE_KEY})
    assert set(session.last_seen) == set(session.heard) == {_RESTORE_KEY}

    _coordinator(hass, receiver).forget_device(_RESTORE_KEY)
    assert session.last_seen == session.heard == {}

    assert await hass.config_entries.async_remove(receiver.entry_id)
    assert receiver.entry_id not in hass.data[DOMAIN][DATA_SESSION]


async def test_removing_a_receiver_that_never_loaded(hass, receiver_entry_builder):
    """A disabled receiver has nothing to forget, and is still removable."""
    entry = receiver_entry_builder()

    # Nothing from this integration loaded at all, then another receiver only.
    await async_remove_entry(hass, entry)
    hass.data[DOMAIN] = {}
    await async_remove_entry(hass, entry)
    hass.data[DOMAIN][DATA_SESSION] = {"other": "kept"}
    await async_remove_entry(hass, entry)

    assert hass.data[DOMAIN][DATA_SESSION] == {"other": "kept"}


async def test_silence_check_resends_the_cached_message_or_an_empty_one(
    hass, receiver_entry_builder
):
    """Both refresh availability only; neither is a transmission."""
    receiver = await _setup_receiver(
        hass,
        receiver_entry_builder,
        devices={
            _RESTORE_KEY: {
                CONF_MODEL: "Acurite-606TX",
                DEVICE_FIELDS: ["temperature_C"],
            }
        },
    )
    coordinator = _coordinator(hass, receiver)
    sent = []
    async_dispatcher_connect(
        hass,
        signal_device_update(receiver.entry_id, _RESTORE_KEY),
        callback(lambda event: sent.append(event)),
    )

    with freeze_time(dt_util.utcnow() + timedelta(seconds=601)):
        await coordinator._async_watchdog(dt_util.utcnow())
    assert sent == [NormalizedEvent(device_key=_RESTORE_KEY, model="", is_repaint=True)]

    _feed(coordinator, {"model": "Acurite-606TX", "id": 42, "temperature_C": 20.5})
    sent.clear()
    with freeze_time(dt_util.utcnow() + timedelta(seconds=601)):
        await coordinator._async_watchdog(dt_util.utcnow())
    assert [(event.fields, event.is_repaint) for event in sent] == [
        ({"temperature_C": 20.5}, True)
    ]


async def test_each_receiver_keeps_its_own_session(hass, receiver_entry_builder):
    """What one receiver heard says nothing about another's devices."""
    devices = {
        _RESTORE_KEY: {CONF_MODEL: "Acurite-606TX", DEVICE_FIELDS: ["temperature_C"]}
    }
    first = await _setup_receiver(
        hass, receiver_entry_builder, devices=devices, host="one.local"
    )
    second = await _setup_receiver(
        hass, receiver_entry_builder, devices=devices, host="two.local"
    )
    _feed(
        _coordinator(hass, first),
        {"model": "Acurite-606TX", "id": 42, "temperature_C": 20.5},
    )

    assert _coordinator(hass, first).session.heard == {_RESTORE_KEY: {"T"}}
    assert _coordinator(hass, second).session.heard == {}


async def _button_entity(hass, receiver_entry_builder):
    """Return the loaded event entity of a button that was never pressed."""
    await _setup_receiver(
        hass,
        receiver_entry_builder,
        devices={
            _RESTORE_KEY: {CONF_MODEL: "Acurite-606TX", DEVICE_FIELDS: ["button"]}
        },
    )
    return hass.data["entity_components"]["event"].get_entity(
        "event.acurite_606tx_42_button"
    )


@pytest.mark.parametrize(
    ("flags", "kept"),
    [({}, True), ({"is_replay": True}, False), ({"is_repaint": True}, False)],
)
async def test_only_a_live_press_is_kept_to_fire(
    hass, receiver_entry_builder, flags, kept
):
    """A replay or an availability refresh is not a press."""
    button = await _button_entity(hass, receiver_entry_builder)
    press = NormalizedEvent(
        device_key=_RESTORE_KEY,
        model="Acurite-606TX",
        fields={"button": "A"},
        **flags,
    )

    button.note_creating_frame(press)

    assert button._creating_frame is (press if kept else None)


async def test_a_kept_press_is_dropped_when_the_entity_is_removed(
    hass, receiver_entry_builder
):
    """Removing the entity cancels the pending press instead of firing it."""
    button = await _button_entity(hass, receiver_entry_builder)
    button.note_creating_frame(
        NormalizedEvent(
            device_key=_RESTORE_KEY, model="Acurite-606TX", fields={"button": "A"}
        )
    )

    with patch.object(button, "_handle_dispatch") as fired:
        await button.async_added_to_hass()
        assert button._creating_frame is None
        await button.async_remove()
        await hass.async_block_till_done()

    fired.assert_not_called()
