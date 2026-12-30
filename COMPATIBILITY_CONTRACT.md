# rtl_433 Identity Contract

**Status: FROZEN.** Existing installs have config entries, entities and devices
stored in Home Assistant's registries under the formats below. Changing a format
without a migration orphans those records: users lose entity history, renamed
`entity_id`s, dashboards and automations.

`tests/test_migration_roundtrip.py` guards this document. Code is cited by symbol
rather than by line number so the references do not drift.

---

## 1. Config-entry version and migration ladder

`Rtl433ConfigFlow` (`config_flow.py`) declares the current schema, and new entries
are created at it:

```python
VERSION = 3
MINOR_VERSION = 1
```

A version 3 entry is a **location**: it owns the adopted devices, the ignore list,
the user mappings and the availability settings, and has no `unique_id`. Its
rtl_433 server is a **receiver** config subentry (`subentry_type="receiver"`), which
owns the connection target, `manage_settings`, `initial_frequency`, and the server's
`unique_id` (`hub:{host}:{port}`, or a stable radio id). The format allows several
receivers per location. This version creates one, and `async_setup_entry` refuses an
entry that has any other number.

### Invariants

- Migrations are **monotonic and non-destructive**: each step is guarded and only
  moves forward.
- **No migration may downgrade.** A future schema (`version > 3`) is rejected by
  returning `False` rather than mutating the entry.

### `async_migrate_entry` ladder (`migration.py`)

**Version 1 → 2**: the 0.1.0 per-device-entry model → the receiver model.

- A legacy **device** entry (`CONF_ENTRY_TYPE == ENTRY_TYPE_DEVICE`) re-homes its
  registry objects to the parent receiver (`CONF_RECEIVER_ENTRY_ID`), then moves to
  `version=2, minor_version=2`. The receiver later folds and removes it.
- A **receiver** entry consolidates all child device entries into
  `entry.data[CONF_DEVICES]` (`_migrate_receiver_entry`), re-homing their registry
  objects before removal, then falls through the minor ladder.

Either ordering converges on the same result.

**Minor versions** — each step is guarded by `(entry.minor_version or 1) < N`:

| Minor | Step |
|---|---|
| 2 | Seed `entry.data[CONF_USER_MAPPINGS]` from any legacy `<config>/rtl_433_mappings.yaml`, which is read once and never modified. |
| 3 | Disable already-created "Last seen" sensors, which now ship disabled by default. |
| 4 | Drop a `CONF_AVAILABILITY_TIMEOUT` option still equal to `LEGACY_DEFAULT_AVAILABILITY_TIMEOUT` (600) so device-class defaults apply. Other values are preserved. |
| 5 | Rewrite persisted doorbell `event_types` from `"0"`/`"1"` to `"ring"`/`"secret_knock"`. The `unique_id` is unchanged. |
| 6 | Re-enable "Last seen" for event-driven devices, only where the integration (not the user) disabled it. |
| 7 | Repeat the minor-4 cleanup for values the options flow had re-persisted. The options flow no longer writes them. |
| 8 | Strip the retired `discovery_enabled` key from `data` and `options`. |

This ladder runs only for `version <= 2`, because version 3 restarts at minor 1.

**Version 2 → 3** (`_migrate_entry_to_location`): the receiver entry becomes a
location holding one receiver. The entry keeps its `entry_id`, so every identity
that begins with it is unchanged unless §2 or §3 says otherwise.

- The receiver's `subentry_id` is **derived from the `entry_id`**
  (`migrated_receiver_id`), so repeating an interrupted upgrade names the same
  receiver. The derivation is frozen too: its result is stored in unique_ids.
- `_copy_sdr_store` copies the managed radio settings from the Store
  `rtl_433.sdr_{entry_id}` to `rtl_433.sdr_{receiver_id}` and leaves the old file in
  place. It is the only step that can fail, so it runs first, and raises
  `ConfigEntryNotReady` with the entry still at version 2.
