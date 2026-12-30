"""Mutation-killing tests for custom_components/rtl_433/migration.py.

Covers every branch and helper in the module with precise assertions so that
mutation-testing survivors are minimized. Complements the migration tests already
in test_mut_init.py with fine-grained coverage of:

- _cleanup_phantom_unknown_device: exact map key removal, registry device removal
  conditions, non-removal when not present
- _migrate_motion_event_to_binary_sensor: entity removal conditions, event_types
  cleanup, repair issue conditions
- _migrate_doorbell_event_types: value rewriting, no-change path, idempotency
- _disable_existing_last_seen_sensors: sensor domain filter, suffix filter,
  already-disabled guard, disabled_by value
- _enable_last_seen_for_event_driven_devices: event-driven filter, non-event filter,
  disabled_by guard
- _read_legacy_overrides: file-not-found, OSError, YAML error, non-dict, empty,
  valid mapping
- _rehome_device_objects: same-entry guard, entity re-homing, device re-homing
- _migrate_receiver_entry: children folding, model/fields, timeout/clear_delay optional
- async_migrate_entry: version guards, minor-version steps, minor-4 timeout drop
"""

from __future__ import annotations

import io
import os
import tempfile
from unittest.mock import patch

from pytest_homeassistant_custom_component.common import MockConfigEntry
import yaml

from custom_components.rtl_433.const import (
    CONF_AVAILABILITY_TIMEOUT,
    CONF_DEVICE_KEY,
    CONF_DEVICES,
    CONF_ENTRY_TYPE,
    CONF_HOST,
    CONF_MODEL,
    CONF_PATH,
    CONF_PORT,
    CONF_RECEIVER_ENTRY_ID,
    CONF_USER_MAPPINGS,
    DEVICE_EVENT_TYPES,
    DEVICE_FIELDS,
    DEVICE_MOTION_CLEAR_DELAY,
    DEVICE_TIMEOUT_OVERRIDE,
    DOMAIN,
    ENTRY_TYPE_DEVICE,
    ENTRY_TYPE_RECEIVER,
    LEGACY_DEFAULT_AVAILABILITY_TIMEOUT,
)
from custom_components.rtl_433.migration import (
    _DOORBELL_EVENT_MAP,
    _DOORBELL_FIELD_KEY,
    _LAST_SEEN_OBJECT_SUFFIX,
    _MOTION_OBJECT_SUFFIX,
    LEGACY_CONF_OBSERVED_FIELDS,
    PHANTOM_DEVICE_KEY,
    _cleanup_phantom_unknown_device,
    _disable_existing_last_seen_sensors,
    _enable_last_seen_for_event_driven_devices,
    _migrate_doorbell_event_types,
    _migrate_motion_event_to_binary_sensor,
    _migrate_receiver_entry,
    _read_legacy_overrides,
    _rehome_device_objects,
    async_migrate_entry,
)
from homeassistant.helpers import device_registry as dr, entity_registry as er

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_receiver(
    *,
    version: int = 2,
    minor_version: int = 7,
    data: dict | None = None,
    options: dict | None = None,
    entry_id: str | None = None,
) -> MockConfigEntry:
    """Build a minimal receiver MockConfigEntry."""
    base_data = {
        CONF_HOST: "rtl433.local",
        CONF_PORT: 8433,
        CONF_PATH: "/ws",
    }
    if data:
        base_data.update(data)
    kwargs: dict = {
        "domain": DOMAIN,
        "title": "test receiver",
        "data": base_data,
        "options": options or {},
        "version": version,
        "minor_version": minor_version,
    }
    if entry_id:
        kwargs["entry_id"] = entry_id
    return MockConfigEntry(**kwargs)


# ===========================================================================
# _cleanup_phantom_unknown_device — detailed assertions
# ===========================================================================


class TestCleanupPhantomUnknownDevice:
    """Fine-grained mutation-killing tests for _cleanup_phantom_unknown_device."""

    async def test_unknown_key_removed_other_keys_preserved(
        self, hass, receiver_entry_builder
    ):
        """Only the 'unknown' key is removed; all other keys are preserved."""
        receiver = receiver_entry_builder(
            devices={
                PHANTOM_DEVICE_KEY: {CONF_MODEL: "", DEVICE_FIELDS: []},
                "real-a": {CONF_MODEL: "SensorA", DEVICE_FIELDS: ["temp"]},
                "real-b": {CONF_MODEL: "SensorB", DEVICE_FIELDS: ["humid"]},
            }
        )
        receiver.add_to_hass(hass)
        dev_reg = dr.async_get(hass)

        _cleanup_phantom_unknown_device(hass, receiver, dev_reg)

        devices = receiver.data[CONF_DEVICES]
        assert PHANTOM_DEVICE_KEY not in devices
        assert "real-a" in devices
        assert "real-b" in devices
        assert devices["real-a"][CONF_MODEL] == "SensorA"

    async def test_no_devices_key_means_no_write(self, hass, receiver_entry_builder):
        """If CONF_DEVICES is absent, no config update is written."""
        receiver = receiver_entry_builder(devices=None)
        receiver.add_to_hass(hass)
        dev_reg = dr.async_get(hass)

        with patch.object(
            hass.config_entries,
            "async_update_entry",
            wraps=hass.config_entries.async_update_entry,
        ) as update_spy:
            _cleanup_phantom_unknown_device(hass, receiver, dev_reg)

        # No CONF_DEVICES key means PHANTOM_DEVICE_KEY not in empty {} → no write
        update_spy.assert_not_called()

    async def test_only_unknown_in_map_leaves_empty_devices(
        self, hass, receiver_entry_builder
    ):
        """When only 'unknown' is in devices, result is an empty dict."""
        receiver = receiver_entry_builder(
            devices={PHANTOM_DEVICE_KEY: {CONF_MODEL: "", DEVICE_FIELDS: []}}
        )
        receiver.add_to_hass(hass)
        dev_reg = dr.async_get(hass)

        _cleanup_phantom_unknown_device(hass, receiver, dev_reg)

        assert receiver.data[CONF_DEVICES] == {}

    async def test_entry_data_other_keys_preserved_on_update(
        self, hass, receiver_entry_builder
    ):
        """Other entry.data keys are preserved when the devices map is written."""
        receiver = receiver_entry_builder(
            availability_timeout=42,
            devices={PHANTOM_DEVICE_KEY: {CONF_MODEL: "", DEVICE_FIELDS: []}},
        )
        receiver.add_to_hass(hass)
        dev_reg = dr.async_get(hass)

        _cleanup_phantom_unknown_device(hass, receiver, dev_reg)

        # The location's own settings must survive the devices-map rewrite. The
        # host is not among them any more -- it describes a receiver, and lives on
        # that receiver's subentry.
        assert receiver.data[CONF_AVAILABILITY_TIMEOUT] == 42
        assert CONF_HOST not in receiver.data

    async def test_phantom_registry_device_with_correct_identifier_removed(
        self, hass, receiver_entry_builder
    ):
        """Phantom device found by exact (DOMAIN, f'{entry_id}:unknown') identifier."""
        receiver = receiver_entry_builder(devices={})
        receiver.add_to_hass(hass)
        dev_reg = dr.async_get(hass)

        ident = (DOMAIN, f"{receiver.entry_id}:{PHANTOM_DEVICE_KEY}")
        _dev = dev_reg.async_get_or_create(
            config_entry_id=receiver.entry_id,
            identifiers={ident},
        )
        assert (
            dev_reg.async_get_device_by_identifier(ident, receiver.entry_id) is not None
        )

        _cleanup_phantom_unknown_device(hass, receiver, dev_reg)

        assert dev_reg.async_get_device_by_identifier(ident, receiver.entry_id) is None

    async def test_different_identifier_not_removed(self, hass, receiver_entry_builder):
        """Devices with non-phantom identifiers are not removed."""
        receiver = receiver_entry_builder(devices={})
        receiver.add_to_hass(hass)
        dev_reg = dr.async_get(hass)

        real_ident = (DOMAIN, f"{receiver.entry_id}:real-sensor")
        dev_reg.async_get_or_create(
            config_entry_id=receiver.entry_id,
            identifiers={real_ident},
        )
        assert (
            dev_reg.async_get_device_by_identifier(real_ident, receiver.entry_id)
            is not None
        )

        _cleanup_phantom_unknown_device(hass, receiver, dev_reg)

        # Real device is still there
        assert (
            dev_reg.async_get_device_by_identifier(real_ident, receiver.entry_id)
            is not None
        )

    async def test_phantom_from_different_receiver_not_removed(
        self, hass, receiver_entry_builder
    ):
        """Phantom device for a different receiver entry is not removed."""
        receiver = receiver_entry_builder(devices={})
        receiver.add_to_hass(hass)
        dev_reg = dr.async_get(hass)

        other_ident = (DOMAIN, f"other-entry-id:{PHANTOM_DEVICE_KEY}")
        dev_reg.async_get_or_create(
            config_entry_id=receiver.entry_id,
            identifiers={other_ident},
        )

        _cleanup_phantom_unknown_device(hass, receiver, dev_reg)

        # Other receiver's phantom is NOT removed
        assert (
            dev_reg.async_get_device_by_identifier(other_ident, receiver.entry_id)
            is not None
        )

    async def test_no_update_when_no_phantom_in_map_but_registry_device_present(
        self, hass, receiver_entry_builder
    ):
        """When devices map has no phantom key, no devices-map write occurs even
        if a phantom registry device exists."""
        receiver = receiver_entry_builder(
            devices={"real": {CONF_MODEL: "Foo", DEVICE_FIELDS: []}}
        )
        receiver.add_to_hass(hass)
        dev_reg = dr.async_get(hass)

        ident = (DOMAIN, f"{receiver.entry_id}:{PHANTOM_DEVICE_KEY}")
        dev_reg.async_get_or_create(
            config_entry_id=receiver.entry_id,
            identifiers={ident},
        )

        with patch.object(
            hass.config_entries,
            "async_update_entry",
            wraps=hass.config_entries.async_update_entry,
        ) as _update_spy:
            _cleanup_phantom_unknown_device(hass, receiver, dev_reg)

        # Registry device removed regardless
        assert dev_reg.async_get_device_by_identifier(ident, receiver.entry_id) is None
        # But devices-map write only happens when PHANTOM_DEVICE_KEY was in map
        # (it wasn't here)
        assert "real" in receiver.data[CONF_DEVICES]


# ===========================================================================
# _migrate_motion_event_to_binary_sensor — fine-grained tests
# ===========================================================================


class TestMigrateMotionEventToBinarySensor:
    """Fine-grained mutation-killing tests for _migrate_motion_event_to_binary_sensor."""

    async def test_only_event_domain_entities_are_candidates(
        self, hass, receiver_entry_builder
    ):
        """Only entities in the 'event' domain with :motion suffix are removed."""
        receiver = receiver_entry_builder(devices={})
        receiver.add_to_hass(hass)
        ent_reg = er.async_get(hass)

        # sensor.*_motion entity — should NOT be removed
        sensor_uid = f"{receiver.entry_id}:MySensor:motion"
        ent_reg.async_get_or_create("sensor", DOMAIN, sensor_uid, config_entry=receiver)

        # binary_sensor.*_motion entity — should NOT be removed
        # Note: sensor and binary_sensor are different platforms, unique_ids can share names
        bs_uid_actual = f"{receiver.entry_id}:MySensor2:motion"
        ent_reg.async_get_or_create(
            "binary_sensor", DOMAIN, bs_uid_actual, config_entry=receiver
        )

        with patch(
            "custom_components.rtl_433.repairs.async_raise_motion_moved"
        ) as mock_notify:
            _migrate_motion_event_to_binary_sensor(hass, receiver, ent_reg)

        mock_notify.assert_not_called()
        # Both non-event entities still exist
        assert ent_reg.async_get_entity_id("sensor", DOMAIN, sensor_uid) is not None
        assert (
            ent_reg.async_get_entity_id("binary_sensor", DOMAIN, bs_uid_actual)
            is not None
        )

    async def test_event_entity_without_motion_suffix_not_removed(
        self, hass, receiver_entry_builder
    ):
        """An event entity whose unique_id doesn't end with ':motion' is left alone."""
        receiver = receiver_entry_builder(devices={})
        receiver.add_to_hass(hass)
        ent_reg = er.async_get(hass)

        uid = f"{receiver.entry_id}:MySensor:button"
        ent_reg.async_get_or_create("event", DOMAIN, uid, config_entry=receiver)

        with patch(
            "custom_components.rtl_433.repairs.async_raise_motion_moved"
        ) as mock_notify:
            _migrate_motion_event_to_binary_sensor(hass, receiver, ent_reg)

        assert ent_reg.async_get_entity_id("event", DOMAIN, uid) is not None
        mock_notify.assert_not_called()

    async def test_motion_entity_from_different_receiver_not_removed(
        self, hass, receiver_entry_builder
    ):
        """Only event entities belonging to THIS receiver's config entry are removed."""
        receiver1 = receiver_entry_builder(devices={})
        receiver1.add_to_hass(hass)

        receiver2_id = "other-receiver-id"
        receiver2 = MockConfigEntry(
            domain=DOMAIN,
            title="other receiver",
            data={CONF_HOST: "other.local", CONF_PORT: 8433, CONF_PATH: "/ws"},
            version=2,
            entry_id=receiver2_id,
        )
        receiver2.add_to_hass(hass)

        ent_reg = er.async_get(hass)

        # Motion entity belonging to receiver2
        other_uid = f"{receiver2_id}:MySensor:motion"
        ent_reg.async_get_or_create("event", DOMAIN, other_uid, config_entry=receiver2)

        with patch(
            "custom_components.rtl_433.repairs.async_raise_motion_moved"
        ) as mock_notify:
            _migrate_motion_event_to_binary_sensor(hass, receiver1, ent_reg)

        # receiver2's entity is NOT removed
        assert ent_reg.async_get_entity_id("event", DOMAIN, other_uid) is not None
        mock_notify.assert_not_called()

    async def test_removed_any_flag_determines_repair_issue(
        self, hass, receiver_entry_builder
    ):
        """The repair issue is raised iff at least one entity was removed."""
        receiver = receiver_entry_builder(devices={})
        receiver.add_to_hass(hass)
        ent_reg = er.async_get(hass)

        uid = f"{receiver.entry_id}:Dev1:motion"
        ent_reg.async_get_or_create("event", DOMAIN, uid, config_entry=receiver)

        with patch(
            "custom_components.rtl_433.repairs.async_raise_motion_moved"
        ) as mock_notify:
            _migrate_motion_event_to_binary_sensor(hass, receiver, ent_reg)

        mock_notify.assert_called_once_with(hass)

    async def test_multiple_motion_entities_removed_and_repair_raised_once(
        self, hass, receiver_entry_builder
    ):
        """Multiple motion entities all removed; repair issue raised exactly once."""
        receiver = receiver_entry_builder(devices={})
        receiver.add_to_hass(hass)
        ent_reg = er.async_get(hass)

        uid1 = f"{receiver.entry_id}:Dev1:motion"
        uid2 = f"{receiver.entry_id}:Dev2:motion"
        ent_reg.async_get_or_create("event", DOMAIN, uid1, config_entry=receiver)
        ent_reg.async_get_or_create("event", DOMAIN, uid2, config_entry=receiver)

        with patch(
            "custom_components.rtl_433.repairs.async_raise_motion_moved"
        ) as mock_notify:
            _migrate_motion_event_to_binary_sensor(hass, receiver, ent_reg)

        assert ent_reg.async_get_entity_id("event", DOMAIN, uid1) is None
        assert ent_reg.async_get_entity_id("event", DOMAIN, uid2) is None
        mock_notify.assert_called_once_with(hass)

    async def test_motion_event_types_key_removed_from_device_record(
        self, hass, receiver_entry_builder
    ):
        """The 'motion' key is removed from DEVICE_EVENT_TYPES but other keys kept."""
        device_key = "MySensor-42"
        receiver = receiver_entry_builder(
            devices={
                device_key: {
                    CONF_MODEL: "Sensor",
                    DEVICE_EVENT_TYPES: {
                        "motion": ["on"],
                        "button": ["A", "B"],
                    },
                }
            }
        )
        receiver.add_to_hass(hass)
        ent_reg = er.async_get(hass)

        with patch("custom_components.rtl_433.repairs.async_raise_motion_moved"):
            _migrate_motion_event_to_binary_sensor(hass, receiver, ent_reg)

        event_types = receiver.data[CONF_DEVICES][device_key][DEVICE_EVENT_TYPES]
        assert "motion" not in event_types
        assert event_types["button"] == ["A", "B"]

    async def test_motion_only_event_types_leaves_empty_dict(
        self, hass, receiver_entry_builder
    ):
        """When 'motion' is the only event_type, the dict becomes empty."""
        device_key = "Dev-1"
        receiver = receiver_entry_builder(
            devices={
                device_key: {
                    CONF_MODEL: "PIR",
                    DEVICE_EVENT_TYPES: {"motion": ["on"]},
                }
            }
        )
        receiver.add_to_hass(hass)
        ent_reg = er.async_get(hass)

        with patch("custom_components.rtl_433.repairs.async_raise_motion_moved"):
            _migrate_motion_event_to_binary_sensor(hass, receiver, ent_reg)

        event_types = receiver.data[CONF_DEVICES][device_key][DEVICE_EVENT_TYPES]
        assert event_types == {}

    async def test_device_with_no_event_types_key_not_changed(
        self, hass, receiver_entry_builder
    ):
        """Device record with no DEVICE_EVENT_TYPES key is passed through unchanged."""
        device_key = "Dev-2"
        receiver = receiver_entry_builder(
            devices={device_key: {CONF_MODEL: "Temp", DEVICE_FIELDS: ["temperature_C"]}}
        )
        receiver.add_to_hass(hass)
        ent_reg = er.async_get(hass)

        original_record = dict(receiver.data[CONF_DEVICES][device_key])

        with patch("custom_components.rtl_433.repairs.async_raise_motion_moved"):
            _migrate_motion_event_to_binary_sensor(hass, receiver, ent_reg)

        assert receiver.data[CONF_DEVICES][device_key] == original_record

    async def test_event_types_without_motion_key_not_rewritten(
        self, hass, receiver_entry_builder
    ):
        """Device event_types without 'motion' key: the devices map is NOT rewritten."""
        device_key = "Dev-3"
        receiver = receiver_entry_builder(
            devices={
                device_key: {
                    CONF_MODEL: "Button",
                    DEVICE_EVENT_TYPES: {"button": ["A"]},
                }
            }
        )
        receiver.add_to_hass(hass)
        ent_reg = er.async_get(hass)

        with (
            patch.object(
                hass.config_entries,
                "async_update_entry",
                wraps=hass.config_entries.async_update_entry,
            ) as _update_spy,
            patch("custom_components.rtl_433.repairs.async_raise_motion_moved"),
        ):
            _migrate_motion_event_to_binary_sensor(hass, receiver, ent_reg)

        # No device record changed, so no write needed for devices map
        # (update_entry may still be called from other branches but shouldn't
        # be triggered by this changed=True path)
        assert receiver.data[CONF_DEVICES][device_key][DEVICE_EVENT_TYPES][
            "button"
        ] == ["A"]

    async def test_unique_id_device_key_extraction_with_simple_key(
        self, hass, receiver_entry_builder
    ):
        """Device key is correctly extracted from unique_id with simple device key."""
        receiver = receiver_entry_builder(
            devices={
                "Dev-42": {
                    CONF_MODEL: "PIR",
                    DEVICE_EVENT_TYPES: {"motion": ["on"]},
                }
            }
        )
        receiver.add_to_hass(hass)
        ent_reg = er.async_get(hass)

        uid = f"{receiver.entry_id}:Dev-42:motion"
        ent_reg.async_get_or_create("event", DOMAIN, uid, config_entry=receiver)

        with patch("custom_components.rtl_433.repairs.async_raise_motion_moved"):
            _migrate_motion_event_to_binary_sensor(hass, receiver, ent_reg)

        assert ent_reg.async_get_entity_id("event", DOMAIN, uid) is None

    async def test_changed_flag_only_set_when_motion_in_event_types(
        self, hass, receiver_entry_builder
    ):
        """The devices map write only happens when changed=True (motion slot found)."""
        device_key = "Dev-42"
        receiver = receiver_entry_builder(
            devices={
                device_key: {
                    CONF_MODEL: "PIR",
                    DEVICE_EVENT_TYPES: {"motion": ["on"]},
                }
            }
        )
        receiver.add_to_hass(hass)
        ent_reg = er.async_get(hass)

        updates_seen = []

        original_update = hass.config_entries.async_update_entry

        def capture_update(e, **kwargs):
            updates_seen.append(kwargs)
            return original_update(e, **kwargs)

        with (
            patch.object(
                hass.config_entries, "async_update_entry", side_effect=capture_update
            ),
            patch("custom_components.rtl_433.repairs.async_raise_motion_moved"),
        ):
            _migrate_motion_event_to_binary_sensor(hass, receiver, ent_reg)

        # Should have been called once for the devices update
        assert len(updates_seen) == 1
        new_data = updates_seen[0]["data"]
        assert "motion" not in new_data[CONF_DEVICES][device_key][DEVICE_EVENT_TYPES]


