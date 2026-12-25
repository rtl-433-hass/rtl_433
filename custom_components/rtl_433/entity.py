"""Shared base entity and receiver-wide platform-setup helper for the integration.

Every ``sensor``/``binary_sensor`` entity created for a device nested under the
receiver config entry derives from :class:`Rtl433Entity`. The base centralizes the
four concerns the platforms would otherwise duplicate:

* **Device registry** — a single :class:`DeviceInfo` keyed by
  ``{receiver_entry_id}:{device_key}`` and linked to the receiver device via
  ``via_device_id`` so every device groups under its receiver.
* **Dispatcher subscription** — each entity subscribes to the per-device signal
  ``signal_device_update(receiver_entry_id, device_key)`` that the coordinator fans a
  :class:`~pyrtl_433.normalizer.NormalizedEvent` out on, and
  unsubscribes in ``async_will_remove_from_hass``.
* **Availability** — computed from the coordinator's ``last_seen`` timestamp
  versus the effective per-device timeout. On startup the entity baselines a
  missing ``last_seen`` to "now" so a restored state shows until the timeout
  elapses ("restore then time out") rather than immediately reading unavailable.
* **State restoration** — via :class:`RestoreEntity`; the field-specific
  subclasses pull the last state in their own ``async_added_to_hass``.

The module also hosts :func:`async_setup_receiver_platform`, the shared
``async_setup_entry`` body used by both the ``sensor`` and ``binary_sensor``
platforms. It runs once on the single receiver config entry and: creates entities for
every device recorded in ``entry.data[CONF_DEVICES]`` (unioned with the fields
the coordinator already knows), subscribes to ``signal_new_device`` to add a new
device's entities at runtime (the ``dynamic-devices`` Quality Scale rule),
registers a per-device listener on ``signal_device_update`` that adds entities as
previously unseen mapped fields arrive, and keeps ``entry.data[CONF_DEVICES]``
current via the idempotent :func:`async_upsert_device` helper.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
import dataclasses
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

from pyrtl_433.library import FieldDescriptor, Registry, lookup
from pyrtl_433.naming import display_name, identity_suffix

from homeassistant.components.sensor import SensorStateClass
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity import DeviceInfo, Entity, EntityCategory
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.restore_state import RestoreEntity
from homeassistant.util import dt as dt_util

from .calibration import COMMODITY_DEVICE_CLASS, normalize_calibration
from .const import (
    AVAILABILITY_TIMEOUT_NEVER,
    CALIBRATION_COMMODITY,
    CALIBRATION_SCALE,
    CALIBRATION_UNIT,
    CONF_DEVICES,
    CONF_MODEL,
    CONSUMPTION_FIELD_KEYS,
    DATA_ENTRY_LIBRARY,
    DEVICE_CALIBRATION,
    DEVICE_EVENT_TYPES,
    DEVICE_FIELDS,
    DOMAIN,
    MANUFACTURER,
    signal_device_update,
    signal_new_device,
    signal_receiver_availability,
    signal_receiver_update,
)
from .sdr_settings import SDR_SETTINGS

if TYPE_CHECKING:
    from pyrtl_433.normalizer import NormalizedEvent

    from .coordinator import Rtl433Coordinator
    from .sdr_settings import SdrSetting


# Seconds a replayed value waits before it is written, so a reconnect backlog
# burst is recorded once (see ``Rtl433Entity._handle_dispatch``).
REPLAY_WRITE_DELAY = 1.0

# Key under which a field entity persists the server timestamp of its value in
# its restore data (see ``Rtl433Entity._value_time``).
RESTORE_EVENT_TIME = "event_time"


def restored_event_time(stored: dict[str, Any]) -> datetime | None:
    """Return the value timestamp persisted in restore data, or ``None``."""
    raw = stored.get(RESTORE_EVENT_TIME)
    if not isinstance(raw, str):
        return None
    return dt_util.parse_datetime(raw)


def stored_event_time(value_time: datetime | None) -> str | None:
    """Return ``value_time`` in the form restore data persists it."""
    return value_time.isoformat() if value_time is not None else None


def _resolve_entity_category(value: str | None) -> EntityCategory | None:
    """Map a descriptor's ``entity_category`` string to the HA enum.

    The library stores the category as a plain string (e.g. ``"diagnostic"``);
    an unrecognized value is treated as "no category" rather than raising.
    """
    if value is None:
        return None
    try:
        return EntityCategory(value)
    except ValueError:
        return None


def _apply_calibration(
    descriptor: FieldDescriptor, calibration: dict[str, Any]
) -> FieldDescriptor:
    """Overlay a per-device calibration onto a consumption field descriptor.

    Highest precedence: the calibration's commodity device_class, convertible base
    unit, ``state_class: total_increasing`` and value scale replace the library
    descriptor's, making a unitless counter Energy-dashboard-eligible. The base
    ``consumption``/``consumption_data`` descriptors carry
    ``value_transform: {int: true}``; merging a ``scale`` makes the transform
    float-valued, which is correct for an energy/volume reading. The caller has
    already validated the calibration via :func:`normalize_calibration`.
    """
    commodity = calibration[CALIBRATION_COMMODITY]
    transform = dict(descriptor.value_transform or {})
    transform["scale"] = calibration[CALIBRATION_SCALE]
    return dataclasses.replace(
        descriptor,
        device_class=COMMODITY_DEVICE_CLASS[commodity].value,
        unit_of_measurement=calibration[CALIBRATION_UNIT],
        state_class=SensorStateClass.TOTAL_INCREASING.value,
        value_transform=transform,
    )


class Rtl433Entity(RestoreEntity):
    """Base entity for one mapped field of one rtl_433 device.

    Subclasses (``Rtl433Sensor`` / ``Rtl433BinarySensor``) supply the value
    handling; this class owns identity, device info, availability, and the
    dispatcher lifecycle.
    """

    _attr_has_entity_name = True
    _attr_should_poll = False

    def __init__(
        self,
        coordinator: Rtl433Coordinator,
        receiver_entry_id: str,
        device_key: str,
        model: str,
        descriptor: FieldDescriptor,
    ) -> None:
        """Initialize identity, device info, and entity description fields."""
        self._coordinator = coordinator
        self._receiver_entry_id = receiver_entry_id
        self._device_key = device_key
        self._descriptor = descriptor

        # Instance-scoped unique_id: scoping by the parent receiver entry id means two
        # receivers observing the same model+id never collide.
        self._attr_unique_id = (
            f"{receiver_entry_id}:{device_key}:{descriptor.object_suffix}"
        )

        # Per-field entity metadata common to both platforms. ``_attr_name`` is a
        # device-relative name because ``_attr_has_entity_name`` is set. A
        # descriptor with no name is left UNSET (not None) so HA derives the
        # name from ``device_class`` — setting ``_attr_name = None`` explicitly
        # would instead produce a nameless entity.
        if descriptor.name is not None:
            self._attr_name = descriptor.name
        self._attr_entity_category = _resolve_entity_category(
            descriptor.entity_category
        )
        self._attr_entity_registry_enabled_default = descriptor.enabled_by_default
        if descriptor.icon is not None:
            self._attr_icon = descriptor.icon

        device_name = display_name(model, device_key)
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, f"{receiver_entry_id}:{device_key}")},
            name=device_name,
            model=model or None,
            serial_number=identity_suffix(model, device_key),
            manufacturer=MANUFACTURER,
            # The receiver device is registered by ``async_setup_entry`` before any
            # platform is forwarded, so the lookup always resolves; ``via_device``
            # (the identifier tuple) is deprecated and gone from ``DeviceInfo``.
            via_device_id=dr.async_get_device_id_by_identifier(
                coordinator.hass,
                (DOMAIN, receiver_entry_id),
                config_entry_id=receiver_entry_id,
            ),
        )

        self._unsub_dispatcher: Callable[[], None] | None = None
        self._unsub_receiver_availability: Callable[[], None] | None = None

        # Server ``event_time`` of the frame behind the current value, persisted
        # in the subclasses' restore data (see ``_replay_is_newer``). ``None``
        # means unknown: no value yet, restore data that predates it, or a
        # server that sends no timestamps.
        self._value_time: datetime | None = None
        # True once a frame received in this process confirmed the value: a live
        # transmission, or a replay at least as new as what restore held and
        # still within the silence timeout. A value that exists only because it
        # was restored may be older than the last one recorded (Home Assistant
        # dumps restore state every 15 minutes and skips that dump on a hard
        # reboot), so a measurement stays unavailable until this flips rather
        # than being written into the Recorder at the reconnect clock.
        self._heard_this_session = False
        self._unsub_replay_write: CALLBACK_TYPE | None = None

    # ------------------------------------------------------------------ #
    # Availability                                                       #
    # ------------------------------------------------------------------ #
    @property
    def available(self) -> bool:
        """Return whether the receiver is connected and the device seen within its timeout.

        Two gates, both owned by the coordinator (see ``coordinator/_watchdog.py``):

        * **Receiver connection.** ``receiver_available`` is ``False`` the moment the
          receiver's WebSocket drops — no grace window. The integration is then
          hearing nothing at all, so no device's cached state means anything and
          every entity behind the receiver reads unavailable — including never-expire
          devices, whose exemption is from *silence*, not from the transport
          being gone.
        * **Per-device silence.** Mirrors the coordinator's watchdog logic but
          evaluated lazily so the value is correct between watchdog ticks too. On
          startup the entity baselines ``last_seen`` to "now" (see
          :meth:`async_added_to_hass`), so a restored never-expire device reads
          available until it is heard again. A timeout of ``0`` is never-expire:
          once the device has been seen at least once it stays available
          indefinitely (still unavailable when never seen).
        * **This session.** A measurement sensor with a finite timeout also
          requires a frame received in this process (see
          :meth:`_requires_session_frame`). The startup baseline would otherwise
          make a restored temperature look current for the whole timeout, and
          the receiver-availability repaint would record that old number with a
          new timestamp. Never-expire devices are exempt: their restored state
          is the state, not a stale sample of a fast series. Event and binary
          sensors are exempt too: a contact's restored open/closed *is* the
          state, and an event entity that started ``unavailable`` would swallow
          the first real press (device triggers ignore that transition).

        Routes through the coordinator's ``_effective_timeout`` so the
        device-class-aware resolution (and never-expire) is identical to the
        watchdog's.
        """
        if not self._coordinator.receiver_available:
            return False
        last_seen = self._coordinator.last_seen.get(self._device_key)
        if last_seen is None:
            return False
        timeout = self._coordinator._effective_timeout(self._device_key)
        if timeout == AVAILABILITY_TIMEOUT_NEVER:
            return True
        if self._requires_session_frame() and not self._heard_this_session:
            return False
        return (dt_util.utcnow() - last_seen) <= timedelta(seconds=timeout)

    def _requires_session_frame(self) -> bool:
        """Whether a finite timeout also requires a frame from this process.

        Measurement sensors override this. Everyone else keeps the restored
        state visible: an event entity must start available so the first press
        is not dropped, and a binary sensor's restored value is the state.
        """
        return False

    # ------------------------------------------------------------------ #
    # Lifecycle                                                          #
    # ------------------------------------------------------------------ #
    async def async_added_to_hass(self) -> None:
        """Restore last state, baseline last-seen, and subscribe to updates."""
        await super().async_added_to_hass()

        # "Restore then time out": if the coordinator has no
        # last-seen for this device yet (fresh start, device silent so far),
        # baseline it to now so the restored state shows until the timeout
        # elapses instead of reading unavailable immediately. A real event
        # overwrites this with its true timestamp.
        # After a reload the time from before it is kept, so a device that had
        # already gone silent does not get a fresh timeout.
        self._coordinator.last_seen.setdefault(self._device_key, dt_util.utcnow())
        self._coordinator.available.setdefault(self._device_key, True)

        # Let the subclass re-apply its restored value (if any).
        await self._async_restore_state()
        # On a reload that value is the one the entity just held, not a snapshot
        # that may predate it, so it stays confirmed if it was before.
        if self._descriptor.object_suffix in self._coordinator.session.heard.get(
            self._device_key, ()
        ):
            self._heard_this_session = True

        # The server's reconnect backlog usually arrives before the platforms
        # are set up, so the coordinator's cached frame for this device may be a
        # replay that is newer than the value just restored -- a door that
        # opened while Home Assistant was restarting. Adopt it now. Home
        # Assistant writes the first state when this method returns, so do not
        # schedule a second write.
        cached = self._coordinator.devices.get(self._device_key)
        if cached is not None and cached.is_replay:
            self._adopt_replay(cached, schedule_write=False)

        self._unsub_dispatcher = async_dispatcher_connect(
            self.hass,
            signal_device_update(self._receiver_entry_id, self._device_key),
            self._handle_dispatch,
        )
        # The receiver-connection gate flips for every device at once and is not tied
        # to any device's event stream, so it gets its own receiver-wide signal. It
        # fires only on a connection edge, so this subscription costs one state
        # write per entity per outage.
        self._unsub_receiver_availability = async_dispatcher_connect(
            self.hass,
            signal_receiver_availability(self._receiver_entry_id),
            self._handle_receiver_availability,
        )

    async def async_will_remove_from_hass(self) -> None:
        """Tear down the dispatcher subscriptions and any pending replay write."""
        self._cancel_replay_write()
        if self._unsub_dispatcher is not None:
            self._unsub_dispatcher()
            self._unsub_dispatcher = None
        if self._unsub_receiver_availability is not None:
            self._unsub_receiver_availability()
            self._unsub_receiver_availability = None

    # ------------------------------------------------------------------ #
    # Update handling                                                    #
    # ------------------------------------------------------------------ #
    @callback
    def _handle_dispatch(self, event: NormalizedEvent) -> None:
        """Handle a dispatched event for this device.

        Three classes of dispatch, in order:

        * ``is_repaint`` -- the availability watchdog re-sent the device's
          *cached* last frame only so entities re-read ``available``. Its value
          is not news: re-applying it could overwrite a newer restored value and
          would re-arm a binary sensor's ``clear_delay`` timer. Only re-write.
        * ``is_replay`` -- the server's reconnect backlog: frames already
          delivered, frames sent while Home Assistant was not listening, and
          frames from before this connection. Only the middle kind is news, and
          the timestamp is what tells them apart, so a frame is adopted only
          when it is at least as new as the value the entity holds (see
          :meth:`_replay_is_newer`). The write is deferred so a burst of backlog
          frames is recorded once, as its newest value, rather than as a run of
          historical readings all stamped "now".
        * live -- apply the field when the frame carries it, then write (a
          field-less live frame still writes so ``available`` is re-read).
        """
        if event.is_repaint:
            self.async_write_ha_state()
            return
        if event.is_replay:
            self._adopt_replay(event)
            return
        if self._descriptor.field_key in event.fields:
            self._adopt_frame(event)
            self._mark_heard()
        # A live write supersedes a replayed value still waiting to be written.
        self._cancel_replay_write()
        self.async_write_ha_state()

    def _adopt_replay(
        self, event: NormalizedEvent, *, schedule_write: bool = True
    ) -> None:
        """Adopt a replay that is at least as new as the held value.

        The server replays in order, so a frame as new as the held value that
        nothing newer follows is the server's latest reading: it confirms a
        restored value even when the number is the same. A reading older than
        the silence timeout confirms nothing, because the device would be
        unavailable by now had Home Assistant kept running. Its value is still
        adopted, for comparison with later frames.

        Written when the value changed or was just confirmed. Anything else is
        the already-delivered tail of the backlog, and writing it would add a
        row on every reconnect for a ``force_update`` sensor.
        """
        if not self._replay_is_newer(event):
            return
        before = self._current_value()
        was_heard = self._heard_this_session
        self._adopt_frame(event)
        if self._within_silence_timeout(event.event_time):
            self._mark_heard()
        confirmed = self._heard_this_session and not was_heard
        if schedule_write and (confirmed or self._current_value() != before):
            self._schedule_replay_write()

    def _mark_heard(self) -> None:
        """Record, for this entity and any reload of it, that its value is confirmed."""
        self._heard_this_session = True
        self._coordinator.session.heard.setdefault(self._device_key, set()).add(
            self._descriptor.object_suffix
        )

    def _within_silence_timeout(self, when: datetime | None) -> bool:
        """Whether a reading sent at ``when`` is recent enough to be current."""
        timeout = self._coordinator._effective_timeout(self._device_key)
        if timeout == AVAILABILITY_TIMEOUT_NEVER:
            return True
        return when is not None and dt_util.utcnow() - when <= timedelta(
            seconds=timeout
        )

    def _replay_is_newer(self, event: NormalizedEvent) -> bool:
        """Whether a replayed frame should replace the entity's value.

        Server time is compared with server time, so clock skew between the
        server and Home Assistant does not matter. An *equal* timestamp is
        accepted so a reload that changed the field's transform (a utility-meter
        calibration) re-applies it to the frame behind a restored value. A frame
        with no timestamp is never adopted (the library classifies those live).
        """
        if not self._accepts_replay():
            return False
        if self._descriptor.field_key not in event.fields:
            return False
        if event.event_time is None:
            return False
        return self._value_time is None or event.event_time >= self._value_time

    def _adopt_frame(self, event: NormalizedEvent) -> None:
        """Apply the frame's value for this field and remember when it was sent."""
        self._apply_value(event.fields[self._descriptor.field_key])
        self._value_time = event.event_time

    def _seed_from_coordinator(self) -> None:
        """Seed the value from the coordinator's cached *live* frame, if any.

        Called at the end of the field subclasses' ``__init__``; it covers a
        device that transmitted before its entity existed. A replayed cached
        frame is left to :meth:`async_added_to_hass`, which first restores the
        previous value so the two can be compared.
        """
        cached = self._coordinator.devices.get(self._device_key)
        if (
            cached is not None
            and not cached.is_replay
            and self._descriptor.field_key in cached.fields
        ):
            self._adopt_frame(cached)
            self._mark_heard()

    def _schedule_replay_write(self) -> None:
        """Write state once the backlog burst has settled.

        Not re-armed while pending, so a steady stream of replayed frames is
        still written at most :data:`REPLAY_WRITE_DELAY` after the first.
        A backlog that arrives slower than that delay can therefore record an
        intermediate frame, and the coordinator cache keeps the last frame
        received rather than the one with the greatest ``event_time``. Both are
        follow-ups; neither is what publishes a stale restore on reconnect.
        """
        if self._unsub_replay_write is None:
            self._unsub_replay_write = async_call_later(
                self.hass, REPLAY_WRITE_DELAY, self._write_replayed_value
            )

    def _cancel_replay_write(self) -> None:
        """Drop a pending deferred replay write, if any."""
        if self._unsub_replay_write is not None:
            self._unsub_replay_write()
            self._unsub_replay_write = None

    @callback
    def _write_replayed_value(self, _now: datetime) -> None:
        """Write the newest replayed value (deferred; see ``_handle_dispatch``)."""
        self._unsub_replay_write = None
        self.async_write_ha_state()

    @callback
    def _handle_receiver_availability(self) -> None:
        """Repaint when the receiver-connection availability gate flips.

        Values are untouched — only ``available`` changed — so this just re-reads
        the entity state. The Last-seen sensor, the one device entity that
        overrides ``available``, is repainted by the same signal.

        The write is not skipped on the recovery edge. Suppressing it would hide
        a same-session value after a socket blip, and would not stop the
        framework's first write or a watchdog repaint from publishing a restored
        number. Periodic sensors stay unavailable until :attr:`_heard_this_session`
        so this write records ``unavailable`` rather than the restored measurement.
        """
        self.async_write_ha_state()

    # ------------------------------------------------------------------ #
    # Subclass hooks                                                     #
    # ------------------------------------------------------------------ #
    def _apply_value(self, raw_value: Any) -> None:
        """Apply a fresh raw value to the entity's state. Overridden."""
        raise NotImplementedError

    async def _async_restore_state(self) -> None:
        """Re-apply the last known state on startup. Overridden."""
        raise NotImplementedError

    def _current_value(self) -> Any:
        """Return the current value, to tell whether a replay changed it.

        Overridden by every entity that takes the base replay path; the event
        and Last seen entities replace ``_handle_dispatch`` and never reach it.
        """
        raise NotImplementedError

    def _accepts_replay(self) -> bool:
        """Whether a replayed frame may set this entity's value."""
        return True

    def note_creating_frame(self, event: NormalizedEvent) -> None:
        """Hear about the frame whose new field created this entity.

        Called before the entity is added. A no-op here: measurement entities
        already seed their value from the coordinator's cached frame, which is
        this one. The event platform overrides it, because a press has to fire.
        """


