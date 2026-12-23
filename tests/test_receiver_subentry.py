"""A location and the one receiver it holds, through setup, deletion and repair.

The stored format allows several receivers per location. This version sets up
exactly one, so these tests cover both sides of that: what a location with one
looks like in the registries, and what happens to a location with none or two.
"""

from __future__ import annotations

from types import MappingProxyType
from unittest.mock import AsyncMock, patch

import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.rtl_433.const import (
    CONF_DEVICES,
    CONF_HOST,
    CONF_MANAGE_SETTINGS,
    CONF_MODEL,
    CONF_PATH,
    CONF_PORT,
    DEVICE_FIELDS,
    DOMAIN,
    SUBENTRY_TYPE_RECEIVER,
)
from custom_components.rtl_433.coordinator import CannotConnect
from homeassistant.config_entries import (
    SOURCE_HASSIO,
    SOURCE_IGNORE,
    SOURCE_USER,
    ConfigEntryDisabler,
    ConfigEntryState,
    ConfigSubentry,
)
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.helpers.service_info.hassio import HassioServiceInfo

from .conftest import (
    build_receiver_subentry,
    link_unique_id,
    receiver_id,
    receiver_scope,
    receiver_subentry,
)

VALIDATE = "custom_components.rtl_433.config_flow.Rtl433Coordinator.validate_connection"
DEVICE_KEY = "Acurite-606TX-42"
DEVICES = {DEVICE_KEY: {CONF_MODEL: "Acurite-606TX", DEVICE_FIELDS: ["temperature_C"]}}
NEW_SERVER = {CONF_HOST: "new.local", CONF_PORT: 9000, CONF_PATH: "/ws"}


@pytest.fixture
async def location(hass, receiver_entry_builder, no_socket):
    """Set up a location with one receiver and one adopted device."""
    entry = receiver_entry_builder(devices=DEVICES)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


def _rows(hass, entry) -> dict[str, tuple[str, str | None]]:
    """Map each entity's unique_id to its entity_id and owning receiver."""
    return {
        row.unique_id: (row.entity_id, row.config_subentry_id)
        for row in er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)
    }


def _device(hass, entry, identifier):
    return dr.async_get(hass).async_get_device_by_identifier(
        (DOMAIN, identifier), entry.entry_id
    )


async def _delete_receiver(hass, entry) -> None:
    hass.config_entries.async_remove_subentry(entry, receiver_id(entry))
    await hass.async_block_till_done()


async def _submit_reconfigure(hass, entry, user_input, *, reachable=True):
    result = await entry.start_reconfigure_flow(hass)
    assert (result["type"], result["step_id"]) == (FlowResultType.FORM, "reconfigure")
    side_effect = None if reachable else CannotConnect("nope")
    with patch(VALIDATE, AsyncMock(side_effect=side_effect)) as validate:
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], user_input
        )
        await hass.async_block_till_done()
    return result, validate


# --------------------------------------------------------------------------- #
# What belongs to the receiver, and what to the location.                     #
# --------------------------------------------------------------------------- #
async def test_only_the_receivers_own_entities_belong_to_it(hass, location):
    """Deleting a receiver takes what the subentry owns, so the split matters.

    A device's entities belong to the location. Owned by the receiver, they would
    be deleted with it.
    """
    scope = f"{receiver_scope(location)}:"
    rid = receiver_id(location)
    rows = _rows(hass, location)

    owned = {uid for uid, (_, owner) in rows.items() if owner == rid}
    assert owned == {uid for uid in rows if uid.startswith(scope)}
    # One from each platform that has any.
    assert {f"{scope}{suffix}" for suffix in ("gain", "gain_auto", "connectivity")} <= (
        owned
    )
    assert f"{scope}conversion_mode" in owned
    assert f"{scope}decoded_events" in owned

    others = {uid for uid, (_, owner) in rows.items() if owner is None}
    assert owned | others == set(rows)
    assert link_unique_id(location, DEVICE_KEY, "last_seen") in others

    assert _device(hass, location, receiver_scope(location)).config_subentry_id == rid
    assert _device(hass, location, location.entry_id).name == location.title
    assert (
        _device(hass, location, receiver_scope(location)).name
        == receiver_subentry(location).title
    )
    nested = _device(hass, location, f"{location.entry_id}:{DEVICE_KEY}")
    assert nested.config_subentry_id is None


