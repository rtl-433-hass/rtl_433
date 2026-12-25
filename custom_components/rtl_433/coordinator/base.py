"""Push coordinator for one rtl_433 server (receiver config entry).

This module is the Home Assistant adapter over :class:`pyrtl_433.Rtl433Client`.
The client owns the transport — the WebSocket connect/reconnect loop, JSON frame
parsing, event normalization + replay classification, and the HTTP ``/cmd``
getters/setters — while this coordinator owns the *framework policy* the library
deliberately leaves out: injecting Home Assistant's shared aiohttp session,
fanning normalized events out over HA's dispatcher keyed by device, adopting and
enforcing the managed SDR settings on every (re)connect, running the availability
watchdog, and refreshing the receiver device-registry identity.

The coordinator is one class, ``Rtl433Coordinator``, assembled here from three
policy mixins so each concern lives in its own file and ``__init__`` stays the
single place every runtime attribute is declared:

- ``_sdr.py`` (:class:`._sdr._SdrSettingsMixin`) — the managed-SDR desired-state
  Store, write path, adoption, and reconnect enforcement.
- ``_events.py`` (:class:`._events._EventProcessingMixin`) — the HA side of event
  fan-out: routing a frame to the adopted or the pending path, per-device state,
  and dispatch. Normalization and replay classification are done by the client,
  not here.
- ``_watchdog.py`` (:class:`._watchdog._AvailabilityMixin`) — effective-timeout
  resolution and the silence-based availability watchdog.

The client's callbacks are wired into this coordinator: ``on_event`` ->
:meth:`._events._EventProcessingMixin._on_client_event` (HA-side dispatch), and
``on_hub_update`` -> :meth:`_emit_receiver_update` (connect/disconnect edge handling,
receiver-identity refresh, and the ``signal_receiver_update`` dispatch). The library client
does not own the managed-SDR policy or the availability watchdog, so those are
driven here off the connect edge and a HA time-interval respectively.

Decoupling: the coordinator imports nothing from ``library.py``,
``config_flow.py``, or ``entity.py``. To stay file-disjoint and cycle-free it
accepts the pieces it needs as injectable attributes:

- ``skip_keys`` — the set of event keys to drop from measurement fields. Defaults
  to a minimal identity set; the integration setup injects the library skip-keys.
- ``new_device_callback`` — called with ``(device_key, model, is_replay)`` the
  first time an *adopted* device is seen this process, and by
  :meth:`Rtl433Coordinator.adopt_device` when the user approves a pending one;
  ``is_replay`` flags a reconnect-replay/stale-gap frame so the callback knows
  the entities are seeding from a re-broadcast rather than a live transmission.
  The integration setup wires this to the new-device dispatch; the coordinator
  never imports the entity platforms.
- ``effective_timeout_resolver`` — called with ``device_key`` to resolve the
  per-device availability timeout (override → receiver default). The integration setup
  wires this; the fallback is the receiver default.
- ``effective_clear_delay_resolver`` — called with ``device_key`` to resolve the
  per-device motion clear-delay (override → default). The integration setup wires
  this; the binary_sensor reads it. The fallback is the motion default.
- ``receiver_info_callback`` — called (no args) when the SDR device identity
  (``dev_info``/``dev_query``, learned by the client on each connect) is first
  seen or changes. The integration setup wires this to refresh the receiver
  device-registry entry's model/manufacturer/serial; the coordinator never
  touches the device registry itself.
"""

from __future__ import annotations

from collections import OrderedDict
from collections.abc import Callable
import dataclasses
from datetime import datetime
import time
from typing import Any

from pyrtl_433 import CannotConnect as CannotConnect, Rtl433Client, TimePrecision
from pyrtl_433.normalizer import DEFAULT_SKIP_KEYS, NormalizedEvent

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.util import dt as dt_util

from ..const import (
    DEFAULT_AVAILABILITY_TIMEOUT,
    DEFAULT_PATH,
    DEFAULT_PORT,
    LOGGER,
    NOISE_PUBLISH_INTERVAL,
    SDR_STORE_VERSION,
    sdr_store_key,
    signal_device_update,
    signal_pending_update,
    signal_receiver_noise,
    signal_receiver_update,
)
from ._events import PendingDevice, _EventProcessingMixin
from ._sdr import _SdrSettingsMixin, _SdrStore
from ._watchdog import _WATCHDOG_INTERVAL, _AvailabilityMixin

# ``CannotConnect`` is the library's error, re-exported here (and via
# ``coordinator/__init__.py``) so existing import sites — ``config_flow.py``,
# ``repairs.py`` — keep importing it from the coordinator package unchanged.


@dataclasses.dataclass
class ReceiverSession:
    """What a receiver has heard since Home Assistant started, per ``device_key``.

    A config-entry reload rebuilds the coordinator and every entity, but the
    values restored a moment later are the ones the entities just held. This is
    kept on ``hass.data`` across the reload so those values stay current for
    exactly as long as they would have without it. It is never persisted: after
    a restart the restored values may be older than the last ones recorded.
    """

    # When each device was last heard live, or first set up if it has not been.
    last_seen: dict[str, datetime] = dataclasses.field(default_factory=dict)
    # The ``object_suffix`` of each entity whose value a message has confirmed.
    heard: dict[str, set[str]] = dataclasses.field(default_factory=dict)

    def forget_all_but(self, device_keys: set[str]) -> None:
        """Drop devices that are no longer added, such as a replaced one."""
        for record in (self.last_seen, self.heard):
            for device_key in record.keys() - device_keys:
                del record[device_key]


