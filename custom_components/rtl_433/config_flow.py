"""Config flow for the rtl_433 integration.

A config entry is a **location**. It owns the adopted devices, and holds its
rtl_433 server in one **receiver config subentry**. The server's identity (its
``host:port``, or its stable radio id) is the subentry's ``unique_id``. The entry
has none, because a location is only a name for a place.

- **User flow** (:meth:`Rtl433ConfigFlow.async_step_user`): collects the server's
  WebSocket connection parameters (host/port/path, optional ``wss://`` via a
  ``secure`` toggle), validates reachability with the coordinator's
  ``validate_connection`` helper, and creates the location and its receiver
  together.
- **Reconfigure** (``async_step_reconfigure``) edits the connection target in
  place, or re-points the receiver at a replacement radio.
- **Supervisor discovery** (``async_step_hassio`` / ``async_step_hassio_confirm``
  / ``async_step_hassio_replace``) adopts a discovered server.

The **options flow** lives in :mod:`.options_flow` (:class:`Rtl433OptionsFlow`);
``async_get_options_flow`` returns it. This module only validates connectivity;
it never starts a coordinator. The coordinator lifecycle is wired elsewhere.
"""

from __future__ import annotations

from types import MappingProxyType
from typing import Any, TypedDict

import voluptuous as vol

from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    ConfigSubentry,
    ConfigSubentryData,
    OptionsFlow,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.data_entry_flow import AbortFlow
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.selector import (
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
    SelectOptionDict,
    SelectSelector,
    SelectSelectorConfig,
)
from homeassistant.helpers.service_info.hassio import HassioServiceInfo
from homeassistant.util.ulid import ulid_now

from .const import (
    CONF_DEVICES,
    CONF_HOST,
    CONF_INITIAL_FREQUENCY,
    CONF_MANAGE_SETTINGS,
    CONF_PATH,
    CONF_PORT,
    CONF_RADIO_ID,
    DEFAULT_INITIAL_FREQUENCY,
    DEFAULT_MANAGE_SETTINGS,
    DEFAULT_PATH,
    DEFAULT_PORT,
    DOMAIN,
    SUBENTRY_TYPE_RECEIVER,
)
from .coordinator import CannotConnect, Rtl433Coordinator
from .options_flow import Rtl433OptionsFlow
from .receiver_settings import receiver_subentries, receiver_subentry

# Whether to dial the server over ``wss://`` instead of ``ws://``.
CONF_SECURE = "secure"


def _receiver_unique_id(host: str, port: int) -> str:
    """Return the unique_id for a receiver subentry added by host:port.

    The ``hub:`` prefix is frozen storage: it is written into subentry unique_ids
    and read back by every "is this a placeholder identity?" test below, so it
    keeps the pre-rename spelling even though the thing it names is now called a
    receiver.
    """
    return f"hub:{host}:{port}"


def _receiver_title(host: str) -> str:
    """Return the display title for a receiver (and for its first location)."""
    return f"rtl_433 ({host})"


def _receiver_data(
    *,
    host: str,
    port: int,
    path: str,
    secure: bool,
    manage_settings: bool,
    initial_frequency: float | None = None,
) -> dict[str, Any]:
    """Build one receiver subentry's stored data.

    Everything here describes *this server*: where to dial it, and whether Home
    Assistant manages its radio. The initial frequency rides the managed
    desired-state path, so it is only meaningful — and only persisted — when
    managing settings.
    """
    data: dict[str, Any] = {
        CONF_HOST: host,
        CONF_PORT: port,
        CONF_PATH: path,
        CONF_SECURE: secure,
        CONF_MANAGE_SETTINGS: manage_settings,
    }
    if manage_settings and initial_frequency is not None:
        data[CONF_INITIAL_FREQUENCY] = float(initial_frequency)
    return data


def _all_receivers(
    hass: HomeAssistant,
) -> list[tuple[ConfigEntry, ConfigSubentry]]:
    """Return every configured receiver, paired with the location that holds it.

    Home Assistant only keeps subentry unique_ids unique within one entry, but two
    locations dialling the same server would run two coordinators against it, so
    every duplicate check in this module looks at all of them.
    """
    return [
        (entry, subentry)
        for entry in hass.config_entries.async_entries(DOMAIN)
        for subentry in receiver_subentries(entry)
    ]