async def _v2_install(hass, entry, **device_settings):
    """Give ``entry`` the registry rows a version 2 install has."""
    device = dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={(DOMAIN, entry.entry_id)}
    )
    add = er.async_get(hass).async_get_or_create
    gain = add(
        "number",
        DOMAIN,
        f"{entry.entry_id}:hub:gain",
        config_entry=entry,
        device_id=device.id,
    )
    dr.async_get(hass).async_update_device(device.id, **device_settings)
    await hass.async_block_till_done()
    return device, gain


async def test_the_v2_device_becomes_the_receivers(
    hass, receiver_entry_builder, no_socket
):
    """An automation that targets the device still reaches the radio."""
    entry = receiver_entry_builder(devices=DEVICES)
    entry.add_to_hass(hass)
    custom = {"area_id": "attic", "labels": {"radio"}, "name_by_user": "Attic radio"}
    old, gain = await _v2_install(hass, entry, **custom)
    other = MockConfigEntry(domain="other")
    other.add_to_hass(hass)
    helper = er.async_get(hass).async_get_or_create(
        "sensor", "other", "helper", config_entry=other, device_id=old.id
    )

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    receiver = _device(hass, entry, receiver_scope(entry))
    location = _device(hass, entry, entry.entry_id)
    assert receiver.id == old.id
    assert {key: getattr(receiver, key) for key in custom} == custom
    assert receiver.via_device_id == location.id
    assert location.config_subentry_id is None
    nested = _device(hass, entry, f"{entry.entry_id}:{DEVICE_KEY}")
    assert nested.via_device_id == location.id

    row = er.async_get(hass).async_get(gain.entity_id)
    assert (row.id, row.device_id, row.config_subentry_id) == (
        gain.id,
        old.id,
        receiver_id(entry),
    )
    # Another integration's entity on the same device is not ours to assign.
    untouched = er.async_get(hass).async_get(helper.entity_id)
    assert (untouched.device_id, untouched.config_subentry_id) == (old.id, None)

    # It happens once: the location device has the old identifier now.
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert _device(hass, entry, entry.entry_id).id == location.id
    assert _device(hass, entry, receiver_scope(entry)).id == old.id


async def test_a_disabled_v2_device_stays_disabled(
    hass, receiver_entry_builder, no_socket
):
    """Enabling the device again enables its entities, as before the upgrade."""
    entry = receiver_entry_builder()
    entry.add_to_hass(hass)
    old, gain = await _v2_install(hass, entry, disabled_by=dr.DeviceEntryDisabler.USER)
    entities = er.async_get(hass)
    assert entities.async_get(gain.entity_id).disabled_by == "device"

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert _device(hass, entry, receiver_scope(entry)).disabled_by == "user"
    assert _device(hass, entry, entry.entry_id).disabled_by is None

    dr.async_get(hass).async_update_device(old.id, disabled_by=None)
    await hass.async_block_till_done()
    assert entities.async_get(gain.entity_id).disabled_by is None


