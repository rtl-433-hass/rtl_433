"""Tests for the managed SDR controls (Plan 6).

These cover the seven acceptance areas of the receiver-SDR-controls work:

1. Write path / command mapping — each control's ``set_sdr`` write emits the
   exact ``/cmd`` (``val`` strings / verbatim ``arg``) and records desired state.
2. Adoption — normal (populate + mark managed), hop-mode (center frequency left
   unmanaged), and ``/cmd``-down (adopt nothing, issue nothing, never raise).
3. Reconnect enforcement — every managed field is replayed on each of two
   connects, with gain emitted exactly once.
4. Store persistence — desired state survives a recreate/reload from the Store.
5. Toggle gating + suppression — managed: controls present with
   ``EntityCategory.CONFIG`` and the five folded sensors absent; unmanaged: no
   controls and no ``/cmd`` issued (the sensor matrix lives in test_lifecycle).
6. Reload-on-toggle — flipping ``CONF_MANAGE_SETTINGS`` reloads, whereas a
   timeout / discovery-only options change is applied live (no reload).
7. Failure isolation + serialization — a ``/cmd`` failure (write or enforcement)
   retains the desired value and never disturbs the event stream; all ``/cmd``
   issuance is serialized through the single lock.

The coordinator-level scenarios drive the public API directly (no real socket).
The integration scenarios reuse the ``test_lifecycle`` ``_no_socket`` /
``_setup_receiver`` harness, so adoption/enforcement is invoked explicitly where a
scenario needs it.
"""

from __future__ import annotations

from unittest.mock import patch

import pytest

from custom_components.rtl_433.const import (
    CONF_AVAILABILITY_TIMEOUT,
    CONF_MANAGE_SETTINGS,
    DOMAIN,
    SDR_STORE_VERSION,
    sdr_store_key,
    signal_receiver_update,
)
from custom_components.rtl_433.coordinator import Rtl433Coordinator
from custom_components.rtl_433.coordinator.base import Rtl433Client
from custom_components.rtl_433.sdr_settings import (
    KEY_CENTER_FREQUENCY,
    KEY_CONVERSION_MODE,
    KEY_GAIN_AUTO,
    KEY_GAIN_DB,
    KEY_HOP_INTERVAL,
    KEY_PPM_ERROR,
    KEY_SAMPLE_RATE,
    SDR_SETTINGS_BY_KEY,
)
from homeassistant.const import STATE_UNAVAILABLE
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.entity import EntityCategory

from .conftest import receiver_id, receiver_scope

DISPATCH = "custom_components.rtl_433.coordinator.base.async_dispatcher_send"
_CMD_URL = "http://rtl433.local:8433/cmd"

# A single-frequency meta -> the normal-adoption case (center frequency adopted).
_META_SINGLE = {
    "center_frequency": 433920000,
    "samp_rate": 250000,
    "conversion_mode": 1,
    "frequencies": [433920000],
    "hop_times": [600],
    "hop_interval": 600,
    "gain": "32.8",
    "ppm_error": 2,
}
# A two-frequency meta -> the hop-mode case (center frequency left unmanaged).
_META_HOPPING = {**_META_SINGLE, "frequencies": [433920000, 868000000]}


def _run(hass, coro):
    """Drive an async coordinator method to completion on the hass loop."""
    return hass.loop.run_until_complete(coro)


def _queries(aioclient_mock) -> list[dict[str, str]]:
    """Return each recorded request's query params as a plain dict."""
    return [dict(call[1].query) for call in aioclient_mock.mock_calls]


def _setter_queries(aioclient_mock) -> list[dict[str, str]]:
    """Recorded queries for setter commands only (drop the get_* read-backs)."""
    return [q for q in _queries(aioclient_mock) if not q["cmd"].startswith("get_")]


def _mock_setters(aioclient_mock) -> None:
    """Register OK stubs for every setter + the read-back getters.

    Each setter has a distinct ``cmd`` so a registered ``{"cmd": ...}`` matcher
    routes the request even with extra ``val`` / ``arg`` components present.
    """
    for cmd in (
        "center_frequency",
        "sample_rate",
        "ppm_error",
        "convert",
        "hop_interval",
        "gain",
    ):
        aioclient_mock.get(_CMD_URL, params={"cmd": cmd}, json={"result": "Ok"})
    # The setter path reconciles via _refresh_meta -> register its getters too.
    aioclient_mock.get(_CMD_URL, params={"cmd": "get_meta"}, json={"result": {}})
    aioclient_mock.get(_CMD_URL, params={"cmd": "get_gain"}, json={"result": "32.8"})
    aioclient_mock.get(_CMD_URL, params={"cmd": "get_ppm_error"}, json={"result": 2})


@pytest.fixture(autouse=True)
def on_connect_never_starts_itself():
    """Fail a test if handling a connect sets off handling another.

    Handling a connect sends receiver updates, so a mistake in what counts as a
    connect makes it start itself, without end, until memory runs out.
    """
    running = set()
    nested = []
    original = Rtl433Coordinator._on_connect

    async def _on_connect(self) -> None:
        if id(self) in running:
            nested.append(self.ws_url)
            return
        running.add(id(self))
        try:
            await original(self)
        finally:
            running.discard(id(self))

    with patch.object(Rtl433Coordinator, "_on_connect", _on_connect):
        yield
    assert nested == []


@pytest.fixture
async def coordinator(hass, receiver_entry_builder, aioclient_mock):
    """A coordinator wired to a managed receiver entry (no socket opened).

    Async + ``aioclient_mock`` so the client is constructed inside the loop
    with the mocked aiohttp session already patched in (the client captures
    the session at construction).
    """
    entry = receiver_entry_builder(availability_timeout=600)
    entry.add_to_hass(hass)
    return Rtl433Coordinator(
        hass,
        entry,
        host="rtl433.local",
        manage_settings=True,
        skip_keys={"model", "id", "channel", "subtype", "time", "mic"},
        # Pre-adopted so the "the event stream is undisturbed" assertions see the
        # frame land in the runtime state rather than the pending list.
        adopted_keys={"Acurite-606TX-42"},
    )