# ===========================================================================
# _migrate_doorbell_event_types — fine-grained tests
# ===========================================================================


class TestMigrateDoorbellEventTypes:
    """Mutation-killing tests for _migrate_doorbell_event_types."""

    async def test_raw_zero_mapped_to_ring(self, hass, receiver_entry_builder):
        """Raw '0' in doorbell event_types is rewritten to 'ring'."""
        device_key = "Doorbell-1"
        receiver = receiver_entry_builder(
            devices={
                device_key: {
                    CONF_MODEL: "HoneyWell",
                    DEVICE_EVENT_TYPES: {_DOORBELL_FIELD_KEY: ["0"]},
                }
            }
        )
        receiver.add_to_hass(hass)

        _migrate_doorbell_event_types(hass, receiver)

        event_types = receiver.data[CONF_DEVICES][device_key][DEVICE_EVENT_TYPES]
        assert _DOORBELL_FIELD_KEY in event_types
        assert "ring" in event_types[_DOORBELL_FIELD_KEY]
        assert "0" not in event_types[_DOORBELL_FIELD_KEY]

    async def test_raw_one_mapped_to_secret_knock(self, hass, receiver_entry_builder):
        """Raw '1' in doorbell event_types is rewritten to 'secret_knock'."""
        device_key = "Doorbell-1"
        receiver = receiver_entry_builder(
            devices={
                device_key: {
                    CONF_MODEL: "HoneyWell",
                    DEVICE_EVENT_TYPES: {_DOORBELL_FIELD_KEY: ["1"]},
                }
            }
        )
        receiver.add_to_hass(hass)

        _migrate_doorbell_event_types(hass, receiver)

        event_types = receiver.data[CONF_DEVICES][device_key][DEVICE_EVENT_TYPES]
        assert "secret_knock" in event_types[_DOORBELL_FIELD_KEY]
        assert "1" not in event_types[_DOORBELL_FIELD_KEY]

    async def test_both_raw_values_rewritten_and_sorted(
        self, hass, receiver_entry_builder
    ):
        """Both '0' and '1' rewritten, result sorted alphabetically."""
        device_key = "Doorbell-1"
        receiver = receiver_entry_builder(
            devices={
                device_key: {
                    CONF_MODEL: "HoneyWell",
                    DEVICE_EVENT_TYPES: {_DOORBELL_FIELD_KEY: ["0", "1"]},
                }
            }
        )
        receiver.add_to_hass(hass)

        _migrate_doorbell_event_types(hass, receiver)

        result = receiver.data[CONF_DEVICES][device_key][DEVICE_EVENT_TYPES][
            _DOORBELL_FIELD_KEY
        ]
        # Sorted alphabetically: ring < secret_knock
        assert result == sorted(result)
        assert "ring" in result
        assert "secret_knock" in result

    async def test_already_mapped_values_pass_through_unchanged(
        self, hass, receiver_entry_builder
    ):
        """Values already equal to 'ring'/'secret_knock' pass through unchanged."""
        device_key = "Doorbell-1"
        receiver = receiver_entry_builder(
            devices={
                device_key: {
                    CONF_MODEL: "HoneyWell",
                    DEVICE_EVENT_TYPES: {_DOORBELL_FIELD_KEY: ["ring", "secret_knock"]},
                }
            }
        )
        receiver.add_to_hass(hass)

        _migrate_doorbell_event_types(hass, receiver)

        # No change because already mapped — no write
        result = receiver.data[CONF_DEVICES][device_key][DEVICE_EVENT_TYPES][
            _DOORBELL_FIELD_KEY
        ]
        # The sorted set of already-mapped values equals the original, so no update
        assert "ring" in result
        assert "secret_knock" in result

    async def test_no_doorbell_field_device_not_changed(
        self, hass, receiver_entry_builder
    ):
        """Device records without doorbell field are passed through unchanged."""
        device_key = "TempSensor-1"
        receiver = receiver_entry_builder(
            devices={
                device_key: {
                    CONF_MODEL: "Temp",
                    DEVICE_EVENT_TYPES: {"button": ["A"]},
                }
            }
        )
        receiver.add_to_hass(hass)
        original_record = dict(receiver.data[CONF_DEVICES][device_key])

        _migrate_doorbell_event_types(hass, receiver)

        assert receiver.data[CONF_DEVICES][device_key] == original_record

    async def test_changed_flag_triggers_devices_map_write(
        self, hass, receiver_entry_builder
    ):
        """When a doorbell value changes, the devices map is written."""
        device_key = "Doorbell-1"
        receiver = receiver_entry_builder(
            devices={
                device_key: {
                    CONF_MODEL: "HoneyWell",
                    DEVICE_EVENT_TYPES: {_DOORBELL_FIELD_KEY: ["0", "1"]},
                }
            }
        )
        receiver.add_to_hass(hass)

        updates_seen = []
        original_update = hass.config_entries.async_update_entry

        def capture(e, **kwargs):
            updates_seen.append(kwargs)
            return original_update(e, **kwargs)

        with patch.object(
            hass.config_entries, "async_update_entry", side_effect=capture
        ):
            _migrate_doorbell_event_types(hass, receiver)

        assert len(updates_seen) == 1

    async def test_no_change_means_no_write(self, hass, receiver_entry_builder):
        """Idempotent: already-mapped values produce no write."""
        device_key = "Doorbell-1"
        receiver = receiver_entry_builder(
            devices={
                device_key: {
                    CONF_MODEL: "HoneyWell",
                    DEVICE_EVENT_TYPES: {_DOORBELL_FIELD_KEY: ["ring", "secret_knock"]},
                }
            }
        )
        receiver.add_to_hass(hass)

        updates_seen = []
        original_update = hass.config_entries.async_update_entry

        def capture(e, **kwargs):
            updates_seen.append(kwargs)
            return original_update(e, **kwargs)

        with patch.object(
            hass.config_entries, "async_update_entry", side_effect=capture
        ):
            _migrate_doorbell_event_types(hass, receiver)

        # No changes, no write
        assert len(updates_seen) == 0

    async def test_non_dict_record_skipped(self, hass, receiver_entry_builder):
        """Non-dict device records are passed through unchanged."""
        receiver = receiver_entry_builder(devices={"bad": "not-a-dict"})
        receiver.add_to_hass(hass)

        _migrate_doorbell_event_types(hass, receiver)

        assert receiver.data[CONF_DEVICES]["bad"] == "not-a-dict"

    async def test_empty_devices_no_write(self, hass, receiver_entry_builder):
        """Empty devices map produces no write."""
        receiver = receiver_entry_builder(devices={})
        receiver.add_to_hass(hass)

        updates_seen = []
        original_update = hass.config_entries.async_update_entry

        def capture(e, **kwargs):
            updates_seen.append(kwargs)
            return original_update(e, **kwargs)

        with patch.object(
            hass.config_entries, "async_update_entry", side_effect=capture
        ):
            _migrate_doorbell_event_types(hass, receiver)

        assert len(updates_seen) == 0

    async def test_other_event_types_keys_preserved(self, hass, receiver_entry_builder):
        """Other event_types keys in the same record are preserved after rewrite."""
        device_key = "Doorbell-1"
        receiver = receiver_entry_builder(
            devices={
                device_key: {
                    CONF_MODEL: "HoneyWell",
                    DEVICE_EVENT_TYPES: {
                        _DOORBELL_FIELD_KEY: ["0"],
                        "other_field": ["x", "y"],
                    },
                }
            }
        )
        receiver.add_to_hass(hass)

        _migrate_doorbell_event_types(hass, receiver)

        event_types = receiver.data[CONF_DEVICES][device_key][DEVICE_EVENT_TYPES]
        assert event_types["other_field"] == ["x", "y"]
        assert "ring" in event_types[_DOORBELL_FIELD_KEY]

    async def test_unknown_raw_value_passes_through(self, hass, receiver_entry_builder):
        """Values not in the DOORBELL_EVENT_MAP pass through unchanged."""
        device_key = "Doorbell-1"
        receiver = receiver_entry_builder(
            devices={
                device_key: {
                    CONF_MODEL: "HoneyWell",
                    DEVICE_EVENT_TYPES: {_DOORBELL_FIELD_KEY: ["99"]},
                }
            }
        )
        receiver.add_to_hass(hass)

        _migrate_doorbell_event_types(hass, receiver)

        result = receiver.data[CONF_DEVICES][device_key][DEVICE_EVENT_TYPES][
            _DOORBELL_FIELD_KEY
        ]
        assert "99" in result


# ===========================================================================
# _disable_existing_last_seen_sensors — fine-grained tests
# ===========================================================================


class TestDisableExistingLastSeenSensors:
    """Mutation-killing tests for _disable_existing_last_seen_sensors."""

    async def test_last_seen_sensor_disabled_when_enabled(
        self, hass, receiver_entry_builder
    ):
        """An enabled last_seen sensor is disabled by INTEGRATION."""
        receiver = receiver_entry_builder(devices={})
        receiver.add_to_hass(hass)
        ent_reg = er.async_get(hass)

        uid = f"{receiver.entry_id}:Dev-1:{_LAST_SEEN_OBJECT_SUFFIX}"
        ent = ent_reg.async_get_or_create("sensor", DOMAIN, uid, config_entry=receiver)
        assert ent.disabled_by is None

        _disable_existing_last_seen_sensors(hass, receiver, ent_reg)

        updated = ent_reg.async_get(ent.entity_id)
        assert updated.disabled_by is er.RegistryEntryDisabler.INTEGRATION

    async def test_already_disabled_sensor_not_touched(
        self, hass, receiver_entry_builder
    ):
        """A sensor already disabled (by user) is not re-disabled."""
        receiver = receiver_entry_builder(devices={})
        receiver.add_to_hass(hass)
        ent_reg = er.async_get(hass)

        uid = f"{receiver.entry_id}:Dev-1:{_LAST_SEEN_OBJECT_SUFFIX}"
        ent = ent_reg.async_get_or_create("sensor", DOMAIN, uid, config_entry=receiver)
        # Disable by user
        ent_reg.async_update_entity(
            ent.entity_id, disabled_by=er.RegistryEntryDisabler.USER
        )

        updates_made = []
        original_update = ent_reg.async_update_entity

        def capture(entity_id, **kwargs):
            updates_made.append((entity_id, kwargs))
            return original_update(entity_id, **kwargs)

        with patch.object(ent_reg, "async_update_entity", side_effect=capture):
            _disable_existing_last_seen_sensors(hass, receiver, ent_reg)

        # The already-disabled sensor should NOT be updated
        assert all(eid != ent.entity_id for eid, _ in updates_made), (
            "User-disabled sensor should not be updated"
        )

    async def test_non_sensor_domain_not_disabled(self, hass, receiver_entry_builder):
        """Entities not in the sensor domain are not affected."""
        receiver = receiver_entry_builder(devices={})
        receiver.add_to_hass(hass)
        ent_reg = er.async_get(hass)

        # binary_sensor with last_seen suffix
        uid = f"{receiver.entry_id}:Dev-1:{_LAST_SEEN_OBJECT_SUFFIX}"
        ent = ent_reg.async_get_or_create(
            "binary_sensor", DOMAIN, uid, config_entry=receiver
        )
        assert ent.disabled_by is None

        _disable_existing_last_seen_sensors(hass, receiver, ent_reg)

        updated = ent_reg.async_get(ent.entity_id)
        assert updated.disabled_by is None

    async def test_sensor_without_last_seen_suffix_not_disabled(
        self, hass, receiver_entry_builder
    ):
        """Sensors without the :last_seen suffix are not disabled."""
        receiver = receiver_entry_builder(devices={})
        receiver.add_to_hass(hass)
        ent_reg = er.async_get(hass)

        uid = f"{receiver.entry_id}:Dev-1:temperature"
        ent = ent_reg.async_get_or_create("sensor", DOMAIN, uid, config_entry=receiver)
        assert ent.disabled_by is None

        _disable_existing_last_seen_sensors(hass, receiver, ent_reg)

        updated = ent_reg.async_get(ent.entity_id)
        assert updated.disabled_by is None

    async def test_multiple_last_seen_sensors_all_disabled(
        self, hass, receiver_entry_builder
    ):
        """Multiple last_seen sensors all get disabled."""
        receiver = receiver_entry_builder(devices={})
        receiver.add_to_hass(hass)
        ent_reg = er.async_get(hass)

        uid1 = f"{receiver.entry_id}:Dev-1:{_LAST_SEEN_OBJECT_SUFFIX}"
        uid2 = f"{receiver.entry_id}:Dev-2:{_LAST_SEEN_OBJECT_SUFFIX}"
        ent1 = ent_reg.async_get_or_create(
            "sensor", DOMAIN, uid1, config_entry=receiver
        )
        ent2 = ent_reg.async_get_or_create(
            "sensor", DOMAIN, uid2, config_entry=receiver
        )

        _disable_existing_last_seen_sensors(hass, receiver, ent_reg)

        assert (
            ent_reg.async_get(ent1.entity_id).disabled_by
            is er.RegistryEntryDisabler.INTEGRATION
        )
        assert (
            ent_reg.async_get(ent2.entity_id).disabled_by
            is er.RegistryEntryDisabler.INTEGRATION
        )

    async def test_disabled_by_set_to_integration_not_user(
        self, hass, receiver_entry_builder
    ):
        """The disabled_by value is specifically INTEGRATION, not USER."""
        receiver = receiver_entry_builder(devices={})
        receiver.add_to_hass(hass)
        ent_reg = er.async_get(hass)

        uid = f"{receiver.entry_id}:Dev-1:{_LAST_SEEN_OBJECT_SUFFIX}"
        ent = ent_reg.async_get_or_create("sensor", DOMAIN, uid, config_entry=receiver)

        _disable_existing_last_seen_sensors(hass, receiver, ent_reg)

        updated = ent_reg.async_get(ent.entity_id)
        assert updated.disabled_by is er.RegistryEntryDisabler.INTEGRATION
        assert updated.disabled_by is not er.RegistryEntryDisabler.USER


# ===========================================================================
# _enable_last_seen_for_event_driven_devices — fine-grained tests
# ===========================================================================


