"""Tests for the connection-backed availability gate.

The per-device availability model infers "is this radio still there?" from
silence, which only means anything while the integration is actually listening.
Once the receiver's WebSocket is down the integration hears nothing at all, so no
device's cached state can be trusted — the same thing an MQTT availability topic
covers with an LWT. ``Rtl433Coordinator.receiver_available`` is that second gate, and
it follows the socket with no grace window: the moment the connection drops,
*every* device behind the receiver is unavailable whatever its own timeout says.

The first half drives the coordinator seam directly (the client's
``on_hub_update`` callback, the watchdog tick, the log lines); the second half
asserts the user-visible end of it through real entities: a never-expire
event-driven device, its ``event`` entity and the Last-seen sensor all go
unavailable while the receiver is down and come back when it reconnects.
"""

from __future__ import annotations

from datetime import timedelta
import inspect
import logging
from unittest.mock import AsyncMock, patch

from freezegun import freeze_time
from pyrtl_433 import Rtl433Client
import pytest
from pytest_homeassistant_custom_component.common import (
    mock_restore_cache_with_extra_data,
)

from custom_components.rtl_433 import const, repairs
from custom_components.rtl_433.const import (
    AVAILABILITY_TIMEOUT_NEVER,
    CONF_DEVICES,
    CONF_MODEL,
    DEVICE_FIELDS,
    DOMAIN,
    signal_receiver_availability,
    signal_receiver_update,
)
from custom_components.rtl_433.coordinator import Rtl433Coordinator
from homeassistant.core import State
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.restore_state import RestoredExtraData
from homeassistant.util import dt as dt_util
from tests.test_lifecycle import _coordinator, _feed, _setup_receiver

from .conftest import link_unique_id, mark_receiver_connected, receiver_scope

DISPATCH = "custom_components.rtl_433.coordinator._watchdog.async_dispatcher_send"
_LOGGER_NAME = "custom_components.rtl_433"

# This module *is* the outage suite, so it opts out of the conftest fixture that
# leaves every started coordinator connected and drives the edges itself.
pytestmark = pytest.mark.receiver_disconnected


@pytest.fixture(autouse=True)
def no_client_transport():
    """Keep the library client's reconnect loop out of these tests.

    ``_setup_receiver`` runs the real setup, which would otherwise start a live
    reconnect loop against a host that does not resolve. Its failures flip the
    client's ``connected`` flag asynchronously, and with an instant availability
    gate that flag is exactly what these tests assert on — so the loop has to be
    off for them to drive the edges themselves.
    """
    with (
        patch.object(Rtl433Client, "start", new=AsyncMock()),
        patch.object(Rtl433Client, "stop", new=AsyncMock()),
    ):
        yield


@pytest.fixture
async def coordinator(hass, receiver_entry_builder):
    """A started-looking coordinator sitting on a live connection.

    Async so the client is constructed inside the event loop. ``_started`` is set
    by hand (rather than running ``async_start``) so no socket is opened; the
    connect edge below puts the coordinator in the same state a real connect
    would.
    """
    entry = receiver_entry_builder(availability_timeout=600)
    entry.add_to_hass(hass)
    coord = Rtl433Coordinator(hass, entry, host="rtl433.local")
    assert coord.hass is hass
    coord._started = True
    _connect(coord)
    return coord


def _connect(coordinator: Rtl433Coordinator) -> None:
    """Drive the client's connect edge through the real callback.

    The edge also starts SDR adoption in the background, which these tests do not
    want, so the task is captured and its target checked instead. The coroutine
    is closed as it is captured, whatever happens next: one left un-awaited by a
    failure is raised again while pytest shuts down, and mutmut then records the
    mutant as "suspicious" (counted as a survivor) instead of killed.
    """

    def _discard(*args, **_kwargs) -> None:
        for arg in args:
            if inspect.iscoroutine(arg):
                arg.close()

    coordinator._client.connected = True
    with patch.object(
        type(coordinator.entry), "async_create_background_task", side_effect=_discard
    ) as create_task:
        coordinator._emit_receiver_update()
    for created in create_task.call_args_list:
        assert created.args[0] is coordinator.hass


def _drop(coordinator: Rtl433Coordinator) -> None:
    """Drive the client's disconnect edge through the real callback."""
    coordinator._client.connected = False
    coordinator._emit_receiver_update()


def _availability_signals(dispatch, entry_id: str) -> list:
    """Pull the availability-gate dispatches out of a patched dispatcher."""
    return [
        call
        for call in dispatch.call_args_list
        if call.args[1] == signal_receiver_availability(entry_id)
    ]


# --------------------------------------------------------------------------- #
# Constants: the documented contract                                           #
# --------------------------------------------------------------------------- #
def test_there_is_no_grace_window():
    """The gate is the socket state, with no delay constant behind it.

    Deliberate: a delay would present readings as current while the integration
    knows it cannot hear the radio. The debounce lives on the *repair issue*
    instead, so the notification waits while the entities tell the truth at once.
    """
    assert not hasattr(const, "RECEIVER_OFFLINE_GRACE")
    assert timedelta(seconds=90) == repairs._UNREACHABLE_GRACE


def test_availability_signal_is_scoped_per_receiver():
    """The repaint signal is per receiver entry, so two receivers never repaint each other."""
    assert (
        signal_receiver_availability("receiver-a")
        == "rtl_433_receiver_availability_receiver-a"
    )
    assert signal_receiver_availability("receiver-a") != signal_receiver_availability(
        "receiver-b"
    )