# --------------------------------------------------------------------------- #
# 1. Write path / command mapping (incl. gain auto on/off).                    #
# --------------------------------------------------------------------------- #
def test_write_path_command_mapping(hass, coordinator, aioclient_mock):
    """Each control write emits the exact /cmd and records desired state."""
    _mock_setters(aioclient_mock)
    coordinator._client.connected = True
    coordinator._was_connected = True  # already past the connect edge

    cases = [
        (
            "center_frequency",
            868.0,
            {"cmd": "center_frequency", "val": "868000000"},
        ),
        (KEY_SAMPLE_RATE, 1024000, {"cmd": "sample_rate", "val": "1024000"}),
        (KEY_PPM_ERROR, -3, {"cmd": "ppm_error", "val": "-3"}),
        # Conversion mode is stored as the integer ``convert`` val (what the
        # Select entity writes via conversion_label_to_val); 1 == "si".
        (KEY_CONVERSION_MODE, 1, {"cmd": "convert", "val": "1"}),
        (KEY_HOP_INTERVAL, 30, {"cmd": "hop_interval", "val": "30"}),
    ]
    with patch(DISPATCH):
        for field, value, expected in cases:
            aioclient_mock.mock_calls.clear()
            _run(hass, coordinator.set_sdr(field, value))
            setter = _setter_queries(aioclient_mock)
            assert setter, field
            assert setter[0] == expected, field
            assert coordinator.get_desired(field) == value
            assert coordinator.is_managed(field)


def test_write_path_gain_auto_on_sends_empty_arg(hass, coordinator, aioclient_mock):
    """Auto gain on sends gain with an explicit EMPTY arg (the auto sentinel)."""
    _mock_setters(aioclient_mock)
    coordinator._client.connected = True
    coordinator._was_connected = True  # already past the connect edge

    with patch(DISPATCH):
        _run(hass, coordinator.set_sdr(KEY_GAIN_AUTO, True))

    gain_calls = [q for q in _setter_queries(aioclient_mock) if q["cmd"] == "gain"]
    assert len(gain_calls) == 1
    # arg is present and empty; val is never set on the gain command.
    assert gain_calls[0] == {"cmd": "gain", "arg": ""}
    assert coordinator.get_desired(KEY_GAIN_AUTO) is True


def test_write_path_gain_db_when_auto_off_sends_db_arg(
    hass, coordinator, aioclient_mock
):
    """Auto gain off + a dB write sends gain with the formatted dB string arg."""
    _mock_setters(aioclient_mock)
    coordinator._client.connected = True
    coordinator._was_connected = True  # already past the connect edge

    with patch(DISPATCH):
        # Auto off first, then the dB value: the composed arg is the dB string.
        _run(hass, coordinator.set_sdr(KEY_GAIN_AUTO, False))
        aioclient_mock.mock_calls.clear()
        _run(hass, coordinator.set_sdr(KEY_GAIN_DB, 32.8))

    gain_calls = [q for q in _setter_queries(aioclient_mock) if q["cmd"] == "gain"]
    assert len(gain_calls) == 1
    assert gain_calls[0] == {"cmd": "gain", "arg": "32.8"}
    assert coordinator.get_desired(KEY_GAIN_DB) == 32.8
    assert coordinator.get_desired(KEY_GAIN_AUTO) is False

    # A clean integer dB trims the trailing .0 (gain_command_arg uses %g).
    aioclient_mock.mock_calls.clear()
    with patch(DISPATCH):
        _run(hass, coordinator.set_sdr(KEY_GAIN_DB, 40.0))
    gain_calls = [q for q in _setter_queries(aioclient_mock) if q["cmd"] == "gain"]
    assert gain_calls[0] == {"cmd": "gain", "arg": "40"}


# --------------------------------------------------------------------------- #
# 2. Adoption: normal, hop-mode, /cmd-down.                                    #
# --------------------------------------------------------------------------- #
def test_adoption_normal_populates_and_marks_managed(hass, coordinator):
    """A single-frequency meta is adopted: all fields populated + managed."""
    coordinator._client.meta = dict(_META_SINGLE)
    _run(hass, coordinator._adopt_from_server())

    # Center frequency IS adopted when not hopping (meta Hz -> desired MHz).
    assert coordinator.get_desired("center_frequency") == 433.92
    assert coordinator.is_managed("center_frequency")
    assert coordinator.get_desired(KEY_SAMPLE_RATE) == 250000
    assert coordinator.get_desired(KEY_PPM_ERROR) == 2
    assert coordinator.get_desired(KEY_HOP_INTERVAL) == 600
    # conversion_mode is read as its integer convert val (1 == "si").
    assert coordinator.get_desired(KEY_CONVERSION_MODE) == 1
    # gain "32.8" -> auto False + the parsed dB float.
    assert coordinator.get_desired(KEY_GAIN_AUTO) is False
    assert coordinator.get_desired(KEY_GAIN_DB) == 32.8
    assert coordinator.is_managed(KEY_GAIN_DB)


def test_adoption_hop_mode_skips_center_frequency(hass, coordinator):
    """A multi-frequency meta leaves center frequency unmanaged (hop guard)."""
    coordinator._client.meta = dict(_META_HOPPING)
    _run(hass, coordinator._adopt_from_server())

    assert coordinator.get_desired("center_frequency") is None
    assert not coordinator.is_managed("center_frequency")
    # Everything else is still adopted.
    assert coordinator.is_managed(KEY_SAMPLE_RATE)
    assert coordinator.is_managed(KEY_HOP_INTERVAL)
    assert coordinator.is_managed(KEY_GAIN_AUTO)


async def test_initial_frequency_seeds_over_adoption_on_first_connect(
    hass, receiver_entry_builder, hass_storage
):
    """An ``initial_center_frequency`` overrides adoption + is enforced as Hz."""
    entry = receiver_entry_builder(availability_timeout=600)
    entry.add_to_hass(hass)
    coordinator = Rtl433Coordinator(
        hass,
        entry,
        host="rtl433.local",
        manage_settings=True,
        initial_center_frequency=915.0,
    )
    coordinator._client.meta = dict(
        _META_SINGLE
    )  # would adopt 433.92 absent the override
    assert coordinator._desired == {}

    await coordinator._seed_desired_on_first_connect()

    # The setup choice (MHz) wins over the adopted value and is managed.
    assert coordinator.get_desired(KEY_CENTER_FREQUENCY) == 915.0
    assert coordinator.is_managed(KEY_CENTER_FREQUENCY)
    # Enforcement maps the MHz desired value to an integer-Hz command.
    assert coordinator._command_args(KEY_CENTER_FREQUENCY) == (
        "center_frequency",
        915000000,
        None,
    )
    # The seed was persisted (incl. the one-time flag), so a reload won't re-seed.
    assert sdr_store_key(receiver_id(entry)) in hass_storage
    assert coordinator._initial_freq_seeded is True


