"""Constants for the rtl_433 integration.

This module is the single source of truth for keys and defaults shared across
the coordinator, config/options flow, entity platforms, and tests. Other
modules import from here, so names are intended to be stable.
"""

from __future__ import annotations

from datetime import timedelta
import logging
from typing import Any, Final

from pyrtl_433.availability import is_event_driven

from homeassistant.const import Platform

# Integration domain. Must match the "domain" key in manifest.json.
DOMAIN: Final = "rtl_433"

# Generic device-registry manufacturer. The receiver entry starts with this and is
# refined to the SDR's real vendor once the coordinator connects; nested devices
# keep it (rtl_433 decodes them, the physical vendor is unknown).
MANUFACTURER: Final = "rtl_433"

# Module-level logger; other modules use ``from .const import LOGGER``.
LOGGER: Final[logging.Logger] = logging.getLogger(__package__)

# Platforms forwarded once on the location config entry. Every receiver
# subentry's entities are added through the same forwarded platform.
PLATFORMS: Final[list[Platform]] = [
    Platform.SENSOR,
    Platform.BINARY_SENSOR,
    Platform.EVENT,
    Platform.NUMBER,
    Platform.SELECT,
    Platform.SWITCH,
]

# --- Config-entry "type" discriminator -------------------------------------
# Legacy/migration only. Older (0.1.0) installs created a per-device config
# entry per device; the current model is a single receiver entry with nested
# devices, so setup no longer branches on this. ``migration.py`` still reads
# ENTRY_TYPE_DEVICE to re-home those legacy per-device entries onto the receiver.
# The stored value is the frozen legacy v1 spelling: the discriminator was
# written into config entries before the vocabulary rename, so the *name* moved
# to "receiver" while the *value* stays "hub" for the entries already on disk.
CONF_ENTRY_TYPE: Final = "entry_type"
ENTRY_TYPE_RECEIVER: Final = "hub"
ENTRY_TYPE_DEVICE: Final = "device"

# --- Receiver config-entry keys --------------------------------------------------
# Connection target for one rtl_433 HTTP server's WebSocket endpoint.
CONF_HOST: Final = "host"
CONF_PORT: Final = "port"
CONF_PATH: Final = "path"
# Free-text "new stable radio unique_id" the user supplies when re-pointing a receiver
# at a replacement radio (reconfigure / discovery-replace / unreachable repair).
CONF_RADIO_ID: Final = "radio_id"
# Per-receiver toggle: let Home Assistant manage (adopt + enforce) the SDR settings.
# When on, the receiver exposes number/select/switch controls and re-applies the
# stored desired state after a reconnect; when off, those controls are not
# created and the integration leaves the radio's settings untouched.
CONF_MANAGE_SETTINGS: Final = "manage_settings"
# Effective "go unavailable after this many seconds of silence" window.
# Lives on the receiver as the default and may be overridden per device.
CONF_AVAILABILITY_TIMEOUT: Final = "availability_timeout"
# Optional one-shot initial center frequency (MHz) chosen at add time and seeded
# into the receiver's managed desired state on first connect. Absent means "adopt the
# server's current frequency". Only applied when ``manage_settings`` is on.
CONF_INITIAL_FREQUENCY: Final = "initial_frequency"
# Pre-filled value for the add-time initial-frequency field: the common 433.92 MHz
# ISM band most rtl_433 sensors use. Users can clear it to adopt the server's
# current frequency instead.
DEFAULT_INITIAL_FREQUENCY: Final = 433.92
# Per-receiver flag set when the user picks "keep the current rate" on the
# low-sample-rate advisory. Persisted so the edge-triggered repairs tracker stays
# silent for this receiver across restarts/reloads (where its in-memory state resets).
# Absent / falsey means "not dismissed" — many users deliberately want the lower
# rate, so this lets them silence the advisory for good.
CONF_SAMPLE_RATE_DISMISSED: Final = "sample_rate_advisory_dismissed"
# Per-receiver flag set when the user acknowledges the unusable-event-time advisory.
# Persisted for the same reason as the flag above: the remedy is a server-side
# rtl_433 setting we cannot apply for them, so a user who deliberately runs
# without parseable timestamps would otherwise be re-warned on every restart.
CONF_EVENT_TIME_DISMISSED: Final = "event_time_advisory_dismissed"

