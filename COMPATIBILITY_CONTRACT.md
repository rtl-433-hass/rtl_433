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
VERSION = 2
MINOR_VERSION = 8
```

### Invariants

- Migrations are **monotonic and non-destructive**: each step is guarded and only
  moves forward.
- **No migration may downgrade.** A future schema (`version > 2`) is rejected by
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

---

## 2. Entity `unique_id` formats

Every `unique_id` is scoped by the receiver's config-entry id, so two receivers
hearing the same device never collide.

| Entity kind | Format | Source |
|---|---|---|
| Per-device field entity | `f"{receiver_entry_id}:{device_key}:{object_suffix}"` | `entity.py` |
| Receiver SDR control (number / select / switch) | `f"{receiver_entry_id}:hub:{object_suffix}"` | `entity.py` |
| Receiver sensor | `f"{receiver_entry_id}:hub:{suffix}"` | `sensor.py` |
| Receiver connectivity binary sensor | `f"{receiver_entry_id}:hub:connectivity"` | `binary_sensor.py` |

- `receiver_entry_id` is always `entry.entry_id`; the two names denote the same
  value.
- `device_key` is the deterministic per-device identity, stored as the key of
  `entry.data[CONF_DEVICES]`.
- `object_suffix` / `suffix` is the descriptor's stable suffix.
- The literal `hub` segment predates the "receiver" terminology and is part of the
  stored format. Do not rename it.

Migration sweeps match on the `:motion` and `:last_seen` tails, so those must also
stay valid.

---

## 3. Device-registry identifiers

`DOMAIN == "rtl_433"`.

| Device | Identifier tuple |
|---|---|
| Receiver | `(DOMAIN, entry.entry_id)` |
| Per-device (nested) | `(DOMAIN, f"{receiver_entry_id}:{device_key}")`, linked to the receiver by `via_device_id` |
| Phantom `unknown` (legacy cleanup target only) | `(DOMAIN, f"{entry.entry_id}:{PHANTOM_DEVICE_KEY}")` |

The phantom device is never created any more; `_cleanup_phantom_unknown_device`
(`migration.py`) removes any instance left by an old version.

---

## Change control

Changing a `unique_id` template (§2) or a device identifier or its receiver link
(§3) is a **breaking change**. It requires, in the same release:

1. a forward-only, non-downgrading migration with a `VERSION` / `MINOR_VERSION`
   bump (§1), and
2. matching updates to this document and `tests/test_migration_roundtrip.py`.