# --------------------------------------------------------------------------- #
# receiver_available: the gate itself                                         #
# --------------------------------------------------------------------------- #
def test_receiver_available_while_connected(hass, coordinator):
    """An open socket is available, with no outage clock running."""
    assert coordinator.receiver_available is True
    assert coordinator.disconnected_since is None


async def test_receiver_unavailable_before_start(hass, receiver_entry_builder):
    """A coordinator that has never connected is not available.

    Nothing has been received, so there is nothing to report as current — the
    same state ``esphome`` and ``mqtt`` entities start in.
    """
    entry = receiver_entry_builder()
    entry.add_to_hass(hass)
    coord = Rtl433Coordinator(hass, entry, host="rtl433.local")
    assert coord.connected is False
    assert coord.receiver_available is False


def test_drop_closes_the_gate_immediately(hass, coordinator):
    """The gate follows the socket on the same tick, with no grace period."""
    start = dt_util.utcnow()
    with freeze_time(start):
        _drop(coordinator)
        assert coordinator.receiver_available is False
        assert coordinator.disconnected_since == start

    # And it stays closed for as long as the outage lasts.
    with freeze_time(start + timedelta(seconds=600)):
        assert coordinator.receiver_available is False


def test_reconnect_reopens_the_gate(hass, coordinator):
    """Reconnecting reopens the gate at once and clears the outage clock."""
    start = dt_util.utcnow()
    with freeze_time(start):
        _drop(coordinator)

    with freeze_time(start + timedelta(seconds=600)):
        assert coordinator.receiver_available is False
        _connect(coordinator)
        assert coordinator.receiver_available is True
        assert coordinator.disconnected_since is None


def test_a_flapping_socket_is_reported_honestly(hass, coordinator):
    """Each drop and each recovery is reported as it happens.

    A server in a crash-restart loop produces real transitions rather than being
    smoothed over: during each drop the integration genuinely is not listening.
    """
    start = dt_util.utcnow()
    for offset in (0, 20, 40):
        with freeze_time(start + timedelta(seconds=offset)):
            _drop(coordinator)
            assert coordinator.receiver_available is False
        with freeze_time(start + timedelta(seconds=offset + 1)):
            _connect(coordinator)
            assert coordinator.receiver_available is True


async def test_start_leaves_the_receiver_unavailable_until_it_connects(
    hass, receiver_entry_builder
):
    """A receiver that never connects reports unavailable from the moment it starts.

    Otherwise a Home Assistant restart while the rtl_433 server is down would
    leave every restored device reading available.
    """
    entry = receiver_entry_builder()
    entry.add_to_hass(hass)
    coord = Rtl433Coordinator(hass, entry, host="rtl433.local")

    start = dt_util.utcnow()
    with freeze_time(start), patch.object(coord._client, "start"):
        await coord.async_start()
        assert coord.receiver_available is False
        assert coord.disconnected_since == start

    await coord.async_stop()


async def test_no_timer_is_ever_armed(hass, coordinator):
    """The gate is edge-driven and lazy: it schedules nothing.

    Guards the regression the grace window used to carry — a one-shot timer that
    could outlive an abandoned coordinator after a failed setup.
    """
    _drop(coordinator)
    assert not hasattr(coordinator, "_receiver_offline_unsub")


# --------------------------------------------------------------------------- #
# Repaint: one dispatch per flip                                               #
# --------------------------------------------------------------------------- #
async def test_drop_dispatches_the_repaint_once(hass, coordinator):
    """The disconnect edge repaints every device entity exactly once."""
    entry_id = coordinator.entry.entry_id
    with patch(DISPATCH) as dispatch:
        _drop(coordinator)
        assert len(_availability_signals(dispatch, entry_id)) == 1

        # The gate is already closed: re-checking it does not re-dispatch.
        coordinator._async_sync_receiver_availability()
        await coordinator._async_watchdog(dt_util.utcnow())
        assert len(_availability_signals(dispatch, entry_id)) == 1
    assert coordinator._devices_offline is True


async def test_reconnect_dispatches_the_recovery_repaint(hass, coordinator):
    """Coming back repaints the devices once."""
    entry_id = coordinator.entry.entry_id
    _drop(coordinator)

    with patch(DISPATCH) as dispatch:
        _connect(coordinator)
        assert len(_availability_signals(dispatch, entry_id)) == 1
    assert coordinator._devices_offline is False


async def test_watchdog_is_a_backstop_for_a_missed_edge(hass, coordinator):
    """A tick reconciles the gate if a connection edge was ever missed."""
    entry_id = coordinator.entry.entry_id
    # Drop the socket without driving the callback, so no edge was seen.
    coordinator._client.connected = False

    with patch(DISPATCH) as dispatch:
        await coordinator._async_watchdog(dt_util.utcnow())
        assert len(_availability_signals(dispatch, entry_id)) == 1
    assert coordinator._devices_offline is True


async def test_stop_clears_the_gate_state(hass, coordinator):
    """Unloading a receiver resets the outage clock and the dispatched-state latch."""
    _drop(coordinator)

    with patch.object(coordinator._client, "stop"):
        await coordinator.async_stop()

    assert coordinator.disconnected_since is None
    assert coordinator._devices_offline is False