async def test_initial_frequency_wins_when_desired_already_populated(
    hass, receiver_entry_builder, hass_storage
):
    """Regression: the setup frequency wins even if desired state already exists.

    Reproduces the reported bug — a non-empty desired store (e.g. an adopted
    center frequency persisted by an earlier connect) previously caused the
    user's configured frequency to be dropped in favour of the server default.
    """
    entry = receiver_entry_builder(availability_timeout=600)
    entry.add_to_hass(hass)
    coordinator = Rtl433Coordinator(
        hass,
        entry,
        host="rtl433.local",
        manage_settings=True,
        initial_center_frequency=915.0,
    )
    # A prior connect already adopted + persisted the server's 433.92 MHz default.
    coordinator._desired = {KEY_CENTER_FREQUENCY: 433.92}
    coordinator._managed = {KEY_CENTER_FREQUENCY}
    coordinator._initial_freq_seeded = False
    coordinator._client.meta = dict(_META_SINGLE)

    await coordinator._seed_desired_on_first_connect()

    # The configured setup value wins over the already-present adopted value.
    assert coordinator.get_desired(KEY_CENTER_FREQUENCY) == 915.0
    assert coordinator.is_managed(KEY_CENTER_FREQUENCY)
    assert coordinator._initial_freq_seeded is True


async def test_initial_frequency_seeded_once_preserves_user_change(
    hass, receiver_entry_builder, hass_storage
):
    """Once consumed, the one-time seed never overwrites a later user change."""
    entry = receiver_entry_builder(availability_timeout=600)
    entry.add_to_hass(hass)
    coordinator = Rtl433Coordinator(
        hass,
        entry,
        host="rtl433.local",
        manage_settings=True,
        initial_center_frequency=915.0,
    )
    # The user has since changed the frequency via the control; seed is consumed.
    coordinator._desired = {KEY_CENTER_FREQUENCY: 868.0}
    coordinator._managed = {KEY_CENTER_FREQUENCY}
    coordinator._initial_freq_seeded = True
    coordinator._client.meta = dict(_META_SINGLE)

    await coordinator._seed_desired_on_first_connect()

    # The user's value survives the (re)connect; the setup seed does not re-fire.
    assert coordinator.get_desired(KEY_CENTER_FREQUENCY) == 868.0


class _FakeServer:
    """The parts of rtl_433 that a frequency command changes.

    Setting one frequency replaces the whole hop list and ends hopping
    (``set_center_freq`` in rtl_433's ``r_api.c``). Only a restart, which reads
    the config again, brings the list back.
    """

    def __init__(self, *configured: float) -> None:
        self.configured = [int(mhz * 1_000_000) for mhz in configured]
        self.answers = True
        self.restart()

    def restart(self) -> None:
        self.frequencies = list(self.configured)
        self.ppm = 0

    def connect(self, coordinator) -> None:
        """Answer this coordinator's ``/cmd`` requests."""
        client = coordinator._client

        async def _refresh_meta() -> None:
            if self.answers:
                client.meta = {
                    **client.meta,
                    **_META_SINGLE,
                    "center_frequency": self.frequencies[0],
                    "frequencies": list(self.frequencies),
                }

        async def _send_cmd(command, *, val=None, arg=None) -> bool:
            if command == "center_frequency":
                self.frequencies = [val]
            if command == "ppm_error":
                self.ppm = val
            return True

        client.refresh_meta = _refresh_meta
        client._send_cmd = _send_cmd


def _managed_coordinator(hass, entry, initial=433.92):
    """Return a coordinator as setup builds it, 433.92 being the form's default."""
    return Rtl433Coordinator(
        hass,
        entry,
        host="rtl433.local",
        manage_settings=True,
        initial_center_frequency=initial,
    )


async def test_a_hopping_server_keeps_hopping(
    hass, receiver_entry_builder, hass_storage, caplog
):
    """Regression for #211: setup's default frequency ended hopping for good."""
    entry = receiver_entry_builder()
    entry.add_to_hass(hass)
    server = _FakeServer(433.92, 915)
    coordinator = _managed_coordinator(hass, entry)
    server.connect(coordinator)

    with caplog.at_level("INFO", logger="custom_components.rtl_433"):
        await coordinator._on_connect()
        await coordinator._on_connect()

    # Said once, because the frequency the user may have entered is not used.
    assert caplog.messages == [
        "rtl_433 at ws://rtl433.local:8433/ws hops between frequencies; not "
        "applying the initial frequency of 433.92 MHz"
    ]
    assert server.frequencies == [433920000, 915000000]
    assert not coordinator.is_managed(KEY_CENTER_FREQUENCY)
    # Everything else is managed as usual.
    assert coordinator.is_managed(KEY_SAMPLE_RATE)

    # The choice was made at setup, so it does not take effect months later, when
    # the server's config is changed to a single frequency.
    server.configured = [868000000]
    server.restart()
    after_restart = _managed_coordinator(hass, entry)
    server.connect(after_restart)
    await after_restart.async_load_desired_state()
    await after_restart._on_connect()
    assert server.frequencies == [868000000]


async def test_hopping_comes_back_when_an_affected_server_restarts(
    hass, receiver_entry_builder
):
    """A stored frequency is not sent to a server that has started hopping.

    That is the state #211 left behind. What the server said before the restart
    is still in ``meta`` at this point, and has to be ignored.
    """
    entry = receiver_entry_builder()
    entry.add_to_hass(hass)
    server = _FakeServer(433.92, 915)
    server.frequencies = [433920000]
    coordinator = _managed_coordinator(hass, entry)
    server.connect(coordinator)
    coordinator._desired = {KEY_CENTER_FREQUENCY: 433.92, KEY_PPM_ERROR: 7}
    coordinator._managed = {KEY_CENTER_FREQUENCY, KEY_PPM_ERROR}
    coordinator._initial_freq_seeded = True
    await coordinator._on_connect()
    assert server.frequencies == [433920000]

    server.restart()
    await coordinator._on_connect()

    assert server.frequencies == [433920000, 915000000]
    # The other settings are still put back.
    assert server.ppm == 7


async def test_no_frequency_is_sent_until_the_server_says_whether_it_hops(
    hass, receiver_entry_builder
):
    """Ending hopping cannot be undone from here, so a guess is not good enough."""
    entry = receiver_entry_builder()
    entry.add_to_hass(hass)
    server = _FakeServer(433.92)
    coordinator = _managed_coordinator(hass, entry, initial=868.3)
    server.connect(coordinator)

    server.answers = False
    await coordinator._on_connect()
    assert server.frequencies == [433920000]
    assert coordinator._initial_freq_seeded is False

    # Once it answers, the setup choice applies, and so does everything else.
    server.answers = True
    await coordinator._on_connect()
    assert server.frequencies == [868300000]
    assert coordinator.is_managed(KEY_SAMPLE_RATE)

    # An old answer is no answer: the server may have been set to hop since.
    server.configured = [433920000, 915000000]
    server.restart()
    server.answers = False
    await coordinator._on_connect()
    assert server.frequencies == [433920000, 915000000]


