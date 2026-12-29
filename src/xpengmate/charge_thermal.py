"""800V charging curve, plateau classification, and thermal derating analyzer.

Clean-room, pure-stdlib analytics module for ``xpeng-mate``. Reads
``charging_sessions``, ``charging_samples``, ``local_bms_samples``, and
``gb32960_cell_snapshots`` strictly through :class:`Database` public methods
(:meth:`Database.vehicles`, :meth:`Database.charging_sessions`, and
:meth:`Database.aggregate` — never ``_conn``), and also supports direct
in-memory analysis of structured sample records.

Outputs include:
- Standard window interpolation (``10->80%``, ``20->80%``, ``30->80%``,
  ``80->95%`` taper time, energy, and average kW / C-rate).
- Voltage/current/power plateau detection and station classification
  (800V native DCFC vs 400V booster DCFC vs AC slow charging).
- Thermal derating, cold-gate throttling, cell-imbalance taper, and
  station-limited ceiling attribution with a 0-100 ``session_efficiency_score``.
- Zero-CDN inline SVG power-vs-SOC & temperature-vs-SOC overlay chart plus
  redacted JSON, Markdown, and offline HTML reports.
"""

from __future__ import annotations

import bisect
import html
import json
import math
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple, Union

from .storage import Database
from .vehicle_models import vehicle_model_label

__all__ = [
    "CELL_IMBALANCE_DELTA_MV",
    "COLD_GATE_TEMP_C",
    "DEFAULT_PACK_KWH",
    "HIGH_SOC_IMBALANCE_FLOOR",
    "LIMITING_FACTORS",
    "PACK_KWH_LR",
    "PACK_KWH_SR",
    "STANDARD_WINDOWS",
    "STATION_CLASSES",
    "THERMAL_CAP_TEMP_C",
    "ChargeSample",
    "analyze_charging_session",
    "analyze_charging_thermal",
    "format_charge_thermal_json",
    "format_charge_thermal_md",
    "render_charge_thermal_html",
    "render_charge_thermal_svg",
]

PACK_KWH_SR = 66.0
PACK_KWH_LR = 87.5
DEFAULT_PACK_KWH = PACK_KWH_LR

STANDARD_WINDOWS: Tuple[Tuple[str, float, float], ...] = (
    ("10->80%", 10.0, 80.0),
    ("20->80%", 20.0, 80.0),
    ("30->80%", 30.0, 80.0),
    ("80->95%", 80.0, 95.0),
)

COLD_GATE_TEMP_C = 15.0
THERMAL_CAP_TEMP_C = 48.0
CELL_IMBALANCE_DELTA_MV = 30.0
HIGH_SOC_IMBALANCE_FLOOR = 70.0

LIMITING_FACTORS: Tuple[str, ...] = (
    "none",
    "cold_battery",
    "thermal_derating",
    "cell_imbalance",
    "station_power_cap",
    "high_soc_taper",
)

STATION_CLASSES: Tuple[str, ...] = (
    "dc_800v_native",
    "dc_400v_booster",
    "ac_slow",
    "dc_unknown_voltage",
    "unknown",
)

_MAX_VALID_EPOCH_S = 1e12
_MIN_TEMP_C = -60.0
_MAX_TEMP_C = 120.0
_MAX_DELTA_MV = 5000.0
_EPS = 1e-6

_PII_KEYS = frozenset({
    "plate",
    "plate_no",
    "plateNo",
    "latitude",
    "longitude",
    "lat",
    "lon",
    "lng",
    "gps",
    "coords",
    "coordinates",
    "station_name",
    "station_address",
    "station_id",
    "station_operator",
    "operator_name",
    "location",
    "address",
    "phone",
    "mobile",
    "owner",
    "raw",
    "raw_json",
})


@dataclass(frozen=True)
class ChargeSample:
    """Validated single point on a charging curve with optional BMS telemetry."""

    soc: float
    power_kw: float
    observed_at: Optional[float] = None
    voltage_v: Optional[float] = None
    current_a: Optional[float] = None
    min_cell_temp_c: Optional[float] = None
    max_cell_temp_c: Optional[float] = None
    delta_mv: Optional[float] = None


# ---------------------------------------------------------------------------
# Strict numeric coercion & overflow-safe math helpers
# ---------------------------------------------------------------------------


def _finite_float(value: Any) -> Optional[float]:
    """Coerce ``value`` to a finite ``float``; reject ``bool``, NaN, Inf, overflow."""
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
        except (ValueError, OverflowError):
            return None
        return num if math.isfinite(num) else None
    return None