# --------------------------------------------------------------------------- #
# Logging: the connection loss is visible without DEBUG                        #
# --------------------------------------------------------------------------- #
async def test_disconnect_logs_the_loss_and_the_device_count(hass, coordinator, caplog):
    """Losing the socket logs the URL and how many devices it took with it.

    The device is marked adopted first: only an adopted device has entities for
    the gate to take unavailable, so only an adopted device is counted. A device
    that has merely been *heard* sits in the pending list with nothing in Home
    Assistant to mark, and correctly contributes nothing to this total.
    """
    from pyrtl_433.normalizer import NormalizedEvent

    coordinator.adopted.add("Acurite-606TX-42")
    with patch("custom_components.rtl_433.coordinator.base.async_dispatcher_send"):
        coordinator._on_client_event(
            NormalizedEvent(
                device_key="Acurite-606TX-42",
                model="Acurite-606TX",
                fields={"temperature_C": 21.4},
            )
        )

    caplog.set_level(logging.INFO, logger=_LOGGER_NAME)
    _drop(coordinator)

    lines = [m for m in caplog.messages if "lost the connection" in m]
    assert len(lines) == 1
    assert coordinator.ws_url in lines[0]
    assert "1 device(s)" in lines[0]


async def test_the_device_count_is_restart_safe(hass, receiver_entry_builder, caplog):
    """The count comes from the persisted device map, not the live session.

    After a restart with the server already down nothing has transmitted, so a
    count taken from the live map would read 0 while every restored entity does
    in fact go unavailable.
    """
    entry = receiver_entry_builder(
        devices={
            "Acurite-606TX-42": {
                CONF_MODEL: "Acurite-606TX",
                DEVICE_FIELDS: ["temperature_C"],
            },
            "Acurite-606TX-43": {
                CONF_MODEL: "Acurite-606TX",
                DEVICE_FIELDS: ["temperature_C"],
            },
        }
    )
    entry.add_to_hass(hass)
    coord = Rtl433Coordinator(hass, entry, host="rtl433.local")
    coord._started = True
    _connect(coord)

    caplog.set_level(logging.INFO, logger=_LOGGER_NAME)
    assert coord.devices == {}
    _drop(coord)

    lines = [m for m in caplog.messages if "lost the connection" in m]
    assert len(lines) == 1
    assert "2 device(s)" in lines[0]


def test_reconnect_logs_the_outage_duration_at_info(hass, coordinator, caplog):
    """Recovery logs how long the receiver was gone."""
    caplog.set_level(logging.INFO, logger=_LOGGER_NAME)
    start = dt_util.utcnow()
    with freeze_time(start):
        _drop(coordinator)
    with freeze_time(start + timedelta(seconds=90)):
        _connect(coordinator)

    lines = [m for m in caplog.messages if "reconnected to" in m]
    assert len(lines) == 1
    assert "90s" in lines[0]


async def test_first_connect_is_not_reported_as_a_recovery(
    hass, receiver_entry_builder, caplog
):
    """Startup stamps the same clock, but the first connect is not a reconnect."""
    entry = receiver_entry_builder()
    entry.add_to_hass(hass)
    coord = Rtl433Coordinator(hass, entry, host="rtl433.local")

    caplog.set_level(logging.INFO, logger=_LOGGER_NAME)
    with patch.object(coord._client, "start"):
        await coord.async_start()
    _connect(coord)

    assert [m for m in caplog.messages if "reconnected to" in m] == []
    assert [m for m in caplog.messages if "lost the connection" in m] == []

    with patch.object(coord._client, "stop"):
        await coord.async_stop()


async def test_stop_does_not_report_teardown_as_an_outage(hass, coordinator, caplog):
    """The socket close ``async_stop`` performs is not logged as a loss."""
    caplog.set_level(logging.INFO, logger=_LOGGER_NAME)

    async def _close(self=None) -> None:
        _drop(coordinator)

    with patch.object(coordinator._client, "stop", _close):
        await coordinator.async_stop()

    assert [m for m in caplog.messages if "lost the connection" in m] == []


# --------------------------------------------------------------------------- #
# End to end: the entities behind an offline receiver                               #
# --------------------------------------------------------------------------- #
async def test_offline_receiver_takes_every_device_entity_unavailable(
    hass, receiver_entry_builder
):
    """A sustained outage marks devices unavailable, including never-expire ones.

    The door contact is event-driven, so its silence timeout is never-expire and
    nothing about its own liveness would ever hide it. Its measurement sensor,
    its ``event`` entity and its Last-seen sensor must still go unavailable while
    the receiver is unreachable — and come back on reconnect. There is no exception
    for ``event``: zigbee2mqtt publishes the bridge-state availability topic on
    its own event entities, and core's Shelly/ESPHome event entities follow the
    device connection.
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
    # This module opts out of the auto-connect fixture, so put the coordinator
    # on a live connection by hand before exercising the outage.
    mark_receiver_connected(coordinator)
    await hass.async_block_till_done()
    ent_reg = er.async_get(hass)
    temp_eid = ent_reg.async_get_entity_id(
        "sensor", DOMAIN, f"{receiver.entry_id}:{device_key}:T"
    )
    button_eid = ent_reg.async_get_entity_id(
        "event", DOMAIN, f"{receiver.entry_id}:{device_key}:button"
    )
    assert temp_eid is not None
    assert button_eid is not None

    start = dt_util.utcnow()
    with freeze_time(start):
        _feed(
            coordinator,
            {"model": "Acurite-606TX", "id": 42, "temperature_C": 21.0, "button": "A"},
        )
        await hass.async_block_till_done()

    # The device is event-driven, so silence alone never expires it.
    assert coordinator.is_event_driven_device(device_key) is True
    assert hass.states.get(temp_eid).state != "unavailable"
    assert hass.states.get(button_eid).state != "unavailable"

    # Drop the socket: the whole receiver's devices go unavailable at once.
    with freeze_time(start + timedelta(seconds=1)):
        _drop(coordinator)
        await hass.async_block_till_done()
        assert hass.states.get(temp_eid).state == "unavailable"
        assert hass.states.get(button_eid).state == "unavailable"

        # Reconnecting repaints them without waiting for a fresh transmission.
        _connect(coordinator)
        await hass.async_block_till_done()
        assert hass.states.get(temp_eid).state != "unavailable"
        assert hass.states.get(button_eid).state != "unavailable"


async def test_removal_unsubscribes_from_both_signals(hass, receiver_entry_builder):
    """A removed entity drops the availability *and* device subscriptions.

    Both handlers write state, so a subscription left behind would have a
    removed entity writing after teardown.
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
    watts_eid = ent_reg.async_get_entity_id(
        "sensor", DOMAIN, f"{receiver.entry_id}:{device_key}:watts"
    )
    entity = hass.data["entity_components"]["sensor"].get_entity(watts_eid)
    assert entity is not None
    assert entity._unsub_receiver_availability is not None
    assert entity._unsub_dispatcher is not None

    await entity.async_will_remove_from_hass()
    assert entity._unsub_receiver_availability is None
    assert entity._unsub_dispatcher is None

    with patch.object(entity, "async_write_ha_state") as write:
        async_dispatcher_send(hass, signal_receiver_availability(receiver.entry_id))
        _feed(
            _coordinator(hass, receiver),
            {"model": "EnergyMeter-2000", "id": 1234, "power_W": 6.0},
        )
        await hass.async_block_till_done()
        write.assert_not_called()