async def test_a_reconnect_does_not_show_a_hopping_server_as_not_hopping(
    hass, receiver_entry_builder
):
    """The controls and the sample-rate repair read ``frequencies`` from ``meta``.

    Without it they take the server for a single-frequency one: the center
    frequency control becomes usable, and using it ends hopping.
    """
    entry = receiver_entry_builder()
    entry.add_to_hass(hass)
    server = _FakeServer(433.92, 915)
    coordinator = _managed_coordinator(hass, entry)
    server.connect(coordinator)
    await coordinator._on_connect()

    server.answers = False
    await coordinator._on_connect()

    available = SDR_SETTINGS_BY_KEY[KEY_CENTER_FREQUENCY].available
    assert available(coordinator.meta) is False
    assert coordinator._hopping() is None


async def test_nothing_is_adopted_from_an_answer_of_the_previous_connection(
    hass, receiver_entry_builder
):
    """A periodic refresh can fill ``meta`` after the first adoption failed."""
    entry = receiver_entry_builder()
    entry.add_to_hass(hass)
    server = _FakeServer(433.92, 915)
    coordinator = _managed_coordinator(hass, entry, initial=None)
    server.connect(coordinator)
    server.answers = False
    await coordinator._on_connect()
    server.answers = True
    await coordinator._refresh_meta()

    server.answers = False
    await coordinator._on_connect()
    assert coordinator._desired == {}

    server.answers = True
    await coordinator._on_connect()
    assert coordinator.is_managed(KEY_SAMPLE_RATE)
    assert not coordinator.is_managed(KEY_CENTER_FREQUENCY)


async def test_a_partial_answer_is_not_adopted(hass, coordinator):
    """Adopting only the gain would keep the rest from ever being adopted."""
    coordinator._client.meta = {"gain": "32.8", "ppm_error": 2}

    await coordinator._adopt_from_server()

    assert coordinator._desired == {}


async def _receiver_update(coordinator) -> list[str]:
    """Send a receiver update, run the tasks it starts, and return their names.

    Each task runs once, here, instead of in the background. Applying the settings
    sends another update, so a mistake in what starts a task would otherwise keep
    the test running forever.
    """
    tasks = []

    def _create(hass, coro, name) -> None:
        assert hass is coordinator.hass
        tasks.append((coro, name))

    with patch.object(coordinator.entry, "async_create_background_task", _create):
        coordinator._emit_receiver_update()
        started = list(tasks)
        for coro, _name in started:
            await coro
    for coro, _name in tasks[len(started) :]:
        coro.close()
    assert tasks == started
    return [name for _coro, name in started]


async def test_a_reconnect_after_no_answer_applies_the_settings_once(
    hass, receiver_entry_builder
):
    """The refresh on reconnect sends an update of its own, which must not count."""
    entry = receiver_entry_builder()
    entry.add_to_hass(hass)
    server = _FakeServer(433.92)
    coordinator = _managed_coordinator(hass, entry)
    server.connect(coordinator)
    coordinator._client.connected = True
    server.answers = False
    assert len(await _receiver_update(coordinator)) == 1
    coordinator._client.connected = False
    assert await _receiver_update(coordinator) == []

    # The client reports every refresh, before the refresh returns.
    server.answers = True
    refresh = coordinator._client.refresh_meta

    async def _refresh_and_report() -> None:
        assert coordinator._sdr_incomplete is False
        await refresh()
        coordinator._emit_receiver_update()

    coordinator._client.refresh_meta = _refresh_and_report
    coordinator._client.connected = True

    # ``_receiver_update`` fails if a second task starts.
    assert len(await _receiver_update(coordinator)) == 1
    assert server.frequencies == [433920000]


@pytest.mark.parametrize("hops", [False, True])
async def test_a_frequency_left_out_on_connect_is_sent_once_the_server_answers(
    hass, receiver_entry_builder, hops
):
    """One missed answer does not leave the radio on the wrong frequency."""
    entry = receiver_entry_builder()
    entry.add_to_hass(hass)
    server = _FakeServer(433.92)
    coordinator = _managed_coordinator(hass, entry, initial=868.3)
    server.connect(coordinator)
    await coordinator._on_connect()
    assert server.frequencies == [868300000]
    task_name = f"rtl_433 sdr adopt {entry.entry_id}"

    # rtl_433 restarts, and misses the question on reconnect.
    if hops:
        server.configured = [433920000, 915000000]
    server.restart()
    server.answers = False
    coordinator._client.connected = True
    assert await _receiver_update(coordinator) == [task_name]
    assert server.frequencies == server.configured
    # An update that says nothing about the frequencies changes nothing.
    assert await _receiver_update(coordinator) == []

    # The periodic refresh gets through.
    server.answers = True
    await coordinator._refresh_meta()
    assert await _receiver_update(coordinator) == [task_name]
    assert coordinator._sdr_incomplete is False
    assert server.frequencies == (server.configured if hops else [868300000])

    # Only once: a refresh is not a reason to overrule the server.
    await coordinator._refresh_meta()
    assert await _receiver_update(coordinator) == []


async def test_a_single_frequency_still_survives_a_server_restart(
    hass, receiver_entry_builder
):
    """The setup choice is applied again when rtl_433 forgets it."""
    entry = receiver_entry_builder()
    entry.add_to_hass(hass)
    server = _FakeServer(433.92)
    coordinator = _managed_coordinator(hass, entry, initial=868.3)
    server.connect(coordinator)
    await coordinator._on_connect()
    server.restart()

    await coordinator._on_connect()

    assert server.frequencies == [868300000]


def test_adoption_cmd_down_adopts_nothing(hass, coordinator, aioclient_mock):
    """An empty meta (/cmd hidden) adopts nothing, issues nothing, never raises."""
    # The full connect path: getters all 500 -> meta stays empty.
    aioclient_mock.get(_CMD_URL, status=500)
    coordinator._client.connected = True
    coordinator._was_connected = True  # already past the connect edge

    with patch(DISPATCH):
        _run(hass, coordinator._refresh_meta())  # populates nothing
        # Adoption against the empty meta must be a quiet no-op.
        _run(hass, coordinator._adopt_from_server())
        # Enforcement over an empty managed-set issues nothing.
        _run(hass, coordinator._enforce_all())

    assert coordinator.meta == {}
    assert coordinator.get_desired("center_frequency") is None
    assert not coordinator.is_managed(KEY_GAIN_AUTO)
    # No setter command was issued (only the failed getters were attempted).
    assert _setter_queries(aioclient_mock) == []


