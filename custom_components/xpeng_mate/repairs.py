"""Home Assistant Repairs health alerts for XPengMate.

Raises and auto-clears non-fixable informational/warning Repairs issues when:

- Telemetry from the local SQLite database has been stale for more than
  ``DEFAULT_STALE_HOURS`` (default 36 hours, accommodating healthy 12–24h
  vehicle deep sleep without cloud polling), or
- A GB/T 32960 vehicle/BMS alarm is active (``gb_alarm`` is ``True`` or
  ``gb_alarm_level > 0``).

Standalone-importable without ``homeassistant`` installed so pure-Python unit
tests can exercise :func:`evaluate_health_issues` directly.
"""

from __future__ import annotations

import logging
import math
import sys
import time
from dataclasses import dataclass
from typing import Any

_had_ha_mod = "homeassistant" in sys.modules
try:
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant
    from homeassistant.helpers import issue_registry as ir
except ImportError:  # pragma: no cover - standalone unit tests without HA
    if not _had_ha_mod:
        _ha_ns = sys.modules.get("homeassistant")
        if _ha_ns is not None and getattr(_ha_ns, "__file__", None) is None:
            sys.modules.pop("homeassistant", None)
    ConfigEntry = Any  # type: ignore[misc,assignment]
    HomeAssistant = Any  # type: ignore[misc,assignment]
    ir = None  # type: ignore[assignment]

try:
    from .const import DOMAIN
except ImportError:  # pragma: no cover - standalone import without package
    DOMAIN = "xpeng_mate"

_LOGGER = logging.getLogger(__name__)

DEFAULT_STALE_HOURS = 36.0
ISSUE_STALE_TELEMETRY = "stale_telemetry"
ISSUE_GB32960_ALARM = "gb32960_alarm_active"


@dataclass(frozen=True)
class HealthIssue:
    """One active health issue to surface in Home Assistant Repairs."""

    translation_key: str
    severity: str  # "warning" | "error" | "critical"
    placeholders: dict[str, str]


def _valid_positive_ts(value: object) -> float | None:
    """Return a finite positive Unix timestamp, rejecting bools and NaN/Inf."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    num = float(value)
    if not math.isfinite(num) or num <= 0:
        return None
    return num


def _valid_alarm_level(value: object) -> int:
    """Parse GB/T 32960 alarm level, rejecting bools, negatives, and NaN/Inf."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 0
    num = float(value)
    if not math.isfinite(num) or num <= 0:
        return 0
    return int(num)


def evaluate_health_issues(
    snapshot: Any,
    *,
    now_ts: float | None = None,
    stale_hours: float = DEFAULT_STALE_HOURS,
) -> list[HealthIssue]:
    """Evaluate a :class:`VehicleStatus` snapshot into active Repairs issues."""
    if snapshot is None:
        return []

    issues: list[HealthIssue] = []
    now = _valid_positive_ts(now_ts)
    if now is None:
        now = time.time()

    # 1) Stale telemetry detection (only when a valid positive timestamp exists)
    timestamps = [
        valid_ts
        for ts in (
            getattr(snapshot, "last_update", None),
            getattr(snapshot, "bms_observed_at", None),
        )
        if (valid_ts := _valid_positive_ts(ts)) is not None
    ]
    if isinstance(stale_hours, bool) or not isinstance(stale_hours, (int, float)):
        eff_stale_hours = DEFAULT_STALE_HOURS
    else:
        eff_stale_hours = float(stale_hours)
        if not math.isfinite(eff_stale_hours) or eff_stale_hours <= 0:
            eff_stale_hours = DEFAULT_STALE_HOURS

    if timestamps:
        freshest = max(timestamps)
        age_hours = (now - freshest) / 3600.0
        if math.isfinite(age_hours) and age_hours > eff_stale_hours:
            issues.append(
                HealthIssue(
                    translation_key=ISSUE_STALE_TELEMETRY,
                    severity="warning",
                    placeholders={"hours": f"{age_hours:.1f}"},
                )
            )

    # 2) Active GB/T 32960 alarm detection
    gb_alarm = getattr(snapshot, "gb_alarm", None)
    gb_level = getattr(snapshot, "gb_alarm_level", None)
    level_int = _valid_alarm_level(gb_level)
    if gb_alarm is True or level_int > 0:
        if level_int >= 3:
            sev = "critical"
        elif level_int == 2:
            sev = "error"
        else:
            sev = "warning"
        issues.append(
            HealthIssue(
                translation_key=ISSUE_GB32960_ALARM,
                severity=sev,
                placeholders={"level": str(max(1, level_int))},
            )
        )

    return issues


def _entry_issue_id(entry_id: str, translation_key: str) -> str:
    return f"{translation_key}_{entry_id}"


def async_sync_repair_issues(
    hass: HomeAssistant,
    entry: ConfigEntry,
    snapshot: Any,
    *,
    now_ts: float | None = None,
    stale_hours: float = DEFAULT_STALE_HOURS,
) -> list[HealthIssue]:
    """Create active Repairs issues and clear resolved ones for ``entry``."""
    active = evaluate_health_issues(
        snapshot, now_ts=now_ts, stale_hours=stale_hours
    )
    if ir is None or hass is None:
        return active

    entry_id = str(getattr(entry, "entry_id", "default"))
    active_by_key = {issue.translation_key: issue for issue in active}

    for key in (ISSUE_STALE_TELEMETRY, ISSUE_GB32960_ALARM):
        issue_id = _entry_issue_id(entry_id, key)
        issue = active_by_key.get(key)
        try:
            if issue is None:
                ir.async_delete_issue(hass, DOMAIN, issue_id)
            else:
                severity_enum = getattr(
                    ir.IssueSeverity,
                    issue.severity.upper(),
                    ir.IssueSeverity.WARNING,
                )
                ir.async_create_issue(
                    hass,
                    DOMAIN,
                    issue_id,
                    is_fixable=False,
                    severity=severity_enum,
                    translation_key=issue.translation_key,
                    translation_placeholders=issue.placeholders,
                )
        except Exception:  # pragma: no cover - never break polling on HA API skew
            _LOGGER.debug("XPeng repairs sync skipped for %s", issue_id, exc_info=True)
    return active


def async_clear_repair_issues(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Clear all Repairs issues associated with ``entry`` on unload."""
    if ir is None or hass is None:
        return
    entry_id = str(getattr(entry, "entry_id", "default"))
    for key in (ISSUE_STALE_TELEMETRY, ISSUE_GB32960_ALARM):
        try:
            ir.async_delete_issue(hass, DOMAIN, _entry_issue_id(entry_id, key))
        except Exception:  # pragma: no cover
            _LOGGER.debug("XPeng repairs clear skipped for %s", key, exc_info=True)