def _disabled_v2_entry(hass):
    """Add an entry Home Assistant has not converted, because it is disabled."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=2,
        minor_version=8,
        unique_id="hub:new.local:9000",
        data={**NEW_SERVER, CONF_DEVICES: DEVICES},
        disabled_by=ConfigEntryDisabler.USER,
    )
    entry.add_to_hass(hass)
    return entry


async def test_a_disabled_v2_server_is_not_added_twice(hass):
    """It has no receiver to compare with until it is enabled and converted."""
    _disabled_v2_entry(hass)
    assert (await _advertise(hass))["reason"] == "already_configured"

    async def add(**changes):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": SOURCE_USER}
        )
        with (
            patch(VALIDATE, AsyncMock()),
            patch("custom_components.rtl_433.async_setup_entry", return_value=True),
        ):
            return await hass.config_entries.flow.async_configure(
                result["flow_id"], {**NEW_SERVER, **changes}
            )

    assert (await add())["reason"] == "already_configured"
    # A different server on either count is a different server.
    assert (await add(**{CONF_PORT: 9001}))["type"] == FlowResultType.CREATE_ENTRY
    assert (await add(**{CONF_HOST: "b.local"}))["type"] == FlowResultType.CREATE_ENTRY


async def test_a_disabled_v2_server_cannot_be_reconfigured(hass):
    """Its address is not where Reconfigure edits it yet."""
    entry = _disabled_v2_entry(hass)
    result = await entry.start_reconfigure_flow(hass)
    assert (result["type"], result["reason"]) == (FlowResultType.ABORT, "not_converted")
    assert not entry.subentries


async def test_the_reconnect_form_decides_who_manages_the_radio(hass, location):
    """An answer saved for the deleted server does not override the form's."""
    hass.config_entries.async_update_entry(
        location, options={CONF_MANAGE_SETTINGS: True, "availability_timeout": 900}
    )
    await hass.async_block_till_done()
    await _delete_receiver(hass, location)
    await _submit_reconfigure(
        hass, location, {**NEW_SERVER, CONF_MANAGE_SETTINGS: False}
    )
    assert location.state is ConfigEntryState.LOADED
    assert hass.data[DOMAIN][location.entry_id].manage_settings is False
    assert location.options == {"availability_timeout": 900}


async def test_a_generated_name_follows_the_address(hass, location):
    """The receiver is named with its location when it moves."""
    old = "rtl_433 (rtl433.local)"
    hass.config_entries.async_update_entry(location, title=old)
    hass.config_entries.async_update_subentry(
        location, receiver_subentry(location), title=old
    )
    await _submit_reconfigure(hass, location, NEW_SERVER)
    new = "rtl_433 (new.local)"
    assert (location.title, receiver_subentry(location).title) == (new, new)


@pytest.mark.parametrize(
    ("before", "after"),
    [("Garden shed", "Garden shed"), ("rtl_433 (old.local)", "rtl_433 (new.local)")],
)
async def test_reconnecting_keeps_a_chosen_name(hass, location, before, after):
    """Only a name made from the old address follows the new one."""
    hass.config_entries.async_update_entry(location, title=before)
    await _delete_receiver(hass, location)
    await _submit_reconfigure(hass, location, NEW_SERVER)
    assert (location.title, receiver_subentry(location).title) == (after, after)


async def test_a_leftover_v2_row_does_not_name_the_receiver(
    hass, receiver_entry_builder, no_socket
):
    """The upgrade leaves a duplicate Last seen under its old, shorter id."""
    entry = receiver_entry_builder(devices=DEVICES)
    entry.add_to_hass(hass)
    rid = receiver_id(entry)
    er.async_get(hass).async_get_or_create(
        "binary_sensor",
        DOMAIN,
        f"{entry.entry_id}:{DEVICE_KEY}:last_seen",
        config_entry=entry,
    )
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    await _delete_receiver(hass, entry)
    await _submit_reconfigure(hass, entry, NEW_SERVER)
    assert receiver_id(entry) == rid


async def test_a_restored_receiver_device_keeps_its_own_settings(hass, location):
    """Deleting and re-adding the server does not copy the location's again."""
    registry = dr.async_get(hass)
    own = {"area_id": "attic", "labels": {"radio"}, "name_by_user": "Attic radio"}
    other = {"area_id": "hall", "labels": {"house"}, "name_by_user": "Home"}
    registry.async_update_device(
        _device(hass, location, receiver_scope(location)).id, **own
    )
    registry.async_update_device(_device(hass, location, location.entry_id).id, **other)
    await _delete_receiver(hass, location)
    await _submit_reconfigure(hass, location, NEW_SERVER)
    restored = _device(hass, location, receiver_scope(location))
    assert {key: getattr(restored, key) for key in own} == own


async def test_two_receivers_are_refused(hass, location, caplog):
    """A location written by a later version is not half set up."""
    coordinator = hass.data[DOMAIN][location.entry_id]
    second = ConfigSubentry(
        subentry_type=SUBENTRY_TYPE_RECEIVER,
        title="second",
        unique_id="hub:second.local:8433",
        data=MappingProxyType(NEW_SERVER),
    )
    hass.config_entries.async_add_subentry(location, second)
    await hass.config_entries.async_reload(location.entry_id)
    await hass.async_block_till_done()

    assert location.state is ConfigEntryState.SETUP_ERROR
    assert location.reason == (
        "rtl_433 (rtl433.local) has 2 receivers, and this version of the integration "
        "needs exactly one"
    )
    assert hass.data[DOMAIN].get(location.entry_id) is not coordinator