# --------------------------------------------------------------------------- #
# 3. Reconnect enforcement replays all managed fields on each connect.         #
# --------------------------------------------------------------------------- #
def test_enforcement_replays_all_managed_on_each_connect(
    hass, coordinator, aioclient_mock
):
    """Two successive enforce passes each replay every managed field once."""
    _mock_setters(aioclient_mock)
    coordinator._client.connected = True
    coordinator._was_connected = True  # already past the connect edge
    coordinator._client.meta = dict(_META_SINGLE)
    # Seed desired state directly (as adoption / the Store would).
    coordinator._desired = {
        "center_frequency": 433.92,
        KEY_SAMPLE_RATE: 250000,
        KEY_PPM_ERROR: 2,
        KEY_CONVERSION_MODE: 1,
        KEY_HOP_INTERVAL: 600,
        KEY_GAIN_DB: 32.8,
        KEY_GAIN_AUTO: False,
    }
    coordinator._managed = set(coordinator._desired)

    expected = {
        "center_frequency": {"cmd": "center_frequency", "val": "433920000"},
        "sample_rate": {"cmd": "sample_rate", "val": "250000"},
        "ppm_error": {"cmd": "ppm_error", "val": "2"},
        "convert": {"cmd": "convert", "val": "1"},
        "hop_interval": {"cmd": "hop_interval", "val": "600"},
        "gain": {"cmd": "gain", "arg": "32.8"},
    }

    for _connect in range(2):
        aioclient_mock.mock_calls.clear()
        with patch(DISPATCH):
            _run(hass, coordinator._enforce_all())
        by_cmd = {q["cmd"]: q for q in _setter_queries(aioclient_mock)}
        # Every managed field replayed; gain emitted exactly once.
        assert by_cmd == expected
        gain_count = sum(
            1 for q in _setter_queries(aioclient_mock) if q["cmd"] == "gain"
        )
        assert gain_count == 1


def test_enforce_all_reconciles_meta_and_emits(hass, coordinator, aioclient_mock):
    """After replaying the managed fields, ``_enforce_all`` re-reads meta + emits.

    Regression: a first-connect seed sent ``center_frequency`` but never refreshed
    ``self.meta``, so the receiver's actual-frequency sensor kept showing the stale
    pre-enforce value until the next 60s tick. The post-replay read-back now
    converges it immediately (and the emit repaints the controls).
    """
    # The server reports the newly-applied 915 MHz on the post-enforce read-back.
    aioclient_mock.get(
        _CMD_URL,
        params={"cmd": "get_meta"},
        json={"result": {"center_frequency": 915000000, "samp_rate": 250000}},
    )
    aioclient_mock.get(_CMD_URL, params={"cmd": "get_gain"}, json={"result": "32.8"})
    aioclient_mock.get(_CMD_URL, params={"cmd": "get_ppm_error"}, json={"result": 2})
    aioclient_mock.get(
        _CMD_URL, params={"cmd": "center_frequency"}, json={"result": "Ok"}
    )
    coordinator._client.connected = True
    coordinator._was_connected = True  # already past the connect edge
    coordinator._client.meta = {
        "center_frequency": 433920000,
        "frequencies": [433920000],
    }  # stale connect-time snapshot
    coordinator._desired = {"center_frequency": 915.0}
    coordinator._managed = {"center_frequency"}

    with patch(DISPATCH) as dispatch:
        _run(hass, coordinator._enforce_all())

    # The setter was sent in Hz and meta converged to the server's new value.
    by_cmd = {q["cmd"]: q for q in _setter_queries(aioclient_mock)}
    assert by_cmd["center_frequency"] == {"cmd": "center_frequency", "val": "915000000"}
    assert coordinator.meta["center_frequency"] == 915000000
    # A receiver update was emitted so the sensor/controls repaint without waiting.
    assert dispatch.called


def test_enforce_all_no_managed_skips_meta_reconcile(hass, coordinator, aioclient_mock):
    """With nothing managed there is no read-back (the connect refresh already ran)."""
    aioclient_mock.get(_CMD_URL, params={"cmd": "get_meta"}, json={"result": {}})
    coordinator._client.connected = True
    coordinator._was_connected = True  # already past the connect edge
    coordinator._desired = {}
    coordinator._managed = set()

    with patch(DISPATCH):
        _run(hass, coordinator._enforce_all())

    # No /cmd of any kind was issued (no setters, no read-back getters).
    assert _queries(aioclient_mock) == []


# --------------------------------------------------------------------------- #
# 4. Store persistence across reload / recreate.                              #
# --------------------------------------------------------------------------- #
async def test_store_persistence_across_recreate(
    hass, receiver_entry_builder, hass_storage
):
    """A written desired state is restored from the Store on a fresh coordinator."""
    entry = receiver_entry_builder(availability_timeout=600)
    entry.add_to_hass(hass)

    first = Rtl433Coordinator(hass, entry, host="rtl433.local", manage_settings=True)
    first._desired = {"center_frequency": 868.0, KEY_GAIN_AUTO: True}
    first._managed = {"center_frequency", KEY_GAIN_AUTO}
    await first._persist_desired()

    # The payload landed in the per-receiver Store key.
    assert sdr_store_key(receiver_id(entry)) in hass_storage

    # A brand-new coordinator (as a reload would build) loads from the Store —
    # NOT by re-adopting (its meta is empty, so adoption would yield nothing).
    second = Rtl433Coordinator(hass, entry, host="rtl433.local", manage_settings=True)
    assert second.get_desired("center_frequency") is None  # not loaded yet
    await second.async_load_desired_state()
    assert second.get_desired("center_frequency") == 868.0
    assert second.get_desired(KEY_GAIN_AUTO) is True
    assert second.is_managed("center_frequency")
    assert second.is_managed(KEY_GAIN_AUTO)


async def test_store_wiped_when_management_off(
    hass, receiver_entry_builder, hass_storage
):
    """Loading with management off removes the Store and clears desired state."""
    entry = receiver_entry_builder(availability_timeout=600)
    entry.add_to_hass(hass)

    managed = Rtl433Coordinator(hass, entry, host="rtl433.local", manage_settings=True)
    managed._desired = {"center_frequency": 868.0}
    managed._managed = {"center_frequency"}
    await managed._persist_desired()
    assert sdr_store_key(receiver_id(entry)) in hass_storage

    off = Rtl433Coordinator(hass, entry, host="rtl433.local", manage_settings=False)
    await off.async_load_desired_state()
    assert off.get_desired("center_frequency") is None
    assert off._managed == set()
    assert sdr_store_key(receiver_id(entry)) not in hass_storage


def _seed_store(hass_storage, entry_id, *, version, values, managed):
    """Pre-seed the per-receiver SDR Store with an on-disk payload at ``version``."""
    hass_storage[sdr_store_key(entry_id)] = {
        "version": version,
        "data": {"values": values, "managed": managed},
    }


