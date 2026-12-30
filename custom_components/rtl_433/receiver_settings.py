"""Resolvers for a location's and its receiver's effective settings.

A config entry is a **location**. Its rtl_433 server is a **receiver config
subentry**, which owns the connection target and the radio settings. Everything
about *sensors* (the adopted devices, the ignore list, the user mappings, the
availability defaults) stays on the entry.

Each accessor here takes whichever of the two owns the value. ``__init__`` (setup
+ the options-update listener) uses them to build and reconfigure the
coordinator; kept here so that wiring stays readable.
"""

from __future__ import annotations

from typing import Any

from homeassistant.config_entries import ConfigEntry, ConfigSubentry

from .calibration import normalize_calibration
from .const import (
    CONF_AVAILABILITY_TIMEOUT,
    CONF_DEVICES,
    CONF_HOST,
    CONF_IGNORED_DEVICES,
    CONF_MANAGE_SETTINGS,
    CONF_PATH,
    CONF_PORT,
    DEFAULT_AVAILABILITY_TIMEOUT,
    DEFAULT_MANAGE_SETTINGS,
    DEVICE_CALIBRATION,
    SUBENTRY_TYPE_RECEIVER,
)


def receiver_subentries(entry: ConfigEntry) -> list[ConfigSubentry]:
    """Return a location's receiver subentries, in creation order.

    A location is created with exactly one, and this version sets up only a
    location that has exactly one. A list, because Home Assistant lets the user
    delete a subentry, and a later version may have stored more.
    """
    return [
        subentry
        for subentry in entry.subentries.values()
        if subentry.subentry_type == SUBENTRY_TYPE_RECEIVER
    ]


def receiver_subentry(entry: ConfigEntry) -> ConfigSubentry:
    """Return the location's receiver. Only for an entry known to have one."""
    return receiver_subentries(entry)[0]


def _receiver_secure(subentry: ConfigSubentry) -> bool:
    """Return the receiver's ``secure`` (wss) flag, defaulting to False."""
    return bool(subentry.data.get("secure", False))


def _receiver_ignored_devices(entry: ConfigEntry) -> list[str]:
    """Return the receiver's persisted ignore list, as a list of device keys.

    Read from ``entry.data`` alone -- unlike the timeout and manage-settings
    resolvers there is no options-level override, because ignoring a device is
    not a receiver setting the user tunes on a form but a record the approval surfaces
    append to. A copy is returned so a caller can append to it without mutating
    the entry's stored list in place.

    It lives here, with the other "read a receiver setting off the entry" accessors,
    because five callers across four modules need it -- the coordinator seed and
    the update listener in ``__init__``, both approval surfaces, and the shared
    adoption service -- and each of them spelling out the ``.get`` with its own
    default is how one of them ends up defaulting differently.
    """
    return list(entry.data.get(CONF_IGNORED_DEVICES, []))


def _explicit_receiver_timeout(entry: ConfigEntry) -> int | None:
    """Return the receiver's *explicitly set* availability timeout, or ``None``.

    Unlike :func:`_receiver_availability_timeout`, this distinguishes "user set a receiver
    default" from "unset" by testing membership (``in``) rather than ``.get`` with
    a default. ``None`` means no receiver default was configured, letting the resolver
    fall through to the device-class default. An explicit ``0`` is a real value
    (never-expire) and is returned as ``0``, never treated as unset.
    """
    if CONF_AVAILABILITY_TIMEOUT in entry.options:
        return int(entry.options[CONF_AVAILABILITY_TIMEOUT])
    if CONF_AVAILABILITY_TIMEOUT in entry.data:
        return int(entry.data[CONF_AVAILABILITY_TIMEOUT])
    return None


def _receiver_availability_timeout(entry: ConfigEntry) -> int:
    """Resolve the receiver's default availability timeout (options > data > default)."""
    explicit = _explicit_receiver_timeout(entry)
    return DEFAULT_AVAILABILITY_TIMEOUT if explicit is None else explicit


def _receiver_manage_settings(entry: ConfigEntry) -> bool:
    """Resolve the manage-settings toggle (location options > receiver > default).

    The add flows store it on the receiver; the options flow stores it on the
    location, and wins.
    """
    receiver = next(iter(receiver_subentries(entry)), None)
    stored = {} if receiver is None else receiver.data
    return bool(
        entry.options.get(
            CONF_MANAGE_SETTINGS,
            stored.get(CONF_MANAGE_SETTINGS, DEFAULT_MANAGE_SETTINGS),
        )
    )


def _calibration_map(entry: ConfigEntry) -> dict[str, dict]:
    """Build the per-device calibration map from the receiver's devices map.

    Returns ``{device_key: {commodity, unit, scale}}`` for every device that
    carries a *valid* calibration (via :func:`normalize_calibration`, which drops
    a ``none``/unknown commodity or an out-of-range unit). Used both to capture
    the coordinator's setup snapshot and to detect a change in the update
    listener; comparing the normalized maps means only a real calibration change
    (never a routine devices-map upsert) is treated as a change.
    """
    result: dict[str, dict] = {}
    for device_key, record in entry.data.get(CONF_DEVICES, {}).items():
        if not isinstance(record, dict):
            continue
        calibration = normalize_calibration(record.get(DEVICE_CALIBRATION))
        if calibration is not None:
            result[device_key] = calibration
    return result


def _receiver_connection(subentry: ConfigSubentry) -> tuple[Any, ...]:
    """Return the receiver's connection target and stable identity, as a tuple.

    ``(host, port, path, secure, unique_id)`` — everything the coordinator's
    WebSocket connection is built from, plus the stable radio id a rebind
    re-points the receiver at. Captured as the coordinator's setup snapshot so the
    update listener can reload the entry when a reconfigure / discovery / rebind
    writes a new target into the subentry: those flows deliberately do not
    reload the entry themselves, because Home Assistant forbids combining a
    config-entry update listener with the reloading config-flow helpers. Only
    ever compared for equality, so the raw stored values are returned as-is.
    """
    return (
        subentry.data.get(CONF_HOST),
        subentry.data.get(CONF_PORT),
        subentry.data.get(CONF_PATH),
        _receiver_secure(subentry),
        subentry.unique_id,
    )