# --------------------------------------------------------------------------- #
# Deleting the receiver, which Home Assistant offers and cannot be refused.   #
# --------------------------------------------------------------------------- #
async def test_deleting_the_receiver_keeps_the_location_and_its_devices(hass, location):
    """The socket closes and the card says how to recover."""
    coordinator = hass.data[DOMAIN][location.entry_id]
    before = _rows(hass, location)
    scope = f"{receiver_scope(location)}:"

    with patch.object(coordinator, "async_stop", wraps=coordinator.async_stop) as stop:
        await _delete_receiver(hass, location)
    stop.assert_awaited_once_with()

    assert location.state is ConfigEntryState.SETUP_ERROR
    assert location.reason == (
        "rtl_433 (rtl433.local) has no rtl_433 server. Its devices are kept: choose "
        "Reconfigure to connect it to a server again"
    )
    assert location.data[CONF_DEVICES] == DEVICES
    assert _rows(hass, location) == {
        uid: row for uid, row in before.items() if not uid.startswith(scope)
    }


async def test_reconfigure_gives_the_location_a_server_again(hass, location):
    """Every entity comes back under the name it had, with nothing duplicated."""
    registry = er.async_get(hass)
    gain = registry.async_get_entity_id(
        "number", DOMAIN, f"{receiver_scope(location)}:gain"
    )
    registry.async_update_entity(gain, new_entity_id="number.attic_gain")
    before = _rows(hass, location)
    rid = receiver_id(location)
    await _delete_receiver(hass, location)

    result, validate = await _submit_reconfigure(
        hass,
        location,
        {**NEW_SERVER, "secure": True, CONF_MANAGE_SETTINGS: True},
    )

    validate.assert_awaited_once_with(hass, "new.local", 9000, "/ws", secure=True)
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reconfigure_successful"
    assert location.state is ConfigEntryState.LOADED
    assert location.title == "rtl_433 (new.local)"
    receiver = receiver_subentry(location)
    assert receiver.as_dict() == {
        "subentry_id": rid,
        "subentry_type": SUBENTRY_TYPE_RECEIVER,
        "title": "rtl_433 (new.local)",
        "unique_id": "hub:new.local:9000",
        "data": {
            **NEW_SERVER,
            "secure": True,
            CONF_MANAGE_SETTINGS: True,
            "initial_frequency": 433.92,
        },
    }
    assert _rows(hass, location) == before


async def test_a_location_without_devices_gets_a_new_receiver(
    hass, receiver_entry_builder, no_socket
):
    """There is no old id to find, and nothing that needs it."""
    entry = receiver_entry_builder()
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    rid = receiver_id(entry)
    await _delete_receiver(hass, entry)

    await _submit_reconfigure(hass, entry, NEW_SERVER)

    assert entry.state is ConfigEntryState.LOADED
    assert len(entry.subentries) == 1
    assert receiver_id(entry) != rid


async def test_an_unreachable_server_is_not_added(hass, location):
    """The form stays open with the error, and nothing is stored."""
    await _delete_receiver(hass, location)
    result, _ = await _submit_reconfigure(hass, location, NEW_SERVER, reachable=False)
    assert (result["type"], result["step_id"]) == (FlowResultType.FORM, "reconfigure")
    assert result["errors"] == {"base": "cannot_connect"}
    assert not location.subentries


async def test_another_locations_server_is_not_added(
    hass, location, receiver_entry_builder
):
    """Two locations on one server would run two connections to it."""
    receiver_entry_builder(host="new.local", port=9000).add_to_hass(hass)
    await _delete_receiver(hass, location)
    result, _ = await _submit_reconfigure(hass, location, NEW_SERVER)
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"
    assert not location.subentries