class Rtl433ReceiverEntity(Entity):
    """Base for statically-registered entities on the receiver device itself.

    Unlike :class:`Rtl433Entity` (one per device field, availability gated by the
    per-device timeout), receiver entities are one-per-receiver, attach to the receiver device,
    and re-read the coordinator's receiver state on every ``signal_receiver_update``.

    They also subscribe to ``signal_receiver_availability``, which fires only when the
    receiver-connection gate flips (see ``coordinator/_watchdog.py``), so a
    connection-gated receiver entity repaints on exactly the edge where its
    ``available`` changes. Subclasses that do not read the gate (the connectivity
    sensor, the SDR controls) simply re-write an unchanged state on that edge.
    """

    _attr_has_entity_name = True
    _attr_should_poll = False

    def __init__(self, coordinator: Rtl433Coordinator, receiver_entry_id: str) -> None:
        """Attach to the receiver device and remember the coordinator."""
        self._coordinator = coordinator
        self._receiver_entry_id = receiver_entry_id
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, receiver_entry_id)},
        )
        self._unsub_receiver: Callable[[], None] | None = None
        self._unsub_receiver_availability: Callable[[], None] | None = None

    async def async_added_to_hass(self) -> None:
        """Subscribe to the receiver-update and availability-gate signals."""
        await super().async_added_to_hass()
        self._unsub_receiver = async_dispatcher_connect(
            self.hass,
            signal_receiver_update(self._receiver_entry_id),
            self._handle_receiver_update,
        )
        self._unsub_receiver_availability = async_dispatcher_connect(
            self.hass,
            signal_receiver_availability(self._receiver_entry_id),
            self._handle_receiver_update,
        )

    async def async_will_remove_from_hass(self) -> None:
        """Tear down both receiver subscriptions."""
        if self._unsub_receiver is not None:
            self._unsub_receiver()
            self._unsub_receiver = None
        if self._unsub_receiver_availability is not None:
            self._unsub_receiver_availability()
            self._unsub_receiver_availability = None

    @callback
    def _handle_receiver_update(self) -> None:
        """Re-read receiver state and write the entity state."""
        self.async_write_ha_state()