# --- Per-device config-entry keys ------------------------------------------
# entry id of the parent receiver entry; enables cascade removal when a receiver is
# deleted (a device entry records which receiver it belongs to).
# As with ``ENTRY_TYPE_RECEIVER``, the key spelling is frozen legacy v1 data --
# only the constant's name follows the receiver vocabulary.
CONF_RECEIVER_ENTRY_ID: Final = "hub_entry_id"
# Deterministic device identity derived from ``model`` plus the present subset
# of identity fields (id / channel / subtype). Used to scope unique_ids and
# dispatcher signals.
CONF_DEVICE_KEY: Final = "device_key"
# The rtl_433 ``model`` string for the device (e.g. "Acurite-606TXN").
CONF_MODEL: Final = "model"

# --- Identity grammar: the reserved ``receiver`` marker ---------------------
# Colon-separated identity strings (entity unique_ids, device-registry
# identifiers) are parsed positionally, by segment count plus this literal
# marker: a receiver-scoped identifier carries ``receiver`` in its second
# segment (``{location_entry_id}:receiver:{receiver_subentry_id}``), where a
# device-scoped one carries a ``device_key``.
#
# ``pyrtl_433.naming.safe_token`` -- the frozen builder every ``device_key`` is
# made of -- maps ``:`` to ``_``, so a ``device_key`` can never contain a colon
# and the segment count is always unambiguous. It does, however, pass
# ``"receiver"`` through unchanged, so a device whose ``model`` is literally
# ``receiver`` would mint a ``device_key`` that reads as the marker. The token is
# therefore RESERVED: no ``device_key`` may equal it, and the parsers below
# refuse to decode it as one rather than silently addressing the wrong thing.
RECEIVER_SEGMENT: Final = "receiver"
RESERVED_DEVICE_KEYS: Final = frozenset({RECEIVER_SEGMENT})

# The ``subentry_type`` of a receiver config subentry. A location config entry
# holds one of these per rtl_433 server; the literal doubles as the reserved
# identity marker above, because both answer the same question ("is this segment
# naming a receiver?") and a second spelling would let them drift apart.
SUBENTRY_TYPE_RECEIVER: Final = RECEIVER_SEGMENT


def is_reserved_device_key(device_key: str) -> bool:
    """Return whether ``device_key`` collides with a structural identity marker.

    Identity parsers call this instead of comparing against the literal, so the
    reserved set has exactly one definition (see ``RESERVED_DEVICE_KEYS``).
    """
    return device_key in RESERVED_DEVICE_KEYS


def receiver_identity(entry_id: str, receiver_id: str) -> str:
    """Return the identity root of one receiver inside one location.

    ``f"{location_entry_id}:receiver:{receiver_subentry_id}"`` — the receiver
    device's registry identifier, and the prefix every receiver-owned control /
    diagnostic entity's ``unique_id`` is built on. Three segments, with the
    reserved ``receiver`` marker in the middle, so the identity parsers can tell
    it apart from a device-scoped ``f"{scope}:{device_key}"`` without knowing
    which ids are entry ids and which are subentry ids.

    The location entry id leads because a receiver only exists inside a location.
    Only merging one location into another replaces it, for all of that
    location's receivers together (``location_merge.py``).
    """
    return f"{entry_id}:{RECEIVER_SEGMENT}:{receiver_id}"