def _strict_int(value: Any) -> Optional[int]:
    """Coerce ``value`` to ``int`` while strictly rejecting ``bool`` and non-finite."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    num = _finite_float(value)
    if num is None:
        return None
    try:
        if num != math.trunc(num):
            return None
        return int(num)
    except (OverflowError, ValueError):
        return None


def _safe_add(a: float, b: float) -> Optional[float]:
    if not (math.isfinite(a) and math.isfinite(b)):
        return None
    res = a + b
    return res if math.isfinite(res) else None


def _safe_sub(a: float, b: float) -> Optional[float]:
    if not (math.isfinite(a) and math.isfinite(b)):
        return None
    res = a - b
    return res if math.isfinite(res) else None


def _safe_mul(a: float, b: float) -> Optional[float]:
    if not (math.isfinite(a) and math.isfinite(b)):
        return None
    res = a * b
    return res if math.isfinite(res) else None


def _safe_div(num: float, den: float, decimals: Optional[int] = None) -> Optional[float]:
    if not (math.isfinite(num) and math.isfinite(den)) or den == 0.0:
        return None
    try:
        val = num / den
    except OverflowError:
        return None
    if not math.isfinite(val):
        return None
    return round(val, decimals) if decimals is not None else val


def _safe_fsum(values: Sequence[float]) -> Optional[float]:
    try:
        total = math.fsum(values)
    except (OverflowError, ValueError):
        return None
    return total if math.isfinite(total) else None


def _safe_mean(values: Sequence[float], decimals: Optional[int] = None) -> Optional[float]:
    if not values:
        return None
    total = _safe_fsum(values)
    if total is not None:
        return _safe_div(total, float(len(values)), decimals)
    n = float(len(values))
    scaled = _safe_fsum([v / n for v in values])
    if scaled is None:
        return None
    return round(scaled, decimals) if decimals is not None else scaled


def _safe_median(values: Sequence[float], decimals: Optional[int] = None) -> Optional[float]:
    if not values:
        return None
    s = sorted(values)
    n = len(s)
    mid = n // 2
    if n % 2 == 1:
        val = s[mid]
    else:
        lo, hi = s[mid - 1], s[mid]
        diff = _safe_sub(hi, lo)
        if diff is not None:
            val = _safe_add(lo, diff * 0.5)
        else:
            val = _safe_add(lo * 0.5, hi * 0.5)
        if val is None:
            return None
    return round(val, decimals) if decimals is not None else val


def _safe_round(value: Optional[float], decimals: int = 1) -> Optional[float]:
    if value is None or not math.isfinite(value):
        return None
    return round(value, decimals)


def _validate_pack_kwh(pack_kwh: Any) -> float:
    num = _finite_float(pack_kwh)
    if num is None or num <= 0.0 or num > 1000.0:
        raise ValueError(
            "pack_kwh must be a finite positive number in (0, 1000]"
        )
    return num


def _normalize_timestamp_s(
    raw_s: Any = None,
    raw_ms: Any = None,
) -> Optional[float]:
    """Normalize seconds or millisecond epoch to finite seconds, or ``None``."""
    ts = _finite_float(raw_s)
    if ts is not None:
        if ts < 0.0:
            return None
        if 1e11 <= ts <= 1e14:
            ts = ts / 1000.0
        if 0.0 <= ts <= _MAX_VALID_EPOCH_S:
            return ts
        return None
    ts_ms = _finite_float(raw_ms)
    if ts_ms is not None and 0.0 <= ts_ms <= _MAX_VALID_EPOCH_S * 1000.0:
        return ts_ms / 1000.0
    return None


def _mask_vin(vin: Optional[str]) -> str:
    if not vin:
        return "UNKNOWN"
    text = str(vin).strip()
    if not text:
        return "UNKNOWN"
    if len(text) <= 8:
        return "***"
    return f"{text[:4]}***{text[-4:]}"


def _iso_utc(ts: Optional[float]) -> str:
    if ts is None or not math.isfinite(ts):
        return ""
    if ts < 0.0 or ts > 4_102_444_800.0:  # 2100-01-01 UTC
        return ""
    try:
        return datetime.fromtimestamp(float(ts), tz=timezone.utc).strftime(
            "%Y-%m-%d %H:%M UTC"
        )
    except (OSError, OverflowError, ValueError):
        return ""


def _infer_pack_kwh_from_vehicle(vehicle_row: Optional[Mapping[str, Any]]) -> float:
    """Infer 66.0 vs 87.5 kWh from vehicle metadata when ``pack_kwh`` is omitted."""
    if not vehicle_row:
        return DEFAULT_PACK_KWH
    vtype_code = vehicle_row["vehicle_type_code"] if "vehicle_type_code" in vehicle_row.keys() else None
    vtype_name = vehicle_row["vehicle_type_name"] if "vehicle_type_name" in vehicle_row.keys() else None
    text = f"{vtype_code or ''} {vtype_name or ''}".lower()
    if any(tok in text for tok in ("580", "66kwh", "66 kwh", "standard", "sr", "lfp")):
        return PACK_KWH_SR
    if any(tok in text for tok in ("755", "700", "87.5", "long", "max", "lr", "nmc")):
        return PACK_KWH_LR
    label = vehicle_model_label(vtype_code, vtype_name)
    if label == "M03":
        return PACK_KWH_SR
    return DEFAULT_PACK_KWH


# ---------------------------------------------------------------------------
# Sample parsing, sorting, deduplication
# ---------------------------------------------------------------------------


def _get_field(obj: Any, names: Sequence[str]) -> Any:
    if isinstance(obj, Mapping):
        for name in names:
            if name in obj and obj[name] is not None:
                return obj[name]
        return None
    for name in names:
        val = getattr(obj, name, None)
        if val is not None:
            return val
    return None


def _coerce_temp(val: Any) -> Optional[float]:
    num = _finite_float(val)
    if num is None or num < _MIN_TEMP_C or num > _MAX_TEMP_C:
        return None
    return num


def _coerce_sample(raw: Any) -> Optional[ChargeSample]:
    """Validate and normalize one sample mapping or :class:`ChargeSample`."""
    if isinstance(raw, ChargeSample):
        soc = _finite_float(raw.soc)
        pwr = _finite_float(raw.power_kw)
        if soc is None or soc < 0.0 or soc > 100.0:
            return None
        if pwr is None or pwr < 0.0:
            return None
        ts = _normalize_timestamp_s(raw.observed_at)
        volt = _finite_float(raw.voltage_v)
        if volt is not None and volt <= 0.0:
            volt = None
        curr = _finite_float(raw.current_a)
        if curr is not None:
            curr = abs(curr)
        tmin = _coerce_temp(raw.min_cell_temp_c)
        tmax = _coerce_temp(raw.max_cell_temp_c)
        if tmin is None and tmax is not None:
            tmin = tmax
        elif tmax is None and tmin is not None:
            tmax = tmin
        elif tmin is not None and tmax is not None and tmin > tmax:
            tmin, tmax = tmax, tmin
        dmv = _finite_float(raw.delta_mv)
        if dmv is not None and (dmv < 0.0 or dmv > _MAX_DELTA_MV):
            dmv = None
        return ChargeSample(
            soc=soc,
            power_kw=pwr,
            observed_at=ts,
            voltage_v=volt,
            current_a=curr,
            min_cell_temp_c=tmin,
            max_cell_temp_c=tmax,
            delta_mv=dmv,
        )

    if not isinstance(raw, Mapping) and not hasattr(raw, "__dict__"):
        return None

    soc = _finite_float(_get_field(raw, ("soc", "soc_hv", "battery_soc")))
    if soc is None or soc < 0.0 or soc > 100.0:
        return None

    volt = _finite_float(_get_field(raw, ("voltage_v", "voltage", "pack_volt")))
    if volt is not None and volt <= 0.0:
        volt = None

    curr_raw = _finite_float(_get_field(raw, ("current_a", "current", "pack_current")))
    curr = abs(curr_raw) if curr_raw is not None else None

    pwr = _finite_float(_get_field(raw, ("power_kw", "power")))
    if pwr is not None and pwr < 0.0:
        return None
    if pwr is None and volt is not None and curr is not None:
        watts = _safe_mul(volt, curr)
        pwr = _safe_div(watts, 1000.0) if watts is not None else None
    if pwr is None or pwr < 0.0:
        return None

    ts = _normalize_timestamp_s(
        _get_field(raw, ("observed_at", "ts", "timestamp")),
        _get_field(raw, ("ts_ms", "server_ts_ms")),
    )

    tmin = _coerce_temp(_get_field(raw, ("min_cell_temp_c", "temp_min_c", "min_temp_c")))
    tmax = _coerce_temp(_get_field(raw, ("max_cell_temp_c", "temp_max_c", "max_temp_c")))
    if tmin is None and tmax is not None:
        tmin = tmax
    elif tmax is None and tmin is not None:
        tmax = tmin
    elif tmin is not None and tmax is not None and tmin > tmax:
        tmin, tmax = tmax, tmin

    dmv = _finite_float(_get_field(raw, ("delta_mv", "cell_diff_mv")))
    if dmv is None:
        cmax = _finite_float(_get_field(raw, ("cell_max_mv",)))
        cmin = _finite_float(_get_field(raw, ("cell_min_mv",)))
        if cmax is not None and cmin is not None:
            diff = _safe_sub(cmax, cmin)
            if diff is not None and diff >= 0.0:
                dmv = diff
    if dmv is not None and (dmv < 0.0 or dmv > _MAX_DELTA_MV):
        dmv = None

    return ChargeSample(
        soc=soc,
        power_kw=pwr,
        observed_at=ts,
        voltage_v=volt,
        current_a=curr,
        min_cell_temp_c=tmin,
        max_cell_temp_c=tmax,
        delta_mv=dmv,
    )


def _merge_duplicate_samples(group: Sequence[ChargeSample]) -> ChargeSample:
    """Merge duplicate samples sharing identical timestamp/SOC without skew."""
    if len(group) == 1:
        return group[0]
    soc_v = _safe_mean([g.soc for g in group]) or group[-1].soc
    pwr_v = _safe_mean([g.power_kw for g in group])
    if pwr_v is None:
        pwr_v = group[-1].power_kw
    ts_vals = [g.observed_at for g in group if g.observed_at is not None]
    ts_v = ts_vals[0] if ts_vals else None
    v_vals = [g.voltage_v for g in group if g.voltage_v is not None]
    volt_v = _safe_mean(v_vals) if v_vals else None
    i_vals = [g.current_a for g in group if g.current_a is not None]
    curr_v = _safe_mean(i_vals) if i_vals else None
    tmins = [g.min_cell_temp_c for g in group if g.min_cell_temp_c is not None]
    tmaxs = [g.max_cell_temp_c for g in group if g.max_cell_temp_c is not None]
    dmvs = [g.delta_mv for g in group if g.delta_mv is not None]
    return ChargeSample(
        soc=soc_v,
        power_kw=pwr_v,
        observed_at=ts_v,
        voltage_v=volt_v,
        current_a=curr_v,
        min_cell_temp_c=min(tmins) if tmins else None,
        max_cell_temp_c=max(tmaxs) if tmaxs else None,
        delta_mv=max(dmvs) if dmvs else None,
    )


def _prepare_samples(raw_samples: Sequence[Any]) -> Tuple[List[ChargeSample], int, int]:
    """Validate, sort, and deduplicate samples.

    Returns ``(clean_samples, rejected_count, duplicate_merged_count)``.
    """
    valid: List[Tuple[int, ChargeSample]] = []
    rejected = 0
    for idx, item in enumerate(raw_samples):
        parsed = _coerce_sample(item)
        if parsed is None:
            rejected += 1
        else:
            valid.append((idx, parsed))

    if not valid:
        return [], rejected, 0

    all_have_ts = all(s.observed_at is not None for _, s in valid)
    if all_have_ts:
        valid.sort(key=lambda pair: (pair[1].observed_at, pair[1].soc, pair[0]))  # type: ignore[arg-type]
    else:
        # Preserve timestamp order where all present, otherwise sort by SOC.
        valid.sort(
            key=lambda pair: (
                pair[1].soc,
                pair[1].observed_at if pair[1].observed_at is not None else float("inf"),
                pair[0],
            )
        )

    deduped: List[ChargeSample] = []
    dup_merged = 0
    i = 0
    n = len(valid)
    while i < n:
        base = valid[i][1]
        group = [base]
        j = i + 1
        while j < n:
            cand = valid[j][1]
            same_key = (
                abs(cand.observed_at - base.observed_at) <= _EPS  # type: ignore[operator]
                if (all_have_ts and cand.observed_at is not None and base.observed_at is not None)
                else abs(cand.soc - base.soc) <= _EPS
            )
            if same_key:
                group.append(cand)
                j += 1
            else:
                break
        if len(group) > 1:
            dup_merged += len(group) - 1
        deduped.append(_merge_duplicate_samples(group))
        i = j

    return deduped, rejected, dup_merged


# ---------------------------------------------------------------------------
# Standard SOC window interpolation
# ---------------------------------------------------------------------------


def _lerp(a: float, b: float, frac: float) -> Optional[float]:
    diff = _safe_sub(b, a)
    if diff is None:
        p1 = _safe_mul(a, 1.0 - frac)
        p2 = _safe_mul(b, frac)
        if p1 is None or p2 is None:
            return None
        return _safe_add(p1, p2)
    step = _safe_mul(diff, frac)
    if step is None:
        return None
    return _safe_add(a, step)


def _interpolate_window(
    samples: Sequence[ChargeSample],
    label: str,
    soc_lo: float,
    soc_hi: float,
    pack_kwh: float,
) -> Dict[str, Any]:
    """Interpolate duration, energy, and average kW across ``[soc_lo, soc_hi]``."""
    empty = {
        "window": label,
        "start_soc": soc_lo,
        "end_soc": soc_hi,
        "covered": False,
        "duration_min": None,
        "avg_kw": None,
        "peak_kw": None,
        "avg_c_rate": None,
        "energy_kwh": None,
    }
    if len(samples) < 2:
        return empty

    # Find entry crossing of soc_lo
    entry_idx: Optional[int] = None
    entry_exact = False
    entry_pt: Optional[Tuple[Optional[float], float, float]] = None
    for i, s in enumerate(samples):
        if s.soc >= soc_lo - _EPS:
            if i == 0:
                if abs(s.soc - soc_lo) <= _EPS:
                    entry_idx = 0
                    entry_exact = True
                    entry_pt = (s.observed_at, soc_lo, s.power_kw)
                else:
                    return empty  # Started above soc_lo
            else:
                prev = samples[i - 1]
                if abs(s.soc - soc_lo) <= _EPS:
                    entry_idx = i
                    entry_exact = True
                    entry_pt = (s.observed_at, soc_lo, s.power_kw)
                else:
                    ds = s.soc - prev.soc
                    if ds <= _EPS:
                        entry_idx = i
                        entry_exact = True
                        entry_pt = (s.observed_at, soc_lo, s.power_kw)
                    else:
                        frac = max(0.0, min(1.0, (soc_lo - prev.soc) / ds))
                        t_lo = (
                            _lerp(prev.observed_at, s.observed_at, frac)
                            if (prev.observed_at is not None and s.observed_at is not None)
                            else None
                        )
                        p_lo = _lerp(prev.power_kw, s.power_kw, frac)
                        if p_lo is None:
                            return empty
                        entry_idx = i
                        entry_pt = (t_lo, soc_lo, p_lo)
            break

    if entry_idx is None or entry_pt is None:
        return empty

    # Find exit crossing of soc_hi at or after entry_idx
    exit_idx: Optional[int] = None
    exit_pt: Optional[Tuple[Optional[float], float, float]] = None
    for j in range(entry_idx, len(samples)):
        s = samples[j]
        if s.soc >= soc_hi - _EPS:
            if j == 0:
                return empty
            prev = samples[j - 1]
            if abs(s.soc - soc_hi) <= _EPS:
                exit_idx = j
                exit_pt = (s.observed_at, soc_hi, s.power_kw)
            else:
                ds = s.soc - prev.soc
                if ds <= _EPS:
                    exit_idx = j
                    exit_pt = (s.observed_at, soc_hi, s.power_kw)
                else:
                    frac = max(0.0, min(1.0, (soc_hi - prev.soc) / ds))
                    t_hi = (
                        _lerp(prev.observed_at, s.observed_at, frac)
                        if (prev.observed_at is not None and s.observed_at is not None)
                        else None
                    )
                    p_hi = _lerp(prev.power_kw, s.power_kw, frac)
                    if p_hi is None:
                        return empty
                    exit_idx = j
                    exit_pt = (t_hi, soc_hi, p_hi)
            break

    if exit_idx is None or exit_pt is None:
        return empty

    clipped: List[Tuple[Optional[float], float, float]] = [entry_pt]
    start_interior = entry_idx + 1 if entry_exact else entry_idx
    for k in range(start_interior, exit_idx):
        sk = samples[k]
        clipped.append((sk.observed_at, sk.soc, sk.power_kw))
    clipped.append(exit_pt)

    peak_kw = max(pt[2] for pt in clipped)

    all_ts = all(pt[0] is not None for pt in clipped)
    t_lo_v = clipped[0][0]
    t_hi_v = clipped[-1][0]
    dt_total = (
        _safe_sub(t_hi_v, t_lo_v)
        if (all_ts and t_lo_v is not None and t_hi_v is not None)
        else None
    )

    duration_min: Optional[float] = None
    avg_kw: Optional[float] = None
    energy_kwh: Optional[float] = None

    if dt_total is not None and dt_total > _EPS:
        duration_min = _safe_div(dt_total, 60.0, 2)
        weighted_segs: List[float] = []
        energy_segs: List[float] = []
        overflowed = False
        for a, b in zip(clipped, clipped[1:]):
            dt = _safe_sub(b[0], a[0])  # type: ignore[arg-type]
            if dt is None or dt < 0.0:
                continue
            p_mid = _safe_mean([a[2], b[2]])
            if p_mid is None:
                overflowed = True
                break
            w_seg = _safe_mul(p_mid, dt)
            e_seg = _safe_mul(p_mid, dt / 3600.0)
            if w_seg is None or e_seg is None:
                overflowed = True
                break
            weighted_segs.append(w_seg)
            energy_segs.append(e_seg)
        if not overflowed and weighted_segs:
            w_sum = _safe_fsum(weighted_segs)
            e_sum = _safe_fsum(energy_segs)
            if w_sum is not None:
                avg_kw = _safe_div(w_sum, dt_total, 1)
            if e_sum is not None:
                energy_kwh = _safe_round(e_sum, 3)
        if avg_kw is None:
            avg_kw = _safe_mean([pt[2] for pt in clipped], 1)
    else:
        # Timestamp-less fallback: SOC-weighted trapezoidal average
        soc_segs: List[float] = []
        soc_span_total = 0.0
        for a, b in zip(clipped, clipped[1:]):
            ds = b[1] - a[1]
            if ds <= 0.0:
                continue
            p_mid = _safe_mean([a[2], b[2]])
            if p_mid is None:
                continue
            seg = _safe_mul(p_mid, ds)
            if seg is not None:
                soc_segs.append(seg)
                soc_span_total += ds
        if soc_segs and soc_span_total > _EPS:
            w_sum = _safe_fsum(soc_segs)
            if w_sum is not None:
                avg_kw = _safe_div(w_sum, soc_span_total, 1)
        if avg_kw is None:
            avg_kw = _safe_mean([pt[2] for pt in clipped], 1)

    avg_c_rate = (
        _safe_div(avg_kw, pack_kwh, 2) if avg_kw is not None else None
    )
    return {
        "window": label,
        "start_soc": soc_lo,
        "end_soc": soc_hi,
        "covered": True,
        "duration_min": duration_min,
        "avg_kw": avg_kw,
        "peak_kw": _safe_round(peak_kw, 1),
        "avg_c_rate": avg_c_rate,
        "energy_kwh": energy_kwh,
    }


# ---------------------------------------------------------------------------
# Plateau detection & 800V vs 400V booster / AC classification
# ---------------------------------------------------------------------------


def _detect_plateau(
    samples: Sequence[ChargeSample],
    extractor: str,
    *,
    rel_tol: float,
    abs_tol: float,
    min_value: float,
    max_soc: Optional[float] = None,
    min_points: int = 3,
    min_soc_span: float = 10.0,
) -> Dict[str, Any]:
    """Find the widest contiguous plateau where a metric stays within tolerance."""
    empty = {
        "detected": False,
        "mean": None,
        "min": None,
        "max": None,
        "spread": None,
        "soc_start": None,
        "soc_end": None,
        "soc_span": 0.0,
        "duration_min": None,
        "sample_count": 0,
    }
    pts: List[Tuple[ChargeSample, float]] = []
    for s in samples:
        if s.power_kw <= 0.5:
            continue
        if max_soc is not None and s.soc > max_soc:
            continue
        val = getattr(s, extractor)
        if val is None or not math.isfinite(val) or val < min_value:
            continue
        pts.append((s, float(val)))

    if len(pts) < min_points:
        return empty

    min_dq: deque[int] = deque()
    max_dq: deque[int] = deque()
    left = 0
    best_range: Optional[Tuple[int, int, float]] = None  # (l, r, score)

    for right, (_, val) in enumerate(pts):
        while min_dq and pts[min_dq[-1]][1] >= val:
            min_dq.pop()
        min_dq.append(right)
        while max_dq and pts[max_dq[-1]][1] <= val:
            max_dq.pop()
        max_dq.append(right)

        while left <= right:
            lo_v = pts[min_dq[0]][1]
            hi_v = pts[max_dq[0]][1]
            spread = _safe_sub(hi_v, lo_v)
            mid = _safe_mean([lo_v, hi_v])
            if spread is None or mid is None:
                left += 1
            else:
                tol = max(abs_tol, mid * rel_tol)
                if spread <= tol:
                    break
                left += 1
            if min_dq and min_dq[0] < left:
                min_dq.popleft()
            if max_dq and max_dq[0] < left:
                max_dq.popleft()

        count = right - left + 1
        if count >= min_points:
            soc_span = max(0.0, pts[right][0].soc - pts[left][0].soc)
            score = soc_span * 100.0 + float(count)
            if best_range is None or score > best_range[2]:
                best_range = (left, right, score)

    if best_range is None:
        return empty

    l_idx, r_idx, _ = best_range
    window_pts = pts[l_idx : r_idx + 1]
    vals = [v for _, v in window_pts]
    s_start = window_pts[0][0]
    s_end = window_pts[-1][0]
    soc_span = max(0.0, s_end.soc - s_start.soc)
    count = len(window_pts)

    dur_min: Optional[float] = None
    if s_start.observed_at is not None and s_end.observed_at is not None:
        dt = _safe_sub(s_end.observed_at, s_start.observed_at)
        if dt is not None and dt >= 0.0:
            dur_min = _safe_div(dt, 60.0, 2)

    mean_v = _safe_mean(vals, 1)
    lo_v = min(vals)
    hi_v = max(vals)
    spread_v = _safe_sub(hi_v, lo_v)
    detected = count >= min_points and (soc_span >= min_soc_span or count >= 4)

    return {
        "detected": detected,
        "mean": mean_v,
        "min": _safe_round(lo_v, 1),
        "max": _safe_round(hi_v, 1),
        "spread": _safe_round(spread_v, 1),
        "soc_start": _safe_round(s_start.soc, 1),
        "soc_end": _safe_round(s_end.soc, 1),
        "soc_span": round(soc_span, 1),
        "duration_min": dur_min,
        "sample_count": count,
    }


def _classify_station(
    samples: Sequence[ChargeSample],
    *,
    peak_kw: Optional[float],
    median_v: Optional[float],
    max_a: Optional[float],
    power_plateau: Dict[str, Any],
    cold_gate_detected: bool,
    thermal_cap_detected: bool,
) -> Tuple[str, str]:
    """Classify charging architecture: 800V native, 400V booster, or AC slow."""
    if peak_kw is None or peak_kw <= 0.0:
        return "unknown", "No active positive charging power observed."

    # AC slow charging (single/three-phase OBC <= 22 kW)
    if (
        peak_kw <= 22.0
        and (max_a is None or max_a <= 42.0)
        and (peak_kw <= 11.5 or (not cold_gate_detected and not thermal_cap_detected))
    ):
        return (
            "ac_slow",
            f"Low steady power (peak {peak_kw:.1f} kW) consistent with onboard AC charger.",
        )

    # Direct 400V-band charger voltage (legacy 400V / 500V-max DCFC pile)
    if median_v is not None and 250.0 <= median_v < 480.0:
        return (
            "dc_400v_booster",
            f"Charger/bus voltage median {median_v:.1f} V (< 480 V) indicates 400V booster DCFC.",
        )

    # Pack-side 800V voltage with constant-power 400V rear-motor booster signature
    # (~75-115 kW flat ceiling while pack voltage rises and pack current slopes down).
    if (
        median_v is not None
        and median_v >= 480.0
        and power_plateau["detected"]
        and power_plateau["mean"] is not None
        and 75.0 <= power_plateau["mean"] <= 115.0
        and peak_kw <= 125.0
    ):
        plat_pts = [
            s
            for s in samples
            if s.power_kw > 0.5
            and power_plateau["soc_start"] is not None
            and power_plateau["soc_end"] is not None
            and (power_plateau["soc_start"] - _EPS) <= s.soc <= (power_plateau["soc_end"] + _EPS)
            and s.voltage_v is not None
            and s.current_a is not None
        ]
        if len(plat_pts) >= 3:
            v_rise = _safe_sub(plat_pts[-1].voltage_v, plat_pts[0].voltage_v)  # type: ignore[arg-type]
            i_start = plat_pts[0].current_a  # type: ignore[assignment]
            i_end = plat_pts[-1].current_a  # type: ignore[assignment]
            i_drop = (
                _safe_div(i_start - i_end, i_start)  # type: ignore[operator]
                if (i_start is not None and i_end is not None and i_start > 0.0)
                else None
            )
            if (
                v_rise is not None
                and v_rise >= 12.0
                and i_drop is not None
                and i_drop >= 0.04
            ):
                return (
                    "dc_400v_booster",
                    f"Flat {power_plateau['mean']:.1f} kW ceiling with rising pack voltage "
                    f"(+{v_rise:.1f} V) and tapering current matches 400V boost-converter cap.",
                )

    if median_v is not None and median_v >= 480.0:
        return (
            "dc_800v_native",
            f"High-voltage pack bus (median {median_v:.1f} V >= 480 V) on native 800V DCFC.",
        )

    if median_v is None and peak_kw >= 130.0:
        return (
            "dc_800v_native",
            f"High peak power ({peak_kw:.1f} kW >= 130 kW) indicates native 800V DCFC.",
        )

    return (
        "dc_unknown_voltage",
        f"DC charging (peak {peak_kw:.1f} kW) without pack/pile voltage telemetry.",
    )


# ---------------------------------------------------------------------------
# Thermal, cell-imbalance, station-cap attribution & efficiency scoring
# ---------------------------------------------------------------------------


def _compute_active_avg_kw(samples: Sequence[ChargeSample]) -> Optional[float]:
    """Compute time-weighted (or sample-mean) average power over active samples."""
    active = [s for s in samples if s.power_kw > 0.0]
    if not active:
        return None
    if len(active) == 1:
        return _safe_round(active[0].power_kw, 1)

    if all(s.observed_at is not None for s in active):
        dt_total = _safe_sub(active[-1].observed_at, active[0].observed_at)  # type: ignore[arg-type]
        if dt_total is not None and dt_total > _EPS:
            segs: List[float] = []
            ok = True
            for a, b in zip(active, active[1:]):
                dt = _safe_sub(b.observed_at, a.observed_at)  # type: ignore[arg-type]
                if dt is None or dt < 0.0:
                    continue
                p_mid = _safe_mean([a.power_kw, b.power_kw])
                if p_mid is None:
                    ok = False
                    break
                seg = _safe_mul(p_mid, dt)
                if seg is None:
                    ok = False
                    break
                segs.append(seg)
            if ok and segs:
                w_sum = _safe_fsum(segs)
                if w_sum is not None:
                    res = _safe_div(w_sum, dt_total, 1)
                    if res is not None:
                        return res

    return _safe_mean([s.power_kw for s in active], 1)


def _compute_efficiency_score(
    *,
    station_class: str,
    peak_kw: Optional[float],
    ref_avg_kw: Optional[float],
    pack_kwh: float,
    cold_gate_detected: bool,
    thermal_cap_detected: bool,
    cell_imbalance_detected: bool,
    station_cap_detected: bool,
    high_soc_taper_detected: bool,
    start_min_temp_c: Optional[float],
    peak_max_temp_c: Optional[float],
    high_soc_max_delta_mv: Optional[float],
) -> float:
    """Compute a strictly bounded 0-100 ``session_efficiency_score``."""
    if peak_kw is None or peak_kw <= 0.0 or ref_avg_kw is None or ref_avg_kw <= 0.0:
        return 0.0

    if station_class == "ac_slow":
        # AC charging is scored on consistency & battery health rather than 800V C-rate.
        score = 92.0
        if cold_gate_detected:
            deficit = max(0.0, COLD_GATE_TEMP_C - (start_min_temp_c or 0.0))
            score -= min(18.0, 6.0 + deficit * 0.8)
        if thermal_cap_detected:
            excess = max(0.0, (peak_max_temp_c or THERMAL_CAP_TEMP_C) - THERMAL_CAP_TEMP_C)
            score -= min(25.0, 12.0 + excess * 2.5)
        if cell_imbalance_detected:
            excess_mv = max(0.0, (high_soc_max_delta_mv or CELL_IMBALANCE_DELTA_MV) - CELL_IMBALANCE_DELTA_MV)
            score -= min(20.0, 8.0 + excess_mv * 0.4)
        return round(max(0.0, min(100.0, score)), 1)

    avg_c = _safe_div(ref_avg_kw, pack_kwh) or 0.0
    peak_c = _safe_div(peak_kw, pack_kwh) or 0.0

    # Reference native 800V DCFC benchmarks: 1.8C sustained 10->80%, 2.2C peak
    speed_pts = min(60.0, max(0.0, (avg_c / 1.8) * 60.0))
    peak_pts = min(15.0, max(0.0, (peak_c / 2.2) * 15.0))
    health_pts = 25.0

    if cold_gate_detected:
        deficit = max(0.0, COLD_GATE_TEMP_C - (start_min_temp_c or 0.0))
        health_pts -= min(15.0, 8.0 + deficit * 0.6)
    if thermal_cap_detected:
        excess = max(0.0, (peak_max_temp_c or THERMAL_CAP_TEMP_C) - THERMAL_CAP_TEMP_C)
        health_pts -= min(18.0, 10.0 + excess * 1.5)
    if cell_imbalance_detected:
        excess_mv = max(0.0, (high_soc_max_delta_mv or CELL_IMBALANCE_DELTA_MV) - CELL_IMBALANCE_DELTA_MV)
        health_pts -= min(14.0, 7.0 + excess_mv * 0.35)
    if station_cap_detected:
        health_pts -= 8.0
    if high_soc_taper_detected:
        health_pts -= 6.0

    total = speed_pts + peak_pts + max(0.0, health_pts)
    if not math.isfinite(total):
        return 0.0
    return round(max(0.0, min(100.0, total)), 1)


def analyze_charging_session(
    samples: Sequence[Any],
    *,
    pack_kwh: float = DEFAULT_PACK_KWH,
    session_id: Optional[int] = None,
    vin: Optional[str] = None,
    started_at: Optional[float] = None,
    ended_at: Optional[float] = None,
    start_soc: Optional[float] = None,
    end_soc: Optional[float] = None,
    reported_peak_kw: Optional[float] = None,
    energy_added_kwh: Optional[float] = None,
    redact: bool = True,
) -> Dict[str, Any]:
    """Analyze a single charging session from structured sample records.

    Handles unsorted, duplicate, single-point, empty, or missing-temperature
    inputs without raising ``OverflowError`` or emitting non-finite numbers.
    """
    pack = _validate_pack_kwh(pack_kwh)
    clean, rejected_count, dup_merged = _prepare_samples(samples)

    meta_start_ts = _normalize_timestamp_s(started_at)
    meta_end_ts = _normalize_timestamp_s(ended_at)
    meta_start_soc = _finite_float(start_soc)
    if meta_start_soc is not None and not (0.0 <= meta_start_soc <= 100.0):
        meta_start_soc = None
    meta_end_soc = _finite_float(end_soc)
    if meta_end_soc is not None and not (0.0 <= meta_end_soc <= 100.0):
        meta_end_soc = None
    meta_peak_kw = _finite_float(reported_peak_kw)
    if meta_peak_kw is not None and meta_peak_kw < 0.0:
        meta_peak_kw = None
    meta_energy = _finite_float(energy_added_kwh)
    if meta_energy is not None and meta_energy < 0.0:
        meta_energy = None

    ts_list = [s.observed_at for s in clean if s.observed_at is not None]
    eff_start_ts = ts_list[0] if ts_list else meta_start_ts
    eff_end_ts = ts_list[-1] if ts_list else meta_end_ts
    if meta_start_ts is not None and eff_start_ts is not None:
        eff_start_ts = min(eff_start_ts, meta_start_ts)
    if meta_end_ts is not None and eff_end_ts is not None:
        eff_end_ts = max(eff_end_ts, meta_end_ts)

    duration_min: Optional[float] = None
    if eff_start_ts is not None and eff_end_ts is not None:
        dt = _safe_sub(eff_end_ts, eff_start_ts)
        if dt is not None and dt >= 0.0:
            duration_min = _safe_div(dt, 60.0, 2)

    eff_start_soc = clean[0].soc if clean else meta_start_soc
    eff_end_soc = clean[-1].soc if clean else meta_end_soc
    soc_delta = (
        _safe_round(_safe_sub(eff_end_soc, eff_start_soc), 1)
        if (eff_start_soc is not None and eff_end_soc is not None)
        else None
    )

    sample_peak_kw = max((s.power_kw for s in clean), default=None)
    peak_kw = sample_peak_kw
    if meta_peak_kw is not None:
        peak_kw = meta_peak_kw if peak_kw is None else max(peak_kw, meta_peak_kw)

    active_avg_kw = _compute_active_avg_kw(clean)
    peak_c_rate = _safe_div(peak_kw, pack, 2) if peak_kw is not None else None
    avg_c_rate = _safe_div(active_avg_kw, pack, 2) if active_avg_kw is not None else None

    # Standard windows
    windows: Dict[str, Dict[str, Any]] = {}
    for label, lo, hi in STANDARD_WINDOWS:
        windows[label] = _interpolate_window(clean, label, lo, hi, pack)

    # Energy estimate from trapezoidal integration if metadata omitted it
    integrated_energy: Optional[float] = None
    if len(clean) >= 2 and all(s.observed_at is not None for s in clean):
        e_segs: List[float] = []
        ok = True
        for a, b in zip(clean, clean[1:]):
            dt = _safe_sub(b.observed_at, a.observed_at)  # type: ignore[arg-type]
            if dt is None or dt < 0.0:
                continue
            p_mid = _safe_mean([a.power_kw, b.power_kw])
            if p_mid is None:
                ok = False
                break
            e_seg = _safe_mul(p_mid, dt / 3600.0)
            if e_seg is None:
                ok = False
                break
            e_segs.append(e_seg)
        if ok and e_segs:
            e_sum = _safe_fsum(e_segs)
            if e_sum is not None:
                integrated_energy = _safe_round(e_sum, 3)

    eff_energy = meta_energy if meta_energy is not None else integrated_energy

    # Voltage & current distributions + plateau detection
    volts = [s.voltage_v for s in clean if s.voltage_v is not None and s.power_kw > 0.5]
    currs = [s.current_a for s in clean if s.current_a is not None and s.power_kw > 0.5]
    median_v = _safe_median(volts, 1)
    min_v = _safe_round(min(volts), 1) if volts else None
    max_v = _safe_round(max(volts), 1) if volts else None
    median_a = _safe_median(currs, 1)
    max_a = _safe_round(max(currs), 1) if currs else None

    voltage_plateau = _detect_plateau(
        clean, "voltage_v", rel_tol=0.04, abs_tol=15.0, min_value=50.0
    )
    current_plateau = _detect_plateau(
        clean, "current_a", rel_tol=0.06, abs_tol=12.0, min_value=25.0, max_soc=82.0
    )
    power_plateau = _detect_plateau(
        clean, "power_kw", rel_tol=0.06, abs_tol=5.0, min_value=15.0, max_soc=82.0
    )

    # Thermal & cell-imbalance telemetry analysis
    temp_samples = [
        s for s in clean if s.min_cell_temp_c is not None or s.max_cell_temp_c is not None
    ]
    temp_available = bool(temp_samples)

    start_min_temp_c: Optional[float] = None
    end_min_temp_c: Optional[float] = None
    peak_max_temp_c: Optional[float] = None
    temp_rise_c: Optional[float] = None
    cold_gate_detected = False
    cold_gate_recovery_kw: Optional[float] = None
    thermal_cap_detected = False
    soc_at_thermal_cap: Optional[float] = None
    power_drop_pct_at_thermal_cap: Optional[float] = None

    if temp_samples:
        min_temps = [s.min_cell_temp_c for s in temp_samples if s.min_cell_temp_c is not None]
        max_temps = [s.max_cell_temp_c for s in temp_samples if s.max_cell_temp_c is not None]
        if min_temps:
            start_min_temp_c = _safe_round(min_temps[0], 1)
            end_min_temp_c = _safe_round(min_temps[-1], 1)
            rise = _safe_sub(min_temps[-1], min_temps[0])
            temp_rise_c = _safe_round(rise, 1)
        if max_temps:
            peak_max_temp_c = _safe_round(max(max_temps), 1)

        # Cold-gate: min_cell_temp_c < 15°C at session start
        if start_min_temp_c is not None and start_min_temp_c < COLD_GATE_TEMP_C:
            cold_gate_detected = True
            cold_pwrs = [
                s.power_kw
                for s in temp_samples
                if s.min_cell_temp_c is not None and s.min_cell_temp_c < COLD_GATE_TEMP_C
            ]
            warm_pwrs = [
                s.power_kw
                for s in temp_samples
                if s.min_cell_temp_c is not None and s.min_cell_temp_c >= COLD_GATE_TEMP_C
            ]
            if cold_pwrs and warm_pwrs:
                rec = _safe_sub(max(warm_pwrs), cold_pwrs[0])
                if rec is not None and rec > 0.0:
                    cold_gate_recovery_kw = _safe_round(rec, 1)

        # Thermal-cap: max_cell_temp_c >= 48°C
        hot_indices = [
            idx
            for idx, s in enumerate(temp_samples)
            if s.max_cell_temp_c is not None and s.max_cell_temp_c >= THERMAL_CAP_TEMP_C
        ]
        if hot_indices:
            thermal_cap_detected = True
            first_hot_idx = hot_indices[0]
            soc_at_thermal_cap = _safe_round(temp_samples[first_hot_idx].soc, 1)
            pre_hot_pwrs = [s.power_kw for s in temp_samples[: first_hot_idx + 1] if s.power_kw > 0.0]
            hot_pwrs = [temp_samples[idx].power_kw for idx in hot_indices if temp_samples[idx].power_kw >= 0.0]
            if pre_hot_pwrs and hot_pwrs:
                ref_p = max(pre_hot_pwrs)
                min_hot_p = min(hot_pwrs)
                if ref_p > 0.0 and min_hot_p < ref_p:
                    drop = _safe_div((ref_p - min_hot_p) * 100.0, ref_p, 1)
                    if drop is not None:
                        power_drop_pct_at_thermal_cap = drop

    # Cell imbalance: delta_mv >= 30 mV near high SOC (>= 70%)
    delta_samples = [s for s in clean if s.delta_mv is not None]
    max_delta_mv = _safe_round(max(s.delta_mv for s in delta_samples), 1) if delta_samples else None  # type: ignore[misc]
    high_soc_deltas = [
        s.delta_mv
        for s in delta_samples
        if s.soc >= HIGH_SOC_IMBALANCE_FLOOR and s.delta_mv is not None
    ]
    high_soc_max_delta_mv = _safe_round(max(high_soc_deltas), 1) if high_soc_deltas else None
    cell_imbalance_detected = (
        high_soc_max_delta_mv is not None
        and high_soc_max_delta_mv >= CELL_IMBALANCE_DELTA_MV
    )

    # Station classification
    station_class, station_reason = _classify_station(
        clean,
        peak_kw=peak_kw,
        median_v=median_v,
        max_a=max_a,
        power_plateau=power_plateau,
        cold_gate_detected=cold_gate_detected,
        thermal_cap_detected=thermal_cap_detected,
    )

    # Station-limited flat ceiling attribution
    expected_native_kw = max(140.0, 2.0 * pack)
    temps_healthy = (not cold_gate_detected) and (not thermal_cap_detected)
    station_cap_detected = False
    if (
        station_class not in ("ac_slow", "unknown")
        and temps_healthy
        and not cell_imbalance_detected
        and peak_kw is not None
    ):
        if station_class == "dc_400v_booster" and peak_kw < expected_native_kw * 0.78:
            station_cap_detected = True
        elif (
            power_plateau["detected"]
            and power_plateau["mean"] is not None
            and power_plateau["mean"] < expected_native_kw * 0.75
            and peak_kw < expected_native_kw * 0.80
        ):
            station_cap_detected = True
        elif (
            current_plateau["detected"]
            and current_plateau["mean"] is not None
            and current_plateau["mean"] <= 260.0
            and peak_kw < expected_native_kw * 0.75
        ):
            station_cap_detected = True

    # High-SOC natural taper attribution
    high_soc_taper_detected = False
    if (
        station_class not in ("ac_slow", "unknown")
        and eff_start_soc is not None
        and eff_end_soc is not None
        and eff_end_soc > 80.0
    ):
        if eff_start_soc >= 75.0:
            high_soc_taper_detected = True
        elif soc_delta is not None and soc_delta > 0.0:
            above_80_span = max(0.0, eff_end_soc - max(80.0, eff_start_soc))
            if (above_80_span / soc_delta) >= 0.60:
                high_soc_taper_detected = True

    # Primary limiting factor selection (severity-weighted)
    factor_weights: Dict[str, float] = {}
    if thermal_cap_detected:
        excess = max(0.0, (peak_max_temp_c or THERMAL_CAP_TEMP_C) - THERMAL_CAP_TEMP_C)
        drop_bonus = (power_drop_pct_at_thermal_cap or 0.0) * 0.35
        factor_weights["thermal_derating"] = 40.0 + min(30.0, excess * 4.0) + drop_bonus
    if cold_gate_detected:
        deficit = max(0.0, COLD_GATE_TEMP_C - (start_min_temp_c or 0.0))
        early_c = _safe_div(clean[0].power_kw, pack) if clean else None
        low_c_bonus = 15.0 if (early_c is not None and early_c < 1.0) else 0.0
        factor_weights["cold_battery"] = 36.0 + min(30.0, deficit * 2.5) + low_c_bonus
    if cell_imbalance_detected:
        excess_mv = max(0.0, (high_soc_max_delta_mv or CELL_IMBALANCE_DELTA_MV) - CELL_IMBALANCE_DELTA_MV)
        factor_weights["cell_imbalance"] = 30.0 + min(25.0, excess_mv * 0.8)
    if station_cap_detected:
        factor_weights["station_power_cap"] = (
            32.0 if station_class == "dc_400v_booster" else 26.0
        )
    if high_soc_taper_detected:
        factor_weights["high_soc_taper"] = 16.0

    detected_factors = sorted(
        factor_weights.keys(), key=lambda k: (-factor_weights[k], k)
    )
    limiting_factor = detected_factors[0] if detected_factors else "none"

    # Reference average kW for efficiency score: prefer 10->80% window if covered
    w_10_80 = windows["10->80%"]
    ref_avg_kw = (
        w_10_80["avg_kw"]
        if (w_10_80["covered"] and w_10_80["avg_kw"] is not None)
        else active_avg_kw
    )
    efficiency_score = _compute_efficiency_score(
        station_class=station_class,
        peak_kw=peak_kw,
        ref_avg_kw=ref_avg_kw,
        pack_kwh=pack,
        cold_gate_detected=cold_gate_detected,
        thermal_cap_detected=thermal_cap_detected,
        cell_imbalance_detected=cell_imbalance_detected,
        station_cap_detected=station_cap_detected,
        high_soc_taper_detected=high_soc_taper_detected,
        start_min_temp_c=start_min_temp_c,
        peak_max_temp_c=peak_max_temp_c,
        high_soc_max_delta_mv=high_soc_max_delta_mv,
    )

    recommendations: List[str] = []
    if cold_gate_detected:
        recommendations.append(
            f"Cold battery at plug-in (min cell {start_min_temp_c:.1f}°C < {COLD_GATE_TEMP_C:.0f}°C): "
            "enable battery pre-conditioning via navigation 15-25 min before DCFC arrival."
        )
    if thermal_cap_detected:
        recommendations.append(
            f"Thermal cap reached (max cell {peak_max_temp_c:.1f}°C >= {THERMAL_CAP_TEMP_C:.0f}°C): "
            "high pack heat triggered power derating; avoid back-to-back high-C sprints or verify coolant loop."
        )
    if cell_imbalance_detected:
        recommendations.append(
            f"High-SOC cell imbalance detected (max delta {high_soc_max_delta_mv:.0f} mV >= "
            f"{CELL_IMBALANCE_DELTA_MV:.0f} mV at >= {HIGH_SOC_IMBALANCE_FLOOR:.0f}% SOC): "
            "schedule a slow AC top-up to 100% for passive cell balancing."
        )
    if station_cap_detected:
        if station_class == "dc_400v_booster":
            recommendations.append(
                "400V booster station ceiling detected with healthy cell temperatures: "
                "use a native 800V supercharger to unlock full C-rate."
            )
        else:
            recommendations.append(
                "Station-limited flat power ceiling with healthy cell temperatures: "
                "charger output (or shared cabinet) capped session speed."
            )
    if high_soc_taper_detected and limiting_factor == "high_soc_taper":
        recommendations.append(
            "Session concentrated in the high-SOC CV taper zone (>80%): "
            "unplugging near 80% maximizes travel time efficiency."
        )
    if not recommendations:
        if station_class == "ac_slow":
            recommendations.append("Healthy AC charging profile with no thermal or balance anomalies.")
        elif clean:
            recommendations.append("Healthy native fast-charging curve with no thermal or station throttling.")
        else:
            recommendations.append("Insufficient charging samples to evaluate curve performance.")

    points_out: List[Dict[str, Any]] = []
    for s in clean:
        pt: Dict[str, Any] = {
            "soc": _safe_round(s.soc, 1),
            "power_kw": _safe_round(s.power_kw, 1),
        }
        if s.observed_at is not None:
            pt["observed_at"] = round(s.observed_at, 1)
        if s.voltage_v is not None:
            pt["voltage_v"] = _safe_round(s.voltage_v, 1)
        if s.current_a is not None:
            pt["current_a"] = _safe_round(s.current_a, 1)
        if s.min_cell_temp_c is not None:
            pt["min_cell_temp_c"] = _safe_round(s.min_cell_temp_c, 1)
        if s.max_cell_temp_c is not None:
            pt["max_cell_temp_c"] = _safe_round(s.max_cell_temp_c, 1)
        if s.delta_mv is not None:
            pt["delta_mv"] = _safe_round(s.delta_mv, 1)
        points_out.append(pt)

    vin_masked = _mask_vin(vin)
    return {
        "session_id": _strict_int(session_id),
        "vin": vin_masked if redact else (str(vin) if vin else None),
        "vin_masked": vin_masked,
        "pack_kwh": round(pack, 2),
        "started_at": _safe_round(eff_start_ts, 1),
        "ended_at": _safe_round(eff_end_ts, 1),
        "started_iso": _iso_utc(eff_start_ts),
        "duration_min": duration_min,
        "start_soc": _safe_round(eff_start_soc, 1),
        "end_soc": _safe_round(eff_end_soc, 1),
        "soc_delta": soc_delta,
        "energy_added_kwh": _safe_round(eff_energy, 3),
        "sample_count": len(clean),
        "rejected_sample_count": rejected_count,
        "duplicate_merged_count": dup_merged,
        "peak_kw": _safe_round(peak_kw, 1),
        "avg_kw": active_avg_kw,
        "peak_c_rate": peak_c_rate,
        "avg_c_rate": avg_c_rate,
        "station_class": station_class,
        "station_class_reason": station_reason,
        "voltage": {
            "min_v": min_v,
            "median_v": median_v,
            "max_v": max_v,
            "plateau": voltage_plateau,
        },
        "current": {
            "median_a": median_a,
            "max_a": max_a,
            "plateau": current_plateau,
        },
        "power_plateau": power_plateau,
        "windows": windows,
        "thermal": {
            "temp_available": temp_available,
            "start_min_temp_c": start_min_temp_c,
            "end_min_temp_c": end_min_temp_c,
            "peak_max_temp_c": peak_max_temp_c,
            "temp_rise_c": temp_rise_c,
            "cold_gate_detected": cold_gate_detected,
            "cold_gate_recovery_kw": cold_gate_recovery_kw,
            "preconditioning_recommended": cold_gate_detected,
            "thermal_cap_detected": thermal_cap_detected,
            "soc_at_thermal_cap": soc_at_thermal_cap,
            "power_drop_pct_at_thermal_cap": power_drop_pct_at_thermal_cap,
            "max_delta_mv": max_delta_mv,
            "high_soc_max_delta_mv": high_soc_max_delta_mv,
            "cell_imbalance_detected": cell_imbalance_detected,
            "station_cap_detected": station_cap_detected,
            "high_soc_taper_detected": high_soc_taper_detected,
        },
        "limiting_factor": limiting_factor,
        "detected_factors": detected_factors,
        "session_efficiency_score": efficiency_score,
        "recommendations": recommendations,
        "points": points_out,
    }


# ---------------------------------------------------------------------------
# Database-backed multi-session analyzer (public Database API only)
# ---------------------------------------------------------------------------


def _table_exists(db: Database, table_name: str) -> bool:
    row = db.aggregate(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
        (table_name,),
    ).fetchone()
    return row is not None


def _load_bms_window(
    db: Database,
    vin: str,
    lo_ts: float,
    hi_ts: float,
) -> List[Dict[str, Any]]:
    """Load BMS thermal & cell-delta rows in ``[lo_ts, hi_ts]`` via ``db.aggregate``."""
    rows_out: List[Dict[str, Any]] = []
    if _table_exists(db, "local_bms_samples"):
        bms_rows = db.aggregate(
            "SELECT observed_at, soc_hv, temp_min_c, temp_max_c, cell_diff_mv, "
            "cell_max_mv, cell_min_mv, pack_volt, pack_current "
            "FROM local_bms_samples "
            "WHERE vin=? AND observed_at >= ? AND observed_at <= ? "
            "ORDER BY observed_at ASC",
            (vin, lo_ts, hi_ts),
        ).fetchall()
        for r in bms_rows:
            ts = _normalize_timestamp_s(r["observed_at"])
            if ts is None:
                continue
            rows_out.append({
                "observed_at": ts,
                "soc_hv": _finite_float(r["soc_hv"]),
                "temp_min_c": _coerce_temp(r["temp_min_c"]),
                "temp_max_c": _coerce_temp(r["temp_max_c"]),
                "cell_diff_mv": _finite_float(r["cell_diff_mv"]),
                "cell_max_mv": _finite_float(r["cell_max_mv"]),
                "cell_min_mv": _finite_float(r["cell_min_mv"]),
                "pack_volt": _finite_float(r["pack_volt"]),
                "pack_current": _finite_float(r["pack_current"]),
            })

    if not rows_out and _table_exists(db, "gb32960_cell_snapshots"):
        gb_rows = db.aggregate(
            "SELECT observed_at, soc_hv, temp_min_c, temp_max_c, cell_diff_mv, "
            "cell_max_mv, cell_min_mv, pack_volt, pack_current "
            "FROM gb32960_cell_snapshots "
            "WHERE vin=? AND observed_at >= ? AND observed_at <= ? "
            "ORDER BY observed_at ASC",
            (vin, lo_ts, hi_ts),
        ).fetchall()
        for r in gb_rows:
            ts = _normalize_timestamp_s(r["observed_at"])
            if ts is None:
                continue
            rows_out.append({
                "observed_at": ts,
                "soc_hv": _finite_float(r["soc_hv"]),
                "temp_min_c": _coerce_temp(r["temp_min_c"]),
                "temp_max_c": _coerce_temp(r["temp_max_c"]),
                "cell_diff_mv": _finite_float(r["cell_diff_mv"]),
                "cell_max_mv": _finite_float(r["cell_max_mv"]),
                "cell_min_mv": _finite_float(r["cell_min_mv"]),
                "pack_volt": _finite_float(r["pack_volt"]),
                "pack_current": _finite_float(r["pack_current"]),
            })

    rows_out.sort(key=lambda item: item["observed_at"])
    return rows_out


def _nearest_bms(
    bms_rows: Sequence[Dict[str, Any]],
    bms_ts: Sequence[float],
    target_ts: float,
    max_gap_s: float,
) -> Optional[Dict[str, Any]]:
    if not bms_rows:
        return None
    pos = bisect.bisect_left(bms_ts, target_ts)
    best: Optional[Dict[str, Any]] = None
    best_dist = max_gap_s + 1.0
    for idx in (pos - 1, pos):
        if 0 <= idx < len(bms_rows):
            dist = abs(bms_ts[idx] - target_ts)
            if dist <= max_gap_s and dist < best_dist:
                best_dist = dist
                best = bms_rows[idx]
    return best


def analyze_charging_thermal(
    db: Database,
    *,
    vin: Optional[str] = None,
    limit: int = 10,
    pack_kwh: Optional[float] = None,
    bms_match_window_s: float = 300.0,
    redact: bool = True,
) -> Dict[str, Any]:
    """Analyze recent charging sessions in ``db`` with BMS thermal correlation."""
    lim_int = _strict_int(limit)
    if lim_int is None or lim_int <= 0:
        raise ValueError("limit must be a positive integer")
    lim = max(1, min(100, lim_int))

    gap_s = _finite_float(bms_match_window_s)
    if gap_s is None or gap_s < 0.0:
        raise ValueError("bms_match_window_s must be a finite non-negative number")

    vehicles = db.vehicles()
    target_vin = vin or (str(vehicles[0]["vin"]) if vehicles else None)
    veh_row = None
    if target_vin:
        for vr in vehicles:
            if str(vr["vin"]) == target_vin:
                veh_row = vr
                break

    eff_pack_kwh = (
        _validate_pack_kwh(pack_kwh)
        if pack_kwh is not None
        else _infer_pack_kwh_from_vehicle(veh_row)
    )
    vin_masked = _mask_vin(target_vin)

    out: Dict[str, Any] = {
        "vin": vin_masked if redact else target_vin,
        "vin_masked": vin_masked,
        "pack_kwh": round(eff_pack_kwh, 2),
        "session_count": 0,
        "overall_peak_kw": None,
        "overall_peak_c_rate": None,
        "best_10_80_min": None,
        "best_10_80_avg_kw": None,
        "avg_efficiency_score": None,
        "limiting_factor_counts": {},
        "sessions": [],
    }
    if not target_vin or not _table_exists(db, "charging_sessions"):
        return out

    has_samples_tbl = _table_exists(db, "charging_samples")
    session_rows = db.charging_sessions(target_vin, limit=lim)

    analyzed: List[Dict[str, Any]] = []
    factor_counts: Dict[str, int] = {}

    for row in session_rows:
        sid = int(row["id"])
        started_at = _normalize_timestamp_s(row["started_at"])
        ended_at = _normalize_timestamp_s(row["ended_at"])
        start_soc = _finite_float(row["start_soc"])
        end_soc = _finite_float(row["end_soc"])
        peak_power = _finite_float(row["peak_power"])
        energy_added = _finite_float(row["energy_added"])
        if energy_added is None and row["raw_json"]:
            try:
                raw_obj = json.loads(row["raw_json"])
                if isinstance(raw_obj, dict):
                    energy_added = _finite_float(raw_obj.get("energy_added_kwh"))
            except (TypeError, ValueError):
                pass

        merged_samples: List[Dict[str, Any]] = []
        if started_at is not None:
            hi_ts = (ended_at if ended_at is not None else started_at + 86400.0) + 120.0
            lo_ts = max(0.0, started_at - 120.0)

            bms_rows = _load_bms_window(
                db, target_vin, max(0.0, lo_ts - gap_s), hi_ts + gap_s
            )
            bms_ts = [b["observed_at"] for b in bms_rows]

            if has_samples_tbl:
                sample_rows = db.aggregate(
                    "SELECT soc, power, voltage, current, observed_at, ts_ms "
                    "FROM charging_samples "
                    "WHERE vin=? AND observed_at >= ? AND observed_at <= ? "
                    "ORDER BY observed_at ASC",
                    (target_vin, lo_ts, hi_ts),
                ).fetchall()
                for sr in sample_rows:
                    obs = _normalize_timestamp_s(sr["observed_at"], sr["ts_ms"])
                    bms = (
                        _nearest_bms(bms_rows, bms_ts, obs, gap_s)
                        if obs is not None
                        else None
                    )
                    volt = _finite_float(sr["voltage"])
                    if volt is None and bms is not None:
                        volt = bms.get("pack_volt")
                    curr = _finite_float(sr["current"])
                    if curr is None and bms is not None and bms.get("pack_current") is not None:
                        curr = abs(bms["pack_current"])
                    merged_samples.append({
                        "soc": sr["soc"],
                        "power_kw": sr["power"],
                        "voltage_v": volt,
                        "current_a": curr,
                        "observed_at": obs,
                        "min_cell_temp_c": bms["temp_min_c"] if bms else None,
                        "max_cell_temp_c": bms["temp_max_c"] if bms else None,
                        "delta_mv": bms["cell_diff_mv"] if bms else None,
                        "cell_max_mv": bms["cell_max_mv"] if bms else None,
                        "cell_min_mv": bms["cell_min_mv"] if bms else None,
                    })

            # Fallback to local BMS rows if charging_samples had none for this window
            if not merged_samples and bms_rows:
                for b in bms_rows:
                    if not (lo_ts <= b["observed_at"] <= hi_ts):
                        continue
                    pv = b.get("pack_volt")
                    pi = b.get("pack_current")
                    if pv is None or pi is None:
                        continue
                    watts = _safe_mul(pv, abs(pi))
                    pwr = _safe_div(watts, 1000.0) if watts is not None else None
                    if pwr is None or pwr <= 0.5:
                        continue
                    merged_samples.append({
                        "soc": b.get("soc_hv"),
                        "power_kw": pwr,
                        "voltage_v": pv,
                        "current_a": abs(pi),
                        "observed_at": b["observed_at"],
                        "min_cell_temp_c": b["temp_min_c"],
                        "max_cell_temp_c": b["temp_max_c"],
                        "delta_mv": b["cell_diff_mv"],
                        "cell_max_mv": b["cell_max_mv"],
                        "cell_min_mv": b["cell_min_mv"],
                    })

        res = analyze_charging_session(
            merged_samples,
            pack_kwh=eff_pack_kwh,
            session_id=sid,
            vin=target_vin,
            started_at=started_at,
            ended_at=ended_at,
            start_soc=start_soc,
            end_soc=end_soc,
            reported_peak_kw=peak_power,
            energy_added_kwh=energy_added,
            redact=redact,
        )
        analyzed.append(res)
        lf = res["limiting_factor"]
        factor_counts[lf] = factor_counts.get(lf, 0) + 1

    peaks = [s["peak_kw"] for s in analyzed if s["peak_kw"] is not None]
    w1080_durs = [
        s["windows"]["10->80%"]["duration_min"]
        for s in analyzed
        if s["windows"]["10->80%"]["covered"]
        and s["windows"]["10->80%"]["duration_min"] is not None
    ]
    w1080_avgs = [
        s["windows"]["10->80%"]["avg_kw"]
        for s in analyzed
        if s["windows"]["10->80%"]["covered"]
        and s["windows"]["10->80%"]["avg_kw"] is not None
    ]
    scores = [
        s["session_efficiency_score"]
        for s in analyzed
        if s["sample_count"] > 0
    ]

    overall_peak = max(peaks) if peaks else None
    out["session_count"] = len(analyzed)
    out["overall_peak_kw"] = _safe_round(overall_peak, 1)
    out["overall_peak_c_rate"] = (
        _safe_div(overall_peak, eff_pack_kwh, 2) if overall_peak is not None else None
    )
    out["best_10_80_min"] = _safe_round(min(w1080_durs), 2) if w1080_durs else None
    out["best_10_80_avg_kw"] = _safe_round(max(w1080_avgs), 1) if w1080_avgs else None
    out["avg_efficiency_score"] = _safe_mean(scores, 1) if scores else None
    out["limiting_factor_counts"] = factor_counts
    out["sessions"] = analyzed
    return out


# ---------------------------------------------------------------------------
# Redaction, JSON, Markdown, SVG, and Offline HTML renderers
# ---------------------------------------------------------------------------


def _redact_obj(obj: Any) -> Any:
    """Recursively mask VINs and strip PII keys (GPS, plates, station details)."""
    if isinstance(obj, dict):
        cleaned: Dict[str, Any] = {}
        for k, v in obj.items():
            if k in _PII_KEYS:
                continue
            if k == "vin" and isinstance(v, str):
                cleaned[k] = _mask_vin(v)
            else:
                cleaned[k] = _redact_obj(v)
        return cleaned
    if isinstance(obj, list):
        return [_redact_obj(item) for item in obj]
    return obj


def format_charge_thermal_json(
    report: Dict[str, Any],
    *,
    redact: bool = True,
    indent: Optional[int] = 2,
) -> str:
    """Serialize a session or multi-session report as strict JSON (no NaN/Inf)."""
    payload = _redact_obj(report) if redact else report
    return json.dumps(payload, ensure_ascii=False, indent=indent, allow_nan=False)


def _fmt_opt(value: Any, suffix: str = "") -> str:
    if value is None or value == "":
        return "—"
    return f"{value}{suffix}"


def format_charge_thermal_md(
    report: Dict[str, Any],
    *,
    redact: bool = True,
) -> str:
    """Render a concise, redacted Markdown summary of charging & thermal telemetry."""
    data = _redact_obj(report) if redact else report
    if "sessions" in data and isinstance(data["sessions"], list):
        sessions = data["sessions"]
        vin_disp = str(data.get("vin_masked") or _mask_vin(data.get("vin")))
        pack = data.get("pack_kwh", DEFAULT_PACK_KWH)
        lines: List[str] = [
            "# 800V Charging Curve & Thermal Derating Report",
            "",
            f"- **VIN**: `{vin_disp}`",
            f"- **Pack Capacity**: `{pack} kWh`",
            f"- **Sessions Analyzed**: `{data.get('session_count', len(sessions))}`",
            f"- **Overall Peak**: `{_fmt_opt(data.get('overall_peak_kw'), ' kW')}` "
            f"(`{_fmt_opt(data.get('overall_peak_c_rate'), ' C')}`)",
            f"- **Best 10→80%**: `{_fmt_opt(data.get('best_10_80_min'), ' min')}` "
            f"(`{_fmt_opt(data.get('best_10_80_avg_kw'), ' kW')}` avg)",
            f"- **Average Efficiency Score**: `{_fmt_opt(data.get('avg_efficiency_score'), '/100')}`",
            "",
        ]
    else:
        sessions = [data]
        vin_disp = str(data.get("vin_masked") or _mask_vin(data.get("vin")))
        pack = data.get("pack_kwh", DEFAULT_PACK_KWH)
        lines = [
            "# 800V Charging Session Thermal Report",
            "",
            f"- **VIN**: `{vin_disp}`",
            f"- **Pack Capacity**: `{pack} kWh`",
            f"- **Station Class**: `{data.get('station_class', 'unknown')}`",
            f"- **Efficiency Score**: `{_fmt_opt(data.get('session_efficiency_score'), '/100')}`",
            f"- **Limiting Factor**: `{data.get('limiting_factor', 'none')}`",
            "",
        ]

    if not sessions:
        lines.append("_No charging sessions available._")
        return "\n".join(lines) + "\n"

    lines.extend([
        "## Session Overview",
        "",
        "| Session | Start (UTC) | SOC | Station | Peak kW (C) | 10→80% | Temp (min→max) | Max ΔmV | Score | Limiting Factor |",
        "|---|---|---|---|---:|---|---|---:|---:|---|",
    ])

    for idx, s in enumerate(sessions, start=1):
        sid = s.get("session_id")
        sid_lbl = f"#{sid}" if sid is not None else f"#{idx}"
        soc_txt = f"{_fmt_opt(s.get('start_soc'), '%')}→{_fmt_opt(s.get('end_soc'), '%')}"
        peak_txt = f"{_fmt_opt(s.get('peak_kw'))} ({_fmt_opt(s.get('peak_c_rate'), 'C')})"
        w1080 = (s.get("windows") or {}).get("10->80%", {})
        if w1080.get("covered"):
            w_txt = f"{_fmt_opt(w1080.get('duration_min'), 'm')} / {_fmt_opt(w1080.get('avg_kw'), 'kW')}"
        else:
            w_txt = "—"
        th = s.get("thermal") or {}
        if th.get("temp_available"):
            temp_txt = f"{_fmt_opt(th.get('start_min_temp_c'), '°C')}→{_fmt_opt(th.get('peak_max_temp_c'), '°C')}"
        else:
            temp_txt = "—"
        lines.append(
            f"| {sid_lbl} | {s.get('started_iso') or '—'} | {soc_txt} | "
            f"`{s.get('station_class', 'unknown')}` | {peak_txt} | {w_txt} | "
            f"{temp_txt} | {_fmt_opt(th.get('max_delta_mv'), ' mV')} | "
            f"{_fmt_opt(s.get('session_efficiency_score'))} | "
            f"`{s.get('limiting_factor', 'none')}` |"
        )

    # Detailed standard window breakdown for the primary/latest session
    featured = sessions[0]
    win_map = featured.get("windows") or {}
    lines.extend([
        "",
        "## Standard Window Interpolation (Primary Session)",
        "",
        "| Window | Covered | Duration | Avg Power | Peak Power | Avg C-Rate | Energy |",
        "|---|---|---:|---:|---:|---:|---:|",
    ])
    for label, _, _ in STANDARD_WINDOWS:
        w = win_map.get(label, {})
        cov = "yes" if w.get("covered") else "no"
        lines.append(
            f"| {label} | {cov} | {_fmt_opt(w.get('duration_min'), ' min')} | "
            f"{_fmt_opt(w.get('avg_kw'), ' kW')} | {_fmt_opt(w.get('peak_kw'), ' kW')} | "
            f"{_fmt_opt(w.get('avg_c_rate'), ' C')} | {_fmt_opt(w.get('energy_kwh'), ' kWh')} |"
        )

    recs = featured.get("recommendations") or []
    if recs:
        lines.extend(["", "## Attribution & Recommendations", ""])
        for rec in recs:
            lines.append(f"- {rec}")

    return "\n".join(lines) + "\n"


def _svg_num(val: float, lo: float, hi: float) -> str:
    """Format a strictly finite, clamped SVG coordinate."""
    if not math.isfinite(val):
        val = lo
    clamped = max(lo, min(hi, val))
    return f"{clamped:.1f}"


def _select_session_for_svg(target: Dict[str, Any]) -> Dict[str, Any]:
    if "sessions" in target and isinstance(target["sessions"], list):
        for s in target["sessions"]:
            if isinstance(s, dict) and s.get("points"):
                return s
        return target["sessions"][0] if target["sessions"] else {}
    return target


def render_charge_thermal_svg(
    target: Dict[str, Any],
    *,
    width: int = 860,
    height: int = 340,
    title: Optional[str] = None,
) -> str:
    """Render a zero-CDN pure-SVG power-vs-SOC & temperature-vs-SOC overlay chart.

    Guarantees strictly finite SVG coordinates, HTML-escaped text, and zero
    external URLs or embedded scripts.
    """
    w = max(360, min(2000, _strict_int(width) or 860))
    h = max(220, min(1200, _strict_int(height) or 340))
    pad_l, pad_r, pad_t, pad_b = 58.0, 58.0, 34.0, 44.0
    pw = float(w) - pad_l - pad_r
    ph = float(h) - pad_t - pad_b

    session = _select_session_for_svg(target)
    raw_pts = session.get("points") if isinstance(session, dict) else None
    pts: List[Dict[str, float]] = []
    if isinstance(raw_pts, list):
        for p in raw_pts:
            if not isinstance(p, dict):
                continue
            soc_v = _finite_float(p.get("soc"))
            pwr_v = _finite_float(p.get("power_kw"))
            if soc_v is None or pwr_v is None or soc_v < 0.0 or soc_v > 100.0 or pwr_v < 0.0:
                continue
            entry: Dict[str, float] = {"soc": soc_v, "power_kw": pwr_v}
            tmin = _coerce_temp(p.get("min_cell_temp_c"))
            tmax = _coerce_temp(p.get("max_cell_temp_c"))
            if tmin is not None:
                entry["min_cell_temp_c"] = tmin
            if tmax is not None:
                entry["max_cell_temp_c"] = tmax
            pts.append(entry)

    pts.sort(key=lambda item: item["soc"])

    hdr_title = title or "800V Charging Power & Cell Temperature vs SOC"
    aria = html.escape(hdr_title, quote=True)

    elems: List[str] = [
        f'<svg viewBox="0 0 {w} {h}" role="img" aria-label="{aria}">',
        f'<rect x="0" y="0" width="{w}" height="{h}" rx="10" fill="#0b1220"/>',
        f'<text x="{pad_l:.1f}" y="20" fill="#cbd5e1" font-size="12" font-weight="600">'
        f"{html.escape(hdr_title, quote=True)}</text>",
    ]

    if not pts:
        elems.append(
            f'<text x="{w / 2.0:.1f}" y="{h / 2.0:.1f}" fill="#94a3b8" font-size="13" '
            'text-anchor="middle">No charging telemetry samples available</text>'
        )
        elems.append("</svg>")
        return "\n".join(elems)

    max_kw = max(p["power_kw"] for p in pts)
    # Clamp axis upper bound safely even for extreme synthetic inputs (e.g. 1e308)
    safe_max_kw = min(max_kw, 10_000.0)
    y_max_kw = max(50.0, math.ceil(safe_max_kw / 25.0) * 25.0)

    temp_vals: List[float] = []
    for p in pts:
        if "min_cell_temp_c" in p:
            temp_vals.append(p["min_cell_temp_c"])
        if "max_cell_temp_c" in p:
            temp_vals.append(p["max_cell_temp_c"])
    has_temp = bool(temp_vals)
    t_axis_min = min(0.0, math.floor(min(temp_vals) / 10.0) * 10.0) if has_temp else 0.0
    t_axis_max = max(60.0, math.ceil(max(temp_vals) / 10.0) * 10.0) if has_temp else 60.0
    t_span = max(10.0, t_axis_max - t_axis_min)

    def map_x(soc_val: float) -> float:
        clamped = max(0.0, min(100.0, soc_val))
        return pad_l + (clamped / 100.0) * pw

    def map_y_kw(kw_val: float) -> float:
        clamped = max(0.0, min(y_max_kw, kw_val))
        return pad_t + ph - (clamped / y_max_kw) * ph

    def map_y_temp(temp_val: float) -> float:
        clamped = max(t_axis_min, min(t_axis_max, temp_val))
        return pad_t + ph - ((clamped - t_axis_min) / t_span) * ph

    # Shaded 10->80% fast-charge sweet spot & 80->95% taper zone
    x10, x80, x95 = map_x(10.0), map_x(80.0), map_x(95.0)
    elems.append(
        f'<rect x="{_svg_num(x10, pad_l, pad_l + pw)}" y="{pad_t:.1f}" '
        f'width="{_svg_num(x80 - x10, 0.0, pw)}" height="{ph:.1f}" '
        'fill="#38bdf8" fill-opacity="0.06"/>'
    )
    elems.append(
        f'<rect x="{_svg_num(x80, pad_l, pad_l + pw)}" y="{pad_t:.1f}" '
        f'width="{_svg_num(x95 - x80, 0.0, pw)}" height="{ph:.1f}" '
        'fill="#a78bfa" fill-opacity="0.06"/>'
    )

    # Vertical SOC gridlines
    for soc_tick in (0, 20, 40, 60, 80, 100):
        x = map_x(float(soc_tick))
        xs = _svg_num(x, pad_l, pad_l + pw)
        elems.append(
            f'<line x1="{xs}" y1="{pad_t:.1f}" x2="{xs}" y2="{pad_t + ph:.1f}" '
            'stroke="#1e293b" stroke-width="1"/>'
        )
        elems.append(
            f'<text x="{xs}" y="{h - 18:.1f}" fill="#94a3b8" font-size="11" '
            f'text-anchor="middle">{soc_tick}%</text>'
        )

    # Horizontal gridlines (left axis: kW, right axis: °C)
    for step in range(5):
        frac = step / 4.0
        kw_tick = y_max_kw * frac
        y = map_y_kw(kw_tick)
        ys = _svg_num(y, pad_t, pad_t + ph)
        elems.append(
            f'<line x1="{pad_l:.1f}" y1="{ys}" x2="{pad_l + pw:.1f}" y2="{ys}" '
            'stroke="#1e293b" stroke-width="1"/>'
        )
        elems.append(
            f'<text x="{pad_l - 8:.1f}" y="{y + 4.0:.1f}" fill="#7dd3fc" font-size="11" '
            f'text-anchor="end">{kw_tick:.0f}</text>'
        )
        if has_temp:
            t_tick = t_axis_min + t_span * frac
            elems.append(
                f'<text x="{pad_l + pw + 8:.1f}" y="{y + 4.0:.1f}" fill="#fcd34d" font-size="11" '
                f'text-anchor="start">{t_tick:.0f}°</text>'
            )

    # Thermal threshold guides (15°C cold gate, 48°C thermal cap)
    if has_temp:
        y_cold = map_y_temp(COLD_GATE_TEMP_C)
        y_hot = map_y_temp(THERMAL_CAP_TEMP_C)
        elems.append(
            f'<line x1="{pad_l:.1f}" y1="{_svg_num(y_cold, pad_t, pad_t + ph)}" '
            f'x2="{pad_l + pw:.1f}" y2="{_svg_num(y_cold, pad_t, pad_t + ph)}" '
            'stroke="#2dd4bf" stroke-width="1" stroke-dasharray="4 4" opacity="0.55"/>'
        )
        elems.append(
            f'<line x1="{pad_l:.1f}" y1="{_svg_num(y_hot, pad_t, pad_t + ph)}" '
            f'x2="{pad_l + pw:.1f}" y2="{_svg_num(y_hot, pad_t, pad_t + ph)}" '
            'stroke="#ef4444" stroke-width="1" stroke-dasharray="4 4" opacity="0.65"/>'
        )

    # Power curve
    if len(pts) >= 2:
        p_coords = " ".join(
            f"{_svg_num(map_x(p['soc']), pad_l, pad_l + pw)},"
            f"{_svg_num(map_y_kw(p['power_kw']), pad_t, pad_t + ph)}"
            for p in pts
        )
        elems.append(
            f'<polyline fill="none" stroke="#38bdf8" stroke-width="2.5" '
            f'stroke-linejoin="round" stroke-linecap="round" points="{p_coords}"/>'
        )
    for p in pts:
        cx = _svg_num(map_x(p["soc"]), pad_l, pad_l + pw)
        cy = _svg_num(map_y_kw(p["power_kw"]), pad_t, pad_t + ph)
        kw_lbl = f"{p['power_kw']:.1f}" if p["power_kw"] < 1e6 else f"{p['power_kw']:.2e}"
        tip = html.escape(f"SOC {p['soc']:.1f}%: {kw_lbl} kW", quote=True)
        elems.append(
            f'<circle cx="{cx}" cy="{cy}" r="3.2" fill="#38bdf8">'
            f"<title>{tip}</title></circle>"
        )

    # Temperature overlay polylines (max & min cell temp)
    max_t_pts = [p for p in pts if "max_cell_temp_c" in p]
    min_t_pts = [p for p in pts if "min_cell_temp_c" in p]
    if len(max_t_pts) >= 2:
        t_coords = " ".join(
            f"{_svg_num(map_x(p['soc']), pad_l, pad_l + pw)},"
            f"{_svg_num(map_y_temp(p['max_cell_temp_c']), pad_t, pad_t + ph)}"
            for p in max_t_pts
        )
        elems.append(
            f'<polyline fill="none" stroke="#f59e0b" stroke-width="2" '
            f'stroke-linejoin="round" stroke-linecap="round" points="{t_coords}"/>'
        )
    elif len(max_t_pts) == 1:
        p = max_t_pts[0]
        elems.append(
            f'<circle cx="{_svg_num(map_x(p["soc"]), pad_l, pad_l + pw)}" '
            f'cy="{_svg_num(map_y_temp(p["max_cell_temp_c"]), pad_t, pad_t + ph)}" '
            'r="3.2" fill="#f59e0b"/>'
        )

    if len(min_t_pts) >= 2:
        t_coords = " ".join(
            f"{_svg_num(map_x(p['soc']), pad_l, pad_l + pw)},"
            f"{_svg_num(map_y_temp(p['min_cell_temp_c']), pad_t, pad_t + ph)}"
            for p in min_t_pts
        )
        elems.append(
            f'<polyline fill="none" stroke="#2dd4bf" stroke-width="1.6" '
            f'stroke-dasharray="5 3" stroke-linejoin="round" points="{t_coords}"/>'
        )

    # Axis labels & status badge
    elems.append(
        '<text x="14" y="20" fill="#7dd3fc" font-size="10">kW</text>'
    )
    if has_temp:
        elems.append(
            f'<text x="{w - 14:.1f}" y="20" fill="#fcd34d" font-size="10" '
            'text-anchor="end">°C</text>'
        )

    score_v = session.get("session_efficiency_score")
    lf_v = session.get("limiting_factor", "none")
    sc_v = session.get("station_class", "unknown")
    badge_txt = html.escape(
        f"Class: {sc_v} · Score: {_fmt_opt(score_v)}/100 · Factor: {lf_v}",
        quote=True,
    )
    elems.append(
        f'<text x="{w - pad_r:.1f}" y="20" fill="#94a3b8" font-size="10.5" '
        f'text-anchor="end">{badge_txt}</text>'
    )
    elems.append(
        f'<text x="{pad_l + pw / 2.0:.1f}" y="{h - 4:.1f}" fill="#64748b" '
        'font-size="10" text-anchor="middle">State of Charge (SOC %)</text>'
    )
    elems.append("</svg>")
    return "\n".join(elems)


def render_charge_thermal_html(
    db_or_report: Union[Database, Dict[str, Any]],
    *,
    vin: Optional[str] = None,
    limit: int = 10,
    pack_kwh: Optional[float] = None,
) -> str:
    """Render a zero-CDN offline dark-mode HTML charging & thermal report."""
    if isinstance(db_or_report, Database):
        data = analyze_charging_thermal(
            db_or_report, vin=vin, limit=limit, pack_kwh=pack_kwh, redact=True
        )
    else:
        data = _redact_obj(db_or_report)

    sessions = data.get("sessions") if isinstance(data.get("sessions"), list) else [data]
    vin_masked = str(data.get("vin_masked") or _mask_vin(data.get("vin")))
    pack_disp = data.get("pack_kwh", DEFAULT_PACK_KWH)
    svg = render_charge_thermal_svg(data)

    rows_html = ""
    for idx, s in enumerate(sessions, start=1):
        sid = s.get("session_id")
        sid_lbl = f"#{sid}" if sid is not None else f"#{idx}"
        soc_range = f"{_fmt_opt(s.get('start_soc'), '%')} → {_fmt_opt(s.get('end_soc'), '%')}"
        w1080 = (s.get("windows") or {}).get("10->80%", {})
        w_txt = (
            f"{_fmt_opt(w1080.get('duration_min'), ' min')} / {_fmt_opt(w1080.get('avg_kw'), ' kW')}"
            if w1080.get("covered")
            else "—"
        )
        th = s.get("thermal") or {}
        t_txt = (
            f"{_fmt_opt(th.get('start_min_temp_c'), '°C')} → {_fmt_opt(th.get('peak_max_temp_c'), '°C')}"
            if th.get("temp_available")
            else "—"
        )
        rows_html += (
            "<tr>"
            f"<td>{html.escape(sid_lbl)}</td>"
            f"<td>{html.escape(str(s.get('started_iso') or '—'))}</td>"
            f"<td>{html.escape(soc_range)}</td>"
            f"<td><code>{html.escape(str(s.get('station_class', 'unknown')))}</code></td>"
            f"<td>{html.escape(_fmt_opt(s.get('peak_kw'), ' kW'))}</td>"
            f"<td>{html.escape(_fmt_opt(s.get('peak_c_rate'), ' C'))}</td>"
            f"<td>{html.escape(w_txt)}</td>"
            f"<td>{html.escape(t_txt)}</td>"
            f"<td>{html.escape(_fmt_opt(th.get('max_delta_mv'), ' mV'))}</td>"
            f"<td>{html.escape(_fmt_opt(s.get('session_efficiency_score')))}</td>"
            f"<td><code>{html.escape(str(s.get('limiting_factor', 'none')))}</code></td>"
            "</tr>"
        )
    if not rows_html:
        rows_html = '<tr><td colspan="11" class="muted">暂无充电记录</td></tr>'

    return f"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="referrer" content="no-referrer">
<title>XPengMate · 800V 快充曲线与热限流诊断</title>
<style>
  :root {{
    --bg:#090e1a; --panel:#111827; --panel2:#182234; --line:#243044;
    --fg:#e5edf7; --muted:#94a3b8; --accent:#38bdf8;
    --mono:ui-monospace,SFMono-Regular,Menlo,monospace;
  }}
  * {{ box-sizing:border-box; }}
  body {{ margin:0; background:var(--bg); color:var(--fg); font:14px/1.55 -apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif; }}
  a {{ color:var(--accent); text-decoration:none; }}
  .wrap {{ max-width:1120px; margin:0 auto; padding:22px 18px 48px; }}
  header {{ display:flex; flex-wrap:wrap; justify-content:space-between; align-items:center; gap:12px; margin-bottom:18px; }}
  h1 {{ font-size:20px; margin:0; }}
  .sub {{ color:var(--muted); font-size:12px; margin-top:4px; }}
  .kpis {{ display:grid; grid-template-columns:repeat(auto-fit,minmax(180px,1fr)); gap:12px; margin-bottom:16px; }}
  .kpi {{ background:var(--panel); border:1px solid var(--line); border-radius:12px; padding:14px; }}
  .kpi .lbl {{ color:var(--muted); font-size:12px; }}
  .kpi .val {{ font-size:20px; font-weight:700; margin-top:4px; font-family:var(--mono); }}
  .card {{ background:var(--panel); border:1px solid var(--line); border-radius:14px; padding:16px; margin-bottom:16px; }}
  .card h2 {{ font-size:15px; margin:0 0 10px; color:#cbd5e1; }}
  svg {{ width:100%; height:auto; display:block; }}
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
      <h1>XPengMate · 800V 快充曲线与热限流分析</h1>
      <div class="sub">VIN: {html.escape(vin_masked, quote=True)} · Pack: {html.escape(str(pack_disp), quote=True)} kWh · 零 CDN 离线 SVG</div>
    </div>
  </header>

  <section class="kpis">
    <div class="kpi"><div class="lbl">分析会话数</div><div class="val">{len(sessions)}</div></div>
    <div class="kpi"><div class="lbl">峰值功率</div><div class="val">{html.escape(_fmt_opt(data.get('overall_peak_kw', data.get('peak_kw')), ' kW'))}</div></div>
    <div class="kpi"><div class="lbl">最佳 10–80% 用时</div><div class="val">{html.escape(_fmt_opt(data.get('best_10_80_min'), ' min'))}</div></div>
    <div class="kpi"><div class="lbl">平均效率评分</div><div class="val">{html.escape(_fmt_opt(data.get('avg_efficiency_score', data.get('session_efficiency_score')), '/100'))}</div></div>
  </section>

  <section class="card">
    <h2>功率 vs SOC &amp; 电芯温度叠加曲线</h2>
    {svg}
  </section>

  <section class="card">
    <h2>充电会话明细与归因</h2>
    <div class="table-wrap">
      <table>
        <thead>
          <tr>
            <th>会话</th><th>开始时间</th><th>SOC 区间</th><th>桩型判定</th>
            <th>峰值功率</th><th>峰值倍率</th><th>10–80%</th><th>温度</th>
            <th>最大压差</th><th>评分</th><th>限流归因</th>
          </tr>
        </thead>
        <tbody>{rows_html}</tbody>
      </table>
    </div>
  </section>
</div>
</body>
</html>
"""