class Rtl433ReceiverControl(Rtl433ReceiverEntity):
    """Shared base for the managed SDR control entities on the receiver device.

    The ``number`` / ``select`` / ``switch`` control platforms each subclass this
    (alongside the matching HA entity mixin) so the four concerns common to every
    control live in one place: attachment to the receiver device (inherited from
    :class:`Rtl433ReceiverEntity`), the :data:`EntityCategory.CONFIG` category, the
    stable unique_id ``f"{receiver_entry_id}:hub:{object_suffix}"``, and the
    device-relative entity name — all sourced from the field's
    :class:`~custom_components.rtl_433.sdr_settings.SdrSetting`.

    Read-back/repaint is inherited too: :class:`Rtl433ReceiverEntity` subscribes to
    ``signal_receiver_update`` and its ``_handle_receiver_update`` calls
    ``async_write_ha_state``, so after a write the coordinator's post-read-back
    ``signal_receiver_update`` repaints the control with the server's actual value.
    """

    _attr_entity_category = EntityCategory.CONFIG

    def __init__(
        self,
        coordinator: Rtl433Coordinator,
        receiver_entry_id: str,
        setting: SdrSetting,
    ) -> None:
        """Attach to the receiver device and adopt the setting's identity/name."""
        super().__init__(coordinator, receiver_entry_id)
        self._setting = setting
        self._attr_unique_id = f"{receiver_entry_id}:hub:{setting.object_suffix}"
        self._attr_name = setting.name

    @property
    def available(self) -> bool:
        """Apply the setting's runtime availability gate to the current meta.

        Re-evaluated on every ``signal_receiver_update`` (inherited repaint), so a
        control like ``hop_interval`` / ``center_frequency`` appears or hides as
        the server's frequency configuration changes. Defaults to available.
        """
        return self._setting.available(self._coordinator.meta)