- `_migrate_receiver_control_unique_ids` and `_migrate_link_field_unique_ids` give
  existing entities the unique_ids in §2, in place, so each keeps its `entity_id`,
  settings and history.
- Two entries are never merged into one location, because the integration cannot
  know that they are in the same place.

Home Assistant writes config entries to disk sooner than the registries, so a power
cut can leave a version 3 entry beside version 2 registries. `_recover_unsaved_rekey`
therefore repeats the unique_id step at setup. If the new unique_id is already taken,
the older row gets it, and neither row is deleted.

---

## 2. Entity `unique_id` formats

Every `unique_id` is scoped by the location's `entry_id`, so two locations hearing
the same device never collide. Whatever describes one receiver also carries that
receiver's `subentry_id`, so two receivers in one location would not collide either.

| Entity kind | Format | Source |
|---|---|---|
| Per-device field entity | `f"{entry_id}:{device_key}:{object_suffix}"` | `field_unique_id` (`entity.py`) |
| Per-device **link** field (`rssi`, `snr`, Last seen) | `f"{entry_id}:{device_key}:{receiver_id}:{object_suffix}"` | `field_unique_id` (`entity.py`) |
| Receiver SDR control (number / select / switch) | `f"{entry_id}:receiver:{receiver_id}:{object_suffix}"` | `entity.py` |
| Receiver sensor | `f"{entry_id}:receiver:{receiver_id}:{suffix}"` | `sensor.py` |
| Receiver connectivity binary sensor | `f"{entry_id}:receiver:{receiver_id}:connectivity"` | `binary_sensor.py` |

- `receiver_id` is the receiver's `subentry_id`.
- A **link** field measures how well one receiver hears the device, not the device
  itself. It is recognized by its field name (`LINK_FIELD_KEYS`, `const.py`), never
  by its suffix, which a user mapping can change.
- `device_key` is the deterministic per-device identity, stored as the key of
  `entry.data[CONF_DEVICES]`.
- `object_suffix` / `suffix` is the descriptor's stable suffix.
- `receiver` is a reserved segment: it can never be a `device_key`
  (`is_reserved_device_key`).
- In version 2 the link fields had no receiver segment, and receiver entities were
  `f"{entry_id}:hub:{suffix}"`. Only the migration still reads those.

Migration sweeps match on the `:motion` and `:last_seen` tails, so those must also
stay valid.

---

## 3. Device-registry identifiers

`DOMAIN == "rtl_433"`.

| Device | Identifier tuple | Owned by |
|---|---|---|
| Location | `(DOMAIN, entry_id)` | the entry |
| Receiver | `(DOMAIN, f"{entry_id}:receiver:{receiver_id}")`, linked to the location by `via_device_id` | the receiver subentry |
| Per-device (nested) | `(DOMAIN, f"{entry_id}:{device_key}")`, linked to the location by `via_device_id` | the entry |
| Phantom `unknown` (legacy cleanup target only) | `(DOMAIN, f"{entry_id}:{PHANTOM_DEVICE_KEY}")` | |

The version 2 server device becomes the receiver device, keeping its device id, and
the location gets a new one under the old identifier (`_move_v2_device_to_receiver`).
The location device's `entry_type` is `SERVICE`, which a version 2 device's never was:
that is how the move is known to be done, so it must not change.

A device belongs to at most one subentry, and Home Assistant deletes it, with its
entities, when that subentry is deleted. So the receiver's entities **must** be added
with `config_subentry_id` (adding one without it moves the receiver device to the
entry), and a nested device's entities, link fields included, **must not** be.

The phantom device is never created any more; `_cleanup_phantom_unknown_device`
(`migration.py`) removes any instance left by an old version.

---

## Change control

Changing a `unique_id` template (§2) or a device identifier or its receiver link
(§3) is a **breaking change**. It requires, in the same release:

1. a forward-only, non-downgrading migration with a `VERSION` / `MINOR_VERSION`
   bump (§1), and
2. matching updates to this document and `tests/test_migration_roundtrip.py`.
