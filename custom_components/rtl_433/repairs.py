"""Repairs surface for the rtl_433 integration.

Scope is deliberately tight: repairs cover only *genuinely
actionable* problems, not speculative ones). Three receiver-scoped issues live here:

- **server unreachable** — raised when a receiver's WebSocket coordinator has been
  unable to stay connected, cleared automatically the moment it comes back.
- **sample rate low for band** — an advisory raised when a *single* high-band
  frequency (>= 800 MHz) is left at the bare default sample rate. Its fix flow is
  a two-option menu: *apply* rtl_433's own 1.024 MS/s default (persisted via
  ``set_sdr`` so it survives a restart even when the receiver is offline), or *keep*
  the current rate and durably silence the advisory for this receiver. Many devices
  decode fine at the low rate, so the advisory is optional; it is edge-triggered
  so a dismissed card is not re-raised while the condition persists, and the
  "keep" choice sets a persisted per-receiver flag so it never re-raises again.
- **event time unusable** — an advisory raised when the server stamps events in a
  form that cannot be parsed, which switches the library's reconnect-replay
  suppression off entirely. Its fix flow only acknowledges: the remedy is a
  server-side ``report_meta`` setting, so confirming sets a persisted per-receiver flag
  and the card otherwise clears itself once readable stamps arrive.

Plus two location-scoped notices, raised when two locations are merged
(``location_merge.py``): :func:`async_raise_history_merged` lists the duplicate
entities that had to be removed, and :func:`async_raise_merged_location_not_loaded`
says that the merged location did not load.

The coordinator owns no repairs policy: it exposes raw receiver state and this module
decides what is worth a card. :func:`async_track_receiver_reachability` polls the
coordinator's ``connected`` flag on an interval, and
:func:`async_track_sample_rate` re-reads
``coordinator.meta`` on each ``signal_receiver_update``, as
:func:`async_track_event_time_precision` does for ``coordinator.time_precision``.
``__init__.py`` wires all three in during receiver setup and registers their
unsubscribes via ``entry.async_on_unload``.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Any

from pyrtl_433 import TimePrecision
import voluptuous as vol

from homeassistant.components.repairs import ConfirmRepairFlow, RepairsFlow
from homeassistant.config_entries import ConfigEntry, ConfigSubentry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.event import async_track_time_interval

from .config_flow import CONF_SECURE, async_rebind_receiver
from .const import (
    CONF_EVENT_TIME_DISMISSED,
    CONF_HOST,
    CONF_PATH,
    CONF_PORT,
    CONF_RADIO_ID,
    CONF_SAMPLE_RATE_DISMISSED,
    DEFAULT_PATH,
    DEFAULT_PORT,
    DOMAIN,
    LOGGER,
    signal_receiver_update,
)
from .coordinator import CannotConnect, Rtl433Coordinator
from .id_change import ISSUE_ID_CHANGED, DeviceIdChangedRepairFlow
from .receiver_settings import receiver_coordinator
from .sdr_settings import KEY_SAMPLE_RATE

# How often reachability is evaluated. Aligned to be responsive without being
# chatty; the issue only flips on a sustained state change.
_REACHABILITY_INTERVAL = timedelta(seconds=30)

# How long the socket may stay down before the issue is raised. A brief blip
# (reconnect backoff) should not raise an issue, so we require the disconnect to
# persist across at least one full grace window before surfacing it.
_UNREACHABLE_GRACE = timedelta(seconds=90)

# translation_key / issue_id prefix for the unreachable-server issue.
ISSUE_UNREACHABLE = "server_unreachable"

# translation_key for the one-shot "motion moved to binary_sensor" advisory.
# A single, integration-wide issue id (the move affects every motion device the
# same way), so it is never duplicated across receivers or restarts.
ISSUE_MOTION_MOVED = "motion_moved_to_binary_sensor"

# translation_key / issue_id prefix for the "sample rate looks low for this
# band" advisory.
ISSUE_SAMPLE_RATE_LOW = "sample_rate_low_for_band"

# translation_key / issue_id prefix for the "event timestamps are unusable"
# advisory. Raised when the server stamps events in a form pyrtl_433 cannot parse
# (``report_meta time:off``, a missing key, or an unrecognised format), which
# switches off replay suppression entirely: every frame then takes the
# no-timestamp "treat as live" short-circuit, so on each reconnect the server's
# re-broadcast buffer is replayed as fresh traffic -- reviving devices that are
# actually silent, and re-firing their event entities and device triggers.
ISSUE_EVENT_TIME_UNUSABLE = "event_time_unusable"

# translation_key / issue_id prefix for the notice listing the entities a location
# merge removed. Home Assistant forbids two registry rows holding one unique_id,
# so when both locations had been recording the same physical sensor only one of
# the two entities, and its history, can stay.
ISSUE_HISTORY_MERGED = "history_merged_on_consolidation"

# translation_key / issue_id prefix for a location that did not load after another
# was merged into it.
ISSUE_MERGED_NOT_LOADED = "merged_location_not_loaded"

# Conservative band heuristic for the sample-rate advisory. rtl_433 does not
# auto-widen the sample rate when retuned via ``/cmd`` (unlike some CLI startup
# paths), so a radio moved into the upper ISM bands can be left at the bare
# 250 kHz default. We only flag the clear-cut case — a *single* frequency at or
# above 800 MHz captured at or below the default rate — and recommend a wider
# rate; many devices still decode fine at 250k, so this is advisory only.
_HIGH_BAND_MIN_HZ = 800_000_000
_LOW_SAMPLE_RATE_MAX_HZ = 250_000
# The rate we suggest in the advisory text (the common RTL-SDR 1.024 MS/s).
_SUGGESTED_SAMPLE_RATE_HZ = 1_024_000


def _issue_id(prefix: str, entry: ConfigEntry, receiver_id: str) -> str:
    """Return a per-receiver issue id: prefix, then location entry, then receiver.

    Every advisory here is about one *receiver*, and a location may hold several,
    so the receiver's subentry id has to be in the id or a second unreachable
    server would silently overwrite the first one's card. The colon separates the
    two ids because neither an entry id nor a subentry id (both ULIDs) can
    contain one.

    The one definition of an encoding that :func:`async_create_fix_flow` has to
    read back the other way, by prefix length.
    """
    return f"{prefix}_{entry.entry_id}:{receiver_id}"


def _unreachable_issue_id(entry: ConfigEntry, receiver_id: str) -> str:
    """Return the per-receiver issue id for the unreachable-server repair."""
    return _issue_id(ISSUE_UNREACHABLE, entry, receiver_id)


def _sample_rate_issue_id(entry: ConfigEntry, receiver_id: str) -> str:
    """Return the per-receiver issue id for the low-sample-rate advisory."""
    return _issue_id(ISSUE_SAMPLE_RATE_LOW, entry, receiver_id)


def _event_time_issue_id(entry: ConfigEntry, receiver_id: str) -> str:
    """Return the per-receiver issue id for the unusable-event-time advisory."""
    return _issue_id(ISSUE_EVENT_TIME_UNUSABLE, entry, receiver_id)


def _advisory_dismissed(subentry: ConfigSubentry, flag: str) -> bool:
    """Return whether the user silenced an advisory for this receiver.

    Read from the receiver subentry's ``data`` (absent / falsey means "not
    dismissed"), so the choice survives the restarts and reloads that reset a
    tracker's in-memory state -- and so silencing one receiver's advisory says
    nothing about the other receivers in the same location.
    """
    return bool(subentry.data.get(flag))


@callback
def _async_dismiss_advisory(
    hass: HomeAssistant, entry: ConfigEntry, subentry: ConfigSubentry, flag: str
) -> None:
    """Durably record that the user silenced an advisory for this receiver.

    Written to the receiver subentry's ``data`` so an edge-triggered tracker stays
    quiet across restarts. The flag is none of the values the update listener
    reloads on, so the write does not tear the location down, and it is skipped
    entirely when the flag is already set — which keeps the entry-update listener
    from firing for nothing.
    """
    if _advisory_dismissed(subentry, flag):
        return
    hass.config_entries.async_update_subentry(
        entry, subentry, data={**subentry.data, flag: True}
    )


def _sample_rate_advisory_dismissed(subentry: ConfigSubentry) -> bool:
    """Return whether the user chose to keep the lower rate for this receiver."""
    return _advisory_dismissed(subentry, CONF_SAMPLE_RATE_DISMISSED)


@callback
def _async_dismiss_sample_rate_advisory(
    hass: HomeAssistant, entry: ConfigEntry, subentry: ConfigSubentry
) -> None:
    """Durably record that the user accepted the lower rate for this receiver."""
    _async_dismiss_advisory(hass, entry, subentry, CONF_SAMPLE_RATE_DISMISSED)


def _event_time_advisory_dismissed(subentry: ConfigSubentry) -> bool:
    """Return whether the user acknowledged unusable event timestamps for this receiver."""
    return _advisory_dismissed(subentry, CONF_EVENT_TIME_DISMISSED)


@callback
def _async_dismiss_event_time_advisory(
    hass: HomeAssistant, entry: ConfigEntry, subentry: ConfigSubentry
) -> None:
    """Durably record that the user accepted unusable event timestamps."""
    _async_dismiss_advisory(hass, entry, subentry, CONF_EVENT_TIME_DISMISSED)


def _sample_rate_looks_low(meta: dict[str, Any]) -> bool:
    """Return whether meta shows a single high-band frequency at a low rate.

    Guards: both values must be present and numeric, and a *hopping* radio
    (more than one configured frequency) is never flagged — it spans bands and a
    single-rate recommendation would be meaningless.
    """
    hopping = len(meta.get("frequencies", []) or []) > 1
    if hopping:
        return False
    freq = meta.get("center_frequency")
    rate = meta.get("samp_rate")
    if not isinstance(freq, (int, float)) or isinstance(freq, bool):
        return False
    if not isinstance(rate, (int, float)) or isinstance(rate, bool):
        return False
    return freq >= _HIGH_BAND_MIN_HZ and rate <= _LOW_SAMPLE_RATE_MAX_HZ


@callback
def async_raise_motion_moved(hass: HomeAssistant) -> None:
    """Raise the (non-fixable, warning) "motion moved to binary_sensor" advisory.

    The issue id is the stable ``ISSUE_MOTION_MOVED`` so re-raising it (on a
    later startup, or for a second receiver) is a no-op rather than a duplicate card.
    """
    ir.async_create_issue(
        hass,
        DOMAIN,
        ISSUE_MOTION_MOVED,
        is_fixable=False,
        severity=ir.IssueSeverity.WARNING,
        translation_key=ISSUE_MOTION_MOVED,
    )


@callback
def async_raise_history_merged(
    hass: HomeAssistant, entry: ConfigEntry, source_id: str, entity_ids: list[str]
) -> None:
    """Raise the "duplicate entities removed" notice for a location merge.

    ``entry`` is the location that was kept and ``source_id`` the entry id of the
    other one. ``entity_ids`` are the copies being removed. The confirmation
    listed them too, but may have shortened the list, and is gone by the time an
    automation is found not to work.

    One card per merge. If a merge is finished in two goes, the second adds to
    the card of the first. It is ``is_persistent`` because nothing would raise it
    again after a restart.
    """
    issue_id = f"{ISSUE_HISTORY_MERGED}_{entry.entry_id}_{source_id}"
    raised = ir.async_get(hass).async_get_issue(DOMAIN, issue_id)
    if raised is not None and raised.translation_placeholders:
        earlier = raised.translation_placeholders["entities"].split(", ")
        entity_ids = [*entity_ids, *earlier]
    entity_ids = sorted(set(entity_ids))
    ir.async_create_issue(
        hass,
        DOMAIN,
        issue_id,
        is_fixable=False,
        is_persistent=True,
        severity=ir.IssueSeverity.WARNING,
        translation_key=ISSUE_HISTORY_MERGED,
        translation_placeholders={
            "location": entry.title,
            "entities": ", ".join(entity_ids),
        },
    )


@callback
def async_raise_merged_location_not_loaded(
    hass: HomeAssistant, entry: ConfigEntry
) -> None:
    """Say that a location did not load after another was merged into it."""
    ir.async_create_issue(
        hass,
        DOMAIN,
        f"{ISSUE_MERGED_NOT_LOADED}_{entry.entry_id}",
        is_fixable=False,
        severity=ir.IssueSeverity.ERROR,
        translation_key=ISSUE_MERGED_NOT_LOADED,
        translation_placeholders={"location": entry.title},
    )


@callback
def async_clear_merged_location_not_loaded(
    hass: HomeAssistant, entry: ConfigEntry
) -> None:
    """Clear :func:`async_raise_merged_location_not_loaded` once it has loaded."""
    ir.async_delete_issue(hass, DOMAIN, f"{ISSUE_MERGED_NOT_LOADED}_{entry.entry_id}")


@callback
def async_raise_sample_rate_low(
    hass: HomeAssistant,
    entry: ConfigEntry,
    subentry: ConfigSubentry,
    meta: dict[str, Any],
) -> None:
    """Raise the dismissible low-sample-rate advisory for a receiver.

    Placeholders carry the concrete frequency (MHz) and current/suggested sample
    rates so the card is actionable. ``is_fixable`` so the user can dismiss it
    with a confirm dialog; the edge-triggered tracker will not re-raise it while
    the condition persists.
    """
    freq_mhz = f"{float(meta.get('center_frequency', 0)) / 1_000_000:g}"
    ir.async_create_issue(
        hass,
        DOMAIN,
        _sample_rate_issue_id(entry, subentry.subentry_id),
        is_fixable=True,
        is_persistent=False,
        severity=ir.IssueSeverity.WARNING,
        translation_key=ISSUE_SAMPLE_RATE_LOW,
        translation_placeholders={
            "title": subentry.title,
            "frequency": freq_mhz,
            "sample_rate": str(int(meta.get("samp_rate", 0))),
            "suggested": str(_SUGGESTED_SAMPLE_RATE_HZ),
        },
    )


@callback
def async_clear_sample_rate_low(
    hass: HomeAssistant, entry: ConfigEntry, receiver_id: str
) -> None:
    """Delete the low-sample-rate advisory for a receiver (no-op if absent)."""
    ir.async_delete_issue(hass, DOMAIN, _sample_rate_issue_id(entry, receiver_id))


@callback
def async_track_sample_rate(
    hass: HomeAssistant,
    entry: ConfigEntry,
    coordinator: Rtl433Coordinator,
) -> Callable[[], None]:
    """Raise / clear the low-sample-rate advisory as the receiver's meta changes.

    Edge-triggered off ``signal_receiver_update`` (which fires on every meta refresh):
    the advisory is raised once when the radio enters the flagged state and
    cleared when it leaves it, so a card the user dismisses while still on a low
    rate is not immediately re-raised. If the user chose "keep the current rate"
    in the fix flow, ``entry.data`` carries a persisted dismissal flag and the
    advisory is never raised again for this receiver. Returns an unsubscribe callable.
    """
    state: dict[str, bool] = {"flagged": False}

    @callback
    def _evaluate(*_: Any) -> None:
        if _sample_rate_advisory_dismissed(coordinator.subentry):
            # User deliberately keeps the lower rate; never nag for this receiver.
            return
        low = _sample_rate_looks_low(coordinator.meta)
        if low and not state["flagged"]:
            state["flagged"] = True
            async_raise_sample_rate_low(
                hass, entry, coordinator.subentry, coordinator.meta
            )
        elif not low:
            # Cleared without consulting ``flagged``: the issue outlives a
            # config-entry reload but this closure does not, so a card raised
            # before the reload would otherwise never be taken down. Deleting an
            # absent issue is a no-op, so calling unconditionally costs nothing.
            # ``flagged`` still governs the raise, which is what stops a card the
            # user dismissed coming straight back while the condition persists.
            state["flagged"] = False
            async_clear_sample_rate_low(hass, entry, coordinator.receiver_id)

    _evaluate()  # meta may already be populated by the time we wire up
    return async_dispatcher_connect(
        hass, signal_receiver_update(coordinator.receiver_id), _evaluate
    )


@callback
def async_raise_event_time_unusable(
    hass: HomeAssistant, entry: ConfigEntry, subentry: ConfigSubentry
) -> None:
    """Raise the dismissible unusable-event-time advisory for a receiver.

    ``is_fixable`` so the card carries the explanation and an acknowledgement;
    the edge-triggered tracker will not re-raise it while the condition persists,
    and the acknowledgement is durable so a restart does not resurrect it.
    """
    ir.async_create_issue(
        hass,
        DOMAIN,
        _event_time_issue_id(entry, subentry.subentry_id),
        is_fixable=True,
        is_persistent=False,
        severity=ir.IssueSeverity.WARNING,
        translation_key=ISSUE_EVENT_TIME_UNUSABLE,
        translation_placeholders={"title": subentry.title},
    )


@callback
def async_clear_event_time_unusable(
    hass: HomeAssistant, entry: ConfigEntry, receiver_id: str
) -> None:
    """Delete the unusable-event-time advisory for a receiver (no-op if absent)."""
    ir.async_delete_issue(hass, DOMAIN, _event_time_issue_id(entry, receiver_id))


@callback
def async_track_event_time_precision(
    hass: HomeAssistant,
    entry: ConfigEntry,
    coordinator: Rtl433Coordinator,
) -> Callable[[], None]:
    """Raise / clear the unusable-event-time advisory as the receiver reports in.

    Edge-triggered off ``signal_receiver_update``, which is the right edge for free:
    pyrtl_433 fires its ``on_hub_update`` callback the first time it observes the
    server's event-time resolution, and again whenever that observation changes
    (an operator editing ``report_meta`` mid-run). Nothing here polls.

    Only :attr:`~pyrtl_433.TimePrecision.UNUSABLE` is flagged. ``SECOND`` — the
    rtl_433 default — was a genuine weakness while frames from one device inside
    a single second were indistinguishable by time alone, but pyrtl_433 0.4.0
    separates them by payload instead, so flagging it now would be noise for a
    setting that works. Returns an unsubscribe callable.
    """
    state: dict[str, bool] = {"flagged": False}

    @callback
    def _evaluate(*_: Any) -> None:
        if _event_time_advisory_dismissed(coordinator.subentry):
            # User deliberately runs without parseable stamps; never nag again.
            return
        unusable = coordinator.time_precision is TimePrecision.UNUSABLE
        if unusable and not state["flagged"]:
            state["flagged"] = True
            async_raise_event_time_unusable(hass, entry, coordinator.subentry)
        elif not unusable:
            # Unconditional for the reload reason given in
            # :func:`async_track_sample_rate`, and here the card's own text
            # promises it clears itself once timestamps start arriving.
            state["flagged"] = False
            async_clear_event_time_unusable(hass, entry, coordinator.receiver_id)

    _evaluate()  # a precision may already have been observed by the time we wire up
    return async_dispatcher_connect(
        hass, signal_receiver_update(coordinator.receiver_id), _evaluate
    )


@callback
def async_raise_receiver_unreachable(
    hass: HomeAssistant, entry: ConfigEntry, subentry: ConfigSubentry
) -> None:
    """Create (or refresh) the "server unreachable" repair issue for a receiver."""
    ir.async_create_issue(
        hass,
        DOMAIN,
        _unreachable_issue_id(entry, subentry.subentry_id),
        is_fixable=True,
        is_persistent=False,
        severity=ir.IssueSeverity.ERROR,
        translation_key=ISSUE_UNREACHABLE,
        translation_placeholders={"title": subentry.title},
    )


@callback
def async_clear_receiver_unreachable(
    hass: HomeAssistant, entry: ConfigEntry, receiver_id: str
) -> None:
    """Delete the "server unreachable" repair issue for a receiver (no-op if absent)."""
    ir.async_delete_issue(hass, DOMAIN, _unreachable_issue_id(entry, receiver_id))


@callback
def async_track_receiver_reachability(
    hass: HomeAssistant,
    entry: ConfigEntry,
    coordinator: Rtl433Coordinator,
) -> Callable[[], None]:
    """Poll the coordinator's connection state and manage the repair issue.

    Returns an unsubscribe callable (register it via ``entry.async_on_unload``).
    The issue is raised only once the socket has been continuously disconnected
    for longer than the grace window (so reconnect backoff blips do not nag),
    and is cleared immediately on the first poll that sees it reconnected.
    """
    # ``None`` until we first observe a disconnect; holds the time the current
    # disconnected streak began so we can apply the grace window.
    state: dict[str, datetime | None] = {"disconnected_since": None}

    @callback
    def _poll(now: datetime) -> None:
        if coordinator.connected:
            if state["disconnected_since"] is not None:
                LOGGER.debug(
                    "rtl_433 receiver %s reachable again; clearing repair issue",
                    coordinator.subentry.title,
                )
            state["disconnected_since"] = None
            async_clear_receiver_unreachable(hass, entry, coordinator.receiver_id)
            return

        if state["disconnected_since"] is None:
            state["disconnected_since"] = now
            return

        if now - state["disconnected_since"] >= _UNREACHABLE_GRACE:
            async_raise_receiver_unreachable(hass, entry, coordinator.subentry)

    return async_track_time_interval(
        hass,
        _poll,
        _REACHABILITY_INTERVAL,
        name=f"rtl_433 reachability {coordinator.receiver_id}",
    )


class ReceiverRadioReplaceRepairFlow(RepairsFlow):
    """Fix flow for an unreachable receiver: re-point it at a replacement radio.

    The dead radio is exactly what raised this issue, so this is the natural
    recovery surface. Leaving the fields unchanged simply revalidates and clears
    the card; entering a new radio id re-points the receiver (preserving entry_id, so
    devices/entities/history survive) via the shared rebind helper.
    """

    def __init__(self, entry: ConfigEntry, subentry: ConfigSubentry) -> None:
        self._entry = entry
        self._subentry = subentry

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> Any:
        return await self.async_step_confirm()

    async def async_step_confirm(self, user_input: dict[str, Any] | None = None) -> Any:
        entry = self._entry
        subentry = self._subentry
        data = subentry.data
        schema = vol.Schema(
            {
                vol.Optional(CONF_RADIO_ID, default=subentry.unique_id or ""): str,
                vol.Required(CONF_HOST, default=data.get(CONF_HOST, "")): str,
                vol.Required(CONF_PORT, default=data.get(CONF_PORT, DEFAULT_PORT)): int,
                vol.Required(CONF_PATH, default=data.get(CONF_PATH, DEFAULT_PATH)): str,
                vol.Optional(CONF_SECURE, default=data.get(CONF_SECURE, False)): bool,
            }
        )
        if user_input is not None:
            host = user_input[CONF_HOST]
            port = user_input[CONF_PORT]
            path = user_input[CONF_PATH]
            secure = user_input[CONF_SECURE]
            try:
                await Rtl433Coordinator.validate_connection(
                    self.hass, host, port, path, secure=secure
                )
            except CannotConnect:
                return self.async_show_form(
                    step_id="confirm",
                    data_schema=schema,
                    errors={"base": "cannot_connect"},
                    description_placeholders={"title": subentry.title},
                )
            new_uid = (user_input.get(CONF_RADIO_ID) or "").strip() or (
                subentry.unique_id or ""
            )
            status = await async_rebind_receiver(
                self.hass,
                entry,
                subentry,
                new_uid,
                {
                    CONF_HOST: host,
                    CONF_PORT: port,
                    CONF_PATH: path,
                    CONF_SECURE: secure,
                },
                title=f"rtl_433 ({host})",
            )
            if status == "already_configured":
                return self.async_show_form(
                    step_id="confirm",
                    data_schema=schema,
                    errors={"base": "id_in_use"},
                    description_placeholders={"title": subentry.title},
                )
            async_clear_receiver_unreachable(self.hass, entry, subentry.subentry_id)
            return self.async_create_entry(title="", data={})

        return self.async_show_form(
            step_id="confirm",
            data_schema=schema,
            description_placeholders={"title": subentry.title},
        )


class SampleRateRepairFlow(RepairsFlow):
    """Fix flow for the low-sample-rate advisory: a two-option menu.

    The advisory is only ever a recommendation — the radio is left at the bare
    default rate, which decodes fine for many devices — so the flow lets the user
    choose between two actions:

    - **apply** widens the rate to the rtl_433 default of 1.024 MS/s through
      :meth:`Rtl433Coordinator.set_sdr`, which persists the desired value (so the
      intent survives a restart even if the receiver is offline) and enforces it live
      when connected. If the coordinator is no longer loaded we degrade to a plain
      dismiss (the same outcome a confirm-only card would have had).
    - **ignore** records a durable per-receiver flag in ``entry.data`` so the
      edge-triggered tracker never re-raises this advisory for the receiver, then
      clears the card. This is the path for users who deliberately want the lower
      rate and do not want to be nagged again.

    Both menu choices clear the current card and complete the flow; HA deletes the
    issue on completion regardless, so the ``async_clear_sample_rate_low`` calls
    are belt-and-suspenders for the offline/degraded paths.
    """

    def __init__(self, entry: ConfigEntry, subentry: ConfigSubentry) -> None:
        self._entry = entry
        self._subentry = subentry

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> Any:
        return self.async_show_menu(
            step_id="init",
            menu_options=["apply", "ignore"],
            description_placeholders={
                "title": self._subentry.title,
                "suggested": str(_SUGGESTED_SAMPLE_RATE_HZ),
            },
        )

    async def async_step_apply(self, user_input: dict[str, Any] | None = None) -> Any:
        entry = self._entry
        coordinator = receiver_coordinator(self.hass, entry, self._subentry.subentry_id)
        if coordinator is not None:
            await coordinator.set_sdr(KEY_SAMPLE_RATE, _SUGGESTED_SAMPLE_RATE_HZ)
        async_clear_sample_rate_low(self.hass, entry, self._subentry.subentry_id)
        return self.async_create_entry(title="", data={})

    async def async_step_ignore(self, user_input: dict[str, Any] | None = None) -> Any:
        entry = self._entry
        _async_dismiss_sample_rate_advisory(self.hass, entry, self._subentry)
        async_clear_sample_rate_low(self.hass, entry, self._subentry.subentry_id)
        return self.async_create_entry(title="", data={})


class EventTimeRepairFlow(RepairsFlow):
    """Fix flow for the unusable-event-time advisory: acknowledge and silence.

    There is no "apply" branch to offer. rtl_433 does accept ``report_meta`` over
    ``/cmd``, but pyrtl_433 exposes no setter for it, and a setting pushed over
    the socket would not survive the server restart the operator is being asked
    to make anyway — the durable form of this change lives in rtl_433's own
    configuration. So the card explains the change to make, and confirming
    records the durable per-receiver flag that keeps the edge-triggered tracker quiet
    across restarts for a user who deliberately runs without parseable
    timestamps.
    """

    def __init__(self, entry: ConfigEntry, subentry: ConfigSubentry) -> None:
        self._entry = entry
        self._subentry = subentry

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> Any:
        return await self.async_step_confirm()

    async def async_step_confirm(self, user_input: dict[str, Any] | None = None) -> Any:
        if user_input is None:
            return self.async_show_form(
                step_id="confirm",
                data_schema=vol.Schema({}),
                description_placeholders={"title": self._subentry.title},
            )
        _async_dismiss_event_time_advisory(self.hass, self._entry, self._subentry)
        async_clear_event_time_unusable(
            self.hass, self._entry, self._subentry.subentry_id
        )
        return self.async_create_entry(title="", data={})


async def async_create_fix_flow(
    hass: HomeAssistant,
    issue_id: str,
    data: dict[str, str | int | float | None] | None,
) -> RepairsFlow:
    """Return the repair flow for an issue.

    The ``server_unreachable`` issue gets an actionable rebind flow (the dead
    radio is what raised it, so this is the natural recovery surface). The
    ``sample_rate_low_for_band`` advisory gets a two-option menu flow that either
    *applies* the recommended 1.024 MS/s rate or *keeps* the current rate and
    durably silences the advisory for the receiver. ``event_time_unusable`` gets a
    single confirm step, because its remedy is server-side and only the
    acknowledgement is ours to record. ``device_id_changed`` (raised by
    :mod:`.id_change`) confirms and runs the replace for the pair it names. Every
    other issue is
    informational/dismissible, so a simple confirm-and-dismiss flow is the right
    surface; those issues also self-clear, so the confirm dialog mainly lets a
    user dismiss a stale card.
    """
    if issue_id.startswith(f"{ISSUE_ID_CHANGED}_") and data:
        # The pair is carried in ``data`` rather than parsed back out of the id:
        # a device key contains the same separators the id is built with.
        entry = hass.config_entries.async_get_entry(str(data.get("entry_id")))
        if entry is not None:
            return DeviceIdChangedRepairFlow(
                entry,
                str(data.get("receiver_id")),
                str(data.get("old_key")),
                str(data.get("new_key")),
            )
    for prefix, flow in (
        (ISSUE_UNREACHABLE, ReceiverRadioReplaceRepairFlow),
        (ISSUE_SAMPLE_RATE_LOW, SampleRateRepairFlow),
        (ISSUE_EVENT_TIME_UNUSABLE, EventTimeRepairFlow),
    ):
        if not issue_id.startswith(prefix):
            continue
        # The other half of :func:`_issue_id`, and the only place that undoes it.
        entry_id, _, receiver_id = issue_id[len(prefix) + 1 :].partition(":")
        entry = hass.config_entries.async_get_entry(entry_id)
        if entry is None:
            break
        subentry = entry.subentries.get(receiver_id)
        if subentry is not None:
            return flow(entry, subentry)
    return ConfirmRepairFlow()


# Re-exported so the wiring module's intent is explicit at the import site.
__all__: list[str] = [
    "async_clear_event_time_unusable",
    "async_clear_receiver_unreachable",
    "async_clear_sample_rate_low",
    "async_create_fix_flow",
    "async_raise_event_time_unusable",
    "async_raise_receiver_unreachable",
    "async_raise_motion_moved",
    "async_raise_sample_rate_low",
    "async_track_event_time_precision",
    "async_track_receiver_reachability",
    "async_track_sample_rate",
]