async def test_store_migration_v1_hz_to_mhz(hass, receiver_entry_builder, hass_storage):
    """A version-1 payload's center frequency is migrated Hz -> MHz on load."""
    entry = receiver_entry_builder(availability_timeout=600)
    entry.add_to_hass(hass)
    _seed_store(
        hass_storage,
        receiver_id(entry),
        version=1,
        values={"center_frequency": 433920000},
        managed=["center_frequency"],
    )

    coordinator = Rtl433Coordinator(
        hass, entry, host="rtl433.local", manage_settings=True
    )
    await coordinator.async_load_desired_state()

    assert coordinator.get_desired("center_frequency") == 433.92
    assert coordinator.is_managed("center_frequency")


async def test_store_migration_v2_value_unchanged(
    hass, receiver_entry_builder, hass_storage
):
    """An already-current (version-2) MHz value is loaded as-is (no re-division)."""
    entry = receiver_entry_builder(availability_timeout=600)
    entry.add_to_hass(hass)
    _seed_store(
        hass_storage,
        receiver_id(entry),
        version=2,
        values={"center_frequency": 433.92},
        managed=["center_frequency"],
    )

    coordinator = Rtl433Coordinator(
        hass, entry, host="rtl433.local", manage_settings=True
    )
    await coordinator.async_load_desired_state()

    assert coordinator.get_desired("center_frequency") == 433.92


async def test_store_migration_v1_without_center_frequency(
    hass, receiver_entry_builder, hass_storage
):
    """A version-1 payload lacking center_frequency migrates other fields untouched."""
    entry = receiver_entry_builder(availability_timeout=600)
    entry.add_to_hass(hass)
    _seed_store(
        hass_storage,
        receiver_id(entry),
        version=1,
        values={KEY_SAMPLE_RATE: 250000, KEY_GAIN_AUTO: True},
        managed=[KEY_SAMPLE_RATE, KEY_GAIN_AUTO],
    )

    coordinator = Rtl433Coordinator(
        hass, entry, host="rtl433.local", manage_settings=True
    )
    await coordinator.async_load_desired_state()

    assert coordinator.get_desired("center_frequency") is None
    assert coordinator.get_desired(KEY_SAMPLE_RATE) == 250000
    assert coordinator.get_desired(KEY_GAIN_AUTO) is True


# --------------------------------------------------------------------------- #
# Center-frequency registry setting: MHz read / Hz to_command round-trip.      #
# --------------------------------------------------------------------------- #
def test_center_frequency_setting_mhz_round_trip():
    """``read`` converts meta Hz -> MHz; ``to_command`` converts MHz -> integer Hz."""
    cf = SDR_SETTINGS_BY_KEY[KEY_CENTER_FREQUENCY]

    assert cf.read({"center_frequency": 915_000_000}) == 915.0
    assert cf.read({"center_frequency": 433_920_000}) == 433.92

    for mhz, hz in ((915.0, 915_000_000), (433.92, 433_920_000), (868.3, 868_300_000)):
        sent = cf.to_command(mhz)
        assert sent == hz
        assert isinstance(sent, int)


# --------------------------------------------------------------------------- #
# 5. Toggle gating + suppression (integration).                               #
# --------------------------------------------------------------------------- #
@pytest.fixture(autouse=True)
def _no_socket():
    """Stub the connect loop so integration setups never open a real socket."""

    async def _noop(self) -> None:
        return None

    with patch.object(Rtl433Client, "start", _noop):
        yield


async def _setup_receiver(hass, receiver_entry_builder, **kwargs):
    """Set up a single receiver entry and return it."""
    receiver = receiver_entry_builder(availability_timeout=600, **kwargs)
    receiver.add_to_hass(hass)
    assert await hass.config_entries.async_setup(receiver.entry_id)
    await hass.async_block_till_done()
    return receiver


# (entry_suffix, platform) for the seven control entities.
_CONTROLS = (
    ("center_frequency", "number"),
    ("sample_rate", "number"),
    ("ppm_error", "number"),
    ("gain", "number"),
    ("hop_interval", "number"),
    ("conversion_mode", "select"),
    ("gain_auto", "switch"),
)


async def test_controls_present_and_config_category_when_managed(
    hass, receiver_entry_builder
):
    """Managed mode registers every control with EntityCategory.CONFIG."""
    receiver = await _setup_receiver(hass, receiver_entry_builder)  # managed by default
    ent_reg = er.async_get(hass)

    for suffix, platform in _CONTROLS:
        eid = ent_reg.async_get_entity_id(
            platform, DOMAIN, f"{receiver_scope(receiver)}:{suffix}"
        )
        assert eid is not None, (platform, suffix)
        assert ent_reg.async_get(eid).entity_category is EntityCategory.CONFIG


async def test_center_and_hop_availability_track_frequencies(
    hass, receiver_entry_builder
):
    """Center frequency and hop interval availability track the hop mode.

    Single frequency: center frequency is controllable, hop interval is inert
    (unavailable). Hopping (>1 frequency): hop interval applies, while pinning a
    single center frequency would break hopping, so that control is hidden.
    """
    receiver = await _setup_receiver(hass, receiver_entry_builder)  # managed by default
    coordinator = hass.data[DOMAIN][receiver.entry_id]
    ent_reg = er.async_get(hass)

    def num_state(suffix):
        eid = ent_reg.async_get_entity_id(
            "number", DOMAIN, f"{receiver_scope(receiver)}:{suffix}"
        )
        assert eid is not None, suffix
        return hass.states.get(eid).state

    # Single frequency -> center frequency available, hop interval hidden.
    coordinator._client.meta = dict(_META_SINGLE)
    async_dispatcher_send(hass, signal_receiver_update(receiver.entry_id))
    await hass.async_block_till_done()
    assert num_state("center_frequency") != STATE_UNAVAILABLE
    assert num_state("hop_interval") == STATE_UNAVAILABLE

    # Hopping -> hop interval available, center frequency hidden.
    coordinator._client.meta = dict(_META_HOPPING)
    async_dispatcher_send(hass, signal_receiver_update(receiver.entry_id))
    await hass.async_block_till_done()
    assert num_state("hop_interval") != STATE_UNAVAILABLE
    assert num_state("center_frequency") == STATE_UNAVAILABLE


async def test_select_entity_writes_convert_int_command(
    hass, receiver_entry_builder, aioclient_mock
):
    """Selecting via the Select entity sends ``convert val=<int>`` and repaints.

    Regression guard: the desired value, the registry's ``to_command``, and the
    Select entity must all agree that ``conversion_mode`` is the integer
    ``convert`` val — a label/int mismatch previously raised when an option was
    selected through the real entity.
    """
    _mock_setters(aioclient_mock)
    receiver = await _setup_receiver(hass, receiver_entry_builder)  # managed by default
    coordinator = hass.data[DOMAIN][receiver.entry_id]
    coordinator._client.connected = True
    coordinator._was_connected = True  # already past the connect edge

    eid = er.async_get(hass).async_get_entity_id(
        "select", DOMAIN, f"{receiver_scope(receiver)}:conversion_mode"
    )
    assert eid is not None

    aioclient_mock.mock_calls.clear()
    await hass.services.async_call(
        "select",
        "select_option",
        {"entity_id": eid, "option": "customary"},
        blocking=True,
    )
    await hass.async_block_till_done()

    convert = [q for q in _setter_queries(aioclient_mock) if q["cmd"] == "convert"]
    assert convert == [{"cmd": "convert", "val": "2"}]
    assert coordinator.get_desired(KEY_CONVERSION_MODE) == 2
    assert hass.states.get(eid).state == "customary"