async def async_setup_receiver_controls(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
    platform: str,
    control_cls: Callable[[Rtl433Coordinator, str, SdrSetting], Rtl433ReceiverControl],
) -> None:
    """Register the receiver's managed controls for one control platform.

    Shared by the ``number`` / ``select`` / ``switch`` platforms, which differ
    only in their entity class. When the receiver's ``manage_settings`` toggle is off
    it creates **no** entities and returns immediately; when management is on it
    statically registers one ``control_cls`` per :data:`SDR_SETTINGS` entry whose
    ``platform`` matches and whose capability gate is satisfied.
    """
    coordinator: Rtl433Coordinator = hass.data[DOMAIN][entry.entry_id]
    if not coordinator.manage_settings:
        return
    async_add_entities(
        control_cls(coordinator, entry.entry_id, setting)
        for setting in SDR_SETTINGS
        if setting.platform == platform and setting.capability(coordinator.meta)
    )


# --------------------------------------------------------------------------- #
# Devices-map helper.                                                          #
# --------------------------------------------------------------------------- #
def resolve_event_type(descriptor: FieldDescriptor, raw: Any) -> str:
    """Return the event type one raw field value should fire as.

    A descriptor may declare an ``event_map`` naming each value it expects --
    a doorbell's ``0`` / ``1`` becoming ``ring`` / ``secret_knock``. A value the
    map does not name, and a descriptor with no map at all (the plain button
    case), fall back to the value as a string, unchanged.

    Shared with the panel's reading preview
    (:func:`~.websocket_api._reading_state`), which has to show the same word the
    entity will fire, or the preview would name a doorbell press one thing and
    the automation another.
    """
    event_map = descriptor.event_map
    return event_map.get(str(raw), str(raw)) if event_map else str(raw)