class _TimeWeightedMean:
    """The mean of a stepwise reading, each value counting for as long as it held.

    rtl_433's noise readings are steps: a value is in effect until the next line
    replaces it. Counting lines instead of time would weight a value by how often
    it is re-reported or by how fast its neighbours jitter -- the client drops
    repeats of an unchanged value, and a ``-M noise`` line re-states the previous
    threshold -- so each value is weighted by the seconds it held instead.
    """

    def __init__(self) -> None:
        """Start with nothing in effect."""
        self.value: float | None = None
        # When the current value (or the interval) started. Only read once a value
        # is in effect, and every set() and take() stamps it first.
        self._since: float
        self._weighted_sum = 0.0
        self._seconds = 0.0

    def set(self, value: float, now: float) -> None:
        """``value`` takes effect at ``now``, closing the one it replaces."""
        self._close(now)
        self.value = value

    def take(self, now: float) -> float | None:
        """Return the mean (0.1 dB) since the last take, and start a new interval.

        Returns ``None`` when nothing has been in effect yet. A value set at the very
        moment of the take (no time elapsed) is returned as is.
        """
        self._close(now)
        mean = self._weighted_sum / self._seconds if self._seconds > 0 else self.value
        self._weighted_sum = 0.0
        self._seconds = 0.0
        return None if mean is None else round(mean, 1)

    def _close(self, now: float) -> None:
        """Credit the current value with the time since it (or the interval) began."""
        if self.value is not None:
            held = now - self._since
            self._weighted_sum += self.value * held
            self._seconds += held
        self._since = now


