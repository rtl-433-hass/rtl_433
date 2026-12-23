"""Repairs surface for the rtl_433 integration.

Scope is deliberately tight: repairs cover only *genuinely
actionable* problems, not speculative ones). Three receiver-scoped issues live here:

- **server unreachable** — raised when a receiver's WebSocket coordinator has been
  unable to stay connected, cleared automatically the moment it comes back. Its
  fix flow says when the connection was lost, then offers to *try again* or to
  *change the connection* for a server that moved or a radio that was replaced.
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
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.util import dt as dt_util

from .config_flow import CONF_SECURE, async_rebind_receiver, retitle_receiver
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


def _issue_id(prefix: str, entry: ConfigEntry) -> str:
    """Return a per-receiver issue id: the issue's prefix, then the entry id.

    The one definition of an encoding that :func:`async_create_fix_flow` has to
    read back the other way, by prefix length.
    """
    return f"{prefix}_{entry.entry_id}"


def _unreachable_issue_id(entry: ConfigEntry) -> str:
    """Return the per-receiver issue id for the unreachable-server repair."""
    return _issue_id(ISSUE_UNREACHABLE, entry)


def _sample_rate_issue_id(entry: ConfigEntry) -> str:
    """Return the per-receiver issue id for the low-sample-rate advisory."""
    return _issue_id(ISSUE_SAMPLE_RATE_LOW, entry)


def _event_time_issue_id(entry: ConfigEntry) -> str:
    """Return the per-receiver issue id for the unusable-event-time advisory."""
    return _issue_id(ISSUE_EVENT_TIME_UNUSABLE, entry)


def _advisory_dismissed(entry: ConfigEntry, flag: str) -> bool:
    """Return whether the user silenced an advisory for this receiver.

    Read from ``entry.data`` (absent / falsey means "not dismissed"), so the
    choice survives the restarts and reloads that reset a tracker's in-memory
    state.
    """
    return bool(entry.data.get(flag))


@callback
def _async_dismiss_advisory(hass: HomeAssistant, entry: ConfigEntry, flag: str) -> None:
    """Durably record that the user silenced an advisory for this receiver.

    Written to ``entry.data`` so an edge-triggered tracker stays quiet across
    restarts. The flag changes none of the reload-triggering settings, so the
    write does not tear the receiver down, and it is skipped entirely when the flag is
    already set — which keeps the entry-update listener from firing for nothing.
    """
    if _advisory_dismissed(entry, flag):
        return
    hass.config_entries.async_update_entry(entry, data={**entry.data, flag: True})


def _sample_rate_advisory_dismissed(entry: ConfigEntry) -> bool:
    """Return whether the user chose to keep the lower rate for this receiver."""
    return _advisory_dismissed(entry, CONF_SAMPLE_RATE_DISMISSED)


@callback
def _async_dismiss_sample_rate_advisory(
    hass: HomeAssistant, entry: ConfigEntry
) -> None:
    """Durably record that the user accepted the lower rate for this receiver."""
    _async_dismiss_advisory(hass, entry, CONF_SAMPLE_RATE_DISMISSED)


def _event_time_advisory_dismissed(entry: ConfigEntry) -> bool:
    """Return whether the user acknowledged unusable event timestamps for this receiver."""
    return _advisory_dismissed(entry, CONF_EVENT_TIME_DISMISSED)


@callback
def _async_dismiss_event_time_advisory(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Durably record that the user accepted unusable event timestamps."""
    _async_dismiss_advisory(hass, entry, CONF_EVENT_TIME_DISMISSED)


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
def async_raise_sample_rate_low(
    hass: HomeAssistant, entry: ConfigEntry, meta: dict[str, Any]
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
        _sample_rate_issue_id(entry),
        is_fixable=True,
        is_persistent=False,
        severity=ir.IssueSeverity.WARNING,
        translation_key=ISSUE_SAMPLE_RATE_LOW,
        translation_placeholders={
            "title": entry.title,
            "frequency": freq_mhz,
            "sample_rate": str(int(meta.get("samp_rate", 0))),
            "suggested": str(_SUGGESTED_SAMPLE_RATE_HZ),
        },
    )