async def async_upsert_device(
    hass: HomeAssistant,
    entry: ConfigEntry,
    device_key: str,
    *,
    model: str | None = None,
    fields: Iterable[str] | None = None,
) -> None:
    """Merge a device's model/fields into ``entry.data[CONF_DEVICES]``.

    The devices map is the authoritative source of truth for recreating nested
    devices/entities on startup. This helper is idempotent and writes only when
    the stored record actually changes: fields are unioned (and stored sorted for
    diff-friendly entries), the model is set when provided. Concurrent
    ``sensor``/``binary_sensor`` setups (and the dynamic-add listeners) converge
    because every write is a union, never a clobber.
    """
    devices = {k: dict(v) for k, v in entry.data.get(CONF_DEVICES, {}).items()}
    rec = devices.setdefault(device_key, {CONF_MODEL: model or "", DEVICE_FIELDS: []})
    changed = False
    if model and rec.get(CONF_MODEL) != model:
        rec[CONF_MODEL] = model
        changed = True
    if fields:
        merged = sorted(set(rec.get(DEVICE_FIELDS, [])) | set(fields))
        if merged != rec.get(DEVICE_FIELDS, []):
            rec[DEVICE_FIELDS] = merged
            changed = True
    if changed:
        hass.config_entries.async_update_entry(
            entry, data={**entry.data, CONF_DEVICES: devices}
        )