class Rtl433Coordinator(_SdrSettingsMixin, _EventProcessingMixin, _AvailabilityMixin):
    """HA adapter that owns and drives a :class:`pyrtl_433.Rtl433Client` for one receiver.

    All state is scoped to a single config entry, so multiple receivers coexist.
    Behavior is grouped into the mixins listed in the module docstring; every
    runtime attribute those mixins read is declared in :meth:`__init__` below,
    or in one of the ``_init_*`` methods it calls.

    Public API:
        ``async_start()`` / ``async_stop()`` — lifecycle.
        ``validate_connection(...)`` — staticmethod used by the config flow.

    Injectable attributes (wired by the integration setup in ``__init__.py``):
        ``skip_keys``: ``set[str]`` of keys excluded from measurement fields.
        ``event_driven_keys_for_model``: ``Callable[[str | None], frozenset[str]]``
            returning the rtl_433 field keys that mark a device of that model as
            event-driven (never-expire availability default).
        ``manage_settings``: ``bool`` per-receiver toggle for adopting + enforcing the
            managed SDR settings. When ``True`` the coordinator adopts the
            server's current settings on first connect, persists the desired
            state to a ``Store``, and replays it on every reconnect; when
            ``False`` the desired-state ``Store`` is wiped on load and the
            radio's settings are left untouched.
        ``new_device_callback``: ``Callable[[str, str, bool], None] | None``.
        ``effective_timeout_resolver``: ``Callable[[str], int | None] | None``.
            Returns the device's explicit timeout (per-device override → explicit
            receiver default), or ``None`` when neither is set so the coordinator
            applies the device-class default from the device's latest payload.
        ``effective_clear_delay_resolver``: ``Callable[[str], int] | None``.

    Observation vs adoption (a device is only ever created in Home Assistant
    once the user approves it from the options flow):
        ``adopted``: ``set[str]`` device keys the user has approved. Seeded from
            ``entry.data[CONF_DEVICES]`` at construction and extended by
            :meth:`adopt_device`. Only these keys reach the runtime state below.
        ``ignored``: ``set[str]`` device keys the user never wants to see.
            Seeded from ``entry.data[CONF_IGNORED_DEVICES]``.
        ``pending``: ``dict[str, PendingDevice]`` devices heard this session that
            are neither adopted nor ignored. In-memory only, so it is empty again
            after a restart or reload.

    Runtime state, describing adopted devices only (read by ``diagnostics.py``):
        ``devices``: ``dict[str, NormalizedEvent]`` last event per device key.
        ``last_seen``: ``dict[str, datetime]`` last-seen (UTC) per device key.
        ``available``: ``dict[str, bool]`` current availability per device key.
        ``seen_fields``: ``set[str]`` every measurement field key ever observed.
        ``device_fields``: ``dict[str, set[str]]`` field keys seen per device.
        ``connected``: ``bool`` whether the client's socket is currently open
            (delegates to the client).
        ``receiver_available``: ``bool`` whether the integration can hear this receiver —
            the socket state, with no grace window, which takes every device
            behind the receiver unavailable the moment it drops (see ``_watchdog.py``).
        ``meta``: ``dict[str, Any]`` latest SDR/meta configuration (client-sourced).
        ``stats``: ``dict[str, Any]`` latest server-stats payload (client-sourced).

    Managed-SDR desired state (restart-surviving, persisted to a ``Store`` keyed
    by ``sdr_store_key(entry_id)``):
        ``_desired``: ``dict[str, Any]`` desired value per managed registry key
            (gain is two keys: ``gain`` dB float + ``gain_auto`` bool).
        ``_managed``: ``set[str]`` registry keys Home Assistant is managing.
        The public read API for the control entities is ``get_desired(field)``,
        ``is_managed(field)``, plus ``set_sdr(field, value)`` to write and
        ``clear_desired_state()`` to drop management.
    """

    # Every parameter after ``entry`` is a keyword-only setting with a default,
    # passed by name at each of the many places a coordinator is built. Bundling
    # them would change all of those call sites, in the source and in the tests
    # at once.
    def __init__(  # noqa: PLR0913
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        *,
        host: str,
        port: int = DEFAULT_PORT,
        path: str = DEFAULT_PATH,
        secure: bool = False,
        manage_settings: bool = True,
        availability_timeout: int = DEFAULT_AVAILABILITY_TIMEOUT,
        initial_center_frequency: float | None = None,
        skip_keys: set[str] | frozenset[str] | None = None,
        event_driven_keys_for_model: (
            Callable[[str | None], frozenset[str]] | None
        ) = None,
        adopted_keys: set[str] | frozenset[str] | None = None,
        ignored_keys: set[str] | frozenset[str] | None = None,
        session: ReceiverSession | None = None,
    ) -> None:
        """Initialize the coordinator with connection params and runtime state."""
        self.hass = hass
        self.entry = entry

        self.host = host
        self.port = port
        self.path = path
        self.secure = secure

        # --- Per-receiver configuration (may be updated by the options flow) -------
        # Default ``True`` so every existing construction site (including tests
        # and pre-Task-3 wiring) keeps adopting + enforcing the SDR settings.
        self.manage_settings = manage_settings
        self.availability_timeout = availability_timeout
        # One-shot center frequency (MHz) chosen at add time. Seeded into the
        # managed desired state on the first-ever connect (over adoption) and
        # never re-applied once desired state is persisted; ``None`` means "adopt
        # the server's current frequency". Only consulted when managing settings.
        self.initial_center_frequency = initial_center_frequency
        self.skip_keys: set[str] = (
            set(skip_keys) if skip_keys is not None else set(DEFAULT_SKIP_KEYS)
        )
        # ``time`` is read raw for the replay classification and must never reach
        # entities as a measurement field. The client always excludes it too, but
        # keep it here so the injected skip-key set the client receives is explicit.
        self.skip_keys.add("time")
        # Returns the rtl_433 field keys whose presence marks a device of the
        # given model as event-driven (no periodic check-in -> never-expire
        # availability). A lookup rather than one set because ``models:`` mappings
        # classify the same key differently per model. Backed by the entry's device
        # library in the setup layer (``event_driven_field_keys``); ``None`` means
        # "classify everything as periodic".
        self.event_driven_keys_for_model = event_driven_keys_for_model

        self._init_hooks()
        self._init_adoption(adopted_keys, ignored_keys)
        self._init_device_state(session)
        self._init_connection_state()
        self._init_sdr_state()

        # The injected HA shared session means the client will NOT close it on
        # ``stop()`` (Home Assistant owns the session lifecycle). Events flow to
        # ``_on_client_event`` (HA-side dispatch) and receiver-state changes to
        # ``_emit_receiver_update``. No ``clock`` is injected: the coordinator has no
        # deterministic time source of its own, so the client defaults to
        # ``datetime.now(UTC)`` — the same wall clock ``dt_util.utcnow`` reads.
        # ``event_tz`` is HA's configured zone, so an offset-less rtl_433 ``time``
        # stamp is classified in that zone (matching the pre-extraction
        # ``dt_util.as_utc`` behavior) rather than the host process zone — the two
        # diverge when the container/OS zone differs from HA's configured zone.
        self._client = Rtl433Client(
            host,
            port=port,
            path=path,
            secure=secure,
            session=async_get_clientsession(hass),
            skip_keys=self.skip_keys,
            on_event=self._on_client_event,
            on_hub_update=self._emit_receiver_update,
            event_tz=dt_util.get_default_time_zone(),
        )

        self._init_noise_state()

        self._started = False
        self._watchdog_unsub: Callable[[], None] | None = None
        self._noise_unsub: Callable[[], None] | None = None

    def _init_hooks(self) -> None:
        """Declare what the integration setup wires after construction."""
        self.new_device_callback: Callable[[str, str, bool], None] | None = None
        self.effective_timeout_resolver: Callable[[str], int | None] | None = None
        self.effective_clear_delay_resolver: Callable[[str], int] | None = None
        # Field keys that resolve to a library descriptor (the merged registry's
        # global ``flat`` table). Used only to flag observed fields with no
        # mapping at DEBUG (a bad decode often shows up as an unexpected field).
        # Empty until wired by the integration setup in ``__init__.py``; while
        # empty the unmapped-field trace is skipped so a failed library load
        # cannot flag every field.
        self.known_field_keys: frozenset[str] = frozenset()
        # Called (no args) when the SDR device identity (``dev_info``/``dev_query``)
        # is first learned or changes on a (re)connect, so the setup layer can
        # refresh the receiver device-registry entry's model/manufacturer/serial.
        self.receiver_info_callback: Callable[[], None] | None = None

        # Per-device calibration snapshot captured at setup (analogous to
        # ``manage_settings``): ``{device_key: {commodity, unit, scale}}`` for
        # every device with a calibration. ``_async_update_listener`` reloads the
        # receiver only when the live calibration map differs from this snapshot, so a
        # routine devices-map upsert (which leaves calibrations untouched) never
        # triggers a reload. Wired by the integration setup in ``__init__.py``.
        self.calibration_snapshot: dict[str, dict[str, Any]] = {}

        # Per-receiver user mappings snapshot captured at setup (analogous to
        # ``calibration_snapshot``): the stored ``entry.data[CONF_USER_MAPPINGS]``
        # override object. ``_async_update_listener`` reloads the receiver only when the
        # live mappings differ from this snapshot, so a routine devices-map upsert
        # never triggers a reload. Wired by the integration setup in ``__init__.py``.
        self.user_mappings_snapshot: dict[str, Any] = {}

        # Connection-target + identity snapshot captured at setup:
        # ``(host, port, path, secure, unique_id)``. The reconfigure / discovery /
        # rebind flows write a new target into ``entry.data`` without reloading the
        # entry themselves (Home Assistant forbids combining an update listener
        # with the reloading config-flow helpers), so ``_async_update_listener``
        # compares the live value against this snapshot and reloads the receiver when it
        # differs. Wired by the integration setup in ``__init__.py``.
        self.connection_snapshot: tuple[Any, ...] = ()

        # Per-device removal callbacks registered by the entity platforms. When a
        # device is removed (async_remove_config_entry_device) each is called with
        # the device_key so the platforms can drop their per-device dedup cache and
        # field listeners; without this the device could never be adopted again
        # after the user deleted it.
        self.device_removers: list[Callable[[str], None]] = []

    def _init_adoption(
        self,
        adopted_keys: set[str] | frozenset[str] | None,
        ignored_keys: set[str] | frozenset[str] | None,
    ) -> None:
        """Declare which devices are adopted, ignored and pending.

        A device is only ever created in Home Assistant once the user approves
        it, and these three collections are what enforce that.
        """
        # ``adopted`` is the in-memory mirror of ``entry.data[CONF_DEVICES]``,
        # the restart-safe record of every device the user has approved. It is
        # the gate on the event path: only an adopted key reaches the runtime
        # state below, so nothing the user has not asked for ever becomes a Home
        # Assistant device. ``ignored`` mirrors ``entry.data[CONF_IGNORED_DEVICES]``
        # and drops a key outright. ``pending`` is everything else heard since
        # this coordinator started — deliberately *not* persisted, so an unwanted
        # device never outlives the session that heard it.
        self.adopted: set[str] = set(adopted_keys or ())
        self.ignored: set[str] = set(ignored_keys or ())
        # Least-recently-heard first, so the cap in ``_events`` can drop from
        # the cold end. An ``OrderedDict`` is a ``dict``, so readers are
        # unaffected.
        self.pending: OrderedDict[str, PendingDevice] = OrderedDict()
        # The last model decoded for each ignored key, so an approval surface can
        # name the thing it is offering to un-ignore. The persisted ignore list
        # is bare keys -- it has always been, because ignoring is a decision
        # about a key and not a record of a device -- and an ignored device has
        # no entry in ``devices`` either, since its frames are dropped before
        # they get there. Without this the only honest label is "Unknown model"
        # over a key that visibly contains the model.
        #
        # Memory-only, like ``pending``: it is seeded when a device is ignored
        # and re-seeded by every later transmission, so after a restart a
        # neighbour's sensor names itself again the moment it transmits.
        self.ignored_models: dict[str, str] = {}

    def _init_device_state(self, session: ReceiverSession | None) -> None:
        """Declare the runtime state of the adopted devices.

        All of it is scoped to this config entry.
        """
        # Every map below describes *adopted* devices only, so the availability
        # watchdog, diagnostics, and the entity platforms keep operating on
        # exactly the set of devices that exists in Home Assistant. Adopted
        # devices are not capped: each one exists because the user asked for it,
        # and its entities are reading the state held here.
        self.devices: dict[str, NormalizedEvent] = {}
        # ``last_seen`` and ``heard`` belong to the session, not to this
        # coordinator, so that a reload does not forget them.
        self.session = session if session is not None else ReceiverSession()
        self.session.forget_all_but(self.adopted)
        self.last_seen: dict[str, datetime] = self.session.last_seen
        self.available: dict[str, bool] = {}
        self.seen_fields: set[str] = set()
        self.device_fields: dict[str, set[str]] = {}
        # First-seen DEBUG dedupe caches: unmapped field keys already logged per
        # device, and the last availability timeout logged per device (so the
        # watchdog only logs a device's timeout when it first resolves or changes).
        self._logged_unmapped: dict[str, set[str]] = {}
        self._logged_timeouts: dict[str, int] = {}

    def _init_connection_state(self) -> None:
        """Declare what is tracked about the connection to the server."""
        # UTC time of the current successful connection (``None`` while
        # disconnected). Set on the connect edge and cleared on drop in
        # :meth:`_emit_receiver_update`; it anchors the pre-connection-backlog gate that
        # :meth:`._events._EventProcessingMixin._on_client_event` re-derives (the
        # library owns the replay classification but does not carry ``is_backlog``
        # on the event object). The library also keeps its own connection anchor
        # for the classification; this HA-side copy is captured on the same connect
        # edge, so the two agree to within the callback latency (well inside the
        # ``DISCOVERY_BACKLOG_GRACE`` window).
        self._connection_time: datetime | None = None
        # Previous client-connected state, so :meth:`_emit_receiver_update` can detect
        # the connect/disconnect edge (the client's ``on_hub_update`` also fires on
        # every meta/stats refresh, where connectivity is unchanged).
        self._was_connected = False
        # --- Receiver-connection availability gate (see ``_watchdog.py``) ---------
        # UTC time the socket last dropped, or ``None`` while connected. The gate
        # itself reads the socket directly and flips instantly, so this is purely
        # reporting: the outage duration in the reconnect log line, and
        # ``disconnected_since`` in a diagnostics dump.
        self._disconnected_since: datetime | None = None
        # Last gate state dispatched on ``signal_receiver_availability``, so the
        # repaint fires once per flip rather than on every check.
        self._devices_offline = False
        # Whether a connection has ever succeeded, so the first connect logs as a
        # connect rather than as a recovery from the startup outage clock.
        self._ever_connected = False
        # Last receiver identity seen, so :meth:`_emit_receiver_update` fires
        # ``receiver_info_callback`` only when ``dev_info``/``dev_query`` actually change
        # (the client's ``refresh_dev_info`` fires ``on_hub_update`` on change, but
        # the callback that refreshes the device-registry entry is HA-side policy).
        self._seen_dev_info: dict[str, Any] = {}
        self._seen_dev_query: str | None = None

        # Device keys already offered to ``new_device_callback`` this process.
        # Kept separate from ``self.devices`` (which a backlog frame populates for
        # liveness/replay) so a device first seen in the backlog can still register
        # on its first genuine post-connection event. Not persisted.
        self._discovered: set[str] = set()

    def _init_sdr_state(self) -> None:
        """Declare the managed SDR settings, which survive a restart."""
        # ``_desired`` maps a registry key -> the desired value HA wants applied;
        # ``_managed`` is the subset of registry keys HA is actively managing.
        # Both are persisted to a per-receiver ``Store`` keyed by ``entry_id`` so a
        # value change never churns the config entry, and loaded once at start.
        # All ``/cmd`` issuance is serialized inside the client (its own ``/cmd``
        # lock) so a user write and a reconnect replay can never interleave.
        self._desired: dict[str, Any] = {}
        self._managed: set[str] = set()
        # Whether the one-time setup ``initial_center_frequency`` seed has already
        # been applied (persisted with the desired state). Gating the seed on this
        # — rather than on ``_desired`` being empty — makes the configured value
        # win over adopted/persisted state exactly once at setup, and never
        # re-applies after the user later changes the frequency via the control.
        self._initial_freq_seeded: bool = False
        # The ``meta["frequencies"]`` list object left over from the previous
        # connection. While ``meta`` still holds this very object, the server has
        # not answered since the (re)connect (see ``_SdrSettingsMixin._hopping``).
        self._stale_frequencies: list[int] | None = None
        # Whether the managed settings were applied on this connection without
        # knowing if the server hops, so that a frequency may have been left out.
        self._sdr_incomplete: bool = False
        self._store: _SdrStore = _SdrStore(
            self.hass, SDR_STORE_VERSION, sdr_store_key(self.entry.entry_id)
        )

    def _init_noise_state(self) -> None:
        """Declare the receiver noise readings.

        See :meth:`_note_noise_reading`.
        """
        # The client's latest raw pair, as last seen by :meth:`_emit_receiver_update`;
        # a callback whose pair differs from it was fired by a noise log line.
        self._noise_raw: tuple[float | None, float | None] = (None, None)
        # Both are published as the time-weighted mean of the interval: a
        # snapshot of a value that moves every tenth of a second would graph as
        # noise. ``_noise_clock`` is monotonic seconds; tests replace it.
        self._noise_mean = _TimeWeightedMean()
        self._min_level_mean = _TimeWeightedMean()
        self._noise_clock: Callable[[], float] = time.monotonic
        # What the noise sensors show: updated at most once per
        # ``NOISE_PUBLISH_INTERVAL`` (the first reading at once).
        self._noise_published: float | None = None
        self._min_level_published: float | None = None

    # ------------------------------------------------------------------ #
    # Client-backed read-only state                                      #
    # ------------------------------------------------------------------ #
    @property
    def ws_url(self) -> str:
        """Return the configured WebSocket URL for this receiver."""
        return self._client.ws_url

    @property
    def connected(self) -> bool:
        """Whether the client's socket is currently open."""
        return self._client.connected

    @property
    def disconnected_since(self) -> datetime | None:
        """UTC start of the current outage, or ``None`` while connected.

        Set on the disconnect edge (and at ``async_start``, before the first
        connect), cleared on the connect edge. The availability gate does not
        read it — that follows the socket directly — but diagnostics report it so
        an outage's age is visible in a support dump.
        """
        return self._disconnected_since

    @property
    def meta(self) -> dict[str, Any]:
        """Latest SDR/meta configuration (client-sourced over HTTP ``/cmd``)."""
        return self._client.meta

    @property
    def stats(self) -> dict[str, Any]:
        """Latest server-stats payload (client-sourced over HTTP ``/cmd``)."""
        return self._client.stats

    @property
    def time_precision(self) -> TimePrecision | None:
        """Resolution of the server's event ``time`` stamps, as seen on the wire.

        ``None`` until the first event frame is classified. Receiver state rather than
        per-device: it follows the server's ``report_meta time:...`` setting, and
        the client fires ``on_hub_update`` when it changes.
        """
        return self._client.time_precision

    @property
    def dev_info(self) -> dict[str, Any]:
        """The SDR's librtlsdr USB device label (client-sourced)."""
        return self._client.dev_info

    @property
    def dev_query(self) -> str | None:
        """The ``-d`` selector rtl_433 opened (client-sourced)."""
        return self._client.dev_query

    @property
    def noise_level(self) -> float | None:
        """Estimated receiver noise level in dB, as published to the sensor.

        Socket-sourced: rtl_433 surfaces its noise floor only as "Auto Level"
        log frames (requires ``-Y autolevel`` and/or ``-M noise`` server-side),
        which the client parses. A busy receiver sends several a second, so this
        is the time-weighted mean of the estimate over the last
        ``NOISE_PUBLISH_INTERVAL`` (the first one is published at once), rounded
        to 0.1 dB. ``None`` until the first such frame arrives.
        """
        return self._noise_published

    @property
    def min_level(self) -> float | None:
        """Auto-adjusted minimum detection level in dB (requires ``-Y autolevel``).

        Carried only by the ``-Y autolevel`` *adjustment* log line, never by the
        ``-M noise`` periodic report, so this trails :attr:`noise_level`: it
        stays ``None`` until the server actually re-adjusts the threshold, which
        a receiver whose noise floor has settled may never do. Published on the
        same schedule as :attr:`noise_level`, as the interval's time-weighted mean.
        """
        return self._min_level_published

    # ------------------------------------------------------------------ #
    # Lifecycle                                                          #
    # ------------------------------------------------------------------ #
    async def async_start(self) -> None:
        """Load desired state, start the client, and arm the watchdog."""
        if self._started:
            return
        self._started = True
        # Stamp the outage clock before the client can connect: until the first
        # successful connect the receiver *is* disconnected, so a server that is down
        # at startup shows its devices unavailable rather than leaving restored
        # states looking current. The connect edge clears it, normally at once.
        self._async_note_disconnected()
        # Load the persisted desired state (or wipe it when management is off)
        # before the client can connect and the connect-edge adoption/enforcement
        # can run against it.
        await self.async_load_desired_state()
        await self._client.start()
        self._watchdog_unsub = async_track_time_interval(
            self.hass,
            self._async_watchdog,
            _WATCHDOG_INTERVAL,
            name=f"rtl_433 watchdog {self.entry.entry_id}",
        )
        self._noise_unsub = async_track_time_interval(
            self.hass,
            self._async_publish_noise,
            NOISE_PUBLISH_INTERVAL,
            name=f"rtl_433 noise {self.entry.entry_id}",
        )
        LOGGER.debug("rtl_433 coordinator started for %s", self.ws_url)

    def forget_device(self, device_key: str) -> None:
        """Un-adopt a device, dropping it back to "heard but not approved".

        Called when a device is removed from its device page
        (``async_remove_config_entry_device``).

        Discarding the key from ``adopted`` is what makes a deletion stick: the
        device's next transmission is routed to the pending list instead of
        silently re-creating the device the user just deleted. Its runtime state
        goes with it, so nothing in ``devices`` / ``last_seen`` / ``available`` /
        ``device_fields`` describes a device that no longer exists in Home
        Assistant.

        Drops every per-device map together, including the two "already logged
        this" memos: a key that comes back is a device we have no history for, so
        its unmapped fields and its resolved timeout are worth logging again.
        """
        self.adopted.discard(device_key)
        self.pending.pop(device_key, None)
        self.devices.pop(device_key, None)
        self.last_seen.pop(device_key, None)
        self.session.heard.pop(device_key, None)
        self.available.pop(device_key, None)
        self.device_fields.pop(device_key, None)
        self._logged_unmapped.pop(device_key, None)
        self._logged_timeouts.pop(device_key, None)
        # Re-arm registration so re-adopting the device wires its entities up.
        self._discovered.discard(device_key)
        self.emit_pending_update()

    @callback
    def adopt_device(self, device_key: str) -> PendingDevice | None:
        """Promote a pending device into adopted runtime state.

        Seeds the same runtime state a live first sighting would have written,
        then fires ``new_device_callback`` — the identical seam the auto-add path
        used — so the entity platforms build the device and its entities exactly
        as before. Seeding from the stored event rather than waiting for the next
        transmission means an adopted device arrives with real values instead of
        an unavailable placeholder.

        Returns the promoted record, or ``None`` when the key is not pending
        (the device stopped transmitting between the form render and the submit,
        or another submit already adopted it).

        Announces nothing. Adoption is a batch the user submits as one action and
        it is only half-applied until ``entry.data`` is written, so the single
        announcement is made by :mod:`~custom_components.rtl_433.adoption` once
        the whole batch has landed -- see :meth:`emit_pending_update`.
        """
        record = self.pending.pop(device_key, None)
        if record is None:
            return None

        event = record.event
        self.adopted.add(device_key)
        self._discovered.add(device_key)
        self.devices[device_key] = event
        self.last_seen[device_key] = record.last_seen
        self.available[device_key] = True
        # Every field seen since this candidate was first heard, not just the
        # ones in the last frame. A weather station splits its readings across
        # frames -- wind in one, rain in the next -- so seeding from the last
        # frame alone built half the device's entities and left the rest missing
        # until another frame happened to carry them. That union is exactly what
        # ``PendingDevice.fields`` is for.
        field_keys = set(record.fields) or set(event.fields)
        self.seen_fields |= field_keys
        self.device_fields.setdefault(device_key, set()).update(field_keys)

        if self.new_device_callback is not None:
            self.new_device_callback(device_key, event.model, False)
        return record

    @callback
    def ignore_device(self, device_key: str) -> None:
        """Drop a pending device and stop recording it as a candidate.

        The caller persists the key to ``entry.data[CONF_IGNORED_DEVICES]``;
        adding it to ``ignored`` here is what makes the change take effect on the
        device's very next transmission without a reload.

        Announces nothing, for the reason :meth:`adopt_device` gives: the caller
        is working through a batch and the change is not fully applied until the
        persisted list is written, so it makes the one announcement afterwards.
        """
        record = self.pending.pop(device_key, None)
        # Remember what it was, so the ignored list can name it straight away
        # rather than waiting for the device to transmit again.
        if record is not None and record.model:
            self.ignored_models[device_key] = record.model
        self.ignored.add(device_key)

    async def async_stop(self) -> None:
        """Stop the client and cancel the watchdog (never close the HA session)."""
        self._started = False

        if self._watchdog_unsub is not None:
            self._watchdog_unsub()
            self._watchdog_unsub = None
        if self._noise_unsub is not None:
            self._noise_unsub()
            self._noise_unsub = None

        # The client closes its own socket and cancels its loops; it never closes
        # the injected HA shared session.
        await self._client.stop()

        self._was_connected = False
        self._connection_time = None

        # A deliberate stop (unload/reload) is not an outage. Closing the socket
        # above fires the client's ``on_hub_update``, so reset the gate's
        # reporting state *after* it has run: the ``_started`` guard in
        # :meth:`_emit_receiver_update` keeps that teardown edge from logging a loss.
        self._disconnected_since = None
        self._devices_offline = False
        self._ever_connected = False
        LOGGER.debug("rtl_433 coordinator stopped for %s", self.ws_url)

    # ------------------------------------------------------------------ #
    # Client callbacks: receiver-state fan-out + connect-edge policy          #
    # ------------------------------------------------------------------ #
    def _emit_receiver_update(self) -> None:
        """Handle the client's ``on_hub_update``: edges, identity, dispatch.

        Wired as the client's ``on_hub_update`` callback, so it runs on every
        connectivity change and every meta/stats/dev_info refresh. It (1) detects
        the connect/disconnect edge to anchor the backlog gate and drive the
        managed-SDR adoption the library does not own, (2) refreshes the receiver
        device-registry identity when it changes, and (3) fans the receiver update out
        to the receiver entities over the dispatcher — exactly as before.
        """
        connected = self._client.connected
        raw = (self._client.noise_level, self._client.min_level)
        noise_changed = raw != self._noise_raw
        self._noise_raw = raw
        if raw == (None, None):
            # The client clears the noise floor on every drop.
            self._reset_noise()
        elif noise_changed:
            self._note_noise_reading(*raw)
        if noise_changed and connected and self._was_connected:
            # Fired by a noise log line: the client invokes this callback right
            # after storing a changed reading, so nothing else is new. Keep it
            # off the receiver-wide fan-out, which would re-write every receiver entity
            # several times a second.
            return
        if connected and not self._was_connected:
            # (Re)connect edge: anchor the HA-side backlog gate, reopen the
            # receiver-offline gate (repainting the devices the outage had taken
            # unavailable), and adopt/enforce the managed SDR settings. The
            # library client refreshes meta/stats/dev_info on connect but owns
            # none of the managed-SDR policy.
            self._was_connected = True
            self._connection_time = dt_util.utcnow()
            self._async_note_connected()
            if self.manage_settings:
                self.entry.async_create_background_task(
                    self.hass,
                    self._on_connect(),
                    name=f"rtl_433 sdr adopt {self.entry.entry_id}",
                )
        elif not connected and self._was_connected:
            # Disconnect edge: stamp the outage clock, log the loss, and repaint
            # every device behind the receiver as unavailable. Skipped once stopped,
            # so the socket close that ``async_stop`` itself performs is not
            # reported as an outage of a receiver that is going away.
            self._was_connected = False
            self._connection_time = None
            if self._started:
                self._async_note_disconnected()
        elif connected and self._sdr_incomplete and self._hopping() is not None:
            # The server did not answer on connect, but has now.
            self._sdr_incomplete = False
            self.entry.async_create_background_task(
                self.hass,
                self._apply_managed_settings(),
                name=f"rtl_433 sdr adopt {self.entry.entry_id}",
            )

        self._maybe_refresh_receiver_identity()
        async_dispatcher_send(self.hass, signal_receiver_update(self.entry.entry_id))

    # ------------------------------------------------------------------ #
    # Receiver noise: collected per log line, published on a schedule    #
    # ------------------------------------------------------------------ #
    def _note_noise_reading(
        self, noise_level: float | None, min_level: float | None
    ) -> None:
        """Collect one parsed "Auto Level" reading for the next publish.

        The very first reading is published straight away, so the sensors do
        not sit at ``unknown`` for a minute after every (re)connect.
        """
        now = self._noise_clock()
        if noise_level is not None:
            self._noise_mean.set(noise_level, now)
        if min_level is not None:
            # Re-setting an unchanged threshold (a noise-only ``-M noise`` line
            # leaves it as it was) just continues its segment.
            self._min_level_mean.set(min_level, now)
        if self._noise_published is None and self._min_level_published is None:
            self._publish_noise()

    @callback
    def _async_publish_noise(self, _now: datetime | None = None) -> None:
        """Interval callback: publish what arrived since the last publish."""
        self._publish_noise()

    def _publish_noise(self) -> None:
        """Publish each reading's time-weighted mean since the last publish.

        A reading that held one value all interval publishes that value again,
        which writes nothing; one never reported stays ``None``.
        """
        now = self._noise_clock()
        published = (
            self._noise_mean.take(now),
            self._min_level_mean.take(now),
        )
        if published == (self._noise_published, self._min_level_published):
            return
        self._noise_published, self._min_level_published = published
        async_dispatcher_send(self.hass, signal_receiver_noise(self.entry.entry_id))

    def _reset_noise(self) -> None:
        """Forget every noise reading: the next connection starts afresh."""
        self._noise_mean = _TimeWeightedMean()
        self._min_level_mean = _TimeWeightedMean()
        self._noise_published = None
        self._min_level_published = None

    async def _on_connect(self) -> None:
        """Adopt + enforce the managed SDR settings on a (re)connect.

        The old connect loop ran this after connecting; the library client owns
        the transport but not this policy, so it is driven here off the connect
        edge. A best-effort ``refresh_meta`` first guarantees ``self.meta`` is
        populated for first-connect adoption — the connect-edge ``on_hub_update``
        fires before the client's own post-connect refresh lands.

        It runs on every reconnect too, and the previous ``frequencies`` are
        marked stale first. The client keeps ``meta`` across a drop, but rtl_433
        may have restarted with a config that hops, and a frequency sent on the old
        answer would end that (``_SdrSettingsMixin._hopping``). They stay in
        ``meta``, because the controls' availability and the sample-rate repair
        read them there and would treat a hopping server as a single-frequency one
        until the refresh lands. If the server does not answer, the settings are
        applied again on the first later refresh that it does answer
        (:meth:`_emit_receiver_update`), because the frequency was left out.
        """
        if not self.manage_settings:
            return
        # This connect applies the settings itself. The refresh below reports an
        # update, which would otherwise apply them a second time alongside it.
        self._sdr_incomplete = False
        self._stale_frequencies = self._client.meta.get("frequencies")
        await self._client.refresh_meta()
        self._sdr_incomplete = self._hopping() is None
        await self._apply_managed_settings()

    async def _apply_managed_settings(self) -> None:
        """Adopt and enforce the managed settings, from the current ``meta``.

        Every step is best-effort and swallows its own ``/cmd`` errors, so nothing
        here can break the event stream.
        """
        try:
            await self._seed_desired_on_first_connect()
            await self._enforce_all()
        except Exception as err:  # noqa: BLE001 - never break on SDR adopt/enforce
            LOGGER.debug(
                "rtl_433 SDR adopt/enforce failed for %s: %s", self.ws_url, err
            )

    def _maybe_refresh_receiver_identity(self) -> None:
        """Refresh the receiver device-registry entry when the SDR identity changes.

        The client learns ``dev_info``/``dev_query`` on each (re)connect and fires
        ``on_hub_update`` when they change, but mapping the identity onto the receiver
        device registry entry is HA-side policy. Fire ``receiver_info_callback`` only on
        an actual change (the client only ever advances these to non-empty values),
        guarded so a registry hiccup can never break the connection.
        """
        info = self._client.dev_info
        query = self._client.dev_query
        if info == self._seen_dev_info and query == self._seen_dev_query:
            return
        self._seen_dev_info = info
        self._seen_dev_query = query
        if self.receiver_info_callback is not None:
            try:
                self.receiver_info_callback()
            except Exception as err:  # noqa: BLE001 - never kill the loop
                LOGGER.debug("rtl_433 receiver_info_callback failed: %s", err)

    @callback
    def emit_pending_update(self) -> None:
        """Announce that the pending map's *membership* changed.

        The single seam every membership change goes through, and the only place
        in this integration that knows the signal's name -- so the discovery
        panel's WebSocket subscription has exactly one thing to listen to. Public
        because the callers are not all in this class: the coordinator announces
        the changes it *originates* (a candidate first heard in
        ``_record_pending``, a device un-adopted from its device page via
        :meth:`forget_device`), while a batch the user submits is announced once,
        by :mod:`~custom_components.rtl_433.adoption`, after both the runtime sets
        and ``entry.data`` have been written.

        That division is the reason :meth:`adopt_device` and
        :meth:`ignore_device` stay silent. Announcing per key would push a full
        list down every open socket once per device in a batch -- forty pushes to
        adopt forty candidates -- and every one of them would render a
        half-applied view, the runtime set already changed and the persisted list
        not yet written.

        Nothing calls this for a repeat sighting of a candidate already on the
        list. That is the whole point of the signal: a busy receiver decodes
        constantly, and dispatching per frame would push a full list down every
        open socket so one count could tick up. Keeping the freshening of those
        counts in the websocket layer (a slow, change-detecting re-send) leaves
        this class a pure state holder that never learns a UI exists.
        """
        async_dispatcher_send(self.hass, signal_pending_update(self.entry.entry_id))

    @callback
    def pending_candidates(self) -> list[PendingDevice]:
        """Return the pending candidates, most recently *discovered* first.

        The order a user is offered candidates in is one decision, so it is made
        here rather than separately by each surface: the options form's picker
        and the WebSocket payload both render this list, and a long list worked
        from the top has to put the same device first in both.

        Ordering by ``first_seen`` rather than ``last_seen`` puts the device the
        user just triggered at the top -- it has only just been discovered -- and,
        unlike ``last_seen``, it does not move afterwards. The panel draws a card
        per candidate and refreshes them every few seconds, so a most-recently-
        *heard* order would have cards swapping places under the cursor as
        devices transmitted. The key breaks a tie, so two devices first heard in
        the same instant keep a stable order too.
        """
        return sorted(
            self.pending.values(),
            key=lambda r: (r.first_seen, r.key),
            reverse=True,
        )

    @callback
    def clear_pending(self) -> int:
        """Forget every pending candidate, and return how many there were.

        A candidate is only ever a working set: the pending map is memory-only
        and rebuilt from live traffic, so clearing it discards nothing the user
        decided. Adopting and ignoring are the decisions, and they have their own
        methods.

        Lives here with the other verbs that write ``pending`` so the map has one
        owner. Clearing does announce -- an emptied list is a membership change
        every open panel needs at once.
        """
        cleared = len(self.pending)
        self.pending.clear()
        self.emit_pending_update()
        return cleared

    def _dispatch(
        self,
        device_key: str,
        normalized: NormalizedEvent,
        *,
        is_replay: bool | None = None,
        is_repaint: bool = False,
    ) -> None:
        """Fan a normalized event out to the device's entities.

        Called by ``_on_client_event`` (:class:`._events._EventProcessingMixin`)
        and the availability watchdog (:class:`._watchdog._AvailabilityMixin`); it
        is the single device-update dispatcher seam.

        The replay flag travels on the ``NormalizedEvent`` itself, so the normal
        ``_on_client_event`` path passes ``is_replay=None`` (the default) to honor
        whatever flag the classification stamped on the object. An explicit
        ``is_replay`` overrides it: the watchdog re-dispatch of a *cached* event
        passes ``is_replay=False`` so its unavailable re-paint is never suppressed
        as a replay even when the cached object happened to be a replay frame.

        ``is_repaint=True`` (watchdog re-paint only) additionally marks the frame
        as an availability re-paint of the *cached* last event rather than a new
        transmission, so ``Rtl433Event`` skips (re-)firing regardless of the cached
        value. An explicit flag rather than object identity: identity was
        unreliable here because a replay-seeded cache leaves the event entity's
        anchor unset after a restart, and the rewrite below mints a fresh object
        anyway.
        """
        if (is_replay is not None and normalized.is_replay != is_replay) or (
            is_repaint and not normalized.is_repaint
        ):
            normalized = dataclasses.replace(
                normalized,
                is_replay=normalized.is_replay if is_replay is None else is_replay,
                is_repaint=is_repaint or normalized.is_repaint,
            )
        async_dispatcher_send(
            self.hass,
            signal_device_update(self.entry.entry_id, device_key),
            normalized,
        )

    # ------------------------------------------------------------------ #
    # SDR ``/cmd`` seams (delegated to the client)                       #
    # ------------------------------------------------------------------ #
    async def _send_cmd(
        self, command: str, *, val: int | None = None, arg: str | None = None
    ) -> bool:
        """Issue one setter ``/cmd`` via the client; return ``True`` on success.

        Thin delegate to the client's ``/cmd`` setter primitive (the only public
        write path in pyrtl_433 0.1.0 is the underscore-prefixed ``_send_cmd``).
        The client serializes sends under its own lock, so a user write and a
        reconnect enforcement replay can never interleave.
        """
        return await self._client._send_cmd(command, val=val, arg=arg)

    async def _refresh_meta(self) -> None:
        """Re-fetch the SDR/meta configuration via the client into ``self.meta``.

        Delegates to the client's ``refresh_meta`` (which fires ``on_hub_update``
        when the values change, repainting the receiver entities). Used by the SDR
        write path to reconcile ``self.meta`` after a setter send.
        """
        await self._client.refresh_meta()

    # ------------------------------------------------------------------ #
    # Config-flow connectivity check                                     #
    # ------------------------------------------------------------------ #
    @staticmethod
    async def validate_connection(
        hass: HomeAssistant,
        host: str,
        port: int = DEFAULT_PORT,
        path: str = DEFAULT_PATH,
        *,
        secure: bool = False,
    ) -> bool:
        """Attempt a short-lived WebSocket connection to verify reachability.

        Delegates to :meth:`pyrtl_433.Rtl433Client.validate_connection` with Home
        Assistant's shared aiohttp session. Returns ``True`` on success and closes
        immediately (no side effects). Raises :class:`pyrtl_433.CannotConnect` if
        the endpoint cannot be reached.
        """
        session = async_get_clientsession(hass)
        return await Rtl433Client.validate_connection(
            session, host, port, path, secure=secure
        )