# --- Receiver devices-map keys ---------------------------------------------------
# Key under a receiver entry's ``data`` holding the consolidated per-device map for
# that receiver. Maps ``device_key`` -> a record with the device's model, the set of
# observed mapped field keys, and an optional per-device availability-timeout
# override. This map is the single source of truth for recreating nested devices
# and their entities on startup, for the dynamic-add listeners, the options-flow
# per-device override, and the 0.1.0 migration.
CONF_DEVICES: Final = "devices"
# Per-receiver list of device keys the user has explicitly ignored. Ignored devices
# never enter the coordinator's pending list, so they cannot be adopted by
# accident and do not reappear after a restart. Mirrors Home Assistant's
# "ignored discovered integrations": the user-facing verb is *Ignore*, never
# "reject". Stored under ``entry.data`` as a list of device keys.
CONF_IGNORED_DEVICES: Final = "ignored_devices"
# Sub-keys inside one ``entry.data[CONF_DEVICES][device_key]`` record. The model
# reuses ``CONF_MODEL`` ("model"); the others are defined here.
DEVICE_FIELDS: Final = "fields"  # sorted list of observed mapped field keys
DEVICE_TIMEOUT_OVERRIDE: Final = "timeout_override"  # int seconds, or absent/None
DEVICE_MOTION_CLEAR_DELAY: Final = "motion_clear_delay"  # int seconds, or absent/None
# Maps ``{field_key: sorted list[str]}`` per device record: the event types
# observed for each event-platform field, persisted so the event entity's
# ``event_types`` survives a restart.
DEVICE_EVENT_TYPES: Final = "event_types"
# Per-device utility-meter calibration sub-record. Holds the user-supplied
# ``{commodity, unit, scale}`` triple that turns a unitless consumption counter
# into an Energy-dashboard-eligible sensor (a real device_class + a convertible
# base unit + ``total_increasing`` + a value scale). Absent (or commodity =
# ``none``) means the consumption field keeps its library/global descriptor.
DEVICE_CALIBRATION: Final = "calibration"
# Per-receiver user mapping overrides. Holds the normalized override object (the same
# shape ``merge_overrides`` consumes: flat field entries, an optional ``models``
# block, and an optional ``skip_keys`` list) edited via the options flow and
# merged over the shipped library at setup.
CONF_USER_MAPPINGS: Final = "user_mappings"
# The locations that were merged into this one, as ``{entry_id: [receiver_id]}``:
# the id each one's registry rows were stored under, and the receivers it had.
# Kept for good, because Home Assistant may start again with registries saved
# before the merge (see ``location_merge.py``).
CONF_MERGED_LOCATIONS: Final = "merged_locations"
# Sub-keys inside the calibration record.
CALIBRATION_COMMODITY: Final = "commodity"  # one of CALIBRATION_COMMODITIES
CALIBRATION_UNIT: Final = "unit"  # an HA-convertible unit for the commodity
CALIBRATION_SCALE: Final = "scale"  # float multiplier on the raw counter

# Commodity choices for the per-device calibration. ``none`` clears the
# calibration; the other three map to a sensor device_class.
COMMODITY_NONE: Final = "none"
COMMODITY_ENERGY: Final = "energy"
COMMODITY_GAS: Final = "gas"
COMMODITY_WATER: Final = "water"
CALIBRATION_COMMODITIES: Final[tuple[str, ...]] = (
    COMMODITY_NONE,
    COMMODITY_ENERGY,
    COMMODITY_GAS,
    COMMODITY_WATER,
)

# The known utility-meter consumption field keys a per-device calibration may be
# applied to (SCM/ERT ``consumption_data``; SCMplus ``Consumption``). The
# calibration overlay (config_flow + entity) only touches these field keys, never
# arbitrary fields.
#
# ``Consumption`` is CamelCased because that is the wire name SCMplus actually
# emits and field matching is case-sensitive -- see the upstream decoder:
# https://github.com/merbanan/rtl_433/blob/90621a8cb56c79b766077cadce4dc37bc613c54c/src/devices/scmplus.c#L126
# The lowercase ``consumption`` is kept alongside it so a user override file that
# defines the old spelling still gets the calibration overlay.
CONSUMPTION_FIELD_KEYS: Final[frozenset[str]] = frozenset(
    {"Consumption", "consumption", "consumption_data"}
)

