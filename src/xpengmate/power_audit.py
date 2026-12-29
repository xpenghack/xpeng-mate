"""Parked 12V / DC-DC power & cloud-poll wakeup audit.

Analyzes ``local_bms_samples`` and ``vehicle_states`` through :class:`Database`
public methods (``db.vehicles()`` and ``db.aggregate(...)`` — never ``_conn``)
to separate normal parked 12V top-ups from prolonged high-load awake sessions
and cloud-poll-induced wakeup storms.

Pure Python standard library only; HTML output is zero-CDN dark-mode with
inline SVG charts and automatic VIN redaction.
"""

from __future__ import annotations

import bisect
import html
import json
import math
import statistics
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Sequence, Tuple

from .storage import Database

__all__ = [
    "analyze_parked_power",
    "format_power_audit_md",
    "render_power_audit_html",
]

_MAX_PARKED_SPEED_KMH = 2.0
_MAX_PARKED_DODO_KM = 0.2
_DODO_EPS = 1e-6
_CLOUD_WAKE_MIN_S = 5.0
_CLOUD_WAKE_MAX_S = 25.0
_INFERRED_DCDC_V12 = 13.5
_CHARGE_CURRENT_CUTOFF_A = -2.0

_CLOUD_STATE_SOURCES = frozenset({
    "cloud",
    "cloud_live",
    "cloud-live",
    "cloud_poll",
    "cloud-poll",
    "widget",
    "widget_state",
    "xpeng_cloud",
    "xpeng-cloud",
    "mqtt_live",
    "mqtt-live",
    "mqtt:service_type=19",
})

_CLOUD_STATE_SOURCE_PREFIXES: Tuple[str, ...] = (
    "cloud_",
    "cloud-",
    "widget_",
    "widget-",
    "xpeng_cloud",
    "xpeng-cloud",
)

_MAX_VALID_EPOCH_S = 1e12


def _mask_vin(vin: Optional[str]) -> str:
    if not vin:
        return "UNKNOWN"
    if len(vin) <= 8:
        return "***"
    return f"{vin[:4]}***{vin[-4:]}"