def _location_by_unique_id(
    hass: HomeAssistant, unique_id: str, *, skip: str | None = None
) -> ConfigEntry | None:
    """Return the location whose receiver is ``unique_id``, ignoring ``skip``."""
    for entry, subentry in _all_receivers(hass):
        if entry.entry_id != skip and subentry.unique_id == unique_id:
            return entry
    return None


def _location_by_host_port(
    hass: HomeAssistant, host: str, port: int
) -> ConfigEntry | None:
    """Return the location whose receiver dials ``host:port``."""
    for entry, subentry in _all_receivers(hass):
        if (
            subentry.data.get(CONF_HOST) == host
            and subentry.data.get(CONF_PORT) == port
        ):
            return entry
    return None


def _is_unconverted(hass: HomeAssistant, host: str, port: int) -> bool:
    """Return whether an entry still in the version 2 format dials ``host:port``.

    Home Assistant converts an entry when it sets it up, so one the user disabled
    has no receiver yet and :func:`_all_receivers` cannot see it.
    """
    return any(
        entry.version < 3
        and entry.data.get(CONF_HOST) == host
        and entry.data.get(CONF_PORT) == port
        for entry in hass.config_entries.async_entries(DOMAIN)
    )


def _deleted_receiver_id(hass: HomeAssistant, entry: ConfigEntry) -> str | None:
    """Return the id of the receiver a location used to have.

    Every adopted device keeps its Last seen entity, whose unique_id names the
    receiver. Reusing the id is what reconnects those entities, the stored radio
    settings, and the names the user gave the receiver's own entities.
    """
    for row in er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id):
        # ``{entry_id}:{device_key}:{receiver_id}:last_seen``. A duplicate that the
        # upgrade left alone has no receiver id, so the count matters.
        parts = row.unique_id.split(":")
        if len(parts) == 4 and parts[3] == "last_seen":
            return parts[2]
    return None


def _update_receiver(
    hass: HomeAssistant,
    entry: ConfigEntry,
    conn_updates: dict[str, Any],
    *,
    unique_id: str,
    title: str | None = None,
) -> None:
    """Write a receiver's new connection target and identity.

    The write alone re-points the receiver: ``_async_update_listener`` sees the
    change and reloads the entry. Reloading here as well is what Home Assistant
    deprecated in 2026.6 (an update listener combined with a flow-side reload
    double-reloads and races), so no flow reloads.
    """
    subentry = receiver_subentry(entry)
    if title is not None:
        hass.config_entries.async_update_entry(entry, title=title)
    hass.config_entries.async_update_subentry(
        entry,
        subentry,
        unique_id=unique_id,
        title=subentry.title if title is None else title,
        data={**subentry.data, **conn_updates},
    )


async def async_rebind_receiver(
    hass: HomeAssistant,
    entry: ConfigEntry,
    new_unique_id: str,
    conn_updates: dict[str, Any],
    title: str | None = None,
) -> str:
    """Re-point a location's receiver at a new stable radio unique_id, in place.

    Preserves the entry_id and the subentry_id, so every device, entity and
    setting survives. When the receiver of a *different* location already owns
    ``new_unique_id``: if that location has a populated devices map it is a real
    install -> return ``"already_configured"`` and change nothing; if it is an
    empty orphan (e.g. a duplicate auto-created by discovery on a new host:port)
    it is removed and the rebind proceeds. Returns ``"ok"`` on success.
    """
    other = _location_by_unique_id(hass, new_unique_id, skip=entry.entry_id)
    if other is not None:
        if other.data.get(CONF_DEVICES):
            return "already_configured"
        await hass.config_entries.async_remove(other.entry_id)
    _update_receiver(hass, entry, conn_updates, unique_id=new_unique_id, title=title)
    return "ok"