# --------------------------------------------------------------------------- #
# Discovery. The entry has no unique_id, so the flow has to carry it.         #
# --------------------------------------------------------------------------- #
def _advertise(hass, uid="serial:0123"):
    return hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": SOURCE_HASSIO},
        data=HassioServiceInfo(
            config={**NEW_SERVER, "unique_id": uid, "addon": "rtl_433"},
            name="rtl_433",
            slug="abc123",
            uuid="deadbeef",
        ),
    )


async def test_an_ignored_radio_stays_ignored(hass):
    """Ignoring a discovered radio is remembered when it is advertised again."""
    result = await _advertise(hass)
    assert result["type"] is FlowResultType.FORM
    result = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": SOURCE_IGNORE},
        data={"unique_id": "serial:0123", "title": "rtl_433"},
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY

    result = await _advertise(hass)
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"
    # A different radio is still offered.
    result = await _advertise(hass, "serial:9999")
    assert result["type"] is FlowResultType.FORM


async def test_one_card_per_radio(hass):
    """A radio advertised twice does not show two discovery cards."""
    assert (await _advertise(hass))["type"] is FlowResultType.FORM
    result = await _advertise(hass)
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_in_progress"


async def test_the_confirm_form_offers_the_setup_choices(hass):
    """Discovery asks what adding a server by hand asks, minus the address."""
    result = await _advertise(hass)
    assert result["step_id"] == "hassio_confirm"
    defaults = {str(key): key.default() for key in result["data_schema"].schema}
    assert defaults == {CONF_MANAGE_SETTINGS: True, "initial_frequency": 433.92}


async def test_a_moved_radio_changes_only_its_address(
    hass, receiver_entry_builder, no_socket
):
    """The add-on advertising a known radio elsewhere keeps its id and names."""
    entry = receiver_entry_builder(unique_id="serial:0123", devices=DEVICES)
    entry.add_to_hass(hass)
    hass.config_entries.async_update_subentry(
        entry, receiver_subentry(entry), title="Attic"
    )
    title = entry.title

    result = await _advertise(hass)
    assert result["reason"] == "already_configured"

    receiver = receiver_subentry(entry)
    assert receiver.unique_id == "serial:0123"
    assert receiver.title == "Attic"
    assert entry.title == title
    assert {key: receiver.data[key] for key in NEW_SERVER} == NEW_SERVER


@pytest.mark.parametrize(
    ("unique_id", "devices", "adopted"),
    [
        # Added by hand: only waiting to learn which radio it is.
        ("hub:new.local:9000", DEVICES, True),
        # Another radio's, but nothing would be attributed to the wrong one.
        ("serial:old", {}, True),
        # Another radio's devices must not silently become this one's.
        ("serial:old", DEVICES, False),
    ],
)
async def test_which_receivers_take_a_discovered_radios_id(
    hass, receiver_entry_builder, unique_id, devices, adopted
):
    """A radio found at a configured address is matched to it only when safe."""
    entry = receiver_entry_builder(
        host="new.local", port=9000, unique_id=unique_id, devices=devices
    )
    entry.add_to_hass(hass)

    result = await _advertise(hass)

    expected = (
        (FlowResultType.ABORT, "serial:0123")
        if adopted
        else (FlowResultType.FORM, unique_id)
    )
    assert (result["type"], receiver_subentry(entry).unique_id) == expected


async def test_another_integrations_receivers_are_not_ours(hass):
    """The subentry type is only unique within an integration."""
    MockConfigEntry(
        domain="other",
        subentries_data=[build_receiver_subentry(NEW_SERVER, unique_id="serial:0123")],
    ).add_to_hass(hass)
    result = await _advertise(hass)
    assert (result["type"], result["step_id"]) == (
        FlowResultType.FORM,
        "hassio_confirm",
    )


async def test_reconfigure_offers_the_current_radio_id(hass, receiver_entry_builder):
    """Leaving the field alone keeps the radio, so it has to show it."""
    entry = receiver_entry_builder(unique_id="serial:0123")
    entry.add_to_hass(hass)
    result = await entry.start_reconfigure_flow(hass)
    defaults = {str(key): key.default() for key in result["data_schema"].schema}
    assert defaults == {
        "radio_id": "serial:0123",
        CONF_HOST: "rtl433.local",
        CONF_PORT: 8433,
        CONF_PATH: "/ws",
        "secure": False,
    }