@callback
def async_clear_sample_rate_low(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Delete the low-sample-rate advisory for a receiver (no-op if absent)."""
    ir.async_delete_issue(hass, DOMAIN, _sample_rate_issue_id(entry))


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
        if _sample_rate_advisory_dismissed(entry):
            # User deliberately keeps the lower rate; never nag for this receiver.
            return
        low = _sample_rate_looks_low(coordinator.meta)
        if low and not state["flagged"]:
            state["flagged"] = True
            async_raise_sample_rate_low(hass, entry, coordinator.meta)
        elif not low:
            # Cleared without consulting ``flagged``: the issue outlives a
            # config-entry reload but this closure does not, so a card raised
            # before the reload would otherwise never be taken down. Deleting an
            # absent issue is a no-op, so calling unconditionally costs nothing.
            # ``flagged`` still governs the raise, which is what stops a card the
            # user dismissed coming straight back while the condition persists.
            state["flagged"] = False
            async_clear_sample_rate_low(hass, entry)

    _evaluate()  # meta may already be populated by the time we wire up
    return async_dispatcher_connect(
        hass, signal_receiver_update(entry.entry_id), _evaluate
    )


@callback
def async_raise_event_time_unusable(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Raise the dismissible unusable-event-time advisory for a receiver.

    ``is_fixable`` so the card carries the explanation and an acknowledgement;
    the edge-triggered tracker will not re-raise it while the condition persists,
    and the acknowledgement is durable so a restart does not resurrect it.
    """
    ir.async_create_issue(
        hass,
        DOMAIN,
        _event_time_issue_id(entry),
        is_fixable=True,
        is_persistent=False,
        severity=ir.IssueSeverity.WARNING,
        translation_key=ISSUE_EVENT_TIME_UNUSABLE,
        translation_placeholders={"title": entry.title},
    )


@callback
def async_clear_event_time_unusable(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Delete the unusable-event-time advisory for a receiver (no-op if absent)."""
    ir.async_delete_issue(hass, DOMAIN, _event_time_issue_id(entry))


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
        if _event_time_advisory_dismissed(entry):
            # User deliberately runs without parseable stamps; never nag again.
            return
        unusable = coordinator.time_precision is TimePrecision.UNUSABLE
        if unusable and not state["flagged"]:
            state["flagged"] = True
            async_raise_event_time_unusable(hass, entry)
        elif not unusable:
            # Unconditional for the reload reason given in
            # :func:`async_track_sample_rate`, and here the card's own text
            # promises it clears itself once timestamps start arriving.
            state["flagged"] = False
            async_clear_event_time_unusable(hass, entry)

    _evaluate()  # a precision may already have been observed by the time we wire up
    return async_dispatcher_connect(
        hass, signal_receiver_update(entry.entry_id), _evaluate
    )


@callback
def async_raise_receiver_unreachable(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Create (or refresh) the "server unreachable" repair issue for a receiver."""
    ir.async_create_issue(
        hass,
        DOMAIN,
        _unreachable_issue_id(entry),
        is_fixable=True,
        is_persistent=False,
        severity=ir.IssueSeverity.ERROR,
        translation_key=ISSUE_UNREACHABLE,
        translation_placeholders={"title": entry.title},
    )


@callback
def async_clear_receiver_unreachable(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Delete the "server unreachable" repair issue for a receiver (no-op if absent)."""
    ir.async_delete_issue(hass, DOMAIN, _unreachable_issue_id(entry))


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
                    entry.title,
                )
            state["disconnected_since"] = None
            async_clear_receiver_unreachable(hass, entry)
            return

        if state["disconnected_since"] is None:
            state["disconnected_since"] = now
            return

        if now - state["disconnected_since"] >= _UNREACHABLE_GRACE:
            async_raise_receiver_unreachable(hass, entry)

    return async_track_time_interval(
        hass,
        _poll,
        _REACHABILITY_INTERVAL,
        name=f"rtl_433 reachability {entry.entry_id}",
    )


def _format_local_time(when: datetime) -> str:
    """Return ``when`` as a date and time in Home Assistant's time zone."""
    return dt_util.as_local(when).strftime("%Y-%m-%d %H:%M:%S")


class ReceiverRadioReplaceRepairFlow(RepairsFlow):
    """Fix flow for an unreachable receiver: wait, retry, or re-point it.

    The usual cause is a server that is down or restarting, so the flow opens on
    a menu that says so and when the connection was lost, rather than on a form
    inviting the user to change settings that are most likely correct:

    - **retry** tests the saved address and reloads the receiver if it answers.
    - **confirm** is the connection form, for a server that moved or a radio that
      was replaced. A new radio id re-points the receiver (preserving entry_id,
      so devices/entities/history survive) via the shared rebind helper.

    The menu has three step ids because each needs its own translated text: the
    connection was lost (``init``), it was never made (``never_connected``), or a
    retry just failed (``retry_failed``; a menu cannot show form errors).
    """

    def __init__(self, entry: ConfigEntry) -> None:
        self._entry = entry

    def _coordinator(self) -> Rtl433Coordinator | None:
        """Return the receiver's coordinator, looked up afresh.

        A reload replaces it, and the dialog can stay open across one.
        """
        return self.hass.data.get(DOMAIN, {}).get(self._entry.entry_id)

    def _show_menu(self, step_id: str, **placeholders: str) -> Any:
        """Show the retry / change-connection menu under ``step_id``'s text."""
        data = self._entry.data
        return self.async_show_menu(
            step_id=step_id,
            menu_options=["retry", "confirm"],
            description_placeholders={
                "title": self._entry.title,
                "address": f"{data[CONF_HOST]}:{data[CONF_PORT]}",
                **placeholders,
            },
        )

    def _finish(self) -> Any:
        """Clear the card and complete the flow."""
        async_clear_receiver_unreachable(self.hass, self._entry)
        return self.async_create_entry(title="", data={})

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> Any:
        coordinator = self._coordinator()
        if coordinator is None:
            # Not loaded, so nothing knows about an outage; the form still works.
            return await self.async_step_confirm()
        since = coordinator.disconnected_since
        if since is None:
            # Reconnected since the card was drawn; the next poll would clear it.
            return self._finish()
        if not coordinator.ever_connected:
            return await self.async_step_never_connected()
        return self._show_menu("init", since=_format_local_time(since))

    async def async_step_never_connected(
        self, user_input: dict[str, Any] | None = None
    ) -> Any:
        """Show the menu for a receiver with no connection to have lost."""
        return self._show_menu("never_connected")

    async def async_step_retry_failed(
        self, user_input: dict[str, Any] | None = None
    ) -> Any:
        """Show the menu again after a retry that did not connect."""
        return self._show_menu("retry_failed")

    async def async_step_retry(self, user_input: dict[str, Any] | None = None) -> Any:
        """Test the saved address, and reconnect now if the server answers."""
        entry = self._entry
        data = entry.data
        try:
            await Rtl433Coordinator.validate_connection(
                self.hass,
                data[CONF_HOST],
                data[CONF_PORT],
                data[CONF_PATH],
                secure=data.get(CONF_SECURE, False),
            )
        except CannotConnect:
            return await self.async_step_retry_failed()
        coordinator = self._coordinator()
        if coordinator is None or not coordinator.connected:
            # The client may be up to a minute from its next attempt, long enough
            # for the reachability poll to raise the card again. Nothing on the
            # entry changed, so the update listener will not reload it for us.
            self.hass.config_entries.async_schedule_reload(entry.entry_id)
        return self._finish()

    async def async_step_confirm(self, user_input: dict[str, Any] | None = None) -> Any:
        entry = self._entry
        data = entry.data
        schema = vol.Schema(
            {
                vol.Optional(CONF_RADIO_ID, default=entry.unique_id or ""): str,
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
                    description_placeholders={"title": entry.title},
                )
            new_uid = (user_input.get(CONF_RADIO_ID) or "").strip() or (
                entry.unique_id or ""
            )
            status = await async_rebind_receiver(
                self.hass,
                entry,
                new_uid,
                {
                    CONF_HOST: host,
                    CONF_PORT: port,
                    CONF_PATH: path,
                    CONF_SECURE: secure,
                },
                title=retitle_receiver(entry, host, port),
            )
            if status == "already_configured":
                return self.async_show_form(
                    step_id="confirm",
                    data_schema=schema,
                    errors={"base": "id_in_use"},
                    description_placeholders={"title": entry.title},
                )
            return self._finish()

        return self.async_show_form(
            step_id="confirm",
            data_schema=schema,
            description_placeholders={"title": entry.title},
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

    def __init__(self, entry: ConfigEntry) -> None:
        self._entry = entry

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> Any:
        return self.async_show_menu(
            step_id="init",
            menu_options=["apply", "ignore"],
            description_placeholders={
                "title": self._entry.title,
                "suggested": str(_SUGGESTED_SAMPLE_RATE_HZ),
            },
        )

    async def async_step_apply(self, user_input: dict[str, Any] | None = None) -> Any:
        entry = self._entry
        coordinator: Rtl433Coordinator | None = self.hass.data.get(DOMAIN, {}).get(
            entry.entry_id
        )
        if coordinator is not None:
            await coordinator.set_sdr(KEY_SAMPLE_RATE, _SUGGESTED_SAMPLE_RATE_HZ)
        async_clear_sample_rate_low(self.hass, entry)
        return self.async_create_entry(title="", data={})

    async def async_step_ignore(self, user_input: dict[str, Any] | None = None) -> Any:
        entry = self._entry
        _async_dismiss_sample_rate_advisory(self.hass, entry)
        async_clear_sample_rate_low(self.hass, entry)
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

    def __init__(self, entry: ConfigEntry) -> None:
        self._entry = entry

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> Any:
        return await self.async_step_confirm()

    async def async_step_confirm(self, user_input: dict[str, Any] | None = None) -> Any:
        if user_input is None:
            return self.async_show_form(
                step_id="confirm",
                data_schema=vol.Schema({}),
                description_placeholders={"title": self._entry.title},
            )
        _async_dismiss_event_time_advisory(self.hass, self._entry)
        async_clear_event_time_unusable(self.hass, self._entry)
        return self.async_create_entry(title="", data={})


async def async_create_fix_flow(
    hass: HomeAssistant,
    issue_id: str,
    data: dict[str, str | int | float | None] | None,
) -> RepairsFlow:
    """Return the repair flow for an issue.

    The ``server_unreachable`` issue gets a menu that either *retries* the saved
    address or opens the connection form to *re-point* the receiver. The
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
                entry, str(data.get("old_key")), str(data.get("new_key"))
            )
    for prefix, flow in (
        (ISSUE_UNREACHABLE, ReceiverRadioReplaceRepairFlow),
        (ISSUE_SAMPLE_RATE_LOW, SampleRateRepairFlow),
        (ISSUE_EVENT_TIME_UNUSABLE, EventTimeRepairFlow),
    ):
        if not issue_id.startswith(prefix):
            continue
        # The other half of :func:`_issue_id`, and the only place that undoes it.
        entry = hass.config_entries.async_get_entry(issue_id[len(prefix) + 1 :])
        if entry is not None:
            return flow(entry)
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