async def async_upsert_event_types(
    hass: HomeAssistant,
    entry: ConfigEntry,
    device_key: str,
    field_key: str,
    types: Iterable[str],
) -> None:
    """Union observed event types into the receiver devices map, stored sorted.

    Writes ``entry.data[CONF_DEVICES][device_key][DEVICE_EVENT_TYPES][field_key]``
    only when the stored set for that field actually grows (a no-op otherwise),
    mirroring :func:`async_upsert_device`'s idempotent union-write so concurrent
    writes converge. Tolerates a record with no ``DEVICE_EVENT_TYPES`` key yet
    (treated as ``{}``) and deep-copies the per-field dict so the stored data is
    never mutated in place.
    """
    devices = {k: dict(v) for k, v in entry.data.get(CONF_DEVICES, {}).items()}
    rec = devices.setdefault(device_key, {CONF_MODEL: "", DEVICE_FIELDS: []})
    by_field = {k: list(v) for k, v in rec.get(DEVICE_EVENT_TYPES, {}).items()}
    merged = sorted(set(by_field.get(field_key, [])) | set(types))
    if merged == by_field.get(field_key, []):
        return
    by_field[field_key] = merged
    rec[DEVICE_EVENT_TYPES] = by_field
    devices[device_key] = rec
    hass.config_entries.async_update_entry(
        entry, data={**entry.data, CONF_DEVICES: devices}
    )