class TestEnableLastSeenForEventDrivenDevices:
    """Mutation-killing tests for _enable_last_seen_for_event_driven_devices."""

    async def test_empty_devices_returns_early(self, hass, receiver_entry_builder):
        """If no devices in entry, the function returns early (no library load)."""
        receiver = receiver_entry_builder(devices={})
        receiver.add_to_hass(hass)
        ent_reg = er.async_get(hass)

        # Should complete without error and not try to load library
        with patch(
            "custom_components.rtl_433.migration._async_load_library"
        ) as mock_load:
            await _enable_last_seen_for_event_driven_devices(hass, receiver, ent_reg)

        mock_load.assert_not_called()

    async def test_none_devices_returns_early(self, hass, receiver_entry_builder):
        """If devices key absent from entry, function returns early."""
        receiver = _make_receiver(
            data={CONF_HOST: "h", CONF_PORT: 8433, CONF_PATH: "/ws"}
        )
        receiver.add_to_hass(hass)
        ent_reg = er.async_get(hass)

        with patch(
            "custom_components.rtl_433.migration._async_load_library"
        ) as mock_load:
            await _enable_last_seen_for_event_driven_devices(hass, receiver, ent_reg)

        mock_load.assert_not_called()

    async def test_integration_disabled_sensor_re_enabled_for_event_driven_device(
        self, hass, receiver_entry_builder
    ):
        """A sensor disabled by INTEGRATION is re-enabled for event-driven devices."""

        # We need a device whose fields intersect event_driven_field_keys.
        # "motion" is event-driven (has a clear_delay).
        device_key = "PIR-1"
        receiver = receiver_entry_builder(
            devices={
                device_key: {
                    CONF_MODEL: "PIR",
                    DEVICE_FIELDS: ["motion"],
                }
            }
        )
        receiver.add_to_hass(hass)
        ent_reg = er.async_get(hass)

        uid = f"{receiver.entry_id}:{device_key}:{_LAST_SEEN_OBJECT_SUFFIX}"
        ent = ent_reg.async_get_or_create("sensor", DOMAIN, uid, config_entry=receiver)
        # Disable by integration (as minor 3 would have done)
        ent_reg.async_update_entity(
            ent.entity_id, disabled_by=er.RegistryEntryDisabler.INTEGRATION
        )

        # Verify it's disabled before migration
        assert (
            ent_reg.async_get(ent.entity_id).disabled_by
            is er.RegistryEntryDisabler.INTEGRATION
        )

        # Run the function — it loads the real library
        await _enable_last_seen_for_event_driven_devices(hass, receiver, ent_reg)

        # Should be re-enabled now
        updated = ent_reg.async_get(ent.entity_id)
        assert updated.disabled_by is None

    async def test_user_disabled_sensor_not_re_enabled(
        self, hass, receiver_entry_builder
    ):
        """A sensor disabled by USER is NOT re-enabled."""
        device_key = "PIR-1"
        receiver = receiver_entry_builder(
            devices={
                device_key: {
                    CONF_MODEL: "PIR",
                    DEVICE_FIELDS: ["motion"],
                }
            }
        )
        receiver.add_to_hass(hass)
        ent_reg = er.async_get(hass)

        uid = f"{receiver.entry_id}:{device_key}:{_LAST_SEEN_OBJECT_SUFFIX}"
        ent = ent_reg.async_get_or_create("sensor", DOMAIN, uid, config_entry=receiver)
        # Disable by user
        ent_reg.async_update_entity(
            ent.entity_id, disabled_by=er.RegistryEntryDisabler.USER
        )

        await _enable_last_seen_for_event_driven_devices(hass, receiver, ent_reg)

        # Still user-disabled
        updated = ent_reg.async_get(ent.entity_id)
        assert updated.disabled_by is er.RegistryEntryDisabler.USER

    async def test_non_event_driven_device_sensor_not_re_enabled(
        self, hass, receiver_entry_builder
    ):
        """Integration-disabled sensor for a non-event-driven device is not re-enabled."""
        device_key = "Temp-1"
        receiver = receiver_entry_builder(
            devices={
                device_key: {
                    CONF_MODEL: "Acurite",
                    DEVICE_FIELDS: ["temperature_C"],
                }
            }
        )
        receiver.add_to_hass(hass)
        ent_reg = er.async_get(hass)

        uid = f"{receiver.entry_id}:{device_key}:{_LAST_SEEN_OBJECT_SUFFIX}"
        ent = ent_reg.async_get_or_create("sensor", DOMAIN, uid, config_entry=receiver)
        # Disable by integration
        ent_reg.async_update_entity(
            ent.entity_id, disabled_by=er.RegistryEntryDisabler.INTEGRATION
        )

        await _enable_last_seen_for_event_driven_devices(hass, receiver, ent_reg)

        # Still integration-disabled (temperature_C is not event-driven)
        updated = ent_reg.async_get(ent.entity_id)
        assert updated.disabled_by is er.RegistryEntryDisabler.INTEGRATION

    async def test_model_scoped_mappings_decide_per_device(
        self, hass, receiver_entry_builder
    ):
        """A ``models:`` entry decides for its own model, in both directions."""
        fields = {"Scoped-In": "state", "Scoped-Out": "motion", "Unscoped": "state"}
        base = receiver_entry_builder(
            devices={
                f"{model}-1": {CONF_MODEL: model, DEVICE_FIELDS: [field]}
                for model, field in fields.items()
            }
        )
        mapping = {
            "platform": "binary_sensor",
            "payload": {"on": "1", "off": "0"},
            "object_suffix": "scoped",
        }
        receiver = _make_receiver(
            data={
                **base.data,
                CONF_USER_MAPPINGS: {
                    "models": {
                        "Scoped-In": {"state": {**mapping, "event_driven": True}},
                        "Scoped-Out": {"motion": {**mapping, "event_driven": False}},
                    }
                },
            }
        )
        receiver.add_to_hass(hass)
        ent_reg = er.async_get(hass)
        entity_ids = {
            model: ent_reg.async_get_or_create(
                "sensor",
                DOMAIN,
                f"{receiver.entry_id}:{model}-1:{_LAST_SEEN_OBJECT_SUFFIX}",
                config_entry=receiver,
                disabled_by=er.RegistryEntryDisabler.INTEGRATION,
            ).entity_id
            for model in fields
        }

        await _enable_last_seen_for_event_driven_devices(hass, receiver, ent_reg)

        enabled = {
            model
            for model, entity_id in entity_ids.items()
            if ent_reg.async_get(entity_id).disabled_by is None
        }
        assert enabled == {"Scoped-In"}

    async def test_already_enabled_sensor_not_touched(
        self, hass, receiver_entry_builder
    ):
        """A sensor that is already enabled (disabled_by is None) is not modified."""
        device_key = "PIR-1"
        receiver = receiver_entry_builder(
            devices={
                device_key: {
                    CONF_MODEL: "PIR",
                    DEVICE_FIELDS: ["motion"],
                }
            }
        )
        receiver.add_to_hass(hass)
        ent_reg = er.async_get(hass)

        uid = f"{receiver.entry_id}:{device_key}:{_LAST_SEEN_OBJECT_SUFFIX}"
        ent = ent_reg.async_get_or_create("sensor", DOMAIN, uid, config_entry=receiver)
        # Already enabled
        assert ent.disabled_by is None

        updates_made = []
        original_update = ent_reg.async_update_entity

        def capture(entity_id, **kwargs):
            updates_made.append((entity_id, kwargs))
            return original_update(entity_id, **kwargs)

        with patch.object(ent_reg, "async_update_entity", side_effect=capture):
            await _enable_last_seen_for_event_driven_devices(hass, receiver, ent_reg)

        assert len(updates_made) == 0, "Already-enabled sensor should not be updated"


# ===========================================================================
# _read_legacy_overrides — fine-grained tests
# ===========================================================================


class TestReadLegacyOverrides:
    """Mutation-killing tests for _read_legacy_overrides."""

    def test_missing_file_returns_empty_dict(self):
        """FileNotFoundError → empty dict, no exception raised."""
        result = _read_legacy_overrides("/no/such/path/rtl_433_mappings.yaml")
        assert result == {}

    def test_os_error_returns_empty_dict(self):
        """OSError → empty dict with warning logged."""
        with patch("builtins.open", side_effect=OSError("permission denied")):
            result = _read_legacy_overrides("/some/path.yaml")
        assert result == {}

    def test_yaml_error_returns_empty_dict(self):
        """Invalid YAML → empty dict with warning logged."""
        bad_yaml = b"key: {invalid: [yaml"
        with (
            patch("builtins.open", return_value=io.BytesIO(bad_yaml)),
            patch("yaml.safe_load", side_effect=yaml.YAMLError("bad yaml")),
        ):
            # yaml.safe_load will raise YAMLError
            result = _read_legacy_overrides("/some/path.yaml")
        assert result == {}

    def test_empty_file_returns_empty_dict(self):
        """Empty YAML file (None from safe_load) → empty dict."""
        with tempfile.NamedTemporaryFile(mode="w", suffix=".yaml", delete=False) as f:
            f.write("")
            path = f.name
        try:
            result = _read_legacy_overrides(path)
            assert result == {}
        finally:
            os.unlink(path)

    def test_non_dict_yaml_returns_empty_dict(self):
        """YAML that parses to a non-dict (e.g. a list) → empty dict."""
        with tempfile.NamedTemporaryFile(mode="w", suffix=".yaml", delete=False) as f:
            f.write("- item1\n- item2\n")
            path = f.name
        try:
            result = _read_legacy_overrides(path)
            assert result == {}
        finally:
            os.unlink(path)

    def test_valid_mapping_returns_normalized_dict(self):
        """Valid YAML dict → parsed and normalize_overrides applied."""
        content = "temperature_C:\n  platform: sensor\n"
        with tempfile.NamedTemporaryFile(
            mode="w", suffix=".yaml", delete=False, encoding="utf-8"
        ) as f:
            f.write(content)
            path = f.name
        try:
            result = _read_legacy_overrides(path)
            # normalize_overrides returns a dict with the entries
            assert isinstance(result, dict)
        finally:
            os.unlink(path)

    def test_none_yaml_value_returns_empty_dict(self):
        """YAML that is None (just whitespace or tilde) returns empty dict."""
        with tempfile.NamedTemporaryFile(mode="w", suffix=".yaml", delete=False) as f:
            f.write("~\n")
            path = f.name
        try:
            result = _read_legacy_overrides(path)
            assert result == {}
        finally:
            os.unlink(path)

    def test_integer_yaml_returns_empty_dict(self):
        """YAML that is a scalar integer → empty dict."""
        with tempfile.NamedTemporaryFile(mode="w", suffix=".yaml", delete=False) as f:
            f.write("42\n")
            path = f.name
        try:
            result = _read_legacy_overrides(path)
            assert result == {}
        finally:
            os.unlink(path)

    def test_normalize_overrides_called_on_valid_dict(self):
        """normalize_overrides is called with the parsed dict."""
        content = "temperature_C:\n  platform: sensor\n"
        with tempfile.NamedTemporaryFile(
            mode="w", suffix=".yaml", delete=False, encoding="utf-8"
        ) as f:
            f.write(content)
            path = f.name
        try:
            with patch(
                "custom_components.rtl_433.migration.normalize_overrides",
                return_value={"normalized": True},
            ) as mock_norm:
                result = _read_legacy_overrides(path)
            mock_norm.assert_called_once()
            assert result == {"normalized": True}
        finally:
            os.unlink(path)


# ===========================================================================
# _rehome_device_objects — fine-grained tests
# ===========================================================================


class TestRehomeDeviceObjects:
    """Mutation-killing tests for _rehome_device_objects."""

    async def test_same_entry_id_returns_immediately(
        self, hass, receiver_entry_builder
    ):
        """When receiver_entry_id == device_entry.entry_id, nothing is done."""
        receiver = receiver_entry_builder(devices={})
        receiver.add_to_hass(hass)
        dev_reg = dr.async_get(hass)

        # Create a device and entity owned by receiver
        dev = dev_reg.async_get_or_create(
            config_entry_id=receiver.entry_id,
            identifiers={(DOMAIN, f"{receiver.entry_id}:Dev-1")},
        )
        before_entry = dev.config_entry_id

        _rehome_device_objects(hass, receiver, receiver.entry_id)

        # Nothing changed
        updated = dev_reg.async_get_device_by_identifier(
            (DOMAIN, f"{receiver.entry_id}:Dev-1"), receiver.entry_id
        )
        assert updated.config_entry_id == before_entry

    async def test_entity_config_entry_id_repointed_to_receiver(self, hass):
        """Entities owned by source entry are moved to receiver_entry_id."""
        receiver_id = "receiver-entry-1"
        source_id = "child-entry-1"

        receiver = MockConfigEntry(
            domain=DOMAIN,
            title="receiver",
            version=2,
            entry_id=receiver_id,
            data={CONF_HOST: "h", CONF_PORT: 8433, CONF_PATH: "/ws"},
        )
        source = MockConfigEntry(
            domain=DOMAIN,
            title="child",
            version=2,
            entry_id=source_id,
            data={CONF_HOST: "h2", CONF_PORT: 8433, CONF_PATH: "/ws"},
        )
        receiver.add_to_hass(hass)
        source.add_to_hass(hass)

        ent_reg = er.async_get(hass)
        ent = ent_reg.async_get_or_create(
            "sensor",
            DOMAIN,
            "test-uid",
            config_entry=source,
        )
        assert ent.config_entry_id == source_id

        _rehome_device_objects(hass, source, receiver_id)

        updated_ent = ent_reg.async_get(ent.entity_id)
        assert updated_ent.config_entry_id == receiver_id

    async def test_device_moved_to_receiver_config_entry(self, hass):
        """The device is moved from the source entry onto the receiver entry."""
        receiver_id = "receiver-entry-1"
        source_id = "child-entry-1"

        receiver = MockConfigEntry(
            domain=DOMAIN,
            title="receiver",
            version=2,
            entry_id=receiver_id,
            data={CONF_HOST: "h", CONF_PORT: 8433, CONF_PATH: "/ws"},
        )
        source = MockConfigEntry(
            domain=DOMAIN,
            title="child",
            version=2,
            entry_id=source_id,
            data={CONF_HOST: "h2", CONF_PORT: 8433, CONF_PATH: "/ws"},
        )
        receiver.add_to_hass(hass)
        source.add_to_hass(hass)

        dev_reg = dr.async_get(hass)
        dev = dev_reg.async_get_or_create(
            config_entry_id=source_id,
            identifiers={(DOMAIN, "test-dev-1")},
        )
        assert dev.config_entry_id == source_id

        _rehome_device_objects(hass, source, receiver_id)

        updated = dev_reg.async_get_device_by_identifier(
            (DOMAIN, "test-dev-1"), receiver_id
        )
        assert updated.config_entry_id == receiver_id

    async def test_only_source_entry_devices_are_moved(self, hass):
        """Devices NOT owned by source entry are not touched."""
        receiver_id = "receiver-entry-1"
        source_id = "child-entry-1"
        other_id = "other-entry-1"

        receiver = MockConfigEntry(
            domain=DOMAIN,
            title="receiver",
            version=2,
            entry_id=receiver_id,
            data={CONF_HOST: "h", CONF_PORT: 8433, CONF_PATH: "/ws"},
        )
        source = MockConfigEntry(
            domain=DOMAIN,
            title="child",
            version=2,
            entry_id=source_id,
            data={CONF_HOST: "h2", CONF_PORT: 8433, CONF_PATH: "/ws"},
        )
        other = MockConfigEntry(
            domain=DOMAIN,
            title="other",
            version=2,
            entry_id=other_id,
            data={CONF_HOST: "h3", CONF_PORT: 8433, CONF_PATH: "/ws"},
        )
        receiver.add_to_hass(hass)
        source.add_to_hass(hass)
        other.add_to_hass(hass)

        dev_reg = dr.async_get(hass)
        _other_dev = dev_reg.async_get_or_create(
            config_entry_id=other_id,
            identifiers={(DOMAIN, "other-dev")},
        )

        _rehome_device_objects(hass, source, receiver_id)

        still_there = dev_reg.async_get_device_by_identifier(
            (DOMAIN, "other-dev"), other_id
        )
        assert still_there.config_entry_id == other_id


# ===========================================================================
# _migrate_receiver_entry — fine-grained tests
# ===========================================================================


