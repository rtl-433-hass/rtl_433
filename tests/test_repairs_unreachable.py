"""The "server unreachable" repair, driven through Home Assistant's repairs flow.

Going through the real flow manager is what proves the menu is wired up: a menu
option with no matching step, or a step id with no text, only fails there.
"""

from __future__ import annotations

from datetime import datetime
from unittest.mock import AsyncMock, patch

from freezegun import freeze_time
import pytest

from custom_components.rtl_433 import repairs
from custom_components.rtl_433.const import CONF_HOST, CONF_PATH, CONF_PORT, DOMAIN
from custom_components.rtl_433.coordinator import CannotConnect
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.translation import async_get_translations
from homeassistant.setup import async_setup_component

from .conftest import mark_receiver_connected

VALIDATE = "custom_components.rtl_433.coordinator.Rtl433Coordinator.validate_connection"
MENU = ["retry", "confirm"]

pytestmark = [
    pytest.mark.receiver_disconnected,
    pytest.mark.usefixtures("no_socket"),
]


@pytest.fixture
async def receiver(hass, receiver_entry_builder):
    """Set up a receiver that has not connected, with its repair raised."""
    assert await async_setup_component(hass, "repairs", {})
    await hass.config.async_set_time_zone("America/Toronto")
    entry = receiver_entry_builder(
        host="alice.local", port=8434, path="/radio", secure=True
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    repairs.async_raise_receiver_unreachable(hass, entry)
    return entry


def _coordinator(hass, entry):
    return hass.data[DOMAIN][entry.entry_id]


def _lose_connection(hass, entry, when: str) -> None:
    """Connect the receiver, then drop it at ``when``."""
    coordinator = _coordinator(hass, entry)
    mark_receiver_connected(coordinator)
    coordinator._client.connected = False
    with freeze_time(when):
        coordinator._emit_receiver_update()


def _issue(hass, entry):
    return ir.async_get(hass).async_get_issue(
        DOMAIN, repairs._unreachable_issue_id(entry)
    )


async def _open(hass, entry):
    return await hass.data["repairs"]["flow_manager"].async_init(
        DOMAIN, context={"issue_id": repairs._unreachable_issue_id(entry)}
    )


async def _choose(hass, result, option):
    return await hass.data["repairs"]["flow_manager"].async_configure(
        result["flow_id"], {"next_step_id": option}
    )


async def _assert_text(hass, result) -> None:
    """The shown step has text, and every placeholder it uses is supplied."""
    strings = await async_get_translations(hass, "en", "issues", [DOMAIN])
    step = (
        f"component.{DOMAIN}.issues.server_unreachable.fix_flow.step."
        f"{result['step_id']}"
    )
    placeholders = result["description_placeholders"]
    text = strings[f"{step}.description"].format(**placeholders)
    assert all(value in text for value in placeholders.values())
    for option in result.get("menu_options", []):
        assert strings[f"{step}.menu_options.{option}"]


async def test_menu_says_when_the_connection_was_lost(hass, receiver):
    """The time is the disconnect edge itself, in Home Assistant's time zone."""
    _lose_connection(hass, receiver, "2026-12-23T19:05:09Z")

    result = await _open(hass, receiver)

    assert result["type"] is FlowResultType.MENU
    assert result["step_id"] == "init"
    assert result["menu_options"] == MENU
    assert result["description_placeholders"] == {
        "title": receiver.title,
        "address": "alice.local:8434",
        "since": "2026-12-23 14:05:09",
    }
    await _assert_text(hass, result)


async def test_menu_does_not_claim_a_loss_that_never_happened(hass, receiver):
    """A server down since startup has no disconnect time, so none is shown."""
    assert isinstance(_coordinator(hass, receiver).disconnected_since, datetime)

    result = await _open(hass, receiver)

    assert result["type"] is FlowResultType.MENU
    assert result["step_id"] == "never_connected"
    assert result["menu_options"] == MENU
    assert "since" not in result["description_placeholders"]
    await _assert_text(hass, result)


async def test_opening_after_reconnect_just_clears_the_repair(hass, receiver):
    """A card left over from an outage that ended has nothing to ask."""
    mark_receiver_connected(_coordinator(hass, receiver))

    result = await _open(hass, receiver)

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert _issue(hass, receiver) is None


async def test_unloaded_receiver_falls_back_to_the_form(hass, receiver):
    """With no coordinator there is no outage to describe."""
    with patch.dict(hass.data[DOMAIN]):
        hass.data[DOMAIN].pop(receiver.entry_id)
        result = await _open(hass, receiver)

    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "confirm"
    await _assert_text(hass, result)


async def test_retry_reconnects_without_touching_the_entry(hass, receiver):
    """A server that answers is reconnected to at once, and nothing is edited."""
    _lose_connection(hass, receiver, "2026-12-23T19:05:09Z")
    hass.config_entries.async_update_entry(receiver, title="alice 433")
    before = (receiver.title, receiver.unique_id, dict(receiver.data))
    old_coordinator = _coordinator(hass, receiver)

    result = await _open(hass, receiver)
    with patch(VALIDATE, AsyncMock(return_value=True)) as validate:
        result = await _choose(hass, result, "retry")
        await hass.async_block_till_done()

    validate.assert_awaited_once_with(hass, "alice.local", 8434, "/radio", secure=True)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert _issue(hass, receiver) is None
    assert _coordinator(hass, receiver) is not old_coordinator
    assert (receiver.title, receiver.unique_id, dict(receiver.data)) == before


async def test_retry_treats_a_missing_secure_setting_as_off(hass, receiver):
    """An entry from before wss:// support is tried over plain ws://."""
    hass.config_entries.async_update_entry(
        receiver,
        data={CONF_HOST: "alice.local", CONF_PORT: 8434, CONF_PATH: "/radio"},
    )
    await hass.async_block_till_done()
    repairs.async_raise_receiver_unreachable(hass, receiver)

    result = await _open(hass, receiver)
    with patch(VALIDATE, AsyncMock(return_value=True)) as validate:
        await _choose(hass, result, "retry")
        await hass.async_block_till_done()

    validate.assert_awaited_once_with(hass, "alice.local", 8434, "/radio", secure=False)


async def test_retry_does_not_reload_a_receiver_that_is_already_back(hass, receiver):
    """The client can win the race while the dialog is open."""
    coordinator = _coordinator(hass, receiver)
    result = await _open(hass, receiver)
    mark_receiver_connected(coordinator)

    with patch(VALIDATE, AsyncMock(return_value=True)):
        result = await _choose(hass, result, "retry")
        await hass.async_block_till_done()

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert _coordinator(hass, receiver) is coordinator


async def test_failed_retry_offers_the_same_choices_again(hass, receiver):
    """A failure keeps the repair open; the next retry can still succeed."""
    coordinator = _coordinator(hass, receiver)
    result = await _open(hass, receiver)

    with patch(VALIDATE, AsyncMock(side_effect=CannotConnect("nope"))):
        result = await _choose(hass, result, "retry")
        await hass.async_block_till_done()

    assert result["type"] is FlowResultType.MENU
    assert result["step_id"] == "retry_failed"
    assert result["menu_options"] == MENU
    assert _issue(hass, receiver) is not None
    assert _coordinator(hass, receiver) is coordinator
    await _assert_text(hass, result)

    with patch(VALIDATE, AsyncMock(return_value=True)):
        result = await _choose(hass, result, "retry")
        await hass.async_block_till_done()
    assert result["type"] is FlowResultType.CREATE_ENTRY


async def test_changing_the_connection_is_still_offered(hass, receiver):
    """The second choice opens the pre-filled form, which re-points the receiver."""
    result = await _choose(hass, await _open(hass, receiver), "confirm")
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "confirm"
    await _assert_text(hass, result)

    with patch(VALIDATE, AsyncMock(return_value=True)):
        result = await hass.data["repairs"]["flow_manager"].async_configure(
            result["flow_id"],
            {CONF_HOST: "bob.local", CONF_PORT: 8433, CONF_PATH: "/ws"},
        )
        await hass.async_block_till_done()

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert receiver.data[CONF_HOST] == "bob.local"
    assert _issue(hass, receiver) is None