# Optional initial center-frequency field shared by both add flows. Presented in
# MHz (the unit the Center-frequency control uses) and pre-filled with the common
# 433.92 MHz band; clearing it means "adopt the server's current frequency". Only
# honored when ``manage_settings`` is on.
_FREQUENCY_SELECTOR = NumberSelector(
    NumberSelectorConfig(
        min=0,
        step="any",
        mode=NumberSelectorMode.BOX,
        unit_of_measurement="MHz",
    )
)


class _NewServer(TypedDict):
    """A receiver that is ready to be stored."""

    title: str
    unique_id: str
    data: dict[str, Any]


STEP_USER_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_HOST): str,
        vol.Required(CONF_PORT, default=DEFAULT_PORT): int,
        vol.Required(CONF_PATH, default=DEFAULT_PATH): str,
        vol.Optional(CONF_SECURE, default=False): bool,
        vol.Optional(CONF_MANAGE_SETTINGS, default=DEFAULT_MANAGE_SETTINGS): bool,
        vol.Optional(
            CONF_INITIAL_FREQUENCY, default=DEFAULT_INITIAL_FREQUENCY
        ): _FREQUENCY_SELECTOR,
    }
)


class Rtl433ConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle setup of an rtl_433 location (one config entry per location)."""

    VERSION = 3
    MINOR_VERSION = 1

    # Connection params carried from ``async_step_hassio`` into the confirm step.
    _discovery: dict[str, Any] | None = None

    @staticmethod
    def _safe_to_adopt(entry: ConfigEntry) -> bool:
        """Whether a host:port-matched receiver may be re-keyed onto a stable id.

        Safe only for a placeholder ``hub:host:port`` receiver (a manual add
        awaiting its stable radio id) or one whose location has adopted nothing.
        A receiver already bound to a *different* stable radio id whose location
        carries real devices is a separate radio that happens to share this
        host:port -- re-keying it would corrupt that radio's identity, so the
        discovery falls through and treats the advertisement as a new radio
        instead.
        """
        unique_id = receiver_subentry(entry).unique_id or ""
        return unique_id.startswith("hub:") or not entry.data.get(CONF_DEVICES)

    def _create_location(
        self, *, title: str, unique_id: str, data: dict[str, Any]
    ) -> ConfigFlowResult:
        """Create a location and its receiver together.

        The location has no unique_id of its own: it is a name for a place, and
        the server's identity belongs to the receiver. Its data starts empty and
        fills with the devices the user adds.
        """
        return self.async_create_entry(
            title=title,
            data={},
            subentries=[
                ConfigSubentryData(
                    subentry_type=SUBENTRY_TYPE_RECEIVER,
                    title=title,
                    unique_id=unique_id,
                    data=data,
                )
            ],
        )

    async def _async_new_server(
        self, user_input: dict[str, Any], errors: dict[str, str]
    ) -> _NewServer | None:
        """Check a submitted :data:`STEP_USER_SCHEMA` form.

        Returns the receiver to store. An unreachable server is reported in
        ``errors`` instead, and one that is already configured aborts the flow.
        """
        host: str = user_input[CONF_HOST]
        port: int = user_input[CONF_PORT]
        path: str = user_input[CONF_PATH]
        secure: bool = user_input[CONF_SECURE]
        try:
            await Rtl433Coordinator.validate_connection(
                self.hass, host, port, path, secure=secure
            )
        except CannotConnect:
            errors["base"] = "cannot_connect"
            return None

        unique_id = _receiver_unique_id(host, port)
        # Guard against duplicating a radio already added by discovery (which keys
        # receivers by a stable radio id, not host:port), and against a second
        # manual add of the same endpoint.
        if (
            _location_by_host_port(self.hass, host, port) is not None
            or _location_by_unique_id(self.hass, unique_id) is not None
            or _is_unconverted(self.hass, host, port)
        ):
            raise AbortFlow("already_configured")
        return {
            "title": _receiver_title(host),
            "unique_id": unique_id,
            "data": _receiver_data(
                host=host,
                port=port,
                path=path,
                secure=secure,
                manage_settings=user_input[CONF_MANAGE_SETTINGS],
                initial_frequency=user_input.get(CONF_INITIAL_FREQUENCY),
            ),
        }

    # ------------------------------------------------------------------ #
    # Location user flow                                                 #
    # ------------------------------------------------------------------ #
    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Collect the server's connection params and create a location for it."""
        errors: dict[str, str] = {}

        if user_input is not None:
            server = await self._async_new_server(user_input, errors)
            if server is not None:
                return self._create_location(**server)

        return self.async_show_form(
            step_id="user",
            data_schema=STEP_USER_SCHEMA,
            errors=errors,
        )

    # ------------------------------------------------------------------ #
    # Receiver reconfigure flow                                          #
    # ------------------------------------------------------------------ #
    @staticmethod
    def _reconfigure_schema(subentry: ConfigSubentry) -> vol.Schema:
        """Build the reconfigure form schema pre-filled from the receiver.

        Mirrors the connection subset of :data:`STEP_USER_SCHEMA` but omits
        ``manage_settings`` (that toggle is owned by the options flow).
        """
        data = subentry.data
        fields: dict[Any, Any] = {}
        uid = subentry.unique_id or ""
        # Only discovered/adopted receivers carry a stable radio id worth
        # rebinding; hub:host:port ones rebind via host:port alone.
        if uid and not uid.startswith("hub:"):
            fields[vol.Optional(CONF_RADIO_ID, default=uid)] = str
        fields.update(
            {
                vol.Required(CONF_HOST, default=data.get(CONF_HOST, "")): str,
                vol.Required(CONF_PORT, default=data.get(CONF_PORT, DEFAULT_PORT)): int,
                vol.Required(CONF_PATH, default=data.get(CONF_PATH, DEFAULT_PATH)): str,
                vol.Optional(CONF_SECURE, default=data.get(CONF_SECURE, False)): bool,
            }
        )
        return vol.Schema(fields)

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Edit the receiver's connection target in place.

        Validates the new host/port/path/secure, recomputes the host:port
        unique_id (guarding against collision with a *different* configured
        receiver), then merges the new connection params into the receiver
        subentry. The entry, its devices and ``manage_settings`` are untouched.
        """
        entry = self._get_reconfigure_entry()
        if entry.version < 3:
            return self.async_abort(reason="not_converted")
        if not receiver_subentries(entry):
            return await self._async_reconnect_location(entry, user_input)
        subentry = receiver_subentry(entry)
        errors: dict[str, str] = {}

        if user_input is not None:
            host: str = user_input[CONF_HOST]
            port: int = user_input[CONF_PORT]
            path: str = user_input[CONF_PATH]
            secure: bool = user_input[CONF_SECURE]

            try:
                await Rtl433Coordinator.validate_connection(
                    self.hass, host, port, path, secure=secure
                )
            except CannotConnect:
                errors["base"] = "cannot_connect"
            else:
                conn = {
                    CONF_HOST: host,
                    CONF_PORT: port,
                    CONF_PATH: path,
                    CONF_SECURE: secure,
                }
                current_uid = subentry.unique_id or ""
                if current_uid.startswith("hub:") or not current_uid:
                    # Added by hand: keep the host:port identity scheme.
                    new_uid = _receiver_unique_id(host, port)
                    if _location_by_unique_id(self.hass, new_uid, skip=entry.entry_id):
                        return self.async_abort(reason="already_configured")
                else:
                    # Discovered/adopted: allow re-pointing at a new stable radio id.
                    new_uid = (
                        user_input.get(CONF_RADIO_ID) or ""
                    ).strip() or current_uid
                status = await async_rebind_receiver(
                    self.hass, entry, new_uid, conn, title=_receiver_title(host)
                )
                if status == "already_configured":
                    return self.async_abort(reason="already_configured")
                return self.async_abort(reason="reconfigure_successful")

        return self.async_show_form(
            step_id="reconfigure",
            data_schema=self._reconfigure_schema(subentry),
            errors=errors,
        )

    async def _async_reconnect_location(
        self, entry: ConfigEntry, user_input: dict[str, Any] | None
    ) -> ConfigFlowResult:
        """Give a location whose receiver was deleted a server again."""
        errors: dict[str, str] = {}
        if user_input is not None:
            server = await self._async_new_server(user_input, errors)
            if server is not None:
                # A name the user chose stays; a generated one names the old server.
                generated = entry.title.startswith("rtl_433 (")
                title = server["title"] if generated else entry.title
                receiver = ConfigSubentry(
                    subentry_type=SUBENTRY_TYPE_RECEIVER,
                    subentry_id=_deleted_receiver_id(self.hass, entry) or ulid_now(),
                    title=title,
                    unique_id=server["unique_id"],
                    data=MappingProxyType(server["data"]),
                )
                # The form asks about managing settings, and an answer saved for
                # the deleted receiver would override this one.
                self.hass.config_entries.async_update_entry(
                    entry,
                    title=title,
                    options={
                        key: value
                        for key, value in entry.options.items()
                        if key != CONF_MANAGE_SETTINGS
                    },
                )
                self.hass.config_entries.async_add_subentry(entry, receiver)
                # Setup failed without a receiver, so no update listener is
                # registered to do this.
                self.hass.config_entries.async_schedule_reload(entry.entry_id)
                return self.async_abort(reason="reconfigure_successful")

        return self.async_show_form(
            step_id="reconfigure", data_schema=STEP_USER_SCHEMA, errors=errors
        )

    # ------------------------------------------------------------------ #
    # Supervisor (hassio) discovery flow                                 #
    # ------------------------------------------------------------------ #
    async def async_step_hassio(
        self, discovery_info: HassioServiceInfo
    ) -> ConfigFlowResult:
        """Handle a Supervisor add-on discovery message for one radio.

        Reads the advertised connection target and the add-on's stable per-radio
        ``unique_id``. A pre-existing receiver on the same ``host:port`` is
        adopted onto that stable id (migration; aborts ``already_configured``).
        A receiver already keyed on that stable id has its stored connection
        updated in place. A genuinely new radio is routed to the confirm step.
        """
        config = discovery_info.config
        radio_uid = config.get("unique_id")
        if not radio_uid:
            return self.async_abort(reason="invalid_discovery_info")

        host: str = config[CONF_HOST]
        port: int = config[CONF_PORT]
        path: str = config.get(CONF_PATH, DEFAULT_PATH)
        secure: bool = config.get(CONF_SECURE, False)
        addon: str = config.get("addon", "rtl_433")
        conn = {
            CONF_HOST: host,
            CONF_PORT: port,
            CONF_PATH: path,
            CONF_SECURE: secure,
        }

        if _is_unconverted(self.hass, host, port):
            return self.async_abort(reason="already_configured")

        # Adopt/migrate a pre-existing receiver on the same server onto the
        # stable id.
        existing = _location_by_host_port(self.hass, host, port)
        if (
            existing is not None
            and receiver_subentry(existing).unique_id != radio_uid
            and self._safe_to_adopt(existing)
        ):
            await async_rebind_receiver(self.hass, existing, radio_uid, conn)
            return self.async_abort(reason="already_configured")

        # Same radio (matched by stable id): update its connection target in place.
        same_radio = _location_by_unique_id(self.hass, radio_uid)
        if same_radio is not None:
            _update_receiver(self.hass, same_radio, conn, unique_id=radio_uid)
            return self.async_abort(reason="already_configured")

        # No location has this unique_id, but the flow still needs it: Home
        # Assistant uses it to show one card per radio and to remember that the
        # user ignored one. ``async_step_hassio_confirm`` clears it again.
        await self.async_set_unique_id(radio_uid)
        self._abort_if_unique_id_configured()

        self._discovery = {
            "unique_id": radio_uid,
            **conn,
            "addon": addon,
        }
        self.context["title_placeholders"] = {"name": f"{addon} ({host}:{port})"}
        # Offer a guided replace when other receivers already exist; else add as new.
        if _all_receivers(self.hass):
            return await self.async_step_hassio_replace()
        return await self.async_step_hassio_confirm()

    async def async_step_hassio_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Confirm adoption of a discovered radio, then create it.

        Shows a confirmation form (``addon``/``host``/``port`` placeholders) that
        offers the same setup choices as the manual flow: the manage-settings
        toggle and an optional initial frequency. On submit, validates
        connectivity; a failed validation re-shows the form with
        ``cannot_connect``.
        """
        assert self._discovery is not None
        disc = self._discovery
        placeholders = {
            "addon": disc["addon"],
            "host": disc[CONF_HOST],
            "port": str(disc[CONF_PORT]),
        }
        confirm_schema = vol.Schema(
            {
                vol.Optional(
                    CONF_MANAGE_SETTINGS, default=DEFAULT_MANAGE_SETTINGS
                ): bool,
                vol.Optional(
                    CONF_INITIAL_FREQUENCY, default=DEFAULT_INITIAL_FREQUENCY
                ): _FREQUENCY_SELECTOR,
            }
        )

        if user_input is not None:
            try:
                await Rtl433Coordinator.validate_connection(
                    self.hass,
                    disc[CONF_HOST],
                    disc[CONF_PORT],
                    disc[CONF_PATH],
                    secure=disc[CONF_SECURE],
                )
            except CannotConnect:
                return self.async_show_form(
                    step_id="hassio_confirm",
                    data_schema=confirm_schema,
                    errors={"base": "cannot_connect"},
                    description_placeholders=placeholders,
                )
            manage_settings: bool = user_input[CONF_MANAGE_SETTINGS]
            # The radio's id belongs to the receiver, not to the location.
            await self.async_set_unique_id(None)
            return self._create_location(
                title=f"rtl_433 ({disc[CONF_HOST]}:{disc[CONF_PORT]})",
                unique_id=disc["unique_id"],
                data=_receiver_data(
                    host=disc[CONF_HOST],
                    port=disc[CONF_PORT],
                    path=disc[CONF_PATH],
                    secure=disc[CONF_SECURE],
                    manage_settings=manage_settings,
                    initial_frequency=user_input.get(CONF_INITIAL_FREQUENCY),
                ),
            )

        return self.async_show_form(
            step_id="hassio_confirm",
            data_schema=confirm_schema,
            description_placeholders=placeholders,
        )

    async def async_step_hassio_replace(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Offer to rebind an existing receiver to a newly discovered radio.

        Shown when discovery sees an unknown radio id while receivers already
        exist (the likely "replacement landed on a new host:port" case). The user
        explicitly chooses to replace a specific receiver or to add the radio as
        new; we never auto-rebind silently.
        """
        assert self._discovery is not None
        disc = self._discovery
        locations = [entry for entry, _ in _all_receivers(self.hass)]
        options = [
            SelectOptionDict(value=entry.entry_id, label=entry.title or entry.entry_id)
            for entry in locations
        ]
        options.append(SelectOptionDict(value="__new__", label="It's a new radio"))
        placeholders = {
            "addon": disc["addon"],
            "host": disc[CONF_HOST],
            "port": str(disc[CONF_PORT]),
        }

        if user_input is not None:
            choice = user_input["replaces"]
            target = next((e for e in locations if e.entry_id == choice), None)
            if target is None:
                return await self.async_step_hassio_confirm()
            # The discovered radio id reached this step only because no receiver
            # owns it, so the rebind can never collide here and always succeeds.
            await async_rebind_receiver(
                self.hass,
                target,
                disc["unique_id"],
                {
                    CONF_HOST: disc[CONF_HOST],
                    CONF_PORT: disc[CONF_PORT],
                    CONF_PATH: disc[CONF_PATH],
                    CONF_SECURE: disc[CONF_SECURE],
                },
                title=_receiver_title(disc[CONF_HOST]),
            )
            return self.async_abort(reason="rebind_successful")

        schema = vol.Schema(
            {
                vol.Required("replaces", default="__new__"): SelectSelector(
                    SelectSelectorConfig(options=options)
                )
            }
        )
        return self.async_show_form(
            step_id="hassio_replace",
            data_schema=schema,
            description_placeholders=placeholders,
        )

    # ------------------------------------------------------------------ #
    # Options flow                                                       #
    # ------------------------------------------------------------------ #
    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        """Return the location options flow (one entry == one location)."""
        return Rtl433OptionsFlow()