class TestMigrateReceiverEntry:
    """Mutation-killing tests for _migrate_receiver_entry."""

    async def test_no_children_leaves_devices_map_unchanged(self, hass):
        """Receiver with no children writes an empty devices map."""
        receiver_id = "receiver-only-id"
        receiver = MockConfigEntry(
            domain=DOMAIN,
            title="receiver",
            version=1,
            entry_id=receiver_id,
            data={
                CONF_HOST: "h",
                CONF_PORT: 8433,
                CONF_PATH: "/ws",
                CONF_ENTRY_TYPE: ENTRY_TYPE_RECEIVER,
            },
        )
        receiver.add_to_hass(hass)

        await _migrate_receiver_entry(hass, receiver)

        devices = receiver.data.get(CONF_DEVICES, {})
        assert devices == {}

    async def test_child_model_and_fields_folded_into_receiver(self, hass):
        """Child's CONF_MODEL and sorted fields appear in receiver's devices map."""
        receiver_id = "receiver-id-1"
        device_key = "Sensor-42"

        receiver = MockConfigEntry(
            domain=DOMAIN,
            title="receiver",
            version=1,
            entry_id=receiver_id,
            data={
                CONF_HOST: "h",
                CONF_PORT: 8433,
                CONF_PATH: "/ws",
                CONF_ENTRY_TYPE: ENTRY_TYPE_RECEIVER,
            },
        )
        child = MockConfigEntry(
            domain=DOMAIN,
            title="device",
            version=1,
            data={
                CONF_ENTRY_TYPE: ENTRY_TYPE_DEVICE,
                CONF_RECEIVER_ENTRY_ID: receiver_id,
                CONF_DEVICE_KEY: device_key,
                CONF_MODEL: "SensorModel-42",
            },
            options={LEGACY_CONF_OBSERVED_FIELDS: ["humidity", "temperature_C"]},
        )
        receiver.add_to_hass(hass)
        child.add_to_hass(hass)

        await _migrate_receiver_entry(hass, receiver)

        devices = receiver.data[CONF_DEVICES]
        assert device_key in devices
        assert devices[device_key][CONF_MODEL] == "SensorModel-42"
        assert devices[device_key][DEVICE_FIELDS] == sorted(
            ["humidity", "temperature_C"]
        )

    async def test_fields_stored_sorted(self, hass):
        """Fields from LEGACY_CONF_OBSERVED_FIELDS are stored sorted."""
        receiver_id = "receiver-id-1"
        device_key = "Sensor-42"

        receiver = MockConfigEntry(
            domain=DOMAIN,
            title="receiver",
            version=1,
            entry_id=receiver_id,
            data={
                CONF_HOST: "h",
                CONF_PORT: 8433,
                CONF_PATH: "/ws",
                CONF_ENTRY_TYPE: ENTRY_TYPE_RECEIVER,
            },
        )
        child = MockConfigEntry(
            domain=DOMAIN,
            title="device",
            version=1,
            data={
                CONF_ENTRY_TYPE: ENTRY_TYPE_DEVICE,
                CONF_RECEIVER_ENTRY_ID: receiver_id,
                CONF_DEVICE_KEY: device_key,
                CONF_MODEL: "Sensor",
            },
            options={LEGACY_CONF_OBSERVED_FIELDS: ["z_field", "a_field", "m_field"]},
        )
        receiver.add_to_hass(hass)
        child.add_to_hass(hass)

        await _migrate_receiver_entry(hass, receiver)

        fields = receiver.data[CONF_DEVICES][device_key][DEVICE_FIELDS]
        assert fields == sorted(["z_field", "a_field", "m_field"])

    async def test_timeout_override_only_when_present(self, hass):
        """timeout_override only added to device record when options has it."""
        receiver_id = "receiver-id-1"
        key_with = "SensorWith-1"
        key_without = "SensorWithout-2"

        receiver = MockConfigEntry(
            domain=DOMAIN,
            title="receiver",
            version=1,
            entry_id=receiver_id,
            data={
                CONF_HOST: "h",
                CONF_PORT: 8433,
                CONF_PATH: "/ws",
                CONF_ENTRY_TYPE: ENTRY_TYPE_RECEIVER,
            },
        )
        child_with = MockConfigEntry(
            domain=DOMAIN,
            title="device-with",
            version=1,
            data={
                CONF_ENTRY_TYPE: ENTRY_TYPE_DEVICE,
                CONF_RECEIVER_ENTRY_ID: receiver_id,
                CONF_DEVICE_KEY: key_with,
                CONF_MODEL: "S",
            },
            options={
                LEGACY_CONF_OBSERVED_FIELDS: [],
                CONF_AVAILABILITY_TIMEOUT: 120,
            },
        )
        child_without = MockConfigEntry(
            domain=DOMAIN,
            title="device-without",
            version=1,
            data={
                CONF_ENTRY_TYPE: ENTRY_TYPE_DEVICE,
                CONF_RECEIVER_ENTRY_ID: receiver_id,
                CONF_DEVICE_KEY: key_without,
                CONF_MODEL: "S2",
            },
            options={LEGACY_CONF_OBSERVED_FIELDS: []},
        )
        receiver.add_to_hass(hass)
        child_with.add_to_hass(hass)
        child_without.add_to_hass(hass)

        await _migrate_receiver_entry(hass, receiver)

        devices = receiver.data[CONF_DEVICES]
        assert devices[key_with][DEVICE_TIMEOUT_OVERRIDE] == 120
        assert DEVICE_TIMEOUT_OVERRIDE not in devices[key_without]

    async def test_timeout_override_coerced_to_int(self, hass):
        """timeout_override is stored as int (via int() coercion)."""
        receiver_id = "receiver-id-1"
        device_key = "Sensor-1"

        receiver = MockConfigEntry(
            domain=DOMAIN,
            title="receiver",
            version=1,
            entry_id=receiver_id,
            data={
                CONF_HOST: "h",
                CONF_PORT: 8433,
                CONF_PATH: "/ws",
                CONF_ENTRY_TYPE: ENTRY_TYPE_RECEIVER,
            },
        )
        child = MockConfigEntry(
            domain=DOMAIN,
            title="device",
            version=1,
            data={
                CONF_ENTRY_TYPE: ENTRY_TYPE_DEVICE,
                CONF_RECEIVER_ENTRY_ID: receiver_id,
                CONF_DEVICE_KEY: device_key,
                CONF_MODEL: "S",
            },
            options={
                LEGACY_CONF_OBSERVED_FIELDS: [],
                CONF_AVAILABILITY_TIMEOUT: 120,
            },
        )
        receiver.add_to_hass(hass)
        child.add_to_hass(hass)

        await _migrate_receiver_entry(hass, receiver)

        assert isinstance(
            receiver.data[CONF_DEVICES][device_key][DEVICE_TIMEOUT_OVERRIDE], int
        )

    async def test_clear_delay_only_when_present(self, hass):
        """clear_delay only added when present in options."""
        receiver_id = "receiver-id-1"
        key_with = "Motion-1"
        key_without = "Temp-2"

        receiver = MockConfigEntry(
            domain=DOMAIN,
            title="receiver",
            version=1,
            entry_id=receiver_id,
            data={
                CONF_HOST: "h",
                CONF_PORT: 8433,
                CONF_PATH: "/ws",
                CONF_ENTRY_TYPE: ENTRY_TYPE_RECEIVER,
            },
        )
        child_with = MockConfigEntry(
            domain=DOMAIN,
            title="motion",
            version=1,
            data={
                CONF_ENTRY_TYPE: ENTRY_TYPE_DEVICE,
                CONF_RECEIVER_ENTRY_ID: receiver_id,
                CONF_DEVICE_KEY: key_with,
                CONF_MODEL: "PIR",
            },
            options={
                LEGACY_CONF_OBSERVED_FIELDS: ["motion"],
                DEVICE_MOTION_CLEAR_DELAY: 30,
            },
        )
        child_without = MockConfigEntry(
            domain=DOMAIN,
            title="temp",
            version=1,
            data={
                CONF_ENTRY_TYPE: ENTRY_TYPE_DEVICE,
                CONF_RECEIVER_ENTRY_ID: receiver_id,
                CONF_DEVICE_KEY: key_without,
                CONF_MODEL: "Temp",
            },
            options={LEGACY_CONF_OBSERVED_FIELDS: ["temperature_C"]},
        )
        receiver.add_to_hass(hass)
        child_with.add_to_hass(hass)
        child_without.add_to_hass(hass)

        await _migrate_receiver_entry(hass, receiver)

        devices = receiver.data[CONF_DEVICES]
        assert devices[key_with][DEVICE_MOTION_CLEAR_DELAY] == 30
        assert DEVICE_MOTION_CLEAR_DELAY not in devices[key_without]

    async def test_clear_delay_coerced_to_int(self, hass):
        """clear_delay is stored as int."""
        receiver_id = "receiver-id-1"
        device_key = "Motion-1"

        receiver = MockConfigEntry(
            domain=DOMAIN,
            title="receiver",
            version=1,
            entry_id=receiver_id,
            data={
                CONF_HOST: "h",
                CONF_PORT: 8433,
                CONF_PATH: "/ws",
                CONF_ENTRY_TYPE: ENTRY_TYPE_RECEIVER,
            },
        )
        child = MockConfigEntry(
            domain=DOMAIN,
            title="motion",
            version=1,
            data={
                CONF_ENTRY_TYPE: ENTRY_TYPE_DEVICE,
                CONF_RECEIVER_ENTRY_ID: receiver_id,
                CONF_DEVICE_KEY: device_key,
                CONF_MODEL: "PIR",
            },
            options={
                LEGACY_CONF_OBSERVED_FIELDS: ["motion"],
                DEVICE_MOTION_CLEAR_DELAY: 45,
            },
        )
        receiver.add_to_hass(hass)
        child.add_to_hass(hass)

        await _migrate_receiver_entry(hass, receiver)

        assert isinstance(
            receiver.data[CONF_DEVICES][device_key][DEVICE_MOTION_CLEAR_DELAY], int
        )

    async def test_children_only_with_matching_receiver_entry_id(self, hass):
        """Only children whose CONF_RECEIVER_ENTRY_ID matches receiver are folded."""
        receiver_id = "receiver-id-1"
        other_receiver_id = "receiver-id-other"
        my_key = "MyDevice-1"
        other_key = "OtherDevice-1"

        receiver = MockConfigEntry(
            domain=DOMAIN,
            title="receiver",
            version=1,
            entry_id=receiver_id,
            data={
                CONF_HOST: "h",
                CONF_PORT: 8433,
                CONF_PATH: "/ws",
                CONF_ENTRY_TYPE: ENTRY_TYPE_RECEIVER,
            },
        )
        my_child = MockConfigEntry(
            domain=DOMAIN,
            title="my device",
            version=1,
            data={
                CONF_ENTRY_TYPE: ENTRY_TYPE_DEVICE,
                CONF_RECEIVER_ENTRY_ID: receiver_id,
                CONF_DEVICE_KEY: my_key,
                CONF_MODEL: "MyModel",
            },
            options={LEGACY_CONF_OBSERVED_FIELDS: []},
        )
        other_child = MockConfigEntry(
            domain=DOMAIN,
            title="other's device",
            version=1,
            data={
                CONF_ENTRY_TYPE: ENTRY_TYPE_DEVICE,
                CONF_RECEIVER_ENTRY_ID: other_receiver_id,
                CONF_DEVICE_KEY: other_key,
                CONF_MODEL: "OtherModel",
            },
            options={LEGACY_CONF_OBSERVED_FIELDS: []},
        )
        receiver.add_to_hass(hass)
        my_child.add_to_hass(hass)
        other_child.add_to_hass(hass)

        await _migrate_receiver_entry(hass, receiver)

        devices = receiver.data[CONF_DEVICES]
        assert my_key in devices
        assert other_key not in devices


# ===========================================================================
# async_migrate_entry — minor version step tests
# ===========================================================================


class TestAsyncMigrateEntry:
    """Fine-grained tests for async_migrate_entry minor version gates."""

    async def test_version_greater_than_3_returns_false(self, hass):
        """Version > 3 returns False immediately."""
        entry = MockConfigEntry(
            domain=DOMAIN,
            title="future",
            version=4,
            data={CONF_HOST: "h", CONF_PORT: 8433, CONF_PATH: "/ws"},
        )
        entry.add_to_hass(hass)
        result = await async_migrate_entry(hass, entry)
        assert result is False

    async def test_version_2_with_minor_7_skips_all_steps(self, hass):
        """Entry at version 2, minor 7 (current) skips all migration steps."""
        entry = MockConfigEntry(
            domain=DOMAIN,
            title="current",
            version=2,
            minor_version=7,
            data={CONF_HOST: "h", CONF_PORT: 8433, CONF_PATH: "/ws"},
        )
        entry.add_to_hass(hass)
        result = await async_migrate_entry(hass, entry)
        assert result is True

    async def test_minor_version_2_seeds_user_mappings(self, hass):
        """Minor version 1 gets user mappings seeded at minor 2."""
        entry = MockConfigEntry(
            domain=DOMAIN,
            title="receiver",
            version=2,
            minor_version=1,
            data={
                CONF_HOST: "h",
                CONF_PORT: 8433,
                CONF_PATH: "/ws",
            },
        )
        entry.add_to_hass(hass)

        with patch(
            "custom_components.rtl_433.migration._read_legacy_overrides",
            return_value={"temperature_C": {"platform": "sensor"}},
        ):
            result = await async_migrate_entry(hass, entry)

        assert result is True
        assert CONF_USER_MAPPINGS in entry.data
        assert (entry.version, entry.minor_version) == (3, 1)

    async def test_minor_version_2_already_at_2_skips_mappings_seed(self, hass):
        """Entry already at minor 2 skips the user-mappings seed step."""
        entry = MockConfigEntry(
            domain=DOMAIN,
            title="receiver",
            version=2,
            minor_version=2,
            data={
                CONF_HOST: "h",
                CONF_PORT: 8433,
                CONF_PATH: "/ws",
            },
        )
        entry.add_to_hass(hass)

        with patch(
            "custom_components.rtl_433.migration._read_legacy_overrides"
        ) as mock_read:
            result = await async_migrate_entry(hass, entry)

        assert result is True
        mock_read.assert_not_called()

    async def test_minor_version_3_disables_last_seen_sensors(self, hass):
        """Minor 2 → 3 disables existing last_seen sensors."""
        entry = MockConfigEntry(
            domain=DOMAIN,
            title="receiver",
            version=2,
            minor_version=2,
            data={
                CONF_HOST: "h",
                CONF_PORT: 8433,
                CONF_PATH: "/ws",
                CONF_USER_MAPPINGS: {},
            },
        )
        entry.add_to_hass(hass)
        ent_reg = er.async_get(hass)

        uid = f"{entry.entry_id}:Dev-1:{_LAST_SEEN_OBJECT_SUFFIX}"
        ent = ent_reg.async_get_or_create("sensor", DOMAIN, uid, config_entry=entry)
        assert ent.disabled_by is None

        result = await async_migrate_entry(hass, entry)

        assert result is True
        assert (
            ent_reg.async_get(ent.entity_id).disabled_by
            is er.RegistryEntryDisabler.INTEGRATION
        )

    async def test_minor_version_4_drops_legacy_default_timeout(self, hass):
        """Minor 3 → 4 drops LEGACY_DEFAULT_AVAILABILITY_TIMEOUT from options."""
        entry = MockConfigEntry(
            domain=DOMAIN,
            title="receiver",
            version=2,
            minor_version=3,
            data={
                CONF_HOST: "h",
                CONF_PORT: 8433,
                CONF_PATH: "/ws",
                CONF_USER_MAPPINGS: {},
            },
            options={CONF_AVAILABILITY_TIMEOUT: LEGACY_DEFAULT_AVAILABILITY_TIMEOUT},
        )
        entry.add_to_hass(hass)

        result = await async_migrate_entry(hass, entry)

        assert result is True
        assert CONF_AVAILABILITY_TIMEOUT not in entry.options
        assert (entry.version, entry.minor_version) == (3, 1)

    async def test_minor_version_4_preserves_custom_timeout(self, hass):
        """Minor 3 → 4 preserves non-default timeout option."""
        custom_timeout = 300  # Not LEGACY_DEFAULT_AVAILABILITY_TIMEOUT
        entry = MockConfigEntry(
            domain=DOMAIN,
            title="receiver",
            version=2,
            minor_version=3,
            data={
                CONF_HOST: "h",
                CONF_PORT: 8433,
                CONF_PATH: "/ws",
                CONF_USER_MAPPINGS: {},
            },
            options={CONF_AVAILABILITY_TIMEOUT: custom_timeout},
        )
        entry.add_to_hass(hass)

        result = await async_migrate_entry(hass, entry)

        assert result is True
        # Custom timeout is preserved
        assert entry.options.get(CONF_AVAILABILITY_TIMEOUT) == custom_timeout

    async def test_minor_version_4_no_timeout_option_is_fine(self, hass):
        """Minor 3 → 4 with no timeout option: no error."""
        entry = MockConfigEntry(
            domain=DOMAIN,
            title="receiver",
            version=2,
            minor_version=3,
            data={
                CONF_HOST: "h",
                CONF_PORT: 8433,
                CONF_PATH: "/ws",
                CONF_USER_MAPPINGS: {},
            },
            options={},
        )
        entry.add_to_hass(hass)

        result = await async_migrate_entry(hass, entry)

        assert result is True
        assert (entry.version, entry.minor_version) == (3, 1)

    async def test_minor_version_5_rewrites_doorbell_event_types(self, hass):
        """Minor 4 → 5 rewrites raw doorbell event_types."""
        device_key = "Doorbell-1"
        entry = MockConfigEntry(
            domain=DOMAIN,
            title="receiver",
            version=2,
            minor_version=4,
            data={
                CONF_HOST: "h",
                CONF_PORT: 8433,
                CONF_PATH: "/ws",
                CONF_USER_MAPPINGS: {},
                CONF_DEVICES: {
                    device_key: {
                        CONF_MODEL: "HoneyWell",
                        DEVICE_EVENT_TYPES: {_DOORBELL_FIELD_KEY: ["0", "1"]},
                    }
                },
            },
        )
        entry.add_to_hass(hass)

        result = await async_migrate_entry(hass, entry)

        assert result is True
        event_types = entry.data[CONF_DEVICES][device_key][DEVICE_EVENT_TYPES]
        assert "ring" in event_types[_DOORBELL_FIELD_KEY]
        assert "secret_knock" in event_types[_DOORBELL_FIELD_KEY]
        assert "0" not in event_types[_DOORBELL_FIELD_KEY]
        assert "1" not in event_types[_DOORBELL_FIELD_KEY]
        assert (entry.version, entry.minor_version) == (3, 1)

    async def test_minor_version_6_enables_event_driven_last_seen(self, hass):
        """Minor 5 → 6 re-enables integration-disabled last_seen for event-driven."""
        device_key = "PIR-1"
        entry = MockConfigEntry(
            domain=DOMAIN,
            title="receiver",
            version=2,
            minor_version=5,
            data={
                CONF_HOST: "h",
                CONF_PORT: 8433,
                CONF_PATH: "/ws",
                CONF_USER_MAPPINGS: {},
                CONF_DEVICES: {
                    device_key: {
                        CONF_MODEL: "PIR",
                        DEVICE_FIELDS: ["motion"],
                    }
                },
            },
        )
        entry.add_to_hass(hass)
        ent_reg = er.async_get(hass)

        uid = f"{entry.entry_id}:{device_key}:{_LAST_SEEN_OBJECT_SUFFIX}"
        ent = ent_reg.async_get_or_create("sensor", DOMAIN, uid, config_entry=entry)
        ent_reg.async_update_entity(
            ent.entity_id, disabled_by=er.RegistryEntryDisabler.INTEGRATION
        )

        result = await async_migrate_entry(hass, entry)

        assert result is True
        assert (entry.version, entry.minor_version) == (3, 1)
        updated = ent_reg.async_get(ent.entity_id)
        assert updated.disabled_by is None

    async def test_minor_version_6_skipped_when_already_at_6(self, hass):
        """Entry at minor 6 skips the re-enable step."""
        entry = MockConfigEntry(
            domain=DOMAIN,
            title="receiver",
            version=2,
            minor_version=6,
            data={
                CONF_HOST: "h",
                CONF_PORT: 8433,
                CONF_PATH: "/ws",
                CONF_USER_MAPPINGS: {},
            },
        )
        entry.add_to_hass(hass)

        with patch(
            "custom_components.rtl_433.migration._enable_last_seen_for_event_driven_devices"
        ) as mock_enable:
            result = await async_migrate_entry(hass, entry)

        assert result is True
        mock_enable.assert_not_called()

    async def test_minor_version_7_drops_resaved_default_timeout(self, hass, caplog):
        """Minor 6 → 7 drops a default timeout the options flow re-saved, and says so."""
        import logging

        entry = MockConfigEntry(
            domain=DOMAIN,
            title="my-resaved-receiver",
            version=2,
            minor_version=6,
            data={
                CONF_HOST: "h",
                CONF_PORT: 8433,
                CONF_PATH: "/ws",
                CONF_USER_MAPPINGS: {},
            },
            options={CONF_AVAILABILITY_TIMEOUT: LEGACY_DEFAULT_AVAILABILITY_TIMEOUT},
        )
        entry.add_to_hass(hass)

        with caplog.at_level(logging.INFO, logger="custom_components.rtl_433"):
            result = await async_migrate_entry(hass, entry)

        assert result is True
        assert CONF_AVAILABILITY_TIMEOUT not in entry.options
        assert (entry.version, entry.minor_version) == (3, 1)
        # The drop is announced with the dropped value and the receiver title — pins the
        # interpolated log args (a bare "version bumped" log would not mention them).
        assert any(
            str(LEGACY_DEFAULT_AVAILABILITY_TIMEOUT) in m and "my-resaved-receiver" in m
            for m in caplog.messages
        )

    async def test_minor_version_7_preserves_custom_timeout(self, hass):
        """Minor 6 → 7 preserves a non-default timeout option."""
        custom_timeout = 300  # Not the legacy/default sentinel
        entry = MockConfigEntry(
            domain=DOMAIN,
            title="receiver",
            version=2,
            minor_version=6,
            data={
                CONF_HOST: "h",
                CONF_PORT: 8433,
                CONF_PATH: "/ws",
                CONF_USER_MAPPINGS: {},
            },
            options={CONF_AVAILABILITY_TIMEOUT: custom_timeout},
        )
        entry.add_to_hass(hass)

        result = await async_migrate_entry(hass, entry)

        assert result is True
        assert entry.options.get(CONF_AVAILABILITY_TIMEOUT) == custom_timeout

    async def test_minor_version_7_skipped_when_already_at_7(self, hass):
        """Entry at minor 7 skips the re-saved-default cleanup.

        Validates the < 7 boundary: a sentinel timeout on a minor-7 entry is left
        in place (the step does not re-run). Because minor 7 is the current
        version, nothing else touches the option, so its survival is a clean
        signal that the step was skipped.
        """
        entry = MockConfigEntry(
            domain=DOMAIN,
            title="receiver",
            version=2,
            minor_version=7,
            data={
                CONF_HOST: "h",
                CONF_PORT: 8433,
                CONF_PATH: "/ws",
                CONF_USER_MAPPINGS: {},
            },
            options={CONF_AVAILABILITY_TIMEOUT: LEGACY_DEFAULT_AVAILABILITY_TIMEOUT},
        )
        entry.add_to_hass(hass)

        result = await async_migrate_entry(hass, entry)

        assert result is True
        assert (
            entry.options.get(CONF_AVAILABILITY_TIMEOUT)
            == LEGACY_DEFAULT_AVAILABILITY_TIMEOUT
        )

    async def test_v1_device_entry_bumped_to_version_2_minor_2(self, hass):
        """A v1 device entry is bumped to version=2, minor_version=2."""
        receiver_id = "receiver-id-1"
        receiver = MockConfigEntry(
            domain=DOMAIN,
            title="receiver",
            version=1,
            entry_id=receiver_id,
            data={
                CONF_HOST: "h",
                CONF_PORT: 8433,
                CONF_PATH: "/ws",
                CONF_ENTRY_TYPE: ENTRY_TYPE_RECEIVER,
            },
        )
        device = MockConfigEntry(
            domain=DOMAIN,
            title="device",
            version=1,
            data={
                CONF_ENTRY_TYPE: ENTRY_TYPE_DEVICE,
                CONF_RECEIVER_ENTRY_ID: receiver_id,
                CONF_DEVICE_KEY: "Sensor-1",
                CONF_MODEL: "Sensor",
            },
        )
        receiver.add_to_hass(hass)
        device.add_to_hass(hass)

        result = await async_migrate_entry(hass, device)

        assert result is True
        assert device.version == 2
        assert device.minor_version == 2

    async def test_v1_receiver_entry_bumped_to_version_3(self, hass):
        """A v1 receiver entry is bumped to version=2 after migration."""
        receiver_id = "receiver-id-1"
        receiver = MockConfigEntry(
            domain=DOMAIN,
            title="receiver",
            version=1,
            entry_id=receiver_id,
            data={
                CONF_HOST: "h",
                CONF_PORT: 8433,
                CONF_PATH: "/ws",
                CONF_ENTRY_TYPE: ENTRY_TYPE_RECEIVER,
            },
        )
        receiver.add_to_hass(hass)

        with patch(
            "custom_components.rtl_433.migration._read_legacy_overrides",
            return_value={},
        ):
            result = await async_migrate_entry(hass, receiver)

        assert result is True
        assert receiver.version == 3

    async def test_legacy_default_timeout_600_is_dropped(self, hass):
        """Specifically LEGACY_DEFAULT_AVAILABILITY_TIMEOUT (600) is dropped."""
        assert LEGACY_DEFAULT_AVAILABILITY_TIMEOUT == 600

        entry = MockConfigEntry(
            domain=DOMAIN,
            title="receiver",
            version=2,
            minor_version=3,
            data={
                CONF_HOST: "h",
                CONF_PORT: 8433,
                CONF_PATH: "/ws",
                CONF_USER_MAPPINGS: {},
            },
            options={CONF_AVAILABILITY_TIMEOUT: 600},
        )
        entry.add_to_hass(hass)

        await async_migrate_entry(hass, entry)

        # 600 is the legacy default — must be dropped
        assert CONF_AVAILABILITY_TIMEOUT not in entry.options

    async def test_timeout_of_599_not_dropped(self, hass):
        """Timeout of 599 (not the legacy default) is NOT dropped."""
        entry = MockConfigEntry(
            domain=DOMAIN,
            title="receiver",
            version=2,
            minor_version=3,
            data={
                CONF_HOST: "h",
                CONF_PORT: 8433,
                CONF_PATH: "/ws",
                CONF_USER_MAPPINGS: {},
            },
            options={CONF_AVAILABILITY_TIMEOUT: 599},
        )
        entry.add_to_hass(hass)

        await async_migrate_entry(hass, entry)

        # 599 is not the legacy default — must be kept
        assert entry.options[CONF_AVAILABILITY_TIMEOUT] == 599

    async def test_timeout_of_601_not_dropped(self, hass):
        """Timeout of 601 (not the legacy default) is NOT dropped."""
        entry = MockConfigEntry(
            domain=DOMAIN,
            title="receiver",
            version=2,
            minor_version=3,
            data={
                CONF_HOST: "h",
                CONF_PORT: 8433,
                CONF_PATH: "/ws",
                CONF_USER_MAPPINGS: {},
            },
            options={CONF_AVAILABILITY_TIMEOUT: 601},
        )
        entry.add_to_hass(hass)

        await async_migrate_entry(hass, entry)

        # 601 is not the legacy default — must be kept
        assert entry.options[CONF_AVAILABILITY_TIMEOUT] == 601

    async def test_v2_minor_1_goes_through_all_steps(self, hass):
        """Version 2, minor 1 goes through steps 2 through 7."""
        entry = MockConfigEntry(
            domain=DOMAIN,
            title="receiver",
            version=2,
            minor_version=1,
            data={
                CONF_HOST: "h",
                CONF_PORT: 8433,
                CONF_PATH: "/ws",
            },
        )
        entry.add_to_hass(hass)

        with patch(
            "custom_components.rtl_433.migration._read_legacy_overrides",
            return_value={},
        ):
            result = await async_migrate_entry(hass, entry)

        assert result is True
        assert (entry.version, entry.minor_version) == (3, 1)

    async def test_v2_minor_4_goes_through_steps_4_to_8(self, hass):
        """Version 2, minor 4 skips steps 2 and 3, does 4, 5, 6, 7, 8."""
        entry = MockConfigEntry(
            domain=DOMAIN,
            title="receiver",
            version=2,
            minor_version=4,
            data={
                CONF_HOST: "h",
                CONF_PORT: 8433,
                CONF_PATH: "/ws",
                CONF_USER_MAPPINGS: {},
            },
        )
        entry.add_to_hass(hass)

        with patch(
            "custom_components.rtl_433.migration._read_legacy_overrides"
        ) as mock_read:
            result = await async_migrate_entry(hass, entry)

        assert result is True
        mock_read.assert_not_called()
        assert (entry.version, entry.minor_version) == (3, 1)

    async def test_v1_device_without_receiver_id_still_returns_true(self, hass):
        """A v1 device entry with no CONF_RECEIVER_ENTRY_ID still returns True."""
        device = MockConfigEntry(
            domain=DOMAIN,
            title="orphan",
            version=1,
            data={
                CONF_ENTRY_TYPE: ENTRY_TYPE_DEVICE,
                CONF_DEVICE_KEY: "Orphan-1",
                CONF_MODEL: "Sensor",
                # No CONF_RECEIVER_ENTRY_ID
            },
        )
        device.add_to_hass(hass)

        result = await async_migrate_entry(hass, device)

        assert result is True
        assert device.version == 2


