"""Home Assistant Diagnostics support for XPengMate.

Exports a redacted troubleshooting bundle (config entry metadata, transport
status, latest coordinator snapshot and entity availability) while stripping
all credentials, VINs, license plates, coordinates and personal identifiers.
"""

from __future__ import annotations

import sys
from typing import Any, Mapping

_had_ha_mod = "homeassistant" in sys.modules
try:
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant
except ImportError:  # pragma: no cover - standalone unit tests without HA
    if not _had_ha_mod:
        _ha_ns = sys.modules.get("homeassistant")
        if _ha_ns is not None and getattr(_ha_ns, "__file__", None) is None:
            sys.modules.pop("homeassistant", None)
    ConfigEntry = Any  # type: ignore[misc,assignment]
    HomeAssistant = Any  # type: ignore[misc,assignment]

try:
    from .const import DOMAIN
except ImportError:  # pragma: no cover - standalone import without package
    DOMAIN = "xpeng_mate"

TO_REDACT = frozenset(
    {
        "access_token",
        "accesstoken",
        "refresh_token",
        "refreshtoken",
        "ptoken",
        "device_id",
        "deviceid",
        "target_id",
        "targetid",
        "token",
        "password",
        "secret",
        "authorization",
        "xp_authorization",
        "vin",
        "plate_no",
        "plateno",
        "plate",
        "latitude",
        "longitude",
        "gcj02_latitude",
        "gcj02_longitude",
        "lat",
        "lon",
        "lng",
        "uid",
        "phone",
        "mobile",
        "email",
        "iccid",
        "imsi",
        "imei",
        "address",
        "db_path",
        "data_dir",
    }
)


def redact_diagnostics(obj: Any) -> Any:
    """Recursively redact sensitive keys from nested mappings/sequences."""
    if isinstance(obj, Mapping):
        out: dict[str, Any] = {}
        for k, v in obj.items():
            key_s = str(k)
            if key_s.lower() in TO_REDACT:
                out[key_s] = "**REDACTED**" if v is not None else None
            else:
                out[key_s] = redact_diagnostics(v)
        return out
    if isinstance(obj, list):
        return [redact_diagnostics(item) for item in obj]
    if isinstance(obj, tuple):
        return [redact_diagnostics(item) for item in obj]
    return obj


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant,
    entry: ConfigEntry,
) -> dict[str, Any]:
    """Return redacted diagnostics for a config entry."""
    domain_data = hass.data.get(DOMAIN, {}) if hasattr(hass, "data") else {}
    entry_data = domain_data.get(getattr(entry, "entry_id", ""), {})
    coordinator = entry_data.get("coordinator") if isinstance(entry_data, Mapping) else None
    snapshot = getattr(coordinator, "data", None)

    raw_snapshot: dict[str, Any]
    if snapshot is None:
        raw_snapshot = {}
    elif hasattr(snapshot, "__dict__"):
        raw_snapshot = {
            k: v for k, v in vars(snapshot).items() if not k.startswith("_")
        }
    elif isinstance(snapshot, Mapping):
        raw_snapshot = dict(snapshot)
    else:
        raw_snapshot = {"repr": type(snapshot).__name__}

    payload = {
        "entry": {
            "entry_id": getattr(entry, "entry_id", ""),
            "title": getattr(entry, "title", ""),
            "version": getattr(entry, "version", 1),
            "data": dict(getattr(entry, "data", {}) or {}),
            "options": dict(getattr(entry, "options", {}) or {}),
        },
        "coordinator": {
            "last_update_success": getattr(coordinator, "last_update_success", None),
            "snapshot": raw_snapshot,
        },
    }
    return redact_diagnostics(payload)