async def test_offline_receiver_takes_the_receiver_diagnostic_sensors_unavailable(
    hass, receiver_entry_builder
):
    """The receiver's own diagnostic sensors are gated too, but connectivity is not.

    Every receiver diagnostic value is fetched over HTTP ``/cmd``, so an outage
    freezes it; the Connectivity binary sensor must stay available because it is
    what reports the outage.
    """
    receiver = await _setup_receiver(hass, receiver_entry_builder)
    coordinator = _coordinator(hass, receiver)
    # This module opts out of the auto-connect fixture, so put the coordinator
    # on a live connection by hand before exercising the outage.
    mark_receiver_connected(coordinator)
    await hass.async_block_till_done()
    # The connect edge below would otherwise spawn the managed-SDR adoption task,
    # whose ``/cmd`` fetch fails in the test environment and drops the socket
    # again — noise for a test about the availability gate.
    coordinator.manage_settings = False
    coordinator._client.meta = {"center_frequency": 433_920_000, "samp_rate": 250_000}
    coordinator._client.stats = {"frames": {"count": 7, "fsk": 2, "events": 5}}

    ent_reg = er.async_get(hass)
    freq_eid = ent_reg.async_get_entity_id(
        "sensor", DOMAIN, f"{receiver_scope(receiver)}:center_frequency"
    )
    ook_eid = ent_reg.async_get_entity_id(
        "sensor", DOMAIN, f"{receiver_scope(receiver)}:ook_frames"
    )
    conn_eid = ent_reg.async_get_entity_id(
        "binary_sensor", DOMAIN, f"{receiver_scope(receiver)}:connectivity"
    )
    assert freq_eid is not None
    assert ook_eid is not None
    assert conn_eid is not None

    start = dt_util.utcnow()
    with freeze_time(start):
        _connect(coordinator)  # repaint with the meta/stats above
        await hass.async_block_till_done()
    assert hass.states.get(freq_eid).state != "unavailable"
    assert hass.states.get(ook_eid).state != "unavailable"

    # Dropping the socket makes the frozen readings read unavailable at once...
    with freeze_time(start + timedelta(seconds=1)):
        _drop(coordinator)
        await hass.async_block_till_done()
        assert hass.states.get(freq_eid).state == "unavailable"
        assert hass.states.get(ook_eid).state == "unavailable"
        # ...but connectivity keeps reporting, which is its whole job.
        assert hass.states.get(conn_eid).state == "off"

        _connect(coordinator)
        await hass.async_block_till_done()
        assert hass.states.get(freq_eid).state != "unavailable"
        assert hass.states.get(ook_eid).state != "unavailable"
        assert hass.states.get(conn_eid).state == "on"


async def test_receiver_entity_repaints_on_the_availability_signal(
    hass, receiver_entry_builder
):
    """Receiver entities subscribe to the gate's own signal, not just ``receiver_update``.

    ``signal_receiver_update`` fires on the connect/disconnect edges but *not* when the
    connection drops, which is the moment a gated receiver entity's ``available``
    changes. Asserted by dispatching the signal directly: a subscription bound to
    the wrong name (or missing) leaves the entity unpainted, which the end-to-end
    test above cannot pin down on its own.
    """
    receiver = await _setup_receiver(hass, receiver_entry_builder)
    ent_reg = er.async_get(hass)
    freq_eid = ent_reg.async_get_entity_id(
        "sensor", DOMAIN, f"{receiver_scope(receiver)}:center_frequency"
    )
    entity = hass.data["entity_components"]["sensor"].get_entity(freq_eid)
    assert entity is not None

    with patch.object(entity, "async_write_ha_state") as write:
        async_dispatcher_send(hass, signal_receiver_availability(receiver.entry_id))
        await hass.async_block_till_done()
        write.assert_called_once()

    # A different receiver's flip must not repaint this one.
    with patch.object(entity, "async_write_ha_state") as write:
        async_dispatcher_send(hass, signal_receiver_availability("some-other-receiver"))
        await hass.async_block_till_done()
        write.assert_not_called()