async def test_no_controls_and_no_cmd_when_unmanaged(
    hass, receiver_entry_builder, aioclient_mock
):
    """Unmanaged mode registers no controls and issues no /cmd at setup."""
    receiver = await _setup_receiver(
        hass, receiver_entry_builder, options={CONF_MANAGE_SETTINGS: False}
    )
    ent_reg = er.async_get(hass)

    for suffix, platform in _CONTROLS:
        assert (
            ent_reg.async_get_entity_id(
                platform, DOMAIN, f"{receiver_scope(receiver)}:{suffix}"
            )
            is None
        ), (platform, suffix)

    # The stubbed connect loop never runs, but to be explicit: no setter /cmd was
    # issued during setup (the coordinator left the server untouched).
    assert _setter_queries(aioclient_mock) == []


# --------------------------------------------------------------------------- #
# 6. Reload-on-toggle vs live-apply.                                          #
# --------------------------------------------------------------------------- #
async def test_toggle_manage_settings_triggers_reload(hass, receiver_entry_builder):
    """Flipping CONF_MANAGE_SETTINGS in options reloads the entry."""
    receiver = await _setup_receiver(hass, receiver_entry_builder)  # managed -> True

    with patch.object(
        hass.config_entries, "async_reload", wraps=hass.config_entries.async_reload
    ) as reload:
        hass.config_entries.async_update_entry(
            receiver, options={CONF_MANAGE_SETTINGS: False}
        )
        await hass.async_block_till_done()

    reload.assert_called_once_with(receiver.entry_id)


async def test_timeout_change_applied_live_no_reload(hass, receiver_entry_builder):
    """A timeout-only options change applies live without reloading the entry."""
    receiver = await _setup_receiver(hass, receiver_entry_builder)
    coordinator = hass.data[DOMAIN][receiver.entry_id]

    with patch.object(hass.config_entries, "async_reload") as reload:
        hass.config_entries.async_update_entry(
            receiver,
            options={
                CONF_AVAILABILITY_TIMEOUT: 123,
                # manage_settings unchanged -> no reload.
                CONF_MANAGE_SETTINGS: True,
            },
        )
        await hass.async_block_till_done()

    reload.assert_not_called()
    # The live value was pushed straight into the running coordinator.
    assert coordinator.availability_timeout == 123


# --------------------------------------------------------------------------- #
# 7. Failure isolation + serialization.                                       #
# --------------------------------------------------------------------------- #
def test_write_failure_keeps_desired_value(hass, coordinator, aioclient_mock):
    """A failing setter /cmd during a write leaves the desired value intact."""
    # The setter 500s; the read-back getters still succeed (empty meta).
    aioclient_mock.get(_CMD_URL, params={"cmd": "center_frequency"}, status=500)
    aioclient_mock.get(_CMD_URL, params={"cmd": "get_meta"}, json={"result": {}})
    aioclient_mock.get(_CMD_URL, params={"cmd": "get_gain"}, json={"result": "32.8"})
    aioclient_mock.get(_CMD_URL, params={"cmd": "get_ppm_error"}, json={"result": 2})
    coordinator._client.connected = True
    coordinator._was_connected = True  # already past the connect edge

    with patch(DISPATCH):
        # Must not raise even though the send fails.
        _run(hass, coordinator.set_sdr("center_frequency", 868.0))

    # The desired value + managed flag survive the failed send.
    assert coordinator.get_desired("center_frequency") == 868.0
    assert coordinator.is_managed("center_frequency")


def test_enforcement_failure_keeps_desired_and_event_stream_works(
    hass, coordinator, aioclient_mock
):
    """A failed enforcement keeps desired state; a normal event still processes."""
    aioclient_mock.get(_CMD_URL, status=500)  # every /cmd fails
    coordinator._client.connected = True
    coordinator._was_connected = True  # already past the connect edge
    coordinator._desired = {"center_frequency": 868.0, KEY_GAIN_AUTO: True}
    coordinator._managed = {"center_frequency", KEY_GAIN_AUTO}

    with patch(DISPATCH):
        # Enforcement swallows the failures and never raises.
        _run(hass, coordinator._enforce_all())

    # Desired state is retained despite every send failing.
    assert coordinator.get_desired("center_frequency") == 868.0
    assert coordinator.is_managed(KEY_GAIN_AUTO)

    # A normal device event fed afterwards is still processed (stream undisturbed).
    with patch(DISPATCH) as dispatch:
        coordinator._client._process_event(
            {"model": "Acurite-606TX", "id": 42, "temperature_C": 21.4}
        )
    assert "Acurite-606TX-42" in coordinator.devices
    # Count the device fan-out specifically rather than every dispatch. Since
    # pyrtl_433 0.4.0 the client also fires ``on_hub_update`` the first time it
    # observes the server's event ``time`` resolution -- here the frame carries no
    # ``time`` at all, so the resolution resolves to UNUSABLE and that first
    # observation reaches ``_emit_receiver_update``. It is receiver state changing, not a
    # second delivery of this device's event, and this test is about the event
    # stream surviving a failed enforcement.
    device_signals = [
        call
        for call in dispatch.call_args_list
        if call.args[1].startswith("rtl_433_device_update")
    ]
    assert len(device_signals) == 1


# The ``/cmd`` issuance lock that serializes a user write against a reconnect
# enforcement replay now lives inside :class:`pyrtl_433.Rtl433Client` (its own
# ``_cmd_lock``) and is verified in the library's own test-suite, so the
# coordinator no longer owns that serialization to test here.


# --------------------------------------------------------------------------- #
# Desired-state load: the parts the round-trip tests never observe.             #
# --------------------------------------------------------------------------- #
# The store tests above write a payload and read it back, which proves the happy
# path but leaves the edges untouched: an absent store, a payload predating a
# field, and whether the load copies or aliases what it read.