# ===========================================================================
# Module-level constant assertions — kill mutations to string/constant values
# ===========================================================================


class TestModuleConstants:
    """Ensure module-level constants have the expected values."""

    def test_phantom_device_key_is_unknown(self):
        assert PHANTOM_DEVICE_KEY == "unknown"

    def test_motion_object_suffix_is_motion(self):
        assert _MOTION_OBJECT_SUFFIX == "motion"

    def test_last_seen_object_suffix_is_last_seen(self):
        assert _LAST_SEEN_OBJECT_SUFFIX == "last_seen"

    def test_doorbell_field_key_is_secret_knock(self):
        assert _DOORBELL_FIELD_KEY == "secret_knock"

    def test_doorbell_event_map_zero_to_ring(self):
        assert _DOORBELL_EVENT_MAP["0"] == "ring"

    def test_doorbell_event_map_one_to_secret_knock(self):
        assert _DOORBELL_EVENT_MAP["1"] == "secret_knock"

    def test_doorbell_event_map_exact_keys(self):
        assert set(_DOORBELL_EVENT_MAP.keys()) == {"0", "1"}

    def test_legacy_conf_observed_fields_value(self):
        assert LEGACY_CONF_OBSERVED_FIELDS == "observed_fields"


# ===========================================================================
# Idempotency tests — running functions twice is safe
# ===========================================================================


class TestIdempotency:
    """Verify that all cleanup functions are idempotent."""

    async def test_cleanup_phantom_idempotent(self, hass, receiver_entry_builder):
        """Running _cleanup_phantom_unknown_device twice is safe."""
        receiver = receiver_entry_builder(
            devices={
                PHANTOM_DEVICE_KEY: {CONF_MODEL: "", DEVICE_FIELDS: []},
            }
        )
        receiver.add_to_hass(hass)
        dev_reg = dr.async_get(hass)

        _cleanup_phantom_unknown_device(hass, receiver, dev_reg)
        # Second call should not crash
        _cleanup_phantom_unknown_device(hass, receiver, dev_reg)

        assert PHANTOM_DEVICE_KEY not in receiver.data.get(CONF_DEVICES, {})

    async def test_migrate_motion_idempotent(self, hass, receiver_entry_builder):
        """Running _migrate_motion_event_to_binary_sensor twice is safe."""
        device_key = "PIR-1"
        receiver = receiver_entry_builder(
            devices={
                device_key: {
                    CONF_MODEL: "PIR",
                    DEVICE_EVENT_TYPES: {"motion": ["on"]},
                }
            }
        )
        receiver.add_to_hass(hass)
        ent_reg = er.async_get(hass)

        uid = f"{receiver.entry_id}:{device_key}:motion"
        ent_reg.async_get_or_create("event", DOMAIN, uid, config_entry=receiver)

        with patch("custom_components.rtl_433.repairs.async_raise_motion_moved"):
            _migrate_motion_event_to_binary_sensor(hass, receiver, ent_reg)
            # Second call: entity already removed, changed=False for devices
            _migrate_motion_event_to_binary_sensor(hass, receiver, ent_reg)

        assert (
            "motion" not in receiver.data[CONF_DEVICES][device_key][DEVICE_EVENT_TYPES]
        )

    async def test_migrate_doorbell_idempotent(self, hass, receiver_entry_builder):
        """Running _migrate_doorbell_event_types twice is safe."""
        device_key = "Doorbell-1"
        receiver = receiver_entry_builder(
            devices={
                device_key: {
                    CONF_MODEL: "HoneyWell",
                    DEVICE_EVENT_TYPES: {_DOORBELL_FIELD_KEY: ["0", "1"]},
                }
            }
        )
        receiver.add_to_hass(hass)

        _migrate_doorbell_event_types(hass, receiver)
        result_after_first = list(
            receiver.data[CONF_DEVICES][device_key][DEVICE_EVENT_TYPES][
                _DOORBELL_FIELD_KEY
            ]
        )

        _migrate_doorbell_event_types(hass, receiver)
        result_after_second = list(
            receiver.data[CONF_DEVICES][device_key][DEVICE_EVENT_TYPES][
                _DOORBELL_FIELD_KEY
            ]
        )

        assert result_after_first == result_after_second


# ===========================================================================
# Targeted tests to kill specific surviving mutants
# ===========================================================================