def _num(value: Any) -> Optional[float]:
    """Lenient finite float coercion; rejects booleans and non-finite values."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        try:
            num = float(value)
        except OverflowError:
            return None
        return num if math.isfinite(num) else None
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            num = float(text)
        except ValueError:
            return None
        return num if math.isfinite(num) else None
    return None


def _is_true(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return math.isfinite(float(value)) and value != 0
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "on")
    return False


def _load_json(blob: Any) -> Dict[str, Any]:
    """Parse ``raw_json`` defensively; return ``{}`` on missing/malformed input."""
    if not blob or not isinstance(blob, str):
        return {}
    try:
        parsed = json.loads(blob)
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _iso_utc(ts: Optional[float]) -> str:
    if ts is None:
        return ""
    try:
        return datetime.fromtimestamp(float(ts), tz=timezone.utc).strftime(
            "%Y-%m-%d %H:%M UTC"
        )
    except (OSError, OverflowError, ValueError):
        return ""


def _date_utc(ts: float) -> str:
    try:
        return datetime.fromtimestamp(float(ts), tz=timezone.utc).strftime("%Y-%m-%d")
    except (OSError, OverflowError, ValueError):
        return "1970-01-01"


def _table_exists(db: Database, name: str) -> bool:
    row = db.aggregate(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
        (name,),
    ).fetchone()
    return row is not None


def _is_cloud_state_row(
    raw_json: Optional[str],
    server_ts_ms: Any = None,
) -> bool:
    """Return True only when a ``vehicle_states`` row came from a cloud poll.

    Real cloud writers (:mod:`xpengmate.cloud_live`, :class:`StateCollector`)
    store a non-empty server JSON payload without a ``source`` field. Local and
    synthetic writers (:mod:`xpengmate.local_ingest`, :mod:`xpengmate.demo_data`)
    always record a ``source`` string, while :meth:`Database.add_tire_reading`
    inserts tire-only rows with ``raw_json IS NULL`` and ``server_ts_ms IS NULL``.
    """
    has_server_ts = _num(server_ts_ms) is not None
    if not raw_json or not isinstance(raw_json, str) or not raw_json.strip():
        return has_server_ts
    try:
        parsed = json.loads(raw_json)
    except (TypeError, ValueError):
        return True
    if not isinstance(parsed, dict):
        return True
    src = str(parsed.get("source") or "").strip().lower()
    if not src:
        return True
    return (
        src in _CLOUD_STATE_SOURCES
        or src.startswith(_CLOUD_STATE_SOURCE_PREFIXES)
    )


def _is_bootup_event(raw: Dict[str, Any]) -> bool:
    for key in ("t4g_event", "event", "event_type"):
        val = raw.get(key)
        if isinstance(val, str) and val.strip().lower() == "bootup":
            return True
    return _is_true(raw.get("bootup"))


@dataclass
class _BmsSample:
    ts: float
    odo: Optional[float]
    speed_kmh: Optional[float]
    charging: bool
    dcdc_on: bool
    power_kw: Optional[float]
    volt_12v: Optional[float]


def _extract_sample(row: Any, raw: Dict[str, Any]) -> Optional[_BmsSample]:
    ts = _num(row["observed_at"])
    if ts is None:
        return None

    odo = _num(row["odometer_km"])
    if odo is None:
        odo = _num(raw.get("odometer_km"))

    speed_kmh = _num(raw.get("speed_kmh"))
    if speed_kmh is None:
        speed_kmh = _num(raw.get("vehicle_speed_kmh"))

    pack_volt = _num(row["pack_volt"])
    if pack_volt is None:
        pack_volt = _num(raw.get("pack_volt"))
        if pack_volt is None:
            pack_volt = _num(raw.get("pack_voltage_v"))

    pack_current = _num(row["pack_current"])
    if pack_current is None:
        pack_current = _num(raw.get("pack_current"))
        if pack_current is None:
            pack_current = _num(raw.get("pack_current_a"))

    volt_12v = _num(row["volt_12v"])
    if volt_12v is None:
        volt_12v = _num(raw.get("volt_12v"))
        if volt_12v is None:
            volt_12v = _num(raw.get("battery_12v_v"))

    chg_state = _num(raw.get("chg_state"))
    is_charging = (
        _is_true(raw.get("charging"))
        or (chg_state is not None and int(round(chg_state)) in (1, 2))
        or (pack_current is not None and pack_current <= _CHARGE_CURRENT_CUTOFF_A)
    )

    if "dcdc_on" in raw and raw["dcdc_on"] is not None:
        dcdc_on = _is_true(raw["dcdc_on"])
    elif "dcdc_active" in raw and raw["dcdc_active"] is not None:
        dcdc_on = _is_true(raw["dcdc_active"])
    elif volt_12v is not None:
        dcdc_on = volt_12v >= _INFERRED_DCDC_V12
    else:
        dcdc_on = False

    power_kw: Optional[float]
    if pack_volt is not None and pack_current is not None:
        raw_calc = (pack_volt * pack_current) / 1000.0
        power_kw = max(0.0, raw_calc) if math.isfinite(raw_calc) else None
    else:
        raw_kw = _num(raw.get("pack_power_kw"))
        power_kw = max(0.0, raw_kw) if raw_kw is not None else None

    return _BmsSample(
        ts=ts,
        odo=odo,
        speed_kmh=speed_kmh,
        charging=is_charging,
        dcdc_on=dcdc_on,
        power_kw=power_kw,
        volt_12v=volt_12v,
    )


def _segment_parked_dcdc(
    samples: Sequence[_BmsSample],
    *,
    gap_split_s: float,
    awake_load_kw: float,
) -> Tuple[List[Dict[str, Any]], Dict[str, Dict[str, Any]]]:
    """Segment parked DC-DC episodes and aggregate daily totals."""
    n = len(samples)
    moved_adj: List[bool] = [False] * n
    for i in range(n):
        cur = samples[i]
        if cur.odo is None:
            continue
        if i > 0:
            prev = samples[i - 1]
            if (
                prev.odo is not None
                and 0.0 <= (cur.ts - prev.ts) <= gap_split_s
                and abs(cur.odo - prev.odo) > (_MAX_PARKED_DODO_KM + _DODO_EPS)
            ):
                moved_adj[i] = True
        if i + 1 < n:
            nxt = samples[i + 1]
            if (
                nxt.odo is not None
                and 0.0 <= (nxt.ts - cur.ts) <= gap_split_s
                and abs(nxt.odo - cur.odo) > (_MAX_PARKED_DODO_KM + _DODO_EPS)
            ):
                moved_adj[i] = True

    daily_map: Dict[str, Dict[str, Any]] = {}

    def _ensure_day(date_str: str) -> Dict[str, Any]:
        bucket = daily_map.get(date_str)
        if bucket is None:
            bucket = {
                "date": date_str,
                "12v_topup_min": 0.0,
                "awake_load_min": 0.0,
                "total_dcdc_min": 0.0,
                "episode_count": 0,
                "est_hv_kwh": 0.0,
                "_episodes": [],
            }
            daily_map[date_str] = bucket
        return bucket

    for s in samples:
        _ensure_day(_date_utc(s.ts))

    episodes: List[Dict[str, Any]] = []
    cur_indices: List[int] = []
    anchor_odo: Optional[float] = None

    def _flush() -> None:
        nonlocal cur_indices, anchor_odo
        if not cur_indices:
            return
        ep_samples = [samples[idx] for idx in cur_indices]
        if len(ep_samples) == 1 and moved_adj[cur_indices[0]]:
            cur_indices = []
            anchor_odo = None
            return

        odos = [s.odo for s in ep_samples if s.odo is not None]
        if len(odos) >= 2 and (max(odos) - min(odos)) > (_MAX_PARKED_DODO_KM + _DODO_EPS):
            cur_indices = []
            anchor_odo = None
            return

        topup_min = 0.0
        awake_min = 0.0
        est_kwh = 0.0
        weighted_kw_s = 0.0
        power_dt_s = 0.0
        touched_dates: set[str] = set()

        for j in range(1, len(ep_samples)):
            prev_s = ep_samples[j - 1]
            curr_s = ep_samples[j]
            dt_s = max(0.0, curr_s.ts - prev_s.ts)
            if dt_s <= 0.0:
                continue
            dt_min = dt_s / 60.0
            has_power = (prev_s.power_kw is not None) or (curr_s.power_kw is not None)
            if prev_s.power_kw is not None and curr_s.power_kw is not None:
                seg_kw = (prev_s.power_kw + curr_s.power_kw) / 2.0
            elif curr_s.power_kw is not None:
                seg_kw = curr_s.power_kw
            elif prev_s.power_kw is not None:
                seg_kw = prev_s.power_kw
            else:
                seg_kw = 0.0

            if has_power and math.isfinite(seg_kw):
                kw_s = seg_kw * dt_s
                if math.isfinite(kw_s) and math.isfinite(weighted_kw_s + kw_s):
                    weighted_kw_s += kw_s
                    power_dt_s += dt_s
            seg_kwh = seg_kw * (dt_s / 3600.0)
            if math.isfinite(seg_kwh) and math.isfinite(est_kwh + seg_kwh):
                est_kwh += seg_kwh

            is_awake_seg = seg_kw >= awake_load_kw
            if is_awake_seg:
                awake_min += dt_min
            else:
                topup_min += dt_min

            # Split any interval straddling 00:00 UTC proportionally across UTC days.
            t_cur = prev_s.ts
            t_end = curr_s.ts
            while t_cur < t_end:
                next_midnight = (math.floor(t_cur / 86400.0) + 1) * 86400.0
                seg_end = min(t_end, next_midnight)
                if seg_end <= t_cur:
                    break
                slice_s = seg_end - t_cur
                slice_min = slice_s / 60.0
                slice_kwh = seg_kw * (slice_s / 3600.0)
                date_str = _date_utc(t_cur)
                day_bucket = _ensure_day(date_str)
                if math.isfinite(slice_kwh) and math.isfinite(day_bucket["est_hv_kwh"] + slice_kwh):
                    day_bucket["est_hv_kwh"] += slice_kwh
                if is_awake_seg:
                    day_bucket["awake_load_min"] += slice_min
                else:
                    day_bucket["12v_topup_min"] += slice_min
                day_bucket["total_dcdc_min"] += slice_min
                touched_dates.add(date_str)
                t_cur = seg_end

        raw_powers = [s.power_kw for s in ep_samples if s.power_kw is not None]
        avg_kw: Optional[float]
        peak_kw: Optional[float]
        if power_dt_s > 0.0:
            avg_val = weighted_kw_s / power_dt_s
            avg_kw = round(avg_val, 3) if math.isfinite(avg_val) else None
            peak_kw = round(max(raw_powers), 3) if raw_powers else avg_kw
        elif raw_powers:
            avg_kw = round(math.fsum(raw_powers) / len(raw_powers), 3)
            peak_kw = round(max(raw_powers), 3)
        else:
            avg_kw = None
            peak_kw = None

        v12_vals = [s.volt_12v for s in ep_samples if s.volt_12v is not None]
        duration_min = max(0.0, (ep_samples[-1].ts - ep_samples[0].ts) / 60.0)

        if awake_min > 0.0 and topup_min > 0.0:
            kind = "mixed"
        elif awake_min > 0.0 or (duration_min == 0.0 and avg_kw is not None and avg_kw >= awake_load_kw):
            kind = "awake_load"
        else:
            kind = "12v_topup"

        start_date = _date_utc(ep_samples[0].ts)
        if not touched_dates:
            touched_dates.add(start_date)
        ep_entry: Dict[str, Any] = {
            "episode_id": len(episodes) + 1,
            "date": start_date,
            "start_ts": ep_samples[0].ts,
            "end_ts": ep_samples[-1].ts,
            "start_iso": _iso_utc(ep_samples[0].ts),
            "end_iso": _iso_utc(ep_samples[-1].ts),
            "duration_min": round(duration_min, 2),
            "12v_topup_min": round(topup_min, 2),
            "awake_load_min": round(awake_min, 2),
            "kind": kind,
            "avg_kw": avg_kw,
            "peak_kw": peak_kw,
            "est_hv_kwh": round(est_kwh, 4),
            "min_v12": round(min(v12_vals), 2) if v12_vals else None,
            "max_v12": round(max(v12_vals), 2) if v12_vals else None,
            "sample_count": len(ep_samples),
        }
        episodes.append(ep_entry)
        for day_str in sorted(touched_dates):
            day_bucket = _ensure_day(day_str)
            day_bucket["episode_count"] += 1
            day_bucket["_episodes"].append(ep_entry)

        cur_indices = []
        anchor_odo = None

    for idx, sample in enumerate(samples):
        is_stationary_speed = (
            sample.speed_kmh is None or sample.speed_kmh <= _MAX_PARKED_SPEED_KMH
        )
        eligible = (not sample.charging) and is_stationary_speed and sample.dcdc_on
        if not eligible:
            _flush()
            continue

        if cur_indices:
            prev_s = samples[cur_indices[-1]]
            gap_exceeded = (sample.ts - prev_s.ts) > gap_split_s
            odo_moved = (
                anchor_odo is not None
                and sample.odo is not None
                and abs(sample.odo - anchor_odo) > (_MAX_PARKED_DODO_KM + _DODO_EPS)
            )
            if gap_exceeded or odo_moved:
                _flush()

        cur_indices.append(idx)
        if anchor_odo is None and sample.odo is not None:
            anchor_odo = sample.odo

    _flush()
    return episodes, daily_map


def _median_episode_gap_hours(episodes: Sequence[Dict[str, Any]]) -> Optional[float]:
    if len(episodes) < 2:
        return None
    gaps_h = [
        max(0.0, (float(episodes[i]["start_ts"]) - float(episodes[i - 1]["end_ts"])) / 3600.0)
        for i in range(1, len(episodes))
    ]
    if not gaps_h:
        return None
    return round(float(statistics.median(gaps_h)), 2)


def _correlate_cloud_polls(
    cloud_poll_ts: Sequence[float],
    bootup_ts: Sequence[float],
) -> Tuple[int, int, Optional[float], Optional[float]]:
    """Cross-correlate cloud polls against bootups in the +5..25s window."""
    total = len(bootup_ts)
    if total == 0:
        return 0, 0, None, None
    if not cloud_poll_ts:
        return 0, total, 0.0, None

    polls = sorted(cloud_poll_ts)
    triggered = 0
    lags: List[float] = []
    for bt in bootup_ts:
        lo = bt - _CLOUD_WAKE_MAX_S
        hi = bt - _CLOUD_WAKE_MIN_S
        # Latest poll <= hi gives the closest triggering poll within [lo, hi].
        pos = bisect.bisect_right(polls, hi) - 1
        if pos >= 0 and polls[pos] >= lo:
            triggered += 1
            lags.append(bt - polls[pos])

    ratio = round(triggered / total, 3)
    med_lag = round(float(statistics.median(lags)), 2) if lags else None
    return triggered, total, ratio, med_lag


def _evaluate_verdict(
    *,
    has_data: bool,
    avg_daily_dcdc_min: float,
    max_daily_dcdc_min: float,
    avg_daily_awake_min: float,
    max_daily_awake_min: float,
    episode_count: int,
    median_gap_hours: Optional[float],
    cloud_triggered_bootups: int,
    total_bootups: int,
    cloud_trigger_ratio: Optional[float],
) -> Tuple[str, List[str]]:
    if not has_data:
        return "healthy", [
            "No fresh parked BMS or bootup telemetry in window; unable to detect abnormal drain."
        ]

    high_reasons: List[str] = []
    watch_reasons: List[str] = []

    if cloud_trigger_ratio is not None and total_bootups > 0:
        pct = cloud_trigger_ratio * 100.0
        if cloud_triggered_bootups >= 4 and cloud_trigger_ratio >= 0.5:
            high_reasons.append(
                f"Cloud-poll wakeup storm: {cloud_triggered_bootups}/{total_bootups} "
                f"({pct:.0f}%) bootups occurred 5-25s after a cloud poll; disable fixed-interval "
                "cloud polling or switch to piggyback mode."
            )
        elif cloud_triggered_bootups >= 2 and cloud_trigger_ratio >= 0.3:
            watch_reasons.append(
                f"Elevated cloud-poll wakeup correlation: {cloud_triggered_bootups}/{total_bootups} "
                f"({pct:.0f}%) bootups followed a cloud poll within 5-25s."
            )

    if avg_daily_dcdc_min >= 150.0 or max_daily_dcdc_min >= 180.0:
        high_reasons.append(
            f"Excessive parked DC-DC runtime: avg {avg_daily_dcdc_min:.1f} min/day "
            f"(peak {max_daily_dcdc_min:.1f} min/day, >2.5h/day threshold)."
        )
    elif avg_daily_dcdc_min >= 60.0 or max_daily_dcdc_min >= 90.0:
        watch_reasons.append(
            f"Elevated parked DC-DC runtime: avg {avg_daily_dcdc_min:.1f} min/day "
            f"(peak {max_daily_dcdc_min:.1f} min/day)."
        )

    if avg_daily_awake_min >= 90.0 or max_daily_awake_min >= 120.0:
        high_reasons.append(
            f"Prolonged parked awake load: avg {avg_daily_awake_min:.1f} min/day "
            f"(peak {max_daily_awake_min:.1f} min/day); check sentry mode, cabin keep, or stuck head-unit sleep."
        )
    elif avg_daily_awake_min >= 30.0 or max_daily_awake_min >= 45.0:
        watch_reasons.append(
            f"Noticeable parked awake load: avg {avg_daily_awake_min:.1f} min/day "
            f"(peak {max_daily_awake_min:.1f} min/day)."
        )

    if median_gap_hours is not None:
        if episode_count >= 6 and median_gap_hours < 1.0:
            high_reasons.append(
                f"Very frequent parked DC-DC cycling: median gap {median_gap_hours:.2f}h "
                f"across {episode_count} episodes."
            )
        elif episode_count >= 4 and median_gap_hours < 3.0:
            watch_reasons.append(
                f"Frequent parked DC-DC top-ups: median gap {median_gap_hours:.2f}h "
                f"across {episode_count} episodes; inspect 12V battery health or wakeup sources."
            )

    if high_reasons:
        return "high_drain", high_reasons + watch_reasons
    if watch_reasons:
        return "watch", watch_reasons
    return "healthy", [
        f"Parked sleep profile is healthy (avg {avg_daily_dcdc_min:.1f} min/day DC-DC, "
        f"{cloud_triggered_bootups}/{total_bootups} cloud-correlated bootups)."
    ]


def analyze_parked_power(
    db: Database,
    *,
    vin: Optional[str] = None,
    days: int = 14,
    gap_split_s: float = 900.0,
    awake_load_kw: float = 0.25,
    redact: bool = False,
) -> Dict[str, Any]:
    """Audit parked 12V/DC-DC runtime and cloud-poll wakeup correlation.

    Parameters
    ----------
    db:
        Open :class:`Database` instance (read via public methods only).
    vin:
        Target VIN; defaults to the first registered vehicle (or latest VIN in
        ``local_bms_samples`` if ``vehicles`` is empty).
    days:
        Rolling lookback window in days anchored at the newest telemetry
        timestamp (``<= 0`` analyzes all history).
    gap_split_s:
        Minimum gap in seconds between consecutive parked DC-DC samples that
        starts a new episode (default ``900.0`` = 15 min).
    awake_load_kw:
        HV pack discharge power threshold in kW separating 12V top-up
        (``< awake_load_kw``) from sustained awake load (``>= awake_load_kw``).
    redact:
        When ``True``, mask ``vin`` in the returned dict (``vin_masked`` is
        always masked).
    """
    if (
        isinstance(gap_split_s, bool)
        or not isinstance(gap_split_s, (int, float))
        or not math.isfinite(gap_split_s)
        or gap_split_s <= 0
    ):
        raise ValueError("gap_split_s must be finite and > 0")
    if (
        isinstance(awake_load_kw, bool)
        or not isinstance(awake_load_kw, (int, float))
        or not math.isfinite(awake_load_kw)
        or awake_load_kw < 0
    ):
        raise ValueError("awake_load_kw must be finite and >= 0")

    days_int = int(days)
    has_bms_table = _table_exists(db, "local_bms_samples")
    has_states_table = _table_exists(db, "vehicle_states")

    vehicles = db.vehicles()
    target_vin: Optional[str] = vin or (str(vehicles[0]["vin"]) if vehicles else None)
    if target_vin is None and has_bms_table:
        row = db.aggregate(
            "SELECT vin FROM local_bms_samples "
            "WHERE typeof(observed_at) IN ('integer', 'real') "
            "AND observed_at > 0 AND observed_at < ? "
            "ORDER BY observed_at DESC LIMIT 1",
            (_MAX_VALID_EPOCH_S,),
        ).fetchone()
        if row is not None and row["vin"]:
            target_vin = str(row["vin"])

    masked_vin = _mask_vin(target_vin)
    empty_report: Dict[str, Any] = {
        "vin": (masked_vin if redact else target_vin) if target_vin else None,
        "vin_masked": masked_vin,
        "days": days_int,
        "gap_split_s": float(gap_split_s),
        "awake_load_kw": float(awake_load_kw),
        "has_data": False,
        "window_start": None,
        "window_end": None,
        "samples_analyzed": 0,
        "stale_samples_ignored": 0,
        "observed_days": 0,
        "episode_count": 0,
        "12v_topup_min": 0.0,
        "awake_load_min": 0.0,
        "total_dcdc_min": 0.0,
        "avg_daily_dcdc_min": 0.0,
        "avg_daily_topup_min": 0.0,
        "avg_daily_awake_min": 0.0,
        "est_hv_kwh": 0.0,
        "median_gap_hours": None,
        "cloud_poll_count": 0,
        "total_bootups": 0,
        "cloud_triggered_bootups": 0,
        "cloud_trigger_ratio": None,
        "median_trigger_lag_s": None,
        "verdict": "healthy",
        "reasons": [
            "No fresh parked BMS or bootup telemetry in window; unable to detect abnormal drain."
        ],
        "daily": [],
        "episodes": [],
    }
    if not target_vin or not has_bms_table:
        return empty_report

    latest_row = db.aggregate(
        "SELECT MAX(observed_at) AS max_ts FROM local_bms_samples "
        "WHERE vin = ? AND typeof(observed_at) IN ('integer', 'real') "
        "AND observed_at > 0 AND observed_at < ?",
        (target_vin, _MAX_VALID_EPOCH_S),
    ).fetchone()
    latest_ts = _num(latest_row["max_ts"]) if latest_row is not None else None
    if latest_ts is None:
        return empty_report

    window_start: Optional[float] = (
        latest_ts - (days_int * 86400.0) if days_int > 0 else None
    )

    if window_start is not None:
        bms_rows = db.aggregate(
            "SELECT id, observed_at, odometer_km, soc_hv, pack_volt, pack_current, "
            "volt_12v, soc_12v, raw_json "
            "FROM local_bms_samples "
            "WHERE vin = ? AND typeof(observed_at) IN ('integer', 'real') "
            "AND observed_at >= ? AND observed_at < ? "
            "ORDER BY observed_at ASC, id ASC",
            (target_vin, max(0.0, window_start), _MAX_VALID_EPOCH_S),
        ).fetchall()
    else:
        bms_rows = db.aggregate(
            "SELECT id, observed_at, odometer_km, soc_hv, pack_volt, pack_current, "
            "volt_12v, soc_12v, raw_json "
            "FROM local_bms_samples "
            "WHERE vin = ? AND typeof(observed_at) IN ('integer', 'real') "
            "AND observed_at > 0 AND observed_at < ? "
            "ORDER BY observed_at ASC, id ASC",
            (target_vin, _MAX_VALID_EPOCH_S),
        ).fetchall()

    fresh_samples: List[_BmsSample] = []
    bootup_ts: List[float] = []
    stale_ignored = 0

    for row in bms_rows:
        ts = _num(row["observed_at"])
        if ts is None:
            continue
        raw = _load_json(row["raw_json"])
        if _is_bootup_event(raw):
            bootup_ts.append(ts)
        if _is_true(raw.get("gb_stale")):
            stale_ignored += 1
            continue
        sample = _extract_sample(row, raw)
        if sample is not None:
            fresh_samples.append(sample)

    cloud_poll_ts: List[float] = []
    if has_states_table:
        if window_start is not None:
            state_rows = db.aggregate(
                "SELECT observed_at, server_ts_ms, raw_json FROM vehicle_states "
                "WHERE vin = ? AND typeof(observed_at) IN ('integer', 'real') "
                "AND observed_at >= ? AND observed_at <= ? "
                "AND observed_at > 0 AND observed_at < ? "
                "ORDER BY observed_at ASC",
                (
                    target_vin,
                    max(0.0, window_start - _CLOUD_WAKE_MAX_S - 5.0),
                    latest_ts + 5.0,
                    _MAX_VALID_EPOCH_S,
                ),
            ).fetchall()
        else:
            state_rows = db.aggregate(
                "SELECT observed_at, server_ts_ms, raw_json FROM vehicle_states "
                "WHERE vin = ? AND typeof(observed_at) IN ('integer', 'real') "
                "AND observed_at > 0 AND observed_at < ? "
                "ORDER BY observed_at ASC",
                (target_vin, _MAX_VALID_EPOCH_S),
            ).fetchall()
        for srow in state_rows:
            sts = _num(srow["observed_at"])
            if sts is None:
                continue
            if _is_cloud_state_row(srow["raw_json"], srow["server_ts_ms"]):
                cloud_poll_ts.append(sts)

    episodes, daily_map = _segment_parked_dcdc(
        fresh_samples,
        gap_split_s=float(gap_split_s),
        awake_load_kw=float(awake_load_kw),
    )

    daily_list: List[Dict[str, Any]] = []
    for date_str in sorted(daily_map.keys()):
        bucket = daily_map[date_str]
        day_eps = bucket["_episodes"]
        daily_list.append(
            {
                "date": date_str,
                "12v_topup_min": round(bucket["12v_topup_min"], 2),
                "awake_load_min": round(bucket["awake_load_min"], 2),
                "total_dcdc_min": round(bucket["total_dcdc_min"], 2),
                "episode_count": int(bucket["episode_count"]),
                "est_hv_kwh": round(bucket["est_hv_kwh"], 4),
                "median_gap_hours": _median_episode_gap_hours(day_eps),
            }
        )

    total_topup_min = round(math.fsum(d["12v_topup_min"] for d in daily_list), 2)
    total_awake_min = round(math.fsum(d["awake_load_min"] for d in daily_list), 2)
    total_dcdc_min = round(total_topup_min + total_awake_min, 2)
    total_hv_kwh = round(math.fsum(d["est_hv_kwh"] for d in daily_list), 4)
    observed_days = len(daily_list)
    denom_days = max(1, observed_days)

    avg_daily_dcdc = round(total_dcdc_min / denom_days, 2) if observed_days else 0.0
    avg_daily_topup = round(total_topup_min / denom_days, 2) if observed_days else 0.0
    avg_daily_awake = round(total_awake_min / denom_days, 2) if observed_days else 0.0
    max_daily_dcdc = max((d["total_dcdc_min"] for d in daily_list), default=0.0)
    max_daily_awake = max((d["awake_load_min"] for d in daily_list), default=0.0)
    overall_median_gap = _median_episode_gap_hours(episodes)

    triggered_bootups, total_bootups, trigger_ratio, median_lag_s = (
        _correlate_cloud_polls(cloud_poll_ts, bootup_ts)
    )

    has_data = bool(fresh_samples) or bool(bootup_ts)
    verdict, reasons = _evaluate_verdict(
        has_data=has_data,
        avg_daily_dcdc_min=avg_daily_dcdc,
        max_daily_dcdc_min=max_daily_dcdc,
        avg_daily_awake_min=avg_daily_awake,
        max_daily_awake_min=max_daily_awake,
        episode_count=len(episodes),
        median_gap_hours=overall_median_gap,
        cloud_triggered_bootups=triggered_bootups,
        total_bootups=total_bootups,
        cloud_trigger_ratio=trigger_ratio,
    )

    start_candidates: List[float] = []
    if fresh_samples:
        start_candidates.append(fresh_samples[0].ts)
    if bootup_ts:
        start_candidates.append(bootup_ts[0])
    actual_start = min(start_candidates) if start_candidates else window_start

    return {
        "vin": masked_vin if redact else target_vin,
        "vin_masked": masked_vin,
        "days": days_int,
        "gap_split_s": float(gap_split_s),
        "awake_load_kw": float(awake_load_kw),
        "has_data": has_data,
        "window_start": actual_start,
        "window_end": latest_ts,
        "samples_analyzed": len(fresh_samples),
        "stale_samples_ignored": stale_ignored,
        "observed_days": observed_days,
        "episode_count": len(episodes),
        "12v_topup_min": total_topup_min,
        "awake_load_min": total_awake_min,
        "total_dcdc_min": total_dcdc_min,
        "avg_daily_dcdc_min": avg_daily_dcdc,
        "avg_daily_topup_min": avg_daily_topup,
        "avg_daily_awake_min": avg_daily_awake,
        "est_hv_kwh": total_hv_kwh,
        "median_gap_hours": overall_median_gap,
        "cloud_poll_count": len(cloud_poll_ts),
        "total_bootups": total_bootups,
        "cloud_triggered_bootups": triggered_bootups,
        "cloud_trigger_ratio": trigger_ratio,
        "median_trigger_lag_s": median_lag_s,
        "verdict": verdict,
        "reasons": reasons,
        "daily": daily_list,
        "episodes": episodes,
    }


def _fmt_opt(val: Any, suffix: str = "") -> str:
    if val is None or val == "":
        return "—"
    return f"{val}{suffix}"


def format_power_audit_md(report: Dict[str, Any]) -> str:
    """Format a compact Markdown summary safe for CLI output or Telegram."""
    verdict = str(report.get("verdict") or "healthy")
    badge_map = {
        "healthy": "HEALTHY",
        "watch": "WATCH",
        "high_drain": "HIGH_DRAIN",
    }
    badge = badge_map.get(verdict, verdict.upper())
    vin_label = str(report.get("vin_masked") or _mask_vin(report.get("vin")))
    days = report.get("days", 14)
    window_label = f"last {days}d" if isinstance(days, int) and days > 0 else "all history"

    ep_count = report.get("episode_count", 0)
    topup_min = report.get("12v_topup_min", 0.0)
    awake_min = report.get("awake_load_min", 0.0)
    hv_kwh = report.get("est_hv_kwh", 0.0)
    med_gap = report.get("median_gap_hours")
    avg_day = report.get("avg_daily_dcdc_min", 0.0)

    trig = report.get("cloud_triggered_bootups", 0)
    tot_b = report.get("total_bootups", 0)
    ratio = report.get("cloud_trigger_ratio")
    ratio_str = f"{ratio * 100.0:.1f}%" if isinstance(ratio, (int, float)) else "—"
    lag = report.get("median_trigger_lag_s")
    lag_str = f" (med +{lag:.1f}s)" if isinstance(lag, (int, float)) else ""

    lines: List[str] = [
        f"### Parked Power Audit [{badge}]",
        f"- **Vehicle**: `{vin_label}` ({window_label}, {report.get('observed_days', 0)}d observed)",
        (
            f"- **Parked DC-DC**: {ep_count} episodes | "
            f"12V top-up `{topup_min:.1f} min` | awake load `{awake_min:.1f} min` | "
            f"avg `{avg_day:.1f} min/day` | est HV `{hv_kwh:.3f} kWh`"
        ),
        f"- **Median Gap**: {_fmt_opt(med_gap, ' h')}",
        f"- **Cloud-Poll Wakeups**: `{trig}/{tot_b}` ({ratio_str}){lag_str}",
    ]

    reasons = report.get("reasons") or []
    if reasons:
        lines.append("")
        lines.append("**Findings**")
        for reason in reasons:
            lines.append(f"- {reason}")

    daily = report.get("daily") or []
    if daily:
        lines.append("")
        lines.append("| Date | Eps | 12V Top-up | Awake Load | HV kWh | Med Gap |")
        lines.append("|---|---:|---:|---:|---:|---:|")
        for d in daily[-14:]:
            lines.append(
                f"| {d['date']} | {d['episode_count']} | "
                f"{d['12v_topup_min']:.1f}m | {d['awake_load_min']:.1f}m | "
                f"{d['est_hv_kwh']:.3f} | {_fmt_opt(d.get('median_gap_hours'), 'h')} |"
            )

    return "\n".join(lines) + "\n"


def _render_daily_stacked_svg(
    daily: Sequence[Dict[str, Any]],
    *,
    awake_load_kw: float,
) -> str:
    width, height = 860, 300
    pad_l, pad_r, pad_t, pad_b = 54, 24, 22, 46
    pw = width - pad_l - pad_r
    ph = height - pad_t - pad_b

    if not daily:
        return (
            '<div class="empty">暂无有效的驻车 BMS/DC-DC 采样数据（请检查本地 '
            "<code>local_bms_samples</code> 采集或调整天数窗口）。</div>"
        )

    max_total = max((float(d["total_dcdc_min"]) for d in daily), default=0.0)
    y_max = max(30.0, math.ceil(max_total / 30.0) * 30.0)

    def map_y(minutes: float) -> float:
        clamped = max(0.0, min(y_max, minutes))
        return pad_t + ph - (clamped / y_max) * ph

    elems: List[str] = [
        f'<svg viewBox="0 0 {width} {height}" role="img" '
        'aria-label="Daily parked DC-DC 12V top-up vs awake load minutes">',
        f'<rect x="0" y="0" width="{width}" height="{height}" rx="10" fill="#0b1220"/>',
    ]

    for step in range(5):
        val = (y_max * step) / 4.0
        y = map_y(val)
        elems.append(
            f'<line x1="{pad_l}" y1="{y:.1f}" x2="{pad_l + pw}" y2="{y:.1f}" '
            'stroke="#1e293b" stroke-width="1"/>'
        )
        elems.append(
            f'<text x="{pad_l - 8}" y="{y + 4:.1f}" fill="#94a3b8" font-size="11" '
            f'text-anchor="end">{val:.0f}</text>'
        )

    if y_max >= 150.0:
        y_thr = map_y(150.0)
        elems.append(
            f'<line x1="{pad_l}" y1="{y_thr:.1f}" x2="{pad_l + pw}" y2="{y_thr:.1f}" '
            'stroke="#ef4444" stroke-width="1" stroke-dasharray="4 4" opacity="0.7"/>'
        )
        elems.append(
            f'<text x="{pad_l + pw - 4}" y="{y_thr - 4:.1f}" fill="#fca5a5" '
            'font-size="10" text-anchor="end">2.5h/day (150m)</text>'
        )

    n = len(daily)
    slot_w = pw / max(1, n)
    bar_w = max(8.0, min(42.0, slot_w * 0.62))
    label_every = max(1, math.ceil(n / 10))

    for i, d in enumerate(daily):
        cx = pad_l + (i + 0.5) * slot_w
        x = cx - bar_w / 2.0
        topup = max(0.0, float(d["12v_topup_min"]))
        awake = max(0.0, float(d["awake_load_min"]))

        y_base = map_y(0.0)
        y_topup = map_y(topup)
        y_total = map_y(topup + awake)

        if topup > 0.0:
            h1 = max(1.5, y_base - y_topup)
            elems.append(
                f'<rect x="{x:.1f}" y="{y_base - h1:.1f}" width="{bar_w:.1f}" '
                f'height="{h1:.1f}" rx="2" fill="#38bdf8">'
                f'<title>{html.escape(d["date"])}: 12V top-up {topup:.1f} min</title>'
                "</rect>"
            )
        if awake > 0.0:
            h2 = max(1.5, y_topup - y_total)
            elems.append(
                f'<rect x="{x:.1f}" y="{y_topup - h2:.1f}" width="{bar_w:.1f}" '
                f'height="{h2:.1f}" rx="2" fill="#f59e0b">'
                f'<title>{html.escape(d["date"])}: awake load {awake:.1f} min</title>'
                "</rect>"
            )

        if i % label_every == 0 or i == n - 1:
            short_date = str(d["date"])[5:] if len(str(d["date"])) >= 10 else str(d["date"])
            elems.append(
                f'<text x="{cx:.1f}" y="{height - 16}" fill="#94a3b8" font-size="11" '
                f'text-anchor="middle">{html.escape(short_date)}</text>'
            )

    elems.append(
        '<text x="14" y="14" fill="#64748b" font-size="10">min</text>'
    )
    elems.append(
        f'<text x="{pad_l + pw / 2:.1f}" y="{height - 2}" fill="#64748b" '
        f'font-size="10" text-anchor="middle">'
        f'UTC Date · threshold {awake_load_kw:.2f} kW</text>'
    )
    elems.append("</svg>")
    return "\n".join(elems)


def render_power_audit_html(
    db: Database,
    *,
    vin: Optional[str] = None,
    days: int = 14,
) -> str:
    """Render a zero-CDN dark-mode HTML parked power & wakeup audit."""
    data = analyze_parked_power(db, vin=vin, days=days, redact=True)
    verdict = str(data["verdict"])
    verdict_labels = {
        "healthy": ("健康 · HEALTHY", "#22c55e", "rgba(34,197,94,0.14)"),
        "watch": ("关注 · WATCH", "#f59e0b", "rgba(245,158,11,0.14)"),
        "high_drain": ("异常耗电 · HIGH DRAIN", "#ef4444", "rgba(239,68,68,0.16)"),
    }
    v_text, v_fg, v_bg = verdict_labels.get(
        verdict, (verdict.upper(), "#94a3b8", "rgba(148,163,184,0.14)")
    )

    svg = _render_daily_stacked_svg(
        data["daily"], awake_load_kw=float(data["awake_load_kw"])
    )

    ratio = data["cloud_trigger_ratio"]
    ratio_txt = f"{ratio * 100.0:.0f}%" if isinstance(ratio, (int, float)) else "—"
    cloud_kpi = f"{data['cloud_triggered_bootups']}/{data['total_bootups']} ({ratio_txt})"

    reasons_html = "".join(
        f"<li>{html.escape(str(r))}</li>" for r in data["reasons"]
    )

    kind_labels = {
        "12v_topup": '<span class="tag tag-blue">12V 补电</span>',
        "awake_load": '<span class="tag tag-amber">持续唤醒</span>',
        "mixed": '<span class="tag tag-purple">混合负载</span>',
    }
    ep_rows_html = ""
    for ep in reversed(data["episodes"][-100:]):
        pwr_txt = f"{_fmt_opt(ep['avg_kw'], ' kW')} / {_fmt_opt(ep['peak_kw'], ' kW')}"
        v12_txt = (
            f"{ep['min_v12']}–{ep['max_v12']} V"
            if ep["min_v12"] is not None and ep["max_v12"] is not None
            else "—"
        )
        ep_rows_html += (
            "<tr>"
            f"<td>#{ep['episode_id']}</td>"
            f"<td>{html.escape(ep['start_iso'] or '—')}</td>"
            f"<td>{kind_labels.get(ep['kind'], html.escape(str(ep['kind'])))}</td>"
            f"<td>{ep['duration_min']:.1f} min</td>"
            f"<td>{ep['12v_topup_min']:.1f} min</td>"
            f"<td>{ep['awake_load_min']:.1f} min</td>"
            f"<td>{html.escape(pwr_txt)}</td>"
            f"<td>{ep['est_hv_kwh']:.3f} kWh</td>"
            f"<td>{html.escape(v12_txt)}</td>"
            f"<td>{ep['sample_count']}</td>"
            "</tr>"
        )
    if not ep_rows_html:
        ep_rows_html = '<tr><td colspan="10" class="muted">暂无驻车 DC-DC 事件记录</td></tr>'

    window_desc = f"{data['days']} 天" if data["days"] > 0 else "全部历史"

    return f"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="referrer" content="no-referrer">
<title>XPengMate · 驻车供电与休眠审计</title>
<style>
  :root {{
    --bg:#090e1a; --panel:#111827; --panel2:#182234; --line:#243044;
    --fg:#e5edf7; --muted:#94a3b8; --accent:#38bdf8;
    --mono:ui-monospace,SFMono-Regular,Menlo,monospace;
  }}
  * {{ box-sizing:border-box; }}
  body {{ margin:0; background:var(--bg); color:var(--fg); font:14px/1.55 -apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif; }}
  a {{ color:var(--accent); text-decoration:none; }}
  .wrap {{ max-width:1100px; margin:0 auto; padding:22px 18px 48px; }}
  header {{ display:flex; flex-wrap:wrap; justify-content:space-between; align-items:center; gap:12px; margin-bottom:18px; }}
  h1 {{ font-size:20px; margin:0; display:flex; align-items:center; gap:10px; flex-wrap:wrap; }}
  .sub {{ color:var(--muted); font-size:12px; margin-top:4px; }}
  .badge {{ display:inline-block; padding:3px 10px; border-radius:999px; font-size:12px; font-weight:700; color:{v_fg}; background:{v_bg}; border:1px solid {v_fg}; }}
  .nav {{ display:flex; gap:8px; flex-wrap:wrap; }}
  .pill {{ background:var(--panel2); border:1px solid var(--line); border-radius:999px; padding:5px 12px; font-size:12px; color:var(--fg); }}
  .kpis {{ display:grid; grid-template-columns:repeat(auto-fit,minmax(190px,1fr)); gap:12px; margin-bottom:16px; }}
  .kpi {{ background:var(--panel); border:1px solid var(--line); border-radius:12px; padding:14px; }}
  .kpi .lbl {{ color:var(--muted); font-size:12px; }}
  .kpi .val {{ font-size:20px; font-weight:700; margin-top:4px; font-family:var(--mono); }}
  .kpi .hint {{ color:var(--muted); font-size:11px; margin-top:3px; }}
  .card {{ background:var(--panel); border:1px solid var(--line); border-radius:14px; padding:16px; margin-bottom:16px; }}
  .card h2 {{ font-size:15px; margin:0 0 10px; color:#cbd5e1; }}
  .reasons {{ margin:0; padding-left:18px; color:var(--fg); }}
  .reasons li {{ margin:4px 0; }}
  .legend {{ display:flex; flex-wrap:wrap; gap:14px; margin:10px 0 4px; font-size:12px; color:var(--muted); }}
  .leg {{ display:inline-flex; align-items:center; gap:6px; }}
  .leg i {{ display:inline-block; width:10px; height:10px; border-radius:2px; }}
  .tag {{ display:inline-block; padding:2px 8px; border-radius:999px; font-size:11px; font-weight:600; }}
  .tag-blue {{ background:rgba(56,189,248,0.15); color:#7dd3fc; }}
  .tag-amber {{ background:rgba(245,158,11,0.15); color:#fcd34d; }}
  .tag-purple {{ background:rgba(167,139,250,0.15); color:#c4b5fd; }}
  svg {{ width:100%; height:auto; display:block; }}
  .empty {{ padding:32px 16px; text-align:center; color:var(--muted); background:#0b1220; border-radius:10px; }}
  table {{ width:100%; border-collapse:collapse; font-size:13px; }}
  th, td {{ text-align:left; padding:8px 10px; border-bottom:1px solid var(--line); white-space:nowrap; }}
  th {{ color:var(--muted); font-weight:600; }}
  .muted {{ color:var(--muted); }}
  .table-wrap {{ overflow-x:auto; }}
</style>
</head>
<body>
<div class="wrap">
  <header>
    <div>
      <h1>XPengMate · 驻车供电与休眠审计 <span class="badge">{html.escape(v_text)}</span></h1>
      <div class="sub">VIN: {html.escape(data['vin_masked'])} · 统计窗口: {window_desc} ({data['observed_days']} 天有数据) · 已忽略过期帧 {data['stale_samples_ignored']} 条 · 零 CDN 离线 SVG</div>
    </div>
    <nav class="nav">
      <a class="pill" href="/">← 静态总览</a>
      <a class="pill" href="/live">实时驾驶舱</a>
      <a class="pill" href="/bms">150 电芯体检</a>
      <a class="pill" href="/charges/compare">快充对比</a>
    </nav>
  </header>

  <section class="kpis">
    <div class="kpi">
      <div class="lbl">驻车 DC-DC 事件</div>
      <div class="val">{data['episode_count']} 次</div>
      <div class="hint">中位间隔 {_fmt_opt(data['median_gap_hours'], ' h')} · 日均 {data['avg_daily_dcdc_min']:.1f} min</div>
    </div>
    <div class="kpi">
      <div class="lbl">12V 补电时长</div>
      <div class="val">{data['12v_topup_min']:.1f} min</div>
      <div class="hint">&lt; {data['awake_load_kw']:.2f} kW · 日均 {data['avg_daily_topup_min']:.1f} min</div>
    </div>
    <div class="kpi">
      <div class="lbl">持续唤醒负载</div>
      <div class="val">{data['awake_load_min']:.1f} min</div>
      <div class="hint">&gt;= {data['awake_load_kw']:.2f} kW · 日均 {data['avg_daily_awake_min']:.1f} min</div>
    </div>
    <div class="kpi">
      <div class="lbl">估算高压耗电</div>
      <div class="val">{data['est_hv_kwh']:.3f} kWh</div>
      <div class="hint">总驻车 DC-DC {data['total_dcdc_min']:.1f} min</div>
    </div>
    <div class="kpi">
      <div class="lbl">云端轮询触发唤醒</div>
      <div class="val">{html.escape(cloud_kpi)}</div>
      <div class="hint">+5..25s 关联窗口 · 云端轮询 {data['cloud_poll_count']} 次</div>
    </div>
  </section>

  <section class="card">
    <h2>诊断结论与建议</h2>
    <ul class="reasons">{reasons_html}</ul>
  </section>

  <section class="card">
    <h2>每日驻车 DC-DC 时长分布（12V 补电 vs 高负载唤醒）</h2>
    {svg}
    <div class="legend">
      <span class="leg"><i style="background:#38bdf8"></i>12V 补电 (&lt; {data['awake_load_kw']:.2f} kW)</span>
      <span class="leg"><i style="background:#f59e0b"></i>高负载唤醒 (&gt;= {data['awake_load_kw']:.2f} kW)</span>
    </div>
  </section>

  <section class="card">
    <h2>驻车 DC-DC 事件明细（最近 100 条）</h2>
    <div class="table-wrap">
      <table>
        <thead>
          <tr>
            <th>事件</th><th>开始时间</th><th>类型</th><th>总时长</th>
            <th>12V 补电</th><th>高负载唤醒</th><th>均功 / 峰功</th>
            <th>估算 HV</th><th>12V 电压</th><th>采样数</th>
          </tr>
        </thead>
        <tbody>{ep_rows_html}</tbody>
      </table>
    </div>
  </section>
</div>
</body>
</html>
"""