# --- hass.data keys ---------------------------------------------------------
# Key under ``hass.data[DOMAIN]`` holding the once-loaded **shipped** mapping
# library tuple ``(registry, skip_keys)`` (no user overrides). The library is
# loaded in an executor during receiver setup and shared across receivers so nothing
# re-reads the YAML files on the event loop. Per-receiver user overrides are merged
# over this and cached separately under ``DATA_ENTRY_LIBRARY``.
DATA_LIBRARY: Final = "_library"
# Key under ``hass.data[DOMAIN]`` holding the per-entry merged library map
# ``{entry_id: (registry, skip_keys)}`` — the shipped library with that receiver's
# stored ``CONF_USER_MAPPINGS`` overrides merged in. The coordinator, entity
# platforms, options flow, and diagnostics read their receiver's entry here.
DATA_ENTRY_LIBRARY: Final = "_entry_library"
# Key under ``hass.data[DOMAIN]`` holding the per-entry location aggregators
# ``{entry_id: Rtl433LocationAggregator}`` -- the fan-in that unions every
# receiver's view of one RF device (see ``aggregator.py``). Keyed by the location
# entry id rather than by a receiver, because the union is the one piece of
# runtime state that is explicitly *not* per receiver.
DATA_AGGREGATOR: Final = "_aggregator"
# Key under ``hass.data[DOMAIN]`` holding the lock that lets one location merge
# run at a time.
DATA_MERGE_LOCK: Final = "_merge_lock"
# Key under ``hass.data[DOMAIN]`` holding the tables Home Assistant describes its
# own entities with: each platform's ``icons.json`` device-class map, and its
# ``entity_component`` strings (names, and a binary entity's on/off words).
# Warmed once during receiver setup, because both accessors do file I/O on first use,
# so the discovery payload can preview a field's entity without awaiting.
DATA_ENTITY_META: Final = "_entity_meta"

# --- Defaults ---------------------------------------------------------------
# Default rtl_433 HTTP server port (the documented "-F http" default).
DEFAULT_PORT: Final = 8433
# Default WebSocket path on the rtl_433 HTTP server.
DEFAULT_PATH: Final = "/ws"
# Default availability window in seconds. RF devices signal presence only by
# transmitting; 600 s (10 min) is a conservative default that tolerates slow
# reporters while still detecting genuinely offline devices. Configurable per
# receiver and overridable per device, so this is not a magic constant elsewhere.
DEFAULT_AVAILABILITY_TIMEOUT: Final = 600
# The pre-device-class-defaults global default. The options flow used to persist
# this exact value into a receiver entry's options on every save, so an entry still
# carrying it is assumed to be on the old default (not a deliberate user choice)
# and is migrated to the device-class-aware defaults (see ``async_migrate_entry``
# minors 4 and 7). The options flow now drops the field when it equals the plain
# default, so once healed an entry cannot re-acquire it. Equal to
# ``DEFAULT_AVAILABILITY_TIMEOUT`` today, but pinned separately so the migrations
# stay correct if that default ever changes.
LEGACY_DEFAULT_AVAILABILITY_TIMEOUT: Final = 600
# Sentinel availability-timeout value meaning "never expire": a device that has
# been seen at least once stays available indefinitely (the watchdog skips the
# staleness flip and the entity's ``available`` short-circuits to True). Set
# explicitly per device or, as an explicit receiver default, for every non-overridden
# device.
AVAILABILITY_TIMEOUT_NEVER: Final = 0
# NOTE: there is deliberately no grace window on the receiver-connection availability
# gate. The per-device timeouts above answer "has this radio transmitted
# recently?", which is only meaningful while the integration is listening; once
# the socket is down every device behind the receiver reads unavailable *immediately*
# (see ``coordinator/_watchdog.py``). That is what every Home Assistant
# integration gating on a live connection flag does -- ``mqtt``, ``zwave_js``,
# ``esphome``, ``deconz``, ``unifi``, and the newest arrivals alike -- and it is
# what the Silver-tier ``entity-unavailable`` quality-scale rule asks for: if we
# cannot read the device, say so. A delay would only ever present stale readings
# as current. The "rtl_433 server unreachable" repair issue is the debounced
# half of this (``repairs._UNREACHABLE_GRACE``): the entities tell the truth at
# once, the notification waits until the outage looks real.
# Default seconds after which a motion/event binary_sensor auto-clears to "off"
# when no explicit clear signal arrives. Overridable per device.
DEFAULT_MOTION_CLEAR_DELAY: Final = 90
# Default for the per-receiver manage-settings toggle. New receivers adopt and manage the
# SDR settings by default; users can opt out per receiver via the options flow.
DEFAULT_MANAGE_SETTINGS: Final = True