# --------------------------------------------------------------------------- #
# Receiver-wide platform setup (sensor + binary_sensor use the same flow).          #
# --------------------------------------------------------------------------- #
@dataclasses.dataclass(frozen=True, slots=True)
class PlatformEntities:
    """The entities one platform creates for each device.

    ``per_device_factory`` is for a single entity that is not driven by a
    field, such as the sensor platform's "Last seen" sensor. It is called once
    per device, as ``per_device_factory(coordinator, entry_id, device_key,
    model)``. Taking it as a callable keeps this module from importing the
    platform modules. A platform that leaves it unset creates no such entity.
    """

    platform: str
    entity_cls: Callable[..., Rtl433Entity]
    per_device_factory: (
        Callable[[Rtl433Coordinator, str, str, str], Rtl433Entity] | None
    ) = None


async def async_setup_receiver_platform(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
    entities: PlatformEntities,
) -> None:
    """Set up one entity platform for every device nested under the receiver entry.

    Runs once on the single receiver config entry. It:

    1. creates entities for every device in ``entry.data[CONF_DEVICES]`` (unioned
       with the fields the coordinator already knows for that device);
    2. subscribes to ``signal_new_device(entry_id)`` so the entities of a device
       the user adopts are created at runtime;
    3. for each device, registers a ``signal_device_update`` listener that adds
       entities as previously unseen mapped fields arrive; and
    4. keeps ``entry.data[CONF_DEVICES]`` current via :func:`async_upsert_device`.

    Every platform runs this independently. Each only builds descriptors whose
    ``platform`` matches, and the devices-map writes are idempotent unions, so
    the platforms converge.
    """
    await _ReceiverPlatform(hass, entry, async_add_entities, entities).async_setup()