async def test_load_with_no_store_yields_empty_state(
    hass, receiver_entry_builder, hass_storage
):
    """A receiver that has never persisted loads empty rather than failing.

    ``async_load`` returns ``None`` for an absent store, so the fallback is what
    keeps every subsequent ``.get`` on the payload from raising.
    """
    entry = receiver_entry_builder(availability_timeout=600)
    entry.add_to_hass(hass)
    assert sdr_store_key(receiver_id(entry)) not in hass_storage

    coordinator = Rtl433Coordinator(
        hass, entry, host="rtl433.local", manage_settings=True
    )
    await coordinator.async_load_desired_state()

    assert coordinator._desired == {}
    assert coordinator._managed == set()
    assert coordinator._initial_freq_seeded is False


async def test_load_restores_the_initial_frequency_seeded_flag(
    hass, receiver_entry_builder, hass_storage
):
    """The seed-once flag survives a reload, so the seed is not re-applied.

    Without it a restart would re-seed ``initial_center_frequency`` over a value
    the user has since changed, which is the bug the flag exists to prevent.
    """
    entry = receiver_entry_builder(availability_timeout=600)
    entry.add_to_hass(hass)

    first = Rtl433Coordinator(hass, entry, host="rtl433.local", manage_settings=True)
    first._desired = {KEY_CENTER_FREQUENCY: 868.0}
    first._managed = {KEY_CENTER_FREQUENCY}
    first._initial_freq_seeded = True
    await first._persist_desired()

    second = Rtl433Coordinator(hass, entry, host="rtl433.local", manage_settings=True)
    await second.async_load_desired_state()
    assert second._initial_freq_seeded is True


async def test_load_treats_a_store_without_the_seeded_flag_as_unseeded(
    hass, receiver_entry_builder, hass_storage
):
    """Stores written before the flag existed must read as not-yet-seeded.

    Defaulting the other way would suppress the seed on every pre-existing receiver.
    """
    entry = receiver_entry_builder(availability_timeout=600)
    entry.add_to_hass(hass)
    hass_storage[sdr_store_key(receiver_id(entry))] = {
        "version": SDR_STORE_VERSION,
        "data": {"values": {KEY_CENTER_FREQUENCY: 868.0}, "managed": []},
    }

    coordinator = Rtl433Coordinator(
        hass, entry, host="rtl433.local", manage_settings=True
    )
    await coordinator.async_load_desired_state()
    assert coordinator._initial_freq_seeded is False


async def test_management_off_also_clears_the_seeded_flag(
    hass, receiver_entry_builder, hass_storage
):
    """Turning management off resets the seed so a re-enable seeds again.

    The Store is removed for the same reason; leaving the flag set would mean a
    re-enabled receiver adopts the server's frequency and never applies the
    configured initial one.
    """
    entry = receiver_entry_builder(availability_timeout=600)
    entry.add_to_hass(hass)

    managed = Rtl433Coordinator(hass, entry, host="rtl433.local", manage_settings=True)
    managed._desired = {KEY_CENTER_FREQUENCY: 868.0}
    managed._managed = {KEY_CENTER_FREQUENCY}
    managed._initial_freq_seeded = True
    await managed._persist_desired()

    off = Rtl433Coordinator(hass, entry, host="rtl433.local", manage_settings=False)
    off._initial_freq_seeded = True
    await off.async_load_desired_state()
    assert off._initial_freq_seeded is False


async def test_loaded_state_is_a_copy_not_a_view_of_the_payload(
    hass, receiver_entry_builder, hass_storage
):
    """Writing a field after load must not mutate what is still on disk.

    The load copies into new containers; aliasing the payload would let an
    in-memory edit reach the Store without a save, so a failed persist would
    still look applied.
    """
    entry = receiver_entry_builder(availability_timeout=600)
    entry.add_to_hass(hass)

    first = Rtl433Coordinator(hass, entry, host="rtl433.local", manage_settings=True)
    first._desired = {KEY_CENTER_FREQUENCY: 868.0}
    first._managed = {KEY_CENTER_FREQUENCY}
    await first._persist_desired()
    stored = hass_storage[sdr_store_key(receiver_id(entry))]["data"]

    second = Rtl433Coordinator(hass, entry, host="rtl433.local", manage_settings=True)
    await second.async_load_desired_state()
    second._desired[KEY_SAMPLE_RATE] = 250000
    second._managed.add(KEY_SAMPLE_RATE)

    assert KEY_SAMPLE_RATE not in stored["values"]
    assert KEY_SAMPLE_RATE not in stored["managed"]


# --------------------------------------------------------------------------- #
# Gain composition: one command built from two desired keys.                     #
# --------------------------------------------------------------------------- #
# The write-path tests reach this through `_command_args`, which fixes both
# inputs at once. These pin the composition itself: which desired key feeds
# which argument, and what an absent or non-bool `gain_auto` means.


def _coordinator(hass, receiver_entry_builder, desired):
    entry = receiver_entry_builder(availability_timeout=600)
    entry.add_to_hass(hass)
    coordinator = Rtl433Coordinator(
        hass, entry, host="rtl433.local", manage_settings=True
    )
    coordinator._desired = dict(desired)
    return coordinator


async def test_gain_arg_is_the_db_value_when_auto_is_off(hass, receiver_entry_builder):
    """dB feeds the value argument and auto feeds the flag, not the reverse."""
    coordinator = _coordinator(
        hass, receiver_entry_builder, {KEY_GAIN_DB: 32.8, KEY_GAIN_AUTO: False}
    )
    assert coordinator._gain_command_arg() == "32.8"


async def test_gain_arg_is_empty_when_auto_is_on(hass, receiver_entry_builder):
    """Auto wins over any stored dB value: an empty arg is what selects auto."""
    coordinator = _coordinator(
        hass, receiver_entry_builder, {KEY_GAIN_DB: 32.8, KEY_GAIN_AUTO: True}
    )
    assert coordinator._gain_command_arg() == ""


async def test_gain_auto_absent_means_manual(hass, receiver_entry_builder):
    """A desired map without the auto key composes as auto-off.

    Defaulting the other way would silently switch a receiver to auto gain the first
    time only the dB half had been set.
    """
    coordinator = _coordinator(hass, receiver_entry_builder, {KEY_GAIN_DB: 40.0})
    assert coordinator._gain_command_arg() == "40"


async def test_gain_auto_is_coerced_to_a_bool(hass, receiver_entry_builder):
    """A truthy non-bool from an older store still reads as auto.

    Stores are JSON, so nothing guarantees the flag round-trips as a real bool.
    """
    coordinator = _coordinator(
        hass, receiver_entry_builder, {KEY_GAIN_DB: 32.8, KEY_GAIN_AUTO: 1}
    )
    assert coordinator._gain_command_arg() == ""


async def test_gain_arg_is_empty_when_no_db_is_desired(hass, receiver_entry_builder):
    """Nothing to send when neither half has been set."""
    coordinator = _coordinator(hass, receiver_entry_builder, {})
    assert coordinator._gain_command_arg() == ""
