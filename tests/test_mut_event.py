"""Tests for what ``Rtl433Event`` sets up when it is built and when it is added.

``tests/test_event_trace.py`` drives the *firing* half of the event entity and
only ever reads the constructor's work sideways -- it checks that a mapped type
is "already seeded" before asserting on a dispatch. That leaves the whole
seeding contract unpinned: which descriptor fields reach the entity, what the
persisted ``event_types`` list contributes across a restart, and the doorbell
guarantee Home Assistant requires.

This file constructs the entity directly and reads those attributes back. They
are what Home Assistant itself reads: ``event_types`` feeds ``EventEntity``'s
``@final`` ``capability_attributes`` (and therefore every automation picker and
``device_trigger`` subtype list), and ``device_class`` decides whether a
doorbell is a doorbell to the rest of the system.

The last tests cover the press that created the entity: it is held until the
entity is added, then fired once, and only while the entity still exists.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import patch

from pyrtl_433.library import FieldDescriptor
from pyrtl_433.normalizer import NormalizedEvent
import pytest
from pytest_homeassistant_custom_component.common import MockEntityPlatform

from custom_components.rtl_433.const import DEVICE_EVENT_TYPES, DEVICE_FIELDS, DOMAIN
from custom_components.rtl_433.coordinator import Rtl433Coordinator
from custom_components.rtl_433.event import Rtl433Event
from homeassistant.components.event import DoorbellEventType, EventDeviceClass
from homeassistant.helpers import device_registry as dr, entity_registry as er

_DEVICE_KEY = "Honeywell-Doorbell-7"
_MODEL = "Honeywell-Doorbell"
_FIELD_KEY = "secret_knock"
_SUFFIX = "secret_knock"


def _descriptor(**overrides: Any) -> FieldDescriptor:
    """Return a doorbell ``secret_knock`` event descriptor, with fields overridable."""
    return FieldDescriptor(
        **{
            "field_key": _FIELD_KEY,
            "platform": "event",
            "name": "Secret knock",
            "object_suffix": _SUFFIX,
            "event_map": {"1": "secret_knock"},
            **overrides,
        }
    )


def _persisted(event_types: list[str]) -> dict[str, Any]:
    """Return the ``devices`` map of the receiver entry, as a restart leaves it."""
    return {
        _DEVICE_KEY: {
            "model": _MODEL,
            DEVICE_FIELDS: [_FIELD_KEY],
            DEVICE_EVENT_TYPES: {_FIELD_KEY: event_types},
        }
    }


@pytest.fixture
async def build_event(hass, receiver_entry_builder):
    """Return a factory building one ``Rtl433Event`` against a real receiver entry.

    The constructor reads the descriptor and ``coordinator.entry.data``, and the
    base entity looks up the receiver device for ``via_device_id``, so the receiver device
    ``async_setup_entry`` always registers first is registered here too.
    """

    def _build(
        descriptor: FieldDescriptor | None = None,
        devices: dict[str, Any] | None = None,
    ) -> Rtl433Event:
        entry = receiver_entry_builder(devices=devices)
        entry.add_to_hass(hass)
        dr.async_get(hass).async_get_or_create(
            config_entry_id=entry.entry_id, identifiers={(DOMAIN, entry.entry_id)}
        )
        coordinator = Rtl433Coordinator(hass, entry, host="rtl433.local")
        return Rtl433Event(
            coordinator,
            entry.entry_id,
            _DEVICE_KEY,
            _MODEL,
            descriptor if descriptor is not None else _descriptor(),
        )

    return _build


async def test_the_entity_takes_its_device_class_from_the_descriptor(build_event):
    """A doorbell has to read as a doorbell to the rest of Home Assistant.

    ``device_class`` is what the dashboard uses to pick the doorbell card and
    what voice assistants and the automation UI key off. Dropped, the entity
    still fires and still shows the right word -- it is just a generic event,
    and every doorbell-shaped integration downstream stops recognizing it.
    """
    entity = build_event(_descriptor(device_class=EventDeviceClass.DOORBELL.value))

    assert entity.device_class == EventDeviceClass.DOORBELL


async def test_a_field_with_no_device_class_declares_none(build_event):
    """A plain remote button must not inherit a device class it never declared."""
    entity = build_event(_descriptor())

    assert entity.device_class is None


async def test_event_types_seeds_from_the_declared_event_map(build_event):
    """The mapped names must be advertised before the button is ever pressed.

    ``event_types`` is the list an automation's trigger picker offers. Seeded
    only on first press, a brand-new device would offer nothing to automate
    until someone stood at the door and pressed the button.
    """
    entity = build_event(
        _descriptor(event_map={"1": "secret_knock", "2": "long_press"})
    )

    assert entity.event_types == ["secret_knock", "long_press"]


async def test_a_field_with_no_event_map_advertises_an_empty_list(build_event):
    """An unmapped field must advertise ``[]``, never nothing at all.

    ``EventEntity.capability_attributes`` is ``@final`` and raises if
    ``event_types`` was never set, so a plain pass-through button (whose types
    are discovered as values arrive) would fail to add to Home Assistant at all.
    """
    entity = build_event(_descriptor(event_map=None))

    assert entity.event_types == []


async def test_persisted_event_types_survive_a_restart(build_event):
    """Types learned from the air must still be offered after Home Assistant restarts.

    An unmapped value seen once is persisted to the receiver entry. If the
    constructor did not read it back, every restart would silently drop the
    trigger from the automation picker -- and any automation already using it
    would look broken until the device happened to transmit that value again.
    """
    entity = build_event(devices=_persisted(["secret_knock", "double_press"]))

    assert entity.event_types == ["secret_knock", "double_press"]


async def test_declared_types_come_first_and_persisted_ones_are_not_duplicated(
    build_event,
):
    """The picker lists the declared names first and shows each name once.

    The persisted list normally re-states what the map already declares, so
    concatenating the two blindly would show a doorbell owner "ring, ring" in
    the trigger picker with no way to tell the entries apart.
    """
    entity = build_event(
        _descriptor(event_map={"1": "secret_knock"}),
        devices=_persisted(["double_press", "secret_knock"]),
    )

    assert entity.event_types == ["secret_knock", "double_press"]


async def test_seeding_copies_the_persisted_list_rather_than_aliasing_it(build_event):
    """Learning a new type at runtime must not edit the config entry in place.

    ``_handle_dispatch`` appends to ``event_types`` and separately schedules the
    persist. If the seed aliased the stored list, the append alone would mutate
    ``entry.data`` -- so a persist that then failed would leave the running
    instance and the stored entry disagreeing, with the discrepancy invisible
    until a restart lost the type.
    """
    stored = ["secret_knock"]
    entity = build_event(devices=_persisted(stored))

    entity.event_types.append("double_press")

    assert stored == ["secret_knock"]


async def test_a_doorbell_always_advertises_ring_first(build_event):
    """A doorbell entity must offer ``ring`` even when its map never names it.

    Home Assistant's doorbell standard requires it: without ``ring`` in
    ``event_types`` the entity logs a deprecation warning today and stops
    working in 2027.4. It leads the list because it is the press everyone
    automates.
    """
    entity = build_event(
        _descriptor(
            device_class=EventDeviceClass.DOORBELL.value,
            event_map={"1": "secret_knock"},
        )
    )

    assert entity.event_types == [DoorbellEventType.RING, "secret_knock"]


async def test_a_doorbell_that_declares_ring_keeps_its_declared_order(build_event):
    """A map that already names ``ring`` is left alone, not given a second one.

    The guarantee is "``ring`` is present", not "``ring`` is prepended": adding
    it unconditionally would list the same trigger twice for the common doorbell
    whose map already declares it.
    """
    entity = build_event(
        _descriptor(
            device_class=EventDeviceClass.DOORBELL.value,
            event_map={"0": "ring", "1": "secret_knock"},
        )
    )

    assert entity.event_types == ["ring", "secret_knock"]


async def test_a_non_doorbell_is_not_given_a_ring_event(build_event):
    """Only doorbells get the ``ring`` guarantee.

    A garage remote or a plain button offered a phantom ``ring`` trigger that
    can never fire is an automation that silently never runs.
    """
    entity = build_event(_descriptor(event_map={"1": "press"}))

    assert entity.event_types == ["press"]


async def test_the_entity_forwards_its_identity_to_the_base_entity(build_event):
    """Identity is what survives a restart: unique_id and the device it hangs under.

    The unique_id is receiver-scoped so two receivers hearing the same doorbell do not
    collide, and the device entry carries the model and nests under the receiver via
    ``via_device_id``. Get any of it wrong and the restored entity is a new one:
    the old entity id, name and automations point at nothing.
    """
    entity = build_event()
    receiver_entry_id = entity._receiver_entry_id

    assert entity.unique_id == f"{receiver_entry_id}:{_DEVICE_KEY}:{_SUFFIX}"
    device_info = entity.device_info
    assert device_info["identifiers"] == {
        (DOMAIN, f"{receiver_entry_id}:{_DEVICE_KEY}")
    }
    assert device_info["model"] == _MODEL
    assert device_info["via_device_id"] == dr.async_get_device_id_by_identifier(
        entity._coordinator.hass,
        (DOMAIN, receiver_entry_id),
        config_entry_id=receiver_entry_id,
    )
    assert entity.name == "Secret knock"


async def test_a_device_with_no_persisted_entry_seeds_from_the_map_alone(build_event):
    """A device heard for the first time still advertises its declared types.

    The persisted lookup walks four levels of the entry's ``devices`` map, none
    of which exist yet for a device that has never been recorded. Every level
    has to fall back to an empty container rather than raising, or the very
    first entity built for a new doorbell would fail to be added at all.
    """
    entity = build_event(devices={"Some-Other-Device-1": {"model": "Other"}})

    assert entity.event_types == ["secret_knock"]


async def test_a_recorded_device_with_no_event_types_yet_seeds_from_the_map(
    build_event,
):
    """A device recorded before it ever fired an event still builds cleanly.

    Sensors are recorded in ``devices`` as soon as a frame arrives, but the
    ``event_types`` sub-map only appears once an unmapped value is learned, so
    this partial shape is the normal state for most of a device's life.
    """
    entity = build_event(
        devices={_DEVICE_KEY: {"model": _MODEL, DEVICE_FIELDS: [_FIELD_KEY]}}
    )

    assert entity.event_types == ["secret_knock"]


async def test_persisted_types_for_another_field_are_not_borrowed(build_event):
    """Each field's learned types stay its own.

    A doorbell that also exposes a battery-low event would otherwise offer the
    other field's names in this entity's trigger picker, firing automations
    wired to a press on something that was never a press.
    """
    entity = build_event(
        devices={
            _DEVICE_KEY: {
                "model": _MODEL,
                DEVICE_FIELDS: [_FIELD_KEY, "battery_low"],
                DEVICE_EVENT_TYPES: {"battery_low": ["depleted"]},
            }
        }
    )

    assert entity.event_types == ["secret_knock"]


async def test_persisted_types_for_another_device_are_not_borrowed(build_event):
    """One device's learned types never leak into another's picker.

    The lookup is keyed by ``device_key``; keyed by anything else, every event
    entity on the receiver would advertise the same merged list of every type any
    device ever transmitted.
    """
    entity = build_event(
        devices={
            "Honeywell-Doorbell-9": {
                "model": _MODEL,
                DEVICE_FIELDS: [_FIELD_KEY],
                DEVICE_EVENT_TYPES: {_FIELD_KEY: ["neighbours_bell"]},
            }
        }
    )

    assert entity.event_types == ["secret_knock"]


def _platform_for(hass, entity: Rtl433Event) -> MockEntityPlatform:
    """Return an ``event`` platform bound to the entity's own receiver entry."""
    platform = MockEntityPlatform(hass, domain="event", platform_name=DOMAIN)
    platform.config_entry = entity._coordinator.entry
    return platform