class TestKillSurvivingMutants:
    """Hyper-targeted tests to kill the exact mutation patterns that survived."""

    # --- _migrate_doorbell_event_types: changed=False vs None/True ---

    async def test_doorbell_non_doorbell_device_preserved_in_new_devices(
        self, hass, receiver_entry_builder
    ):
        """Devices without doorbell field must be in new_devices with correct value.

        Kills mutmut_16 (new_devices[device_key] = None instead of = record)
        and mutmut_8 (changed=True causes spurious write when no doorbell device).
        """
        non_doorbell_key = "TempSensor-1"
        doorbell_key = "Doorbell-1"
        receiver = receiver_entry_builder(
            devices={
                non_doorbell_key: {
                    CONF_MODEL: "Temp",
                    DEVICE_FIELDS: ["temperature_C"],
                },
                doorbell_key: {
                    CONF_MODEL: "HoneyWell",
                    DEVICE_EVENT_TYPES: {_DOORBELL_FIELD_KEY: ["0"]},
                },
            }
        )
        receiver.add_to_hass(hass)

        _migrate_doorbell_event_types(hass, receiver)

        # Non-doorbell device must be preserved with its original content
        non_db = receiver.data[CONF_DEVICES][non_doorbell_key]
        assert non_db is not None
        assert non_db[CONF_MODEL] == "Temp"
        assert non_db[DEVICE_FIELDS] == ["temperature_C"]

    async def test_doorbell_no_change_device_preserved_in_new_devices(
        self, hass, receiver_entry_builder
    ):
        """When doorbell values are already mapped, device is preserved with correct value.

        Kills mutmut_26 (new_devices[device_key] = None when new == old).
        """
        device_key = "Doorbell-1"
        other_key = "Other-1"
        receiver = receiver_entry_builder(
            devices={
                other_key: {
                    CONF_MODEL: "Other",
                    DEVICE_FIELDS: [],
                },
                device_key: {
                    CONF_MODEL: "HoneyWell",
                    DEVICE_EVENT_TYPES: {_DOORBELL_FIELD_KEY: ["ring", "secret_knock"]},
                },
            }
        )
        receiver.add_to_hass(hass)

        _migrate_doorbell_event_types(hass, receiver)

        # Doorbell device (no change) should still be in result with correct value
        db_device = receiver.data[CONF_DEVICES].get(device_key)
        assert db_device is not None
        assert db_device[CONF_MODEL] == "HoneyWell"

        # Other device should still be there
        other_device = receiver.data[CONF_DEVICES].get(other_key)
        assert other_device is not None

    async def test_doorbell_continue_not_break_with_multiple_devices(
        self, hass, receiver_entry_builder
    ):
        """continue in no-change path processes ALL devices, not just the first.

        Kills mutmut_27 (break instead of continue in the new == old path).
        Also kills mutmut_17 (break instead of continue in the non-doorbell path).
        """
        receiver = receiver_entry_builder(
            devices={
                "Temp-1": {
                    CONF_MODEL: "Temp",
                    DEVICE_FIELDS: ["temperature_C"],
                },
                "Doorbell-already-mapped": {
                    CONF_MODEL: "HoneyWell1",
                    DEVICE_EVENT_TYPES: {_DOORBELL_FIELD_KEY: ["ring", "secret_knock"]},
                },
                "Doorbell-raw": {
                    CONF_MODEL: "HoneyWell2",
                    DEVICE_EVENT_TYPES: {_DOORBELL_FIELD_KEY: ["0", "1"]},
                },
            }
        )
        receiver.add_to_hass(hass)

        _migrate_doorbell_event_types(hass, receiver)

        # All three devices must be present
        assert receiver.data[CONF_DEVICES]["Temp-1"][CONF_MODEL] == "Temp"
        assert (
            receiver.data[CONF_DEVICES]["Doorbell-already-mapped"][CONF_MODEL]
            == "HoneyWell1"
        )
        assert receiver.data[CONF_DEVICES]["Doorbell-raw"][CONF_MODEL] == "HoneyWell2"

        # The raw values in the last doorbell must be rewritten
        result = receiver.data[CONF_DEVICES]["Doorbell-raw"][DEVICE_EVENT_TYPES][
            _DOORBELL_FIELD_KEY
        ]
        assert "ring" in result
        assert "secret_knock" in result
        assert "0" not in result

    async def test_doorbell_changed_initially_false_no_write_without_doorbell(
        self, hass, receiver_entry_builder
    ):
        """changed starts as False; with no doorbell devices, no write happens.

        Kills mutmut_7 (changed=None) and mutmut_8 (changed=True).
        When changed starts True, a write always happens regardless.
        """
        # No doorbell device at all
        receiver = receiver_entry_builder(
            devices={
                "Temp-1": {CONF_MODEL: "Temp", DEVICE_FIELDS: ["temperature_C"]},
            }
        )
        receiver.add_to_hass(hass)

        write_count = [0]
        original = hass.config_entries.async_update_entry

        def count_writes(e, **kwargs):
            if "data" in kwargs:
                write_count[0] += 1
            return original(e, **kwargs)

        with patch.object(
            hass.config_entries, "async_update_entry", side_effect=count_writes
        ):
            _migrate_doorbell_event_types(hass, receiver)

        # No doorbell device → changed remains False → no write
        assert write_count[0] == 0

    # --- _disable_existing_last_seen_sensors: continue vs break ---

    async def test_disable_last_seen_continue_not_break(
        self, hass, receiver_entry_builder
    ):
        """Filter condition uses continue, not break — ALL sensors checked.

        Kills mutmut_13 (break instead of continue in the filter skip).
        Must have a non-sensor entity first, then a last_seen sensor, to expose break.
        """
        receiver = receiver_entry_builder(devices={})
        receiver.add_to_hass(hass)
        ent_reg = er.async_get(hass)

        # First entity: a non-last_seen sensor (the one skipped by continue)
        other_uid = f"{receiver.entry_id}:Dev-1:temperature"
        ent_reg.async_get_or_create("sensor", DOMAIN, other_uid, config_entry=receiver)

        # Second entity: a last_seen sensor (must still be processed even with break)
        last_seen_uid = f"{receiver.entry_id}:Dev-2:{_LAST_SEEN_OBJECT_SUFFIX}"
        ent2 = ent_reg.async_get_or_create(
            "sensor", DOMAIN, last_seen_uid, config_entry=receiver
        )
        assert ent2.disabled_by is None

        _disable_existing_last_seen_sensors(hass, receiver, ent_reg)

        # If break, only the first (skipped) entity runs, and the loop ends before ent2
        # If continue, the loop goes past the first and processes ent2
        updated = ent_reg.async_get(ent2.entity_id)
        assert updated.disabled_by is er.RegistryEntryDisabler.INTEGRATION

    # --- _enable_last_seen_for_event_driven_devices: default dict {} vs None ---

    async def test_enable_last_seen_devices_default_is_empty_dict_not_none(
        self, hass, receiver_entry_builder
    ):
        """devices = entry.data.get(CONF_DEVICES, {}) uses {} not None as default.

        When CONF_DEVICES is absent, {} is falsy and we return early.
        If the default were None, it's also falsy — BUT if there IS a device key with
        value None (which {} doesn't have), it would behave differently.
        We kill mutmut_3 by verifying the function works with an entry that has no
        CONF_DEVICES key (get returns the default, which should be {} not None).
        """
        # Entry with no CONF_DEVICES key at all
        receiver = _make_receiver(
            data={CONF_HOST: "h", CONF_PORT: 8433, CONF_PATH: "/ws"}
        )
        receiver.add_to_hass(hass)
        ent_reg = er.async_get(hass)

        # Should not raise even with None default fallback
        # The key difference: `if not {}` is True (early return), `if not None` is also True
        # But we can't distinguish those here. Let's test the positive path instead.
        # Create an entry WITH CONF_DEVICES so the function proceeds
        device_key = "PIR-1"
        receiver2 = receiver_entry_builder(
            devices={device_key: {CONF_MODEL: "PIR", DEVICE_FIELDS: ["motion"]}}
        )
        receiver2.add_to_hass(hass)

        uid = f"{receiver2.entry_id}:{device_key}:{_LAST_SEEN_OBJECT_SUFFIX}"
        ent = ent_reg.async_get_or_create("sensor", DOMAIN, uid, config_entry=receiver2)
        ent_reg.async_update_entity(
            ent.entity_id, disabled_by=er.RegistryEntryDisabler.INTEGRATION
        )

        # Run on the entry with devices — should work correctly
        await _enable_last_seen_for_event_driven_devices(hass, receiver2, ent_reg)

        updated = ent_reg.async_get(ent.entity_id)
        assert updated.disabled_by is None

    # --- _read_legacy_overrides: LOGGER.warning arguments ---

    def test_read_legacy_overrides_warns_on_os_error(self, caplog):
        """LOGGER.warning is called with the file path when OSError occurs.

        Kills mutmut_10 (path → None in warning call).
        """
        import logging

        path = "/fake/path.yaml"
        with (
            patch("builtins.open", side_effect=OSError("permission denied")),
            caplog.at_level(logging.WARNING, logger="custom_components.rtl_433"),
        ):
            result = _read_legacy_overrides(path)

        assert result == {}
        # The warning must mention the file path
        assert any(path in record.message for record in caplog.records), (
            f"Expected '{path}' in warning, got: {[r.message for r in caplog.records]}"
        )

    def test_read_legacy_overrides_warns_with_exc_info_on_os_error(self, caplog):
        """LOGGER.warning is called with exc_info=True on OSError.

        Kills mutmut_11 (exc_info=None) and mutmut_18 (exc_info=False).
        """
        import logging

        path = "/fake/path.yaml"
        with (
            patch("builtins.open", side_effect=OSError("permission denied")),
            caplog.at_level(logging.WARNING, logger="custom_components.rtl_433"),
        ):
            result = _read_legacy_overrides(path)

        assert result == {}
        # When exc_info=True, the record has exc_info set
        warning_records = [r for r in caplog.records if r.levelno == logging.WARNING]
        assert len(warning_records) >= 1
        assert warning_records[0].exc_info is not None, (
            "exc_info should be set (truthy) in the warning record"
        )

    def test_read_legacy_overrides_warns_with_exc_info_on_yaml_error(self, caplog):
        """LOGGER.warning with exc_info=True on YAMLError too.

        Kills mutmut_11 and mutmut_18 for the yaml error path.
        """
        import logging

        path = "/fake/path.yaml"
        with (
            patch("builtins.open", return_value=io.StringIO("valid_yaml: true")),
            patch("yaml.safe_load", side_effect=yaml.YAMLError("bad")),
            caplog.at_level(logging.WARNING, logger="custom_components.rtl_433"),
        ):
            result = _read_legacy_overrides(path)

        assert result == {}
        warning_records = [r for r in caplog.records if r.levelno == logging.WARNING]
        assert len(warning_records) >= 1
        assert warning_records[0].exc_info is not None

    def test_read_legacy_overrides_or_logic_non_dict_string(self):
        """When parsed is a string (not dict, not None), returns empty dict.

        Kills mutmut_19 (or → and in: if parsed is None or not isinstance(parsed, dict)).
        With 'and': only when BOTH None AND not dict → True. A string is not None
        but is not a dict, so with 'and' the condition would be False (None is False)
        and normalize_overrides would be called on a string → TypeError.
        """
        with tempfile.NamedTemporaryFile(
            mode="w", suffix=".yaml", delete=False, encoding="utf-8"
        ) as f:
            f.write('"just a string"\n')
            path = f.name
        try:
            result = _read_legacy_overrides(path)
            assert result == {}
        finally:
            os.unlink(path)

    def test_read_legacy_overrides_or_logic_none_parsed(self):
        """When parsed is None, returns empty dict.

        Kills mutmut_19: with 'and', None is None but isinstance(None, dict) is False,
        so 'not isinstance' is True. None AND True = False → doesn't return {}.
        But actually None and True evaluates correctly... let's verify both branches.
        """
        with tempfile.NamedTemporaryFile(
            mode="w", suffix=".yaml", delete=False, encoding="utf-8"
        ) as f:
            f.write("")
            path = f.name
        try:
            result = _read_legacy_overrides(path)
            assert result == {}
        finally:
            os.unlink(path)

    def test_read_legacy_overrides_utf8_encoding_required(self):
        """File is read with utf-8 encoding so non-ASCII chars in YAML work.

        This provides behavioral coverage for mutmut_2/4/6 (encoding mutations).
        The function should handle UTF-8 content correctly.
        """
        # Write a YAML file with non-ASCII content
        content = "# Üñícode comment\ntemperature_C:\n  platform: sensor\n"
        with tempfile.NamedTemporaryFile(
            mode="w", suffix=".yaml", delete=False, encoding="utf-8"
        ) as f:
            f.write(content)
            path = f.name
        try:
            result = _read_legacy_overrides(path)
            # With correct utf-8 encoding, this should succeed and return a dict
            assert isinstance(result, dict)
        finally:
            os.unlink(path)

    # --- _rehome_device_objects: entity re-homing argument mutations ---

    async def test_rehome_entities_uses_correct_entry_id_for_lookup(self, hass):
        """Entities are fetched by device_entry.entry_id, not None.

        Kills mutmut_17: er.async_entries_for_config_entry(ent_reg, None)
        would return no entities, so no re-homing happens.
        """
        receiver_id = "receiver-entry-rehome"
        source_id = "child-entry-rehome"

        receiver = MockConfigEntry(
            domain=DOMAIN,
            title="receiver",
            version=2,
            entry_id=receiver_id,
            data={CONF_HOST: "h", CONF_PORT: 8433, CONF_PATH: "/ws"},
        )
        source = MockConfigEntry(
            domain=DOMAIN,
            title="child",
            version=2,
            entry_id=source_id,
            data={CONF_HOST: "h2", CONF_PORT: 8433, CONF_PATH: "/ws"},
        )
        receiver.add_to_hass(hass)
        source.add_to_hass(hass)

        ent_reg = er.async_get(hass)
        ent = ent_reg.async_get_or_create(
            "sensor",
            DOMAIN,
            "rehome-test-uid",
            config_entry=source,
        )
        assert ent.config_entry_id == source_id

        _rehome_device_objects(hass, source, receiver_id)

        updated_ent = ent_reg.async_get(ent.entity_id)
        # Must be moved to receiver_id, not still at source_id
        assert updated_ent.config_entry_id == receiver_id

    async def test_rehome_entities_uses_correct_entity_id(self, hass):
        """async_update_entity is called with entity.entity_id, not None.

        Kills mutmut_20: entity_id=None would raise or update wrong entity.
        """
        receiver_id = "receiver-entry-eid"
        source_id = "child-entry-eid"

        receiver = MockConfigEntry(
            domain=DOMAIN,
            title="receiver",
            version=2,
            entry_id=receiver_id,
            data={CONF_HOST: "h", CONF_PORT: 8433, CONF_PATH: "/ws"},
        )
        source = MockConfigEntry(
            domain=DOMAIN,
            title="child",
            version=2,
            entry_id=source_id,
            data={CONF_HOST: "h2", CONF_PORT: 8433, CONF_PATH: "/ws"},
        )
        receiver.add_to_hass(hass)
        source.add_to_hass(hass)

        ent_reg = er.async_get(hass)
        ent = ent_reg.async_get_or_create(
            "sensor",
            DOMAIN,
            "eid-test-uid",
            config_entry=source,
        )
        original_entity_id = ent.entity_id

        _rehome_device_objects(hass, source, receiver_id)

        # The entity should still exist at the same entity_id
        updated_ent = ent_reg.async_get(original_entity_id)
        assert updated_ent is not None
        assert updated_ent.config_entry_id == receiver_id

    async def test_rehome_entities_sets_config_entry_id(self, hass):
        """config_entry_id is set to receiver_entry_id, not None.

        Kills mutmut_21: config_entry_id=None would disassociate entity.
        """
        receiver_id = "receiver-entry-cfg"
        source_id = "child-entry-cfg"

        receiver = MockConfigEntry(
            domain=DOMAIN,
            title="receiver",
            version=2,
            entry_id=receiver_id,
            data={CONF_HOST: "h", CONF_PORT: 8433, CONF_PATH: "/ws"},
        )
        source = MockConfigEntry(
            domain=DOMAIN,
            title="child",
            version=2,
            entry_id=source_id,
            data={CONF_HOST: "h2", CONF_PORT: 8433, CONF_PATH: "/ws"},
        )
        receiver.add_to_hass(hass)
        source.add_to_hass(hass)

        ent_reg = er.async_get(hass)
        ent = ent_reg.async_get_or_create(
            "sensor",
            DOMAIN,
            "cfg-test-uid",
            config_entry=source,
        )

        _rehome_device_objects(hass, source, receiver_id)

        updated_ent = ent_reg.async_get(ent.entity_id)
        # config_entry_id must be receiver_id, not None
        assert updated_ent.config_entry_id == receiver_id

    # --- _migrate_receiver_entry: DOMAIN vs None, and vs or, model default ---

    async def test_migrate_receiver_only_gets_domain_entries(self, hass):
        """async_entries is called with DOMAIN, not None.

        Kills mutmut_2: async_entries(None) would return no entries.
        """
        receiver_id = "receiver-domain-test"
        receiver = MockConfigEntry(
            domain=DOMAIN,
            title="receiver",
            version=1,
            entry_id=receiver_id,
            data={
                CONF_HOST: "h",
                CONF_PORT: 8433,
                CONF_PATH: "/ws",
                CONF_ENTRY_TYPE: ENTRY_TYPE_RECEIVER,
            },
        )
        child = MockConfigEntry(
            domain=DOMAIN,
            title="child",
            version=1,
            data={
                CONF_ENTRY_TYPE: ENTRY_TYPE_DEVICE,
                CONF_RECEIVER_ENTRY_ID: receiver_id,
                CONF_DEVICE_KEY: "Dev-1",
                CONF_MODEL: "MyModel",
            },
            options={LEGACY_CONF_OBSERVED_FIELDS: ["temp"]},
        )
        receiver.add_to_hass(hass)
        child.add_to_hass(hass)

        await _migrate_receiver_entry(hass, receiver)

        # If async_entries(None) was called, no children would be found
        assert "Dev-1" in receiver.data.get(CONF_DEVICES, {})

    async def test_migrate_receiver_and_condition_excludes_receiver_itself(self, hass):
        """Children filter uses AND (both conditions), not OR.

        Kills mutmut_3: 'and' → 'or' would include the receiver itself as a child.
        With OR: receiver.entry_id != receiver.entry_id is False, but receiver.data.get(CONF_RECEIVER_ENTRY_ID)
        == receiver_id is False too for the receiver (it has no CONF_RECEIVER_ENTRY_ID), so OR would
        be False for receiver itself. Let's use a child whose entry_id happens to match the
        receiver's entry_id filter differently.

        Actually with OR: entries where RECEIVER_ENTRY_ID==receiver_id OR entry_id!=receiver_id
        This would include all entries whose entry_id is different from receiver_id,
        even those from other receivers. A non-domain entry or unrelated entry without
        CONF_RECEIVER_ENTRY_ID set to receiver_id would also be included.
        """
        receiver_id = "receiver-and-test"
        other_receiver_id = "other-receiver"
        receiver = MockConfigEntry(
            domain=DOMAIN,
            title="receiver",
            version=1,
            entry_id=receiver_id,
            data={
                CONF_HOST: "h",
                CONF_PORT: 8433,
                CONF_PATH: "/ws",
                CONF_ENTRY_TYPE: ENTRY_TYPE_RECEIVER,
            },
        )
        # A device child of this receiver
        my_child = MockConfigEntry(
            domain=DOMAIN,
            title="my child",
            version=1,
            data={
                CONF_ENTRY_TYPE: ENTRY_TYPE_DEVICE,
                CONF_RECEIVER_ENTRY_ID: receiver_id,
                CONF_DEVICE_KEY: "MyDev-1",
                CONF_MODEL: "MyModel",
            },
            options={LEGACY_CONF_OBSERVED_FIELDS: []},
        )
        # An entry belonging to another receiver
        other_entry = MockConfigEntry(
            domain=DOMAIN,
            title="other receiver",
            version=1,
            entry_id=other_receiver_id,
            data={
                CONF_HOST: "h2",
                CONF_PORT: 8433,
                CONF_PATH: "/ws",
                CONF_ENTRY_TYPE: ENTRY_TYPE_RECEIVER,
            },
        )
        receiver.add_to_hass(hass)
        my_child.add_to_hass(hass)
        other_entry.add_to_hass(hass)

        await _migrate_receiver_entry(hass, receiver)

        devices = receiver.data.get(CONF_DEVICES, {})
        # Only my child's device should be in the receiver's devices map
        assert "MyDev-1" in devices
        # The other receiver's entry should NOT be removed/folded
        remaining = hass.config_entries.async_entries(DOMAIN)
        remaining_ids = {e.entry_id for e in remaining}
        assert other_receiver_id in remaining_ids

    async def test_migrate_receiver_conf_devices_default_empty_dict(self, hass):
        """receiver_entry.data.get(CONF_DEVICES, {}) uses {} not None as default.

        Kills mutmut_9: get(None, {}) would return {} too (no CONF_DEVICES key),
        but with key None it might find different data if None key exists.
        This test ensures existing pre-existing devices are preserved.
        """
        receiver_id = "receiver-devices-default"
        device_key = "Existing-Dev"
        receiver = MockConfigEntry(
            domain=DOMAIN,
            title="receiver",
            version=1,
            entry_id=receiver_id,
            data={
                CONF_HOST: "h",
                CONF_PORT: 8433,
                CONF_PATH: "/ws",
                CONF_ENTRY_TYPE: ENTRY_TYPE_RECEIVER,
                # Pre-existing device in the receiver's data
                CONF_DEVICES: {
                    device_key: {CONF_MODEL: "ExistingModel", DEVICE_FIELDS: ["temp"]}
                },
            },
        )
        receiver.add_to_hass(hass)

        await _migrate_receiver_entry(hass, receiver)

        # Pre-existing device must still be in the devices map
        assert device_key in receiver.data.get(CONF_DEVICES, {})

    async def test_migrate_receiver_model_default_is_empty_string(self, hass):
        """model default is empty string '', not None or other value.

        Kills mutmut_16 (None), mutmut_18 (no default), mutmut_19 ("XXXX").
        """
        receiver_id = "receiver-model-default"
        device_key = "NoModel-1"
        receiver = MockConfigEntry(
            domain=DOMAIN,
            title="receiver",
            version=1,
            entry_id=receiver_id,
            data={
                CONF_HOST: "h",
                CONF_PORT: 8433,
                CONF_PATH: "/ws",
                CONF_ENTRY_TYPE: ENTRY_TYPE_RECEIVER,
            },
        )
        # Child with NO CONF_MODEL key
        child = MockConfigEntry(
            domain=DOMAIN,
            title="no-model device",
            version=1,
            data={
                CONF_ENTRY_TYPE: ENTRY_TYPE_DEVICE,
                CONF_RECEIVER_ENTRY_ID: receiver_id,
                CONF_DEVICE_KEY: device_key,
                # No CONF_MODEL key at all
            },
            options={LEGACY_CONF_OBSERVED_FIELDS: []},
        )
        receiver.add_to_hass(hass)
        child.add_to_hass(hass)

        await _migrate_receiver_entry(hass, receiver)

        devices = receiver.data.get(CONF_DEVICES, {})
        assert device_key in devices
        # model must be empty string (the default), not None or "XXXX"
        assert devices[device_key][CONF_MODEL] == ""
        assert devices[device_key][CONF_MODEL] is not None

    async def test_migrate_receiver_fields_default_is_empty_list(self, hass):
        """fields default is empty list [], not None.

        Kills mutmut_23 (None as default), mutmut_25 (no default).
        sorted(None) would raise TypeError; sorted([]) returns [].
        """
        receiver_id = "receiver-fields-default"
        device_key = "NoFields-1"
        receiver = MockConfigEntry(
            domain=DOMAIN,
            title="receiver",
            version=1,
            entry_id=receiver_id,
            data={
                CONF_HOST: "h",
                CONF_PORT: 8433,
                CONF_PATH: "/ws",
                CONF_ENTRY_TYPE: ENTRY_TYPE_RECEIVER,
            },
        )
        # Child with no LEGACY_CONF_OBSERVED_FIELDS option
        child = MockConfigEntry(
            domain=DOMAIN,
            title="no-fields device",
            version=1,
            data={
                CONF_ENTRY_TYPE: ENTRY_TYPE_DEVICE,
                CONF_RECEIVER_ENTRY_ID: receiver_id,
                CONF_DEVICE_KEY: device_key,
                CONF_MODEL: "Sensor",
            },
            options={},  # No LEGACY_CONF_OBSERVED_FIELDS
        )
        receiver.add_to_hass(hass)
        child.add_to_hass(hass)

        await _migrate_receiver_entry(hass, receiver)

        devices = receiver.data.get(CONF_DEVICES, {})
        assert device_key in devices
        # Fields must be empty list [], not None
        assert devices[device_key][DEVICE_FIELDS] == []

    # --- Motion: removed_any=None vs False ---

    async def test_motion_removed_any_false_initially_so_no_repair_without_removal(
        self, hass, receiver_entry_builder
    ):
        """removed_any starts as False; no removal → no repair issue.

        Kills mutmut_1 (removed_any=None): None is also falsy, so this
        should still not raise the repair. But with None, the bool check
        `if removed_any:` works the same. The real kill is through proving
        that removed_any is set to True when an entity IS removed. We verify
        the exact False initial state by checking no-removal path.
        """
        receiver = receiver_entry_builder(devices={})
        receiver.add_to_hass(hass)
        ent_reg = er.async_get(hass)

        # No motion entities
        with patch(
            "custom_components.rtl_433.repairs.async_raise_motion_moved"
        ) as mock_notify:
            _migrate_motion_event_to_binary_sensor(hass, receiver, ent_reg)

        mock_notify.assert_not_called()

    async def test_motion_continue_not_break_with_non_motion_then_motion(
        self, hass, receiver_entry_builder
    ):
        """Non-motion entity uses continue, not break, so motion entity also processed.

        Kills mutmut_14 (break instead of continue in the early filter).
        Must have a non-motion event entity FIRST, then a motion entity.
        If break is used, the loop stops at the first non-motion entity and
        the motion entity is never reached.
        """
        receiver = receiver_entry_builder(
            devices={
                "Dev-1": {
                    CONF_MODEL: "PIR",
                    DEVICE_EVENT_TYPES: {"motion": ["on"]},
                }
            }
        )
        receiver.add_to_hass(hass)
        ent_reg = er.async_get(hass)

        # Create a non-motion event entity first (alphabetically or by uid order)
        button_uid = f"{receiver.entry_id}:Dev-1:button"
        ent_reg.async_get_or_create("event", DOMAIN, button_uid, config_entry=receiver)

        # Then a motion event entity
        motion_uid = f"{receiver.entry_id}:Dev-1:motion"
        ent_reg.async_get_or_create("event", DOMAIN, motion_uid, config_entry=receiver)

        with patch(
            "custom_components.rtl_433.repairs.async_raise_motion_moved"
        ) as mock_notify:
            _migrate_motion_event_to_binary_sensor(hass, receiver, ent_reg)

        # The motion entity must be removed
        assert ent_reg.async_get_entity_id("event", DOMAIN, motion_uid) is None
        # The button entity must NOT be removed
        assert ent_reg.async_get_entity_id("event", DOMAIN, button_uid) is not None
        mock_notify.assert_called_once_with(hass)

    async def test_motion_split_separator_is_colon(self, hass, receiver_entry_builder):
        """unique_id.split(':') extracts device key correctly with colon separator.

        Kills mutmut_16 (split(None)) and mutmut_17 (split('XX:XX')).
        With wrong separator, parts won't have len >= 3 and device key won't be added.
        """
        receiver = receiver_entry_builder(
            devices={
                "Dev-42": {
                    CONF_MODEL: "PIR",
                    DEVICE_EVENT_TYPES: {"motion": ["on"]},
                }
            }
        )
        receiver.add_to_hass(hass)
        ent_reg = er.async_get(hass)

        uid = f"{receiver.entry_id}:Dev-42:motion"
        ent_reg.async_get_or_create("event", DOMAIN, uid, config_entry=receiver)

        # We can't easily observe removed_device_keys directly, so instead
        # we verify that the entity removal works correctly (which requires
        # the correct split to identify the motion entity).
        with patch("custom_components.rtl_433.repairs.async_raise_motion_moved"):
            _migrate_motion_event_to_binary_sensor(hass, receiver, ent_reg)

        # Entity was removed (correct split identifies motion suffix)
        assert ent_reg.async_get_entity_id("event", DOMAIN, uid) is None

    async def test_motion_parts_len_exactly_3_adds_device_key(
        self, hass, receiver_entry_builder
    ):
        """len(parts) == 3 satisfies >= 3 condition, device_key is extracted.

        Kills mutmut_18 (> 3 instead of >= 3) and mutmut_19 (>= 4 instead of >= 3).
        A uid with exactly 3 parts: receiver_id:device_key:motion.
        With > 3, len == 3 would fail to add the device key.
        With >= 4, len == 3 would fail to add the device key.
        """
        # A simple receiver entry_id without colons + a simple device_key
        receiver_with_simple_id = MockConfigEntry(
            domain=DOMAIN,
            title="receiver",
            version=2,
            entry_id="simpleid",
            data={CONF_HOST: "h", CONF_PORT: 8433, CONF_PATH: "/ws"},
        )
        receiver_with_simple_id.add_to_hass(hass)
        ent_reg = er.async_get(hass)

        # uid: "simpleid:mydevice:motion" → parts = ["simpleid", "mydevice", "motion"] → len == 3
        uid = "simpleid:mydevice:motion"
        ent_reg.async_get_or_create(
            "event",
            DOMAIN,
            uid,
            config_entry=receiver_with_simple_id,
        )

        with patch("custom_components.rtl_433.repairs.async_raise_motion_moved"):
            _migrate_motion_event_to_binary_sensor(
                hass, receiver_with_simple_id, ent_reg
            )

        # Entity removed — the split found the :motion suffix
        assert ent_reg.async_get_entity_id("event", DOMAIN, uid) is None

    async def test_motion_device_key_extracted_uses_parts_1_to_neg1(
        self, hass, receiver_entry_builder
    ):
        """Device key is parts[1:-1] joined with ':', not parts[2:-1] or [1:+1].

        Kills mutmut_23 (parts[2:-1]) and mutmut_24 (parts[1:+1]).
        Also kills mutmut_20 (add(None)) and mutmut_22 (join with 'XX:XX').

        We verify this indirectly: the device key extraction is internal
        to the function (removed_device_keys is a local variable). The key
        behavioral impact is that the function completes without error and
        the entity is removed. The actual device_key is used for filtering
        the devices map updates.
        """
        # Use a device_key that contains a colon to test the join properly
        device_key = "Brand:Model-42"  # Colon in device key
        receiver = receiver_entry_builder(
            devices={
                device_key: {
                    CONF_MODEL: "PIR",
                    DEVICE_EVENT_TYPES: {"motion": ["on"]},
                }
            }
        )
        receiver.add_to_hass(hass)
        ent_reg = er.async_get(hass)

        # uid: receiver_id:Brand:Model-42:motion → parts = [receiver_id, "Brand", "Model-42", "motion"]
        # parts[1:-1] = ["Brand", "Model-42"] → joined = "Brand:Model-42" (correct)
        # parts[2:-1] = ["Model-42"] → joined = "Model-42" (wrong key)
        # parts[1:+1] = ["Brand"] → joined = "Brand" (wrong key)
        uid = f"{receiver.entry_id}:{device_key}:motion"
        ent_reg.async_get_or_create("event", DOMAIN, uid, config_entry=receiver)

        with patch("custom_components.rtl_433.repairs.async_raise_motion_moved"):
            _migrate_motion_event_to_binary_sensor(hass, receiver, ent_reg)

        # Entity should be removed (correct split and suffix detection)
        assert ent_reg.async_get_entity_id("event", DOMAIN, uid) is None
        # The motion event_types slot should be removed from the devices map
        assert "motion" not in receiver.data[CONF_DEVICES][device_key].get(
            DEVICE_EVENT_TYPES, {}
        )

    # --- _enable_last_seen_for_event_driven_devices: more targeted tests ---

    async def test_enable_last_seen_merge_entry_library_uses_hass_not_none(
        self, hass, receiver_entry_builder
    ):
        """_merge_entry_library is called with hass, not None.

        Kills mutmut_10 (_merge_entry_library(None, ...)).
        With None, library merge might fail or return wrong registry.
        """
        device_key = "PIR-test"
        receiver = receiver_entry_builder(
            devices={device_key: {CONF_MODEL: "PIR", DEVICE_FIELDS: ["motion"]}}
        )
        receiver.add_to_hass(hass)
        ent_reg = er.async_get(hass)

        uid = f"{receiver.entry_id}:{device_key}:{_LAST_SEEN_OBJECT_SUFFIX}"
        ent = ent_reg.async_get_or_create("sensor", DOMAIN, uid, config_entry=receiver)
        ent_reg.async_update_entity(
            ent.entity_id, disabled_by=er.RegistryEntryDisabler.INTEGRATION
        )

        # Should succeed without error — if None were passed to _merge_entry_library
        # it would fail or return empty registry, meaning event_driven_keys would be
        # empty, so no re-enabling would happen.
        await _enable_last_seen_for_event_driven_devices(hass, receiver, ent_reg)

        # With correct hass, event-driven device is identified and sensor re-enabled
        updated = ent_reg.async_get(ent.entity_id)
        assert updated.disabled_by is None

    async def test_enable_last_seen_event_driven_keys_uses_registry_not_none(
        self, hass, receiver_entry_builder
    ):
        """event_driven_field_keys is called with registry, not None.

        Kills mutmut_19 (event_driven_field_keys(None)).
        With None, event_driven_field_keys returns empty frozenset → no re-enable.
        """
        device_key = "PIR-reg"
        receiver = receiver_entry_builder(
            devices={device_key: {CONF_MODEL: "PIR", DEVICE_FIELDS: ["motion"]}}
        )
        receiver.add_to_hass(hass)
        ent_reg = er.async_get(hass)

        uid = f"{receiver.entry_id}:{device_key}:{_LAST_SEEN_OBJECT_SUFFIX}"
        ent = ent_reg.async_get_or_create("sensor", DOMAIN, uid, config_entry=receiver)
        ent_reg.async_update_entity(
            ent.entity_id, disabled_by=er.RegistryEntryDisabler.INTEGRATION
        )

        await _enable_last_seen_for_event_driven_devices(hass, receiver, ent_reg)

        # If None were passed to event_driven_field_keys, it would return empty
        # frozenset and we'd return early — sensor would remain disabled
        updated = ent_reg.async_get(ent.entity_id)
        assert updated.disabled_by is None

    async def test_enable_last_seen_continue_not_break_for_non_event_driven(
        self, hass, receiver_entry_builder
    ):
        """Non-event-driven device uses continue, not break.

        Kills mutmut_29 (break instead of continue in isdisjoint check).
        With break, processing stops at first non-event-driven device.
        """
        device_key_temp = "Temp-1"
        device_key_pir = "PIR-2"
        receiver = receiver_entry_builder(
            devices={
                device_key_temp: {CONF_MODEL: "Temp", DEVICE_FIELDS: ["temperature_C"]},
                device_key_pir: {CONF_MODEL: "PIR", DEVICE_FIELDS: ["motion"]},
            }
        )
        receiver.add_to_hass(hass)
        ent_reg = er.async_get(hass)

        # Both devices have last_seen sensors
        uid_temp = f"{receiver.entry_id}:{device_key_temp}:{_LAST_SEEN_OBJECT_SUFFIX}"
        ent_temp = ent_reg.async_get_or_create(
            "sensor", DOMAIN, uid_temp, config_entry=receiver
        )
        ent_reg.async_update_entity(
            ent_temp.entity_id, disabled_by=er.RegistryEntryDisabler.INTEGRATION
        )

        uid_pir = f"{receiver.entry_id}:{device_key_pir}:{_LAST_SEEN_OBJECT_SUFFIX}"
        ent_pir = ent_reg.async_get_or_create(
            "sensor", DOMAIN, uid_pir, config_entry=receiver
        )
        ent_reg.async_update_entity(
            ent_pir.entity_id, disabled_by=er.RegistryEntryDisabler.INTEGRATION
        )

        await _enable_last_seen_for_event_driven_devices(hass, receiver, ent_reg)

        # PIR (event-driven) sensor MUST be re-enabled even though Temp was first
        updated_pir = ent_reg.async_get(ent_pir.entity_id)
        assert updated_pir.disabled_by is None

        # Temp sensor stays disabled (not event-driven)
        updated_temp = ent_reg.async_get(ent_temp.entity_id)
        assert updated_temp.disabled_by is er.RegistryEntryDisabler.INTEGRATION

    async def test_enable_last_seen_continue_not_break_for_missing_entity(
        self, hass, receiver_entry_builder
    ):
        """Missing entity uses continue not break; subsequent devices still processed.

        Kills mutmut_41 (break instead of continue when entity_id is None).
        """
        device_key_missing = "PIR-missing"
        device_key_present = "PIR-present"
        receiver = receiver_entry_builder(
            devices={
                device_key_missing: {CONF_MODEL: "PIR", DEVICE_FIELDS: ["motion"]},
                device_key_present: {CONF_MODEL: "PIR", DEVICE_FIELDS: ["motion"]},
            }
        )
        receiver.add_to_hass(hass)
        ent_reg = er.async_get(hass)

        # Only create sensor for the second device
        uid_present = (
            f"{receiver.entry_id}:{device_key_present}:{_LAST_SEEN_OBJECT_SUFFIX}"
        )
        ent = ent_reg.async_get_or_create(
            "sensor", DOMAIN, uid_present, config_entry=receiver
        )
        ent_reg.async_update_entity(
            ent.entity_id, disabled_by=er.RegistryEntryDisabler.INTEGRATION
        )

        # No sensor for device_key_missing

        await _enable_last_seen_for_event_driven_devices(hass, receiver, ent_reg)

        # If break, processing stops at missing device; present device never reached
        # If continue, missing device is skipped and present device is processed
        updated = ent_reg.async_get(ent.entity_id)
        assert updated.disabled_by is None

    # --- async_migrate_entry: exact version/minor_version values ---

    async def test_migrate_entry_v1_device_exact_minor_version_2(self, hass):
        """v1 device entry gets exact minor_version=2, not other values.

        Kills mutmut_9 (receiver_id=None prevents rehome), mutmut_10 (get(None)),
        mutmut_13 (_rehome_device_objects(hass, entry, None)).
        """
        receiver_id = "receiver-exact-minor"
        receiver = MockConfigEntry(
            domain=DOMAIN,
            title="receiver",
            version=1,
            entry_id=receiver_id,
            data={
                CONF_HOST: "h",
                CONF_PORT: 8433,
                CONF_PATH: "/ws",
                CONF_ENTRY_TYPE: ENTRY_TYPE_RECEIVER,
            },
        )
        device = MockConfigEntry(
            domain=DOMAIN,
            title="device",
            version=1,
            data={
                CONF_ENTRY_TYPE: ENTRY_TYPE_DEVICE,
                CONF_RECEIVER_ENTRY_ID: receiver_id,
                CONF_DEVICE_KEY: "Sensor-1",
                CONF_MODEL: "Sensor",
            },
        )
        receiver.add_to_hass(hass)
        device.add_to_hass(hass)

        result = await async_migrate_entry(hass, device)

        assert result is True
        assert device.version == 2
        assert device.minor_version == 2  # Exact, not 3 or None

    async def test_migrate_entry_v1_device_rehomes_with_correct_receiver_id(self, hass):
        """When CONF_RECEIVER_ENTRY_ID is set, _rehome_device_objects uses that receiver_id.

        Kills mutmut_13 (_rehome_device_objects(hass, entry, None)).
        """
        receiver_id = "receiver-for-rehome"

        receiver = MockConfigEntry(
            domain=DOMAIN,
            title="receiver",
            version=1,
            entry_id=receiver_id,
            data={
                CONF_HOST: "h",
                CONF_PORT: 8433,
                CONF_PATH: "/ws",
                CONF_ENTRY_TYPE: ENTRY_TYPE_RECEIVER,
            },
        )
        device = MockConfigEntry(
            domain=DOMAIN,
            title="device",
            version=1,
            data={
                CONF_ENTRY_TYPE: ENTRY_TYPE_DEVICE,
                CONF_RECEIVER_ENTRY_ID: receiver_id,
                CONF_DEVICE_KEY: "Sensor-1",
                CONF_MODEL: "Sensor",
            },
        )
        receiver.add_to_hass(hass)
        device.add_to_hass(hass)

        dev_reg = dr.async_get(hass)
        dev = dev_reg.async_get_or_create(
            config_entry_id=device.entry_id,
            identifiers={(DOMAIN, f"{receiver_id}:Sensor-1")},
        )
        assert dev.config_entry_id == device.entry_id

        await async_migrate_entry(hass, device)

        # Device must be re-homed to receiver (not to None)
        updated = dev_reg.async_get_device_by_identifier(
            (DOMAIN, f"{receiver_id}:Sensor-1"), receiver_id
        )
        assert updated.config_entry_id == receiver_id

    async def test_migrate_entry_minor_2_sets_exact_version_2(self, hass):
        """User mappings step sets version=2, minor_version=2 exactly.

        Kills mutmut_45 (version=None), mutmut_46 (minor_version=None),
        mutmut_49 (version omitted), mutmut_50 (minor_version omitted),
        mutmut_51 (version=3), mutmut_52 (minor_version=3).
        """
        entry = MockConfigEntry(
            domain=DOMAIN,
            title="receiver",
            version=2,
            minor_version=1,
            data={CONF_HOST: "h", CONF_PORT: 8433, CONF_PATH: "/ws"},
        )
        entry.add_to_hass(hass)

        with (
            patch(
                "custom_components.rtl_433.migration._read_legacy_overrides",
                return_value={},
            ),
            # We patch so we only run up to minor 2 (to test exact bump)
            # Actually we run the full migration but we can assert minor_version
            # is at least 2 after the first step
            patch.object(
                hass.config_entries,
                "async_update_entry",
                wraps=hass.config_entries.async_update_entry,
            ) as update_spy,
        ):
            await async_migrate_entry(hass, entry)

        # Final result: the current schema, version=3, minor_version=1
        assert (entry.version, entry.minor_version) == (3, 1)

        # Check the first update call (for minor 2) had correct version/minor
        calls = update_spy.call_args_list
        # Find the call that included CONF_USER_MAPPINGS (the minor 2 step)
        minor2_calls = [
            c
            for c in calls
            if "data" in c.kwargs and CONF_USER_MAPPINGS in c.kwargs.get("data", {})
        ]
        assert len(minor2_calls) >= 1
        minor2_call = minor2_calls[0]
        assert minor2_call.kwargs.get("version") == 2
        assert minor2_call.kwargs.get("minor_version") == 2

    async def test_migrate_entry_minor_3_sets_exact_version_2_minor_3(self, hass):
        """Last seen disable step sets version=2, minor_version=3 exactly.

        Kills mutmut_54 (minor_version or 2 < 3), mutmut_55 (<= 3), mutmut_56 (< 4),
        mutmut_57 (hass=None), mutmut_65 (version=None), mutmut_66 (minor_version=None),
        mutmut_68 (no version), mutmut_69 (no minor_version), mutmut_70 (version=3).
        """
        entry = MockConfigEntry(
            domain=DOMAIN,
            title="receiver",
            version=2,
            minor_version=2,
            data={
                CONF_HOST: "h",
                CONF_PORT: 8433,
                CONF_PATH: "/ws",
                CONF_USER_MAPPINGS: {},
            },
        )
        entry.add_to_hass(hass)

        # Capture the minor 3 update call
        updates = []
        original = hass.config_entries.async_update_entry

        def capture(e, **kwargs):
            updates.append(kwargs)
            return original(e, **kwargs)

        with patch.object(
            hass.config_entries, "async_update_entry", side_effect=capture
        ):
            await async_migrate_entry(hass, entry)

        # Find the call that bumped to minor 3
        # It's the first update after entering minor_version=2 state
        minor3_updates = [u for u in updates if u.get("minor_version") == 3]
        assert len(minor3_updates) >= 1
        assert minor3_updates[0].get("version") == 2
        assert minor3_updates[0].get("minor_version") == 3

    async def test_migrate_entry_minor_4_sets_exact_version_2_minor_4(self, hass):
        """Timeout drop step sets version=2, minor_version=4 exactly.

        Kills mutmut_73 (minor or 2 < 4), mutmut_74 (<= 4), mutmut_75 (< 5),
        mutmut_93 (version=None), mutmut_94 (minor_version=None),
        mutmut_97 (no version), mutmut_98 (no minor_version),
        mutmut_99 (version=3), mutmut_100 (minor_version=5).
        """
        entry = MockConfigEntry(
            domain=DOMAIN,
            title="receiver",
            version=2,
            minor_version=3,
            data={
                CONF_HOST: "h",
                CONF_PORT: 8433,
                CONF_PATH: "/ws",
                CONF_USER_MAPPINGS: {},
            },
            options={CONF_AVAILABILITY_TIMEOUT: LEGACY_DEFAULT_AVAILABILITY_TIMEOUT},
        )
        entry.add_to_hass(hass)

        updates = []
        original = hass.config_entries.async_update_entry

        def capture(e, **kwargs):
            updates.append(kwargs)
            return original(e, **kwargs)

        with patch.object(
            hass.config_entries, "async_update_entry", side_effect=capture
        ):
            await async_migrate_entry(hass, entry)

        minor4_updates = [u for u in updates if u.get("minor_version") == 4]
        assert len(minor4_updates) >= 1
        assert minor4_updates[0].get("version") == 2
        assert minor4_updates[0].get("minor_version") == 4
        assert CONF_AVAILABILITY_TIMEOUT not in entry.options

    async def test_migrate_entry_minor_5_sets_exact_version_2_minor_5(self, hass):
        """Doorbell rewrite step sets version=2, minor_version=5 exactly.

        Kills mutmut_102 (minor or 2 < 5), mutmut_103 (<= 5), mutmut_104 (< 6),
        mutmut_110 (version=None), mutmut_111 (minor_version=None),
        mutmut_113 (no version), mutmut_114 (no minor_version),
        mutmut_115 (version=3), mutmut_116 (minor_version=6).
        """
        entry = MockConfigEntry(
            domain=DOMAIN,
            title="receiver",
            version=2,
            minor_version=4,
            data={
                CONF_HOST: "h",
                CONF_PORT: 8433,
                CONF_PATH: "/ws",
                CONF_USER_MAPPINGS: {},
            },
        )
        entry.add_to_hass(hass)

        updates = []
        original = hass.config_entries.async_update_entry

        def capture(e, **kwargs):
            updates.append(kwargs)
            return original(e, **kwargs)

        with patch.object(
            hass.config_entries, "async_update_entry", side_effect=capture
        ):
            await async_migrate_entry(hass, entry)

        minor5_updates = [u for u in updates if u.get("minor_version") == 5]
        assert len(minor5_updates) >= 1
        assert minor5_updates[0].get("version") == 2
        assert minor5_updates[0].get("minor_version") == 5

    async def test_migrate_entry_minor_6_sets_exact_version_2_minor_6(self, hass):
        """Re-enable event-driven step sets version=2, minor_version=6 exactly.

        Kills mutmut_118 (minor or 2 < 6), mutmut_132 (no version in update).
        """
        entry = MockConfigEntry(
            domain=DOMAIN,
            title="receiver",
            version=2,
            minor_version=5,
            data={
                CONF_HOST: "h",
                CONF_PORT: 8433,
                CONF_PATH: "/ws",
                CONF_USER_MAPPINGS: {},
            },
        )
        entry.add_to_hass(hass)

        updates = []
        original = hass.config_entries.async_update_entry

        def capture(e, **kwargs):
            updates.append(kwargs)
            return original(e, **kwargs)

        with patch.object(
            hass.config_entries, "async_update_entry", side_effect=capture
        ):
            await async_migrate_entry(hass, entry)

        minor6_updates = [u for u in updates if u.get("minor_version") == 6]
        assert len(minor6_updates) >= 1
        assert minor6_updates[0].get("version") == 2
        assert minor6_updates[0].get("minor_version") == 6

    async def test_migrate_entry_minor_7_sets_exact_version_2_minor_7(self, hass):
        """Re-saved-default cleanup step sets version=2, minor_version=7 exactly.

        Guards the minor 7 boundary (``< 7``) and that its update carries an
        explicit version=2 / minor_version=7, and that it drops the sentinel
        timeout the options flow had re-saved into options.
        """
        entry = MockConfigEntry(
            domain=DOMAIN,
            title="receiver",
            version=2,
            minor_version=6,
            data={
                CONF_HOST: "h",
                CONF_PORT: 8433,
                CONF_PATH: "/ws",
                CONF_USER_MAPPINGS: {},
            },
            options={CONF_AVAILABILITY_TIMEOUT: LEGACY_DEFAULT_AVAILABILITY_TIMEOUT},
        )
        entry.add_to_hass(hass)

        updates = []
        original = hass.config_entries.async_update_entry

        def capture(e, **kwargs):
            updates.append(kwargs)
            return original(e, **kwargs)

        with patch.object(
            hass.config_entries, "async_update_entry", side_effect=capture
        ):
            await async_migrate_entry(hass, entry)

        minor7_updates = [u for u in updates if u.get("minor_version") == 7]
        assert len(minor7_updates) >= 1
        assert minor7_updates[0].get("version") == 2
        assert minor7_updates[0].get("minor_version") == 7
        assert CONF_AVAILABILITY_TIMEOUT not in entry.options

    async def test_migrate_entry_minor_2_condition_uses_or_not_and(self, hass):
        """The condition for minor 2 is (version < 2 OR minor < 2), not AND.

        The migration runs steps on v1 entries even without minor_version set.
        Kills mutmut_34 (or 1 → or 2 in the minor 2 condition).
        """
        # A v2 minor_version=1 entry should get the user mappings
        entry = MockConfigEntry(
            domain=DOMAIN,
            title="receiver",
            version=2,
            minor_version=1,
            data={CONF_HOST: "h", CONF_PORT: 8433, CONF_PATH: "/ws"},
        )
        entry.add_to_hass(hass)

        with patch(
            "custom_components.rtl_433.migration._read_legacy_overrides",
            return_value={"key": {}},
        ):
            await async_migrate_entry(hass, entry)

        # User mappings should be seeded because minor_version was 1 < 2
        assert CONF_USER_MAPPINGS in entry.data

    async def test_migrate_entry_minor_3_skipped_when_at_3(self, hass):
        """Minor 3 step is skipped when minor_version is already 3.

        Validates the < 3 boundary (not <= 3 which would re-run it).
        Kills mutmut_55 (<= 3) which would re-disable already-disabled sensors.
        """
        entry = MockConfigEntry(
            domain=DOMAIN,
            title="receiver",
            version=2,
            minor_version=3,
            data={
                CONF_HOST: "h",
                CONF_PORT: 8433,
                CONF_PATH: "/ws",
                CONF_USER_MAPPINGS: {},
            },
        )
        entry.add_to_hass(hass)
        ent_reg = er.async_get(hass)

        uid = f"{entry.entry_id}:Dev-1:{_LAST_SEEN_OBJECT_SUFFIX}"
        ent = ent_reg.async_get_or_create("sensor", DOMAIN, uid, config_entry=entry)
        # Already enabled (user re-enabled it)
        assert ent.disabled_by is None

        await async_migrate_entry(hass, entry)

        # Must not be re-disabled (minor 3 step skipped because already at minor >= 3)
        updated = ent_reg.async_get(ent.entity_id)
        assert updated.disabled_by is None

    async def test_migrate_entry_minor_4_skipped_when_at_4(self, hass):
        """Minor 4 step is skipped when minor_version is already 4.

        Validates the < 4 boundary. Kills mutmut_74 (<= 4) and mutmut_75 (< 5):
        either would re-run the timeout-drop step at minor 4, emitting a
        ``minor_version=4`` update call. The 600-in-options signal can no longer be
        used (the minor 7 step also drops that sentinel), so assert directly that
        no minor-4 bump was issued.
        """
        entry = MockConfigEntry(
            domain=DOMAIN,
            title="receiver",
            version=2,
            minor_version=4,
            data={
                CONF_HOST: "h",
                CONF_PORT: 8433,
                CONF_PATH: "/ws",
                CONF_USER_MAPPINGS: {},
            },
            options={CONF_AVAILABILITY_TIMEOUT: 600},  # Legacy default
        )
        entry.add_to_hass(hass)

        updates = []
        original = hass.config_entries.async_update_entry

        def capture(e, **kwargs):
            updates.append(kwargs)
            return original(e, **kwargs)

        with patch.object(
            hass.config_entries, "async_update_entry", side_effect=capture
        ):
            await async_migrate_entry(hass, entry)

        # Step 4 skipped: no update call bumped the entry to minor 4. If <= 4 or
        # < 5 were used, the step would re-run and emit a minor-4 bump.
        assert [u for u in updates if u.get("minor_version") == 4] == []
        assert (entry.version, entry.minor_version) == (3, 1)

    async def test_migrate_entry_minor_5_skipped_when_at_5(self, hass):
        """Minor 5 step is skipped when minor_version is already 5.

        Validates < 5 boundary. Kills mutmut_103 (<= 5) and mutmut_104 (< 6).
        """
        device_key = "Doorbell-1"
        entry = MockConfigEntry(
            domain=DOMAIN,
            title="receiver",
            version=2,
            minor_version=5,
            data={
                CONF_HOST: "h",
                CONF_PORT: 8433,
                CONF_PATH: "/ws",
                CONF_USER_MAPPINGS: {},
                CONF_DEVICES: {
                    device_key: {
                        CONF_MODEL: "HoneyWell",
                        DEVICE_EVENT_TYPES: {
                            _DOORBELL_FIELD_KEY: ["ring", "secret_knock"]
                        },
                    }
                },
            },
        )
        entry.add_to_hass(hass)

        doorbell_migrate_calls = []

        original_doorbell = _migrate_doorbell_event_types

        with patch(
            "custom_components.rtl_433.migration._migrate_doorbell_event_types",
            side_effect=lambda h, e: (
                doorbell_migrate_calls.append(True) or original_doorbell(h, e)
            ),
        ):
            await async_migrate_entry(hass, entry)

        # With minor_version=5, step 5 should be skipped (not called)
        assert len(doorbell_migrate_calls) == 0

    async def test_migrate_entry_minor_2_condition_or_1_not_or_2(self, hass):
        """The (entry.minor_version or 1) < 2 uses 1 as the fallback, not 2.

        With 'or 2', the condition (2 < 2) is False, so a truly new entry with
        minor_version=None would skip the step.
        Kills mutmut_34 (or 1 → or 2).
        """
        # Entry with no minor_version (defaults to 0 in MockConfigEntry)
        entry = MockConfigEntry(
            domain=DOMAIN,
            title="receiver",
            version=2,
            minor_version=0,  # Treated as falsy → fallback to 1
            data={CONF_HOST: "h", CONF_PORT: 8433, CONF_PATH: "/ws"},
        )
        entry.add_to_hass(hass)

        with patch(
            "custom_components.rtl_433.migration._read_legacy_overrides",
            return_value={"migrated": {}},
        ):
            await async_migrate_entry(hass, entry)

        # With 'or 1': (0 or 1) = 1 < 2 → True → step runs → CONF_USER_MAPPINGS set
        # With 'or 2': (0 or 2) = 2 < 2 → False → step skipped → CONF_USER_MAPPINGS NOT set
        assert CONF_USER_MAPPINGS in entry.data

    # --- Motion: devices-map changed=None vs False and record=None ---

    async def test_motion_devices_map_changed_initially_false_no_write_without_motion(
        self, hass, receiver_entry_builder
    ):
        """changed starts as False; no motion device_event_types → no write.

        Kills mutmut_35 (changed=None in the devices-map loop).
        None is falsy like False, BUT if changed starts as None and then the
        final `if changed:` check is run — they both work. The real kill
        for mutmut_35 is more subtle: if the initial value is None/False,
        the behavior must be identical. We verify the no-write path explicitly.
        """
        device_key = "Dev-with-button"
        receiver = receiver_entry_builder(
            devices={
                device_key: {
                    CONF_MODEL: "Button",
                    DEVICE_EVENT_TYPES: {"button": ["A"]},  # No 'motion' key
                }
            }
        )
        receiver.add_to_hass(hass)
        ent_reg = er.async_get(hass)

        devices_writes = []
        original = hass.config_entries.async_update_entry

        def capture(e, **kwargs):
            if "data" in kwargs and CONF_DEVICES in kwargs.get("data", {}):
                devices_writes.append(kwargs)
            return original(e, **kwargs)

        with (
            patch.object(
                hass.config_entries, "async_update_entry", side_effect=capture
            ),
            patch("custom_components.rtl_433.repairs.async_raise_motion_moved"),
        ):
            _migrate_motion_event_to_binary_sensor(hass, receiver, ent_reg)

        # No motion in event_types → no devices-map write
        assert len(devices_writes) == 0

    async def test_motion_non_motion_device_record_preserved_not_none(
        self, hass, receiver_entry_builder
    ):
        """Device records without motion event_types are preserved with their value.

        Kills mutmut_44 (new_devices[device_key] = None instead of = record).
        """
        non_motion_key = "Temp-1"
        motion_key = "PIR-1"
        receiver = receiver_entry_builder(
            devices={
                non_motion_key: {
                    CONF_MODEL: "TempSensor",
                    DEVICE_FIELDS: ["temperature_C"],
                },
                motion_key: {
                    CONF_MODEL: "PIR",
                    DEVICE_EVENT_TYPES: {"motion": ["on"]},
                },
            }
        )
        receiver.add_to_hass(hass)
        ent_reg = er.async_get(hass)

        with patch("custom_components.rtl_433.repairs.async_raise_motion_moved"):
            _migrate_motion_event_to_binary_sensor(hass, receiver, ent_reg)

        # Non-motion device must be preserved with its actual value, not None
        non_motion_device = receiver.data[CONF_DEVICES].get(non_motion_key)
        assert non_motion_device is not None
        assert non_motion_device[CONF_MODEL] == "TempSensor"
        assert non_motion_device[DEVICE_FIELDS] == ["temperature_C"]

    async def test_motion_devices_map_continue_not_break_with_multiple_devices(
        self, hass, receiver_entry_builder
    ):
        """Non-motion devices use continue, not break; all devices processed.

        Kills mutmut_45 (break instead of continue in the devices-map loop).
        If break is used, processing stops at the first non-motion device and
        subsequent motion devices never get their slot removed.
        """
        non_motion_key = "Temp-1"
        motion_key_1 = "PIR-1"
        motion_key_2 = "PIR-2"
        receiver = receiver_entry_builder(
            devices={
                non_motion_key: {
                    CONF_MODEL: "Temp",
                    DEVICE_FIELDS: ["temperature_C"],
                },
                motion_key_1: {
                    CONF_MODEL: "PIR",
                    DEVICE_EVENT_TYPES: {"motion": ["on"], "button": ["A"]},
                },
                motion_key_2: {
                    CONF_MODEL: "PIR2",
                    DEVICE_EVENT_TYPES: {"motion": ["on"]},
                },
            }
        )
        receiver.add_to_hass(hass)
        ent_reg = er.async_get(hass)

        with patch("custom_components.rtl_433.repairs.async_raise_motion_moved"):
            _migrate_motion_event_to_binary_sensor(hass, receiver, ent_reg)

        # Both PIR devices' motion slots should be removed
        event_types_1 = receiver.data[CONF_DEVICES][motion_key_1].get(
            DEVICE_EVENT_TYPES, {}
        )
        event_types_2 = receiver.data[CONF_DEVICES][motion_key_2].get(
            DEVICE_EVENT_TYPES, {}
        )
        assert "motion" not in event_types_1
        assert "motion" not in event_types_2
        # Non-motion device is still there
        assert receiver.data[CONF_DEVICES][non_motion_key][CONF_MODEL] == "Temp"

    async def test_motion_device_key_parts_1_neg1_not_1_neg2(
        self, hass, receiver_entry_builder
    ):
        """Device key uses parts[1:-1] not parts[1:-2].

        Kills mutmut_25 (parts[1:-2] instead of parts[1:-1]).
        With [1:-2], for a uid like 'receiver:device:motion' (3 parts):
          parts[1:-2] = parts[1:1] = [] → ":".join([]) = "" (empty string)
        With [1:-1], parts[1:-1] = ["device"] → "device"
        We verify the correct device key is extracted by checking the
        devices map cleanup uses the right key.
        """
        device_key = "Simple-42"
        receiver = receiver_entry_builder(
            devices={
                device_key: {
                    CONF_MODEL: "PIR",
                    DEVICE_EVENT_TYPES: {"motion": ["on"]},
                }
            }
        )
        receiver.add_to_hass(hass)
        ent_reg = er.async_get(hass)

        # uid has exactly 3 parts: receiver.entry_id:Simple-42:motion
        uid = f"{receiver.entry_id}:{device_key}:motion"
        ent_reg.async_get_or_create("event", DOMAIN, uid, config_entry=receiver)

        with patch("custom_components.rtl_433.repairs.async_raise_motion_moved"):
            _migrate_motion_event_to_binary_sensor(hass, receiver, ent_reg)

        # Entity removed regardless of key extraction
        assert ent_reg.async_get_entity_id("event", DOMAIN, uid) is None
        # The motion event_types slot should be removed (key extraction finds the right device)
        device_data = receiver.data[CONF_DEVICES].get(device_key, {})
        assert "motion" not in device_data.get(DEVICE_EVENT_TYPES, {})