async def test_missing_receiver_key_reads_unknown_not_unavailable(
    hass, receiver_entry_builder
):
    """A key the server omits is ``unknown`` while connected — not unavailable."""
    receiver = await _setup_receiver(hass, receiver_entry_builder)
    coordinator = _coordinator(hass, receiver)
    # This module opts out of the auto-connect fixture, so put the coordinator
    # on a live connection by hand before exercising the outage.
    mark_receiver_connected(coordinator)
    await hass.async_block_till_done()
    coordinator._client.meta = {}
    coordinator._client.stats = {}
    _connect(coordinator)
    await hass.async_block_till_done()

    ent_reg = er.async_get(hass)
    freq_eid = ent_reg.async_get_entity_id(
        "sensor", DOMAIN, f"{receiver_scope(receiver)}:center_frequency"
    )
    assert hass.states.get(freq_eid).state == "unknown"


async def test_receiver_entity_removal_unsubscribes_from_both_signals(
    hass, receiver_entry_builder
):
    """A removed receiver entity drops the receiver-update *and* availability subscriptions."""
    receiver = await _setup_receiver(hass, receiver_entry_builder)
    ent_reg = er.async_get(hass)
    freq_eid = ent_reg.async_get_entity_id(
        "sensor", DOMAIN, f"{receiver_scope(receiver)}:center_frequency"
    )
    entity = hass.data["entity_components"]["sensor"].get_entity(freq_eid)
    assert entity._unsub_receiver is not None
    assert entity._unsub_receiver_availability is not None

    await entity.async_will_remove_from_hass()
    assert entity._unsub_receiver is None
    assert entity._unsub_receiver_availability is None

    with patch.object(entity, "async_write_ha_state") as write:
        async_dispatcher_send(hass, signal_receiver_availability(receiver.entry_id))
        async_dispatcher_send(hass, signal_receiver_update(receiver.entry_id))
        await hass.async_block_till_done()
        write.assert_not_called()


async def test_offline_receiver_takes_the_last_seen_sensor_unavailable(
    hass, receiver_entry_builder
):
    """Last seen survives the silence timeout but not a disconnected receiver.

    While the socket is down the timestamp is frozen at whenever the integration
    stopped listening, so leaving it available would read as a device that has
    only just gone quiet.
    """
    from tests.test_lifecycle import _enable_entity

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
    assert last_seen_eid is not None
    await _enable_entity(hass, receiver, last_seen_eid)
    coordinator = _coordinator(hass, receiver)
    # This module opts out of the auto-connect fixture, so put the coordinator
    # on a live connection by hand before exercising the outage.
    mark_receiver_connected(coordinator)
    await hass.async_block_till_done()

    start = dt_util.utcnow()
    with freeze_time(start):
        _feed(coordinator, {"model": "EnergyMeter-2000", "id": 1234, "power_W": 5.0})
        await hass.async_block_till_done()
    assert hass.states.get(last_seen_eid).state != "unavailable"

    with freeze_time(start + timedelta(seconds=1)):
        _drop(coordinator)
        await hass.async_block_till_done()
        assert hass.states.get(last_seen_eid).state == "unavailable"