class _ReceiverPlatform:
    """One platform's entities for every device nested under a receiver entry.

    Entities are created from three places: the stored devices map at setup, a
    device being adopted, and a device reporting a field for the first time.
    This remembers what it has created, so that none of them creates the same
    entity twice.

    The two dispatcher listeners are small ``@callback`` closures that call a
    method, where a decorated method would be more direct. mutmut does not
    mutate a decorated function, so this is what keeps the logic they run
    covered by mutation testing.
    """

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        async_add_entities: AddEntitiesCallback,
        entities: PlatformEntities,
    ) -> None:
        """Initialize with nothing created yet."""
        self._hass = hass
        self._entry = entry
        self._async_add_entities = async_add_entities
        self._entities = entities
        self._coordinator: Rtl433Coordinator = hass.data[DOMAIN][entry.entry_id]
        # The receiver's merged library (shipped plus its user overrides). It
        # was cached at setup, so a descriptor lookup never re-reads the YAML
        # files on the event loop.
        self._registry: Registry | None = (
            hass.data[DOMAIN]
            .get(DATA_ENTRY_LIBRARY, {})
            .get(entry.entry_id, (None, None))[0]
        )
        # The unique_ids created so far, by device key.
        self._created: dict[str, set[str]] = {}
        # The device keys whose ``per_device_factory`` entity has been created.
        self._extra_created: set[str] = set()
        # How to stop listening for the new fields of each device, by device
        # key. Kept so that removing a device can stop its listener.
        self._field_unsubs: dict[str, Callable[[], None]] = {}

    async def async_setup(self) -> None:
        """Create the entities of every stored device, then follow changes."""
        # Lets ``async_remove_config_entry_device`` reach what this platform
        # holds for a device.
        self._coordinator.device_removers.append(self._remove_device)
        self._entry.async_on_unload(self._teardown)

        for device_key, record in self._entry.data.get(CONF_DEVICES, {}).items():
            await self._async_add_stored_device(device_key, record)

        @callback
        def handle_new_device(device_key: str, model: str) -> None:
            self._add_adopted_device(device_key, model)

        self._entry.async_on_unload(
            async_dispatcher_connect(
                self._hass,
                signal_new_device(self._entry.entry_id),
                handle_new_device,
            )
        )

    async def _async_add_stored_device(
        self, device_key: str, record: dict[str, Any]
    ) -> None:
        """Create the entities of a device from its record in the devices map."""
        model = record.get(CONF_MODEL, "")
        fields = set(
            record.get(DEVICE_FIELDS, [])
        ) | self._coordinator.device_fields.get(device_key, set())
        self._async_add_entities(
            self._build(device_key, model, fields)
            + self._build_extra(device_key, model)
        )
        # Store any field the coordinator knows of that the map does not.
        await async_upsert_device(
            self._hass, self._entry, device_key, model=model, fields=fields
        )
        self._listen_for_new_fields(device_key, model)

    def _add_adopted_device(self, device_key: str, model: str) -> None:
        """Create the entities of a device that has just been adopted."""
        fields = self._coordinator.device_fields.get(device_key, set())
        new_entities = self._build(device_key, model, fields) + self._build_extra(
            device_key, model
        )
        if new_entities:
            self._async_add_entities(new_entities)
        self._listen_for_new_fields(device_key, model)
        self._hass.async_create_task(
            async_upsert_device(
                self._hass, self._entry, device_key, model=model, fields=fields
            )
        )

    def _listen_for_new_fields(self, device_key: str, model: str) -> None:
        """Add entities as a device reports fields it has not reported before.

        Does nothing when already listening for this device, as when the
        new-device signal fires for it a second time.
        """
        if device_key in self._field_unsubs:
            return

        @callback
        def handle_update(event: NormalizedEvent) -> None:
            self._add_new_fields(device_key, model, event)

        self._field_unsubs[device_key] = async_dispatcher_connect(
            self._hass,
            signal_device_update(self._entry.entry_id, device_key),
            handle_update,
        )

    def _add_new_fields(
        self, device_key: str, model: str, event: NormalizedEvent
    ) -> None:
        """Add entities for the fields of ``event`` that have none yet."""
        incoming = set(event.fields)
        new_entities = self._build(device_key, model, incoming)
        if not new_entities:
            return
        # The dispatcher iterates over a copy of its listeners, so an entity
        # created here never receives the frame that created it.
        for entity in new_entities:
            entity.note_creating_frame(event)
        self._async_add_entities(new_entities)
        # A new entity means at least one mapped field that is not stored yet.
        # ``async_upsert_device`` only writes when the stored set grows.
        mapped = {
            field_key
            for field_key in incoming
            if self._descriptor_for(field_key, model) is not None
        }
        self._hass.async_create_task(
            async_upsert_device(self._hass, self._entry, device_key, fields=mapped)
        )

    def _build(
        self, device_key: str, model: str, field_keys: Iterable[str]
    ) -> list[Rtl433Entity]:
        """Build an entity for each given field that does not have one yet."""
        seen = self._created.setdefault(device_key, set())
        calibration = self._calibration_for(device_key)
        new_entities: list[Rtl433Entity] = []
        # Sorted because every caller passes a *set*, and set iteration order for
        # strings varies per process (PYTHONHASHSEED is not pinned). That order is
        # observable: several field keys share an ``object_suffix`` -- a device
        # reporting both ``rain_in`` and ``rain_mm`` maps both to ``RT`` -- so
        # which one wins the unique_id, and therefore which entity is created and
        # which is deduped away, was previously decided by the hash seed. Sorting
        # makes it the same field on every run and every host.
        for field_key in sorted(field_keys):
            descriptor = self._descriptor_for(field_key, model)
            if descriptor is None:
                continue
            # A per-device calibration overrides the library descriptor of the
            # device's consumption fields.
            if calibration is not None and field_key in CONSUMPTION_FIELD_KEYS:
                descriptor = _apply_calibration(descriptor, calibration)
            unique_id = (
                f"{self._entry.entry_id}:{device_key}:{descriptor.object_suffix}"
            )
            if unique_id in seen:
                continue
            seen.add(unique_id)
            new_entities.append(
                self._entities.entity_cls(
                    self._coordinator,
                    self._entry.entry_id,
                    device_key,
                    model,
                    descriptor,
                )
            )
        return new_entities

    def _build_extra(self, device_key: str, model: str) -> list[Rtl433Entity]:
        """Build the ``per_device_factory`` entity of a device, once.

        Returns an empty list when the platform has no factory, and on every
        call for a device after the first, so that callers can always append
        the result.
        """
        factory = self._entities.per_device_factory
        if factory is None or device_key in self._extra_created:
            return []
        self._extra_created.add(device_key)
        return [factory(self._coordinator, self._entry.entry_id, device_key, model)]

    def _descriptor_for(self, field_key: str, model: str) -> FieldDescriptor | None:
        """Return the descriptor of a field, or ``None`` if it is not ours.

        A library entry scoped to ``model`` wins over the global one. A field
        with no descriptor, or one for another platform, gets no entity here.
        """
        descriptor = lookup(field_key, model, self._registry)
        if descriptor is None or descriptor.platform != self._entities.platform:
            return None
        return descriptor

    def _calibration_for(self, device_key: str) -> dict[str, Any] | None:
        """Return the validated calibration of a device, or ``None``.

        Read from the device's stored record on every build, so that a reload
        picks up a calibration that has just been saved.
        """
        record = self._entry.data.get(CONF_DEVICES, {}).get(device_key, {})
        return normalize_calibration(record.get(DEVICE_CALIBRATION))

    def _remove_device(self, device_key: str) -> None:
        """Forget what was created for a device that is being removed.

        Without this, the device would be skipped as "already created" when it
        is adopted again.
        """
        self._created.pop(device_key, None)
        self._extra_created.discard(device_key)
        unsub = self._field_unsubs.pop(device_key, None)
        if unsub is not None:
            unsub()

    def _teardown(self) -> None:
        """Stop every listener, so that a reloaded entry starts clean."""
        for unsub in list(self._field_unsubs.values()):
            unsub()
        self._field_unsubs.clear()
        if self._remove_device in self._coordinator.device_removers:
            self._coordinator.device_removers.remove(self._remove_device)