def class_default_timeout(
    payload: dict[str, Any] | None,
    event_driven_keys: frozenset[str],
) -> int:
    """Return the device-class default availability timeout for a payload.

    Pure classifier (no I/O, no HA deps) used as the third tier of the
    availability-timeout resolution order: when neither a per-device override nor
    an explicit receiver default is set, a device's *class default* is chosen from its
    latest rtl_433 payload. If the payload is a mapping carrying any
    ``event_driven_keys`` key — an open/close/motion/button/doorbell device,
    which transmits only on a state change and so has no periodic check-in — it
    gets :data:`AVAILABILITY_TIMEOUT_NEVER` (never marked unavailable once seen,
    since any finite silence timeout would eventually misfire). Everything else
    (periodic reporters) gets :data:`DEFAULT_AVAILABILITY_TIMEOUT`. A
    missing/non-dict payload (device not yet seen) falls back to the periodic
    default.

    ``event_driven_keys`` is derived from the active device library via
    :func:`pyrtl_433.library.event_driven_field_keys`, so the classification
    stays in sync with the shipped library and any per-receiver user mappings. The
    intersection test itself is
    :func:`pyrtl_433.availability.is_event_driven`; this function only maps its
    boolean onto the integration's two timeout constants.
    """
    if isinstance(payload, dict) and is_event_driven(payload, event_driven_keys):
        return AVAILABILITY_TIMEOUT_NEVER
    return DEFAULT_AVAILABILITY_TIMEOUT


# --- Managed-SDR desired-state Store ---------------------------------------
# The coordinator persists the desired SDR settings in a
# ``homeassistant.helpers.storage.Store`` keyed by the receiver's config
# *subentry* id so a value change never churns the config entry.
# ``SDR_STORE_VERSION`` is the Store schema version; ``sdr_store_key`` builds
# the per-receiver key, so two receivers in one location keep separate desired
# state.
# Version 2 stores ``center_frequency`` in MHz; version 1 stored it in Hz and is
# migrated on load by the coordinator's Store (see ``_SdrStore``).
SDR_STORE_VERSION: Final = 2


def sdr_store_key(receiver_id: str) -> str:
    """Return the desired-state Store key for one receiver subentry."""
    return f"{DOMAIN}.sdr_{receiver_id}"


# --- Dispatcher signal -----------------------------------------------------
# Template for the per-device dispatcher signal. The coordinator sends and the
# entities subscribe using the same formatted key so updates fan out only to
# the device they belong to. Use ``signal_device_update(...)`` to format it.
SIGNAL_DEVICE_UPDATE: Final = "rtl_433_device_update_{receiver_id}_{device_key}"


def signal_device_update(receiver_id: str, device_key: str) -> str:
    """Return the dispatcher signal name for one device under one receiver.

    Coordinator and entities must agree on this key, so both call this helper
    rather than formatting the template independently.
    """
    return SIGNAL_DEVICE_UPDATE.format(receiver_id=receiver_id, device_key=device_key)


# Location-level per-device update signal. The location aggregator
# (``aggregator.py``) subscribes to every receiver's ``SIGNAL_DEVICE_UPDATE`` for a
# device and re-emits the deduped, receiver-agnostic result on this one, so a
# merged device's field entities hear one stream however many receivers decoded
# the transmission. Carries the same
# :class:`~pyrtl_433.normalizer.NormalizedEvent`, narrowed to the fields the
# union actually accepted (the per-receiver link fields ``rssi`` / ``snr`` /
# ``last_seen`` are stripped, and a duplicate or stale value is dropped), so a
# subscriber reads it exactly as it reads the per-receiver form.
SIGNAL_LOCATION_DEVICE_UPDATE: Final = (
    "rtl_433_location_device_update_{location_id}_{device_key}"
)


def signal_location_device_update(location_id: str, device_key: str) -> str:
    """Return the location-scoped update signal name for one merged device.

    ``location_id`` is the location config entry's id -- the scope the merged
    device's identity is minted in -- so the aggregator and the entities agree on
    the key without either of them knowing which receiver received the frame.
    """
    return SIGNAL_LOCATION_DEVICE_UPDATE.format(
        location_id=location_id, device_key=device_key
    )


# Receiver-level "an adopted device needs building" signal. The coordinator's
# new-device callback (wired in ``__init__.py``) dispatches this for a device the
# user has adopted -- either on its first frame of this process, or the moment it
# is adopted from the options flow -- and the entity platforms subscribe to it to
# create the nested device and its entities at runtime (the ``dynamic-devices``
# Quality Scale rule). Carries ``(device_key, model)``.
SIGNAL_NEW_DEVICE: Final = "rtl_433_new_device_{receiver_id}"