def _press(**overrides: Any) -> NormalizedEvent:
    """Return a live press of the doorbell, with its classification overridable."""
    return NormalizedEvent(
        device_key=_DEVICE_KEY, model=_MODEL, fields={_FIELD_KEY: 1}, **overrides
    )


@pytest.mark.parametrize("classification", ["is_replay", "is_repaint"])
async def test_a_frame_that_is_not_a_live_press_is_not_held(
    hass, build_event, classification
):
    """Only a live press is kept for the entity it creates.

    A replay is a press from before the entity existed and a re-paint is not a
    press at all, so neither may be dispatched when the entity is added.
    """
    entity = build_event()
    entity.note_creating_frame(_press(**{classification: True}))

    with patch.object(entity, "_handle_dispatch") as dispatch:
        await _platform_for(hass, entity).async_add_entities([entity])
        await hass.async_block_till_done()

        dispatch.assert_not_called()


async def test_renaming_the_entity_does_not_dispatch_the_creating_press_again(
    hass, build_event
):
    """The press that created the entity fires once, even if the user renames it.

    Changing an entity id makes Home Assistant remove the entity and add the same
    object back, which runs ``async_added_to_hass`` a second time. A press still
    held from the first add would be dispatched again by the rename.
    """
    entity = build_event()
    press = _press()
    entity.note_creating_frame(press)

    with patch.object(
        entity, "_handle_dispatch", wraps=entity._handle_dispatch
    ) as dispatch:
        await _platform_for(hass, entity).async_add_entities([entity])
        await hass.async_block_till_done()
        dispatch.assert_called_once_with(press)

        er.async_get(hass).async_update_entity(
            entity.entity_id, new_entity_id="event.front_door"
        )
        await hass.async_block_till_done()

        assert entity.entity_id == "event.front_door"
        assert hass.states.get("event.front_door") is not None
        dispatch.assert_called_once_with(press)


async def test_removing_the_entity_cancels_the_creating_press(hass, build_event):
    """A press still waiting to fire is dropped if the entity is removed first.

    The press is deferred to the next loop iteration. If the entity is gone by
    then, firing would write state for an entity Home Assistant no longer has.
    """
    entity = build_event()
    entity.note_creating_frame(_press())

    with patch.object(entity, "_handle_dispatch") as dispatch:
        await _platform_for(hass, entity).async_add_entities([entity])
        await entity.async_remove()
        await hass.async_block_till_done()

        dispatch.assert_not_called()