async def test_value_survives_a_restart_taken_during_an_outage(
    hass, receiver_entry_builder
):
    """A restart while the gate is closed still restores the device's value.

    Home Assistant writes ``unavailable`` as the *state* whenever ``available``
    is False, so the persisted state string is useless and the restore filters
    drop it. The value rides along in the entity's extra restore data instead —
    without which a restored measurement has nothing to compare the backlog to.
    A periodic sensor still does not publish that number until a frame of this
    run; a never-expire contact publishes its restored state immediately.
    """
    device_key = "Acurite-606TX-42"
    restore_entity_id = "sensor.acurite_606tx_42_temperature"

    mock_restore_cache_with_extra_data(
        hass,
        (
            (
                State(restore_entity_id, "unavailable"),
                RestoredExtraData({"native_value": 19.9}).as_dict(),
            ),
        ),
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
    mark_receiver_connected(_coordinator(hass, receiver))
    await hass.async_block_till_done()

    entity = hass.data["entity_components"]["sensor"].get_entity(restore_entity_id)
    assert entity.native_value == 19.9
    assert hass.states.get(restore_entity_id).state == "unavailable"


async def test_diagnostics_report_the_gate(hass, receiver_entry_builder):
    """Diagnostics carry the gate and the outage start for support requests."""
    from custom_components.rtl_433.diagnostics import async_get_config_entry_diagnostics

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
    coordinator = _coordinator(hass, receiver)
    # This module opts out of the auto-connect fixture, so put the coordinator
    # on a live connection by hand before exercising the outage.
    mark_receiver_connected(coordinator)
    await hass.async_block_till_done()

    diag = await async_get_config_entry_diagnostics(hass, receiver)
    assert diag["receiver_available"] is True
    assert diag["disconnected_since"] is None

    start = dt_util.utcnow()
    with freeze_time(start):
        _feed(
            coordinator,
            {"model": "Acurite-606TX", "id": 42, "temperature_C": 21.0},
        )
        await hass.async_block_till_done()
        _drop(coordinator)
        diag = await async_get_config_entry_diagnostics(hass, receiver)
    assert diag["receiver_available"] is False
    assert diag["disconnected_since"] == start.isoformat()

    # The per-device table must agree with what the entities report: the gate
    # short-circuits the silence verdict, which is reported separately so a dump
    # still distinguishes "device fell silent" from "receiver went away".
    device_diag = diag["devices"][device_key]
    assert device_diag["available"] is False
    assert device_diag["silence_available"] is True


# --------------------------------------------------------------------------- #
# Timeout resolution: the tier, not only the number                            #
# --------------------------------------------------------------------------- #
# The suites above can only observe a resolved timeout through what it does to
# availability, and availability cannot see *which* tier produced it. The tier is
# the second element of ``_resolve_timeout`` and the thing the watchdog logs, so
# it is what answers "why did this device never expire?" in a support dump. These
# call the resolver directly and assert the whole tuple.


async def _bare_coordinator(
    hass, receiver_entry_builder, *, adopted_keys=None, **kwargs
):
    """A coordinator that has never connected, for direct-call tests.

    Async because the client is constructed inside the event loop. Nothing is
    started and no socket is opened: these tests drive single methods rather than
    a running receiver.

    ``adopted_keys`` is the in-memory mirror of the entry's device map that
    ``async_setup_entry`` normally seeds. It is the gate on the event path, so any
    test that feeds a frame has to supply it -- without it the frame is recorded
    as a pending discovery and never reaches the runtime state under test.
    """
    entry = receiver_entry_builder(**kwargs)
    entry.add_to_hass(hass)
    return Rtl433Coordinator(
        hass, entry, host="rtl433.local", adopted_keys=adopted_keys
    )


async def test_resolve_timeout_reports_the_receiver_default_tier(
    hass, receiver_entry_builder
):
    """With no resolver wired, every device resolves through the receiver default.

    This is the pre-setup state (the resolver is attached by ``async_setup_entry``)
    and the state a failed resolver falls back to, so it has to be the receiver's own
    number, attributed to the receiver.
    """
    coord = await _bare_coordinator(
        hass, receiver_entry_builder, availability_timeout=600
    )
    assert coord.effective_timeout_resolver is None
    assert coord._resolve_timeout("Acurite-606TX-42") == (600, "receiver-default")


async def test_resolve_timeout_reports_the_override_tier(hass, receiver_entry_builder):
    """A resolver returning a number wins outright, and says which tier it was.

    The resolver collapses the per-device override and the explicit receiver default
    into one int, so ``override-or-receiver`` is the most the log can honestly claim --
    but it must not be mistaken for the class default, which is what a reader uses
    to tell "the user configured this" from "we guessed it".
    """
    coord = await _bare_coordinator(
        hass, receiver_entry_builder, availability_timeout=600
    )
    coord.effective_timeout_resolver = lambda key: 120
    assert coord._resolve_timeout("Acurite-606TX-42") == (120, "override-or-receiver")


async def test_resolve_timeout_treats_never_as_an_answer_not_an_absence(
    hass, receiver_entry_builder
):
    """Never-expire is ``0``, which is falsy -- it must not read as "unset".

    A resolver that returns ``0`` has made a decision: this device never expires.
    Testing it for truth rather than for ``None`` would discard that decision and
    drop the device to the class default, which for anything without an
    event-driven field is the periodic timeout -- so a doorbell configured never
    to expire would start going unavailable between presses.
    """
    coord = await _bare_coordinator(
        hass, receiver_entry_builder, availability_timeout=600
    )
    coord.effective_timeout_resolver = lambda key: AVAILABILITY_TIMEOUT_NEVER
    assert coord._resolve_timeout("Acurite-606TX-42") == (
        AVAILABILITY_TIMEOUT_NEVER,
        "override-or-receiver",
    )


async def test_resolve_timeout_hands_none_to_the_class_default(
    hass, receiver_entry_builder
):
    """``None`` from the resolver means "nothing explicit", so the class decides.

    This is the tier that keeps an event-driven device on never-expire without the
    user configuring anything, so the hand-off has to actually happen rather than
    falling through to the receiver number.
    """
    coord = await _bare_coordinator(
        hass, receiver_entry_builder, availability_timeout=600
    )
    coord.effective_timeout_resolver = lambda key: None
    timeout, source = coord._resolve_timeout("Acurite-606TX-42")
    assert source == "class-default"
    assert timeout == coord._class_default_timeout("Acurite-606TX-42")


async def test_a_broken_resolver_logs_and_falls_back_to_the_receiver_default(
    hass, receiver_entry_builder, caplog
):
    """A resolver that raises must not take the whole watchdog tick with it.

    The resolver runs once per device per tick, so an exception that escaped would
    stop every *later* device in the loop being evaluated at all. It is caught,
    reported with the device it failed on -- otherwise the traceback names no
    device and is unactionable -- and the receiver default stands in.
    """
    coord = await _bare_coordinator(
        hass, receiver_entry_builder, availability_timeout=600
    )

    def _failing_resolver(device_key):
        raise RuntimeError("resolver broken")

    coord.effective_timeout_resolver = _failing_resolver
    caplog.set_level(logging.ERROR, logger=_LOGGER_NAME)

    assert coord._resolve_timeout("Acurite-606TX-42") == (600, "receiver-default")

    lines = [m for m in caplog.messages if "availability timeout" in m]
    assert len(lines) == 1
    assert lines[0] == (
        "rtl_433 failed to determine the availability timeout for "
        "Acurite-606TX-42; using the default"
    )


# --------------------------------------------------------------------------- #
# The restart-safe field set behind the class default                          #
# --------------------------------------------------------------------------- #
# ``_known_field_keys`` is the pairing that stops a device silent since a restart
# being classified from an empty live payload. The suites above reach it only
# through the class-default verdict, which collapses a whole field set down to one
# integer and so cannot see which half supplied it.


async def test_known_field_keys_unions_the_adopted_and_the_live_fields(
    hass, receiver_entry_builder
):
    """Both halves count: neither one alone is the device's full field set.

    A device adopted for temperature that later starts reporting humidity has
    both, and the classification has to see both -- reading only the live payload
    was the bug this pairing exists to fix.
    """
    key = "Acurite-606TX-42"
    coord = await _bare_coordinator(
        hass,
        receiver_entry_builder,
        adopted_keys={key},
        devices={key: {CONF_MODEL: "Acurite-606TX", DEVICE_FIELDS: ["temperature_C"]}},
    )
    _feed(coord, {"model": "Acurite-606TX", "id": 42, "humidity": 55})

    assert {"temperature_C", "humidity"} <= coord._known_field_keys(key)


async def test_known_field_keys_reads_a_device_that_is_silent_since_a_restart(
    hass, receiver_entry_builder
):
    """Nothing live, everything adopted -- the case the whole pairing exists for.

    Home Assistant has just restarted and this device has not transmitted yet. Its
    fields must still come back, or an event-driven device would be classified as
    periodic and expire its battery sensor at the periodic timeout while it waits
    for a door to open.
    """
    key = "Acurite-606TX-42"
    coord = await _bare_coordinator(
        hass,
        receiver_entry_builder,
        devices={
            key: {
                CONF_MODEL: "Acurite-606TX",
                DEVICE_FIELDS: ["temperature_C", "battery_ok"],
            }
        },
    )
    assert coord.devices == {}
    assert coord._known_field_keys(key) == {"temperature_C", "battery_ok"}


async def test_known_field_keys_tolerates_an_entry_with_no_device_map(
    hass, receiver_entry_builder
):
    """A receiver entry written before any device was adopted has no device map at all.

    The watchdog resolves a class default for every device it has ever seen, so it
    reaches this method on a receiver whose entry carries no ``devices`` key yet --
    which must read as "nothing adopted" rather than raising and killing the tick.
    """
    coord = await _bare_coordinator(hass, receiver_entry_builder)
    data = {k: v for k, v in coord.entry.data.items() if k != CONF_DEVICES}
    hass.config_entries.async_update_entry(coord.entry, data=data)

    assert CONF_DEVICES not in coord.entry.data
    assert coord._known_field_keys("Acurite-606TX-42") == set()


async def test_known_field_keys_tolerates_an_adopted_device_with_no_fields(
    hass, receiver_entry_builder
):
    """An adopted record written before fields were recorded reads as empty.

    Older entries carry a model but no field list. That is "we know of this device
    and know nothing about its fields", which classifies as periodic -- not a
    crash, and not a ``None`` handed on to the library.
    """
    key = "Acurite-606TX-42"
    coord = await _bare_coordinator(
        hass, receiver_entry_builder, devices={key: {CONF_MODEL: "Acurite-606TX"}}
    )
    assert coord._known_field_keys(key) == set()


async def test_known_field_keys_is_empty_for_a_device_nobody_has_heard_of(
    hass, receiver_entry_builder
):
    """An unknown key is empty, not an error -- the watchdog asks about anything."""
    coord = await _bare_coordinator(hass, receiver_entry_builder)
    assert coord._known_field_keys("Never-Seen-1") == set()


# --------------------------------------------------------------------------- #
# The watchdog tick itself                                                     #
# --------------------------------------------------------------------------- #
# The suites above drive the tick to observe entity state. These assert the tick's
# own decisions: the staleness boundary, what an un-recorded device defaults to,
# that both halves of the flip condition are required, and the DEBUG line that is
# the only in-log explanation of why a device disappeared.


async def _seen_at(hass, receiver_entry_builder, key, when, **kwargs):
    """A coordinator that last heard ``key`` at ``when`` and nothing since."""
    coord = await _bare_coordinator(hass, receiver_entry_builder, **kwargs)
    coord.last_seen[key] = when
    return coord


async def test_watchdog_expires_a_device_it_has_no_availability_record_for(
    hass, receiver_entry_builder
):
    """A device with a last-seen but no availability entry is assumed available.

    ``available`` is only written once a verdict has been reached, so between the
    first frame and the first tick a device has a last-seen and no entry. Assuming
    it is already unavailable would mean a device that went silent immediately
    after being discovered never flips, and so never tells the user it is gone.
    """
    key = "Acurite-606TX-42"
    start = dt_util.utcnow()
    coord = await _seen_at(
        hass, receiver_entry_builder, key, start, availability_timeout=600
    )
    assert key not in coord.available

    with freeze_time(start + timedelta(seconds=601)):
        await coord._async_watchdog(dt_util.utcnow())

    assert coord.available[key] is False


async def test_watchdog_leaves_a_device_that_is_still_transmitting_alone(
    hass, receiver_entry_builder
):
    """Being available is not on its own a reason to be flipped.

    Both halves of the condition are required: a device only goes unavailable when
    it is *stale* and currently available. Dropping the staleness half would take
    every device unavailable on the first tick after it was heard from.
    """
    key = "Acurite-606TX-42"
    start = dt_util.utcnow()
    coord = await _seen_at(
        hass, receiver_entry_builder, key, start, availability_timeout=600
    )
    coord.available[key] = True

    with freeze_time(start + timedelta(seconds=30)):
        await coord._async_watchdog(dt_util.utcnow())

    assert coord.available[key] is True


async def test_a_device_expires_only_once_the_timeout_has_been_exceeded(
    hass, receiver_entry_builder
):
    """The timeout is a duration to exceed, not to reach.

    At exactly the configured age the device is still within its window; the
    watchdog runs every 30 seconds, so treating the boundary as already stale
    would expire a device that is transmitting exactly on its interval.
    """
    key = "Acurite-606TX-42"
    start = dt_util.utcnow()
    coord = await _seen_at(
        hass, receiver_entry_builder, key, start, availability_timeout=600
    )

    with freeze_time(start + timedelta(seconds=600)):
        await coord._async_watchdog(dt_util.utcnow())
    assert coord.available.get(key, True) is True

    with freeze_time(start + timedelta(seconds=601)):
        await coord._async_watchdog(dt_util.utcnow())
    assert coord.available[key] is False


async def test_the_watchdog_logs_which_device_went_quiet_and_for_how_long(
    hass, receiver_entry_builder, caplog
):
    """The DEBUG line is the only in-log explanation of a disappearing device.

    "Why is this sensor unavailable?" is answered by this one line, so it has to
    name the device and the timeout it exceeded; either alone leaves the reader
    guessing which of their devices the message is about or what it was measured
    against.
    """
    key = "Acurite-606TX-42"
    start = dt_util.utcnow()
    coord = await _seen_at(
        hass, receiver_entry_builder, key, start, availability_timeout=600
    )
    caplog.set_level(logging.DEBUG, logger=_LOGGER_NAME)

    with freeze_time(start + timedelta(seconds=601)):
        await coord._async_watchdog(dt_util.utcnow())

    lines = [m for m in caplog.messages if "went unavailable" in m]
    assert len(lines) == 1
    # Asserted whole rather than by substring: this line is a documented
    # diagnostic, and a substring check passes on a line that has been garbled
    # around the part it happens to quote.
    assert lines[0] == f"rtl_433 device {key} went unavailable (no event for 600s)"


async def test_the_watchdog_announces_a_device_going_quiet_only_once(
    hass, receiver_entry_builder, caplog
):
    """A device that stays silent must not log on every tick.

    The watchdog runs every 30 seconds forever. Re-announcing an already-expired
    device would put a line in the log twice a minute per silent device for as
    long as Home Assistant runs, which buries the transition that actually matters.
    """
    key = "Acurite-606TX-42"
    start = dt_util.utcnow()
    coord = await _seen_at(
        hass, receiver_entry_builder, key, start, availability_timeout=600
    )
    caplog.set_level(logging.DEBUG, logger=_LOGGER_NAME)

    with freeze_time(start + timedelta(seconds=601)):
        await coord._async_watchdog(dt_util.utcnow())
    with freeze_time(start + timedelta(seconds=901)):
        await coord._async_watchdog(dt_util.utcnow())

    assert len([m for m in caplog.messages if "went unavailable" in m]) == 1


async def test_a_never_expire_device_is_skipped_before_any_staleness_maths(
    hass, receiver_entry_builder
):
    """Never-expire means never, however old the last frame is.

    A doorbell that has not been pressed since installation is working perfectly.
    Its age is irrelevant, so the tick must skip it rather than compare it against
    a zero-second window -- which would expire it on the very next tick.
    """
    key = "Doorbell-1"
    start = dt_util.utcnow()
    coord = await _seen_at(hass, receiver_entry_builder, key, start)
    coord.effective_timeout_resolver = lambda device_key: AVAILABILITY_TIMEOUT_NEVER

    with freeze_time(start + timedelta(days=30)):
        await coord._async_watchdog(dt_util.utcnow())

    assert coord.available.get(key, True) is True


async def test_a_never_expire_device_does_not_mask_the_devices_after_it(
    hass, receiver_entry_builder
):
    """Skipping a never-expire device must skip *it*, not abandon the sweep.

    One tick evaluates every device the receiver has ever heard from, in the order they
    were first seen. A doorbell is exempt from silence, so it is stepped over --
    but stepping out of the loop instead would mean every device discovered after
    the first doorbell silently stops being checked, and a weather station that
    died days ago would keep reporting its last reading as current.
    """
    doorbell = "Doorbell-1"
    sensor = "Acurite-606TX-42"
    start = dt_util.utcnow()

    # Insertion order is iteration order, so the exempt device goes first: that is
    # the arrangement in which abandoning the loop costs the second device.
    coord = await _seen_at(
        hass, receiver_entry_builder, doorbell, start, availability_timeout=600
    )
    coord.last_seen[sensor] = start
    assert list(coord.last_seen) == [doorbell, sensor]

    coord.effective_timeout_resolver = lambda key: (
        AVAILABILITY_TIMEOUT_NEVER if key == doorbell else 600
    )

    with freeze_time(start + timedelta(seconds=601)):
        await coord._async_watchdog(dt_util.utcnow())

    assert coord.available.get(doorbell, True) is True
    assert coord.available[sensor] is False


async def test_the_watchdog_repaint_is_not_a_replay(hass, receiver_entry_builder):
    """The re-paint carries the cached frame but must not re-fire it as an event.

    ``is_repaint`` tells ``Rtl433Event`` this is a re-read of a value it has
    already fired; ``is_replay`` is false because nothing was re-delivered by the
    server. Getting either wrong would fire a stale button press -- an automation
    firing at the moment a device is declared *gone*.
    """
    key = "Acurite-606TX-42"
    coord = await _bare_coordinator(
        hass,
        receiver_entry_builder,
        adopted_keys={key},
        availability_timeout=600,
        devices={key: {CONF_MODEL: "Acurite-606TX", DEVICE_FIELDS: ["temperature_C"]}},
    )
    start = dt_util.utcnow()
    with freeze_time(start):
        _feed(coord, {"model": "Acurite-606TX", "id": 42, "temperature_C": 21.0})
    assert key in coord.devices

    with (
        patch.object(coord, "_dispatch") as dispatch,
        freeze_time(start + timedelta(seconds=601)),
    ):
        await coord._async_watchdog(dt_util.utcnow())

    assert dispatch.call_count == 1
    assert dispatch.call_args.kwargs["is_replay"] is False
    assert dispatch.call_args.kwargs["is_repaint"] is True