def signal_new_device(receiver_id: str) -> str:
    """Return the receiver-level new-device dispatcher signal for one receiver."""
    return SIGNAL_NEW_DEVICE.format(receiver_id=receiver_id)


# Receiver-level "connectivity / SDR meta / server stats changed" signal. The
# coordinator dispatches this (no payload) whenever the receiver's connection state,
# meta/SDR configuration, or server stats change; the statically-registered receiver
# entities subscribe and re-read the coordinator's receiver state.
SIGNAL_RECEIVER_UPDATE: Final = "rtl_433_receiver_update_{receiver_id}"


def signal_receiver_update(receiver_id: str) -> str:
    """Return the receiver-level update dispatcher signal for one receiver."""
    return SIGNAL_RECEIVER_UPDATE.format(receiver_id=receiver_id)


# Receiver-level "the published noise readings changed" signal. The receiver's noise
# estimate arrives as rtl_433 "Auto Level" log lines, which a busy receiver emits
# several times a second as the estimate jitters by a dB or so. Relaying each one
# on :data:`SIGNAL_RECEIVER_UPDATE` would re-write every receiver entity and fill the
# recorder, so the coordinator publishes their time-weighted means at most once
# per :data:`NOISE_PUBLISH_INTERVAL` on this separate signal, which
# only the two noise sensors subscribe to.
SIGNAL_RECEIVER_NOISE: Final = "rtl_433_receiver_noise_{receiver_id}"


def signal_receiver_noise(receiver_id: str) -> str:
    """Return the receiver-level noise-reading dispatcher signal for one receiver."""
    return SIGNAL_RECEIVER_NOISE.format(receiver_id=receiver_id)


# How often the noise sensors are updated at most. A minute keeps the recorder
# to about 1,400 rows a day per sensor while still showing a noise floor that is
# creeping up well before it costs any decodes.
NOISE_PUBLISH_INTERVAL: Final = timedelta(seconds=60)


# Receiver-level "the connection-backed availability gate flipped" signal. The
# coordinator dispatches this (no payload) only on an edge: when the socket drops
# (every device behind the receiver becomes unavailable) and when it comes back. Every
# *device* entity subscribes, so one dispatch repaints the whole receiver. Kept
# separate from
# :data:`SIGNAL_RECEIVER_UPDATE` — which also fires on every meta/stats refresh — so
# a routine receiver poll never writes state for hundreds of device entities.
SIGNAL_RECEIVER_AVAILABILITY: Final = "rtl_433_receiver_availability_{receiver_id}"


def signal_receiver_availability(receiver_id: str) -> str:
    """Return the receiver-level availability-gate dispatcher signal for one receiver."""
    return SIGNAL_RECEIVER_AVAILABILITY.format(receiver_id=receiver_id)


# Location-level "the pending-device list changed" signal. Fired when the
# *membership* of the location's merged candidate list changes — a candidate
# appears on any receiver, or one is adopted, ignored, or forgotten — so the
# WebSocket subscription behind the discovery panel can push a fresh list the
# moment the answer to "what is waiting for me?" actually changes.
#
# Scoped to the **location**, not to the receiver that received the frame. A sensor
# two receivers can both hear is ONE candidate row (``aggregator.py`` merges
# their pending maps), so there is one list and one subscription; a per-receiver
# signal would push the same merged list once per receiver that decoded the same
# transmission.
#
# Deliberately NOT fired for a repeat sighting of a candidate already on the
# list. A busy receiver in an urban area decodes constantly, and a per-frame
# dispatch would push a whole list down every open socket so a count could tick
# up by one. The count and last-seen columns still have to stay fresh, so the
# *websocket layer* re-sends on a slow timer and only when the rendered payload
# actually differs (see ``websocket_api.py``). Keeping that coalescing there
# leaves the coordinator a pure state holder with no idea a UI exists.
SIGNAL_PENDING_UPDATE: Final = "rtl_433_pending_update_{location_id}"


def signal_pending_update(location_id: str) -> str:
    """Return the location-level pending-list-changed dispatcher signal."""
    return SIGNAL_PENDING_UPDATE.format(location_id=location_id)
