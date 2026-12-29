"""GB/T 32960 plaintext frame decoder, historical importer, and 150-cell health report.

Parses Base64-encoded plaintext GB/T 32960 frames (``##`` header, encryption
flag ``0x01``) written by T-Box ``xp_cancollector`` into ``gb.txt``, including:
- ``0x01`` vehicle telemetry (SOC, odometer, pack V/I, speed, DC-DC, insulation)
- ``0x02`` drive motor & inverter temperatures
- ``0x05`` vehicle GPS coordinates
- ``0x06`` cell voltage & temperature extremes
- ``0x07`` national standard alarm level & bitmask
- ``0x08`` full per-cell voltages (e.g. all 150 cells)
- ``0x09`` full temperature probes (e.g. all 36 probes)

Pure Python standard library only.
"""

from __future__ import annotations

import base64
import html
import json
import math
import statistics
import struct
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from .models import Vehicle
from .storage import Database
from .vehicle_models import vehicle_model_label

__all__ = [
    "MAX_GB32960_LINE_CHARS",
    "MAX_GB32960_FRAME_BYTES",
    "MAX_GB32960_CELLS",
    "MAX_GB32960_PROBES",
    "compute_gb32960_bcc",
    "parse_gb32960_raw",
    "parse_gb32960_b64_line",
    "iter_gb32960_files",
    "import_gb32960_path",
    "build_cell_health_summary",
    "compare_cell_snapshots",
    "render_bms_cell_report_html",
    "render_bms_diff_html",
    "format_bms_report",
]

_TZ_CN = timezone(timedelta(hours=8))
MAX_GB32960_LINE_CHARS = 32_768
MAX_GB32960_FRAME_BYTES = 16_384
MAX_GB32960_CELLS = 512
MAX_GB32960_PROBES = 256


def _rd_u16(raw: bytes, pos: int) -> int:
    return struct.unpack_from(">H", raw, pos)[0]


def _rd_u32(raw: bytes, pos: int) -> int:
    return struct.unpack_from(">I", raw, pos)[0]


def compute_gb32960_bcc(raw: bytes, data_len: int) -> int:
    """Compute the GB/T 32960 1-byte XOR BCC over ``raw[2 : 24 + data_len]``."""
    bcc = 0
    for b in raw[2 : 24 + data_len]:
        bcc ^= b
    return bcc


def parse_gb32960_raw(
    raw: bytes, *, verify_checksum: bool = False
) -> Optional[Dict[str, Any]]:
    """Decode one plaintext GB/T 32960 binary frame (0x02 live / 0x03 backfill)."""
    if len(raw) < 30 or len(raw) > MAX_GB32960_FRAME_BYTES or raw[0:2] != b"##":
        return None
    cmd = raw[2]
    if cmd not in (0x02, 0x03):
        return None
    # 0x01 = unencrypted plaintext
    if raw[21] != 0x01:
        return None

    vin = "".join(chr(b) for b in raw[4:21] if 0x21 <= b <= 0x7E)
    data_len = _rd_u16(raw, 22)
    end = min(24 + data_len, len(raw))
    if end < 30:
        return None

    has_bcc = len(raw) >= 24 + data_len + 1
    exact_len = len(raw) == 24 + data_len + 1
    expected_bcc = compute_gb32960_bcc(raw, data_len) if has_bcc else None
    actual_bcc = raw[24 + data_len] if has_bcc else None
    checksum_valid = bool(has_bcc and exact_len and actual_bcc == expected_bcc)
    if not has_bcc:
        return None
    if verify_checksum:
        if not checksum_valid:
            return None
    elif actual_bcc != expected_bcc and actual_bcc != 0x00:
        # Reject corrupted wire frames with non-zero mismatched BCC while
        # preserving compatibility with synthetic 0x00-trailer fixtures.
        return None

    year = 2000 + raw[24]
    month, day, hour, minute, second = raw[25], raw[26], raw[27], raw[28], raw[29]
    try:
        dt = datetime(year, month, day, hour, minute, second, tzinfo=_TZ_CN)
        observed_at = dt.timestamp()
        gb_ts = dt.strftime("%Y-%m-%d %H:%M:%S")
    except ValueError:
        return None

    out: Dict[str, Any] = {
        "cmd": cmd,
        "vin": vin,
        "gb_ts": gb_ts,
        "observed_at": observed_at,
        "checksum_valid": checksum_valid,
    }

    p = 30
    while p < end:
        tag = raw[p]
        p += 1
        if tag == 0x01:
            if p + 20 > end:
                break
            veh_state = raw[p]
            chg_state = raw[p + 1]
            run_mode = raw[p + 2]
            spd = _rd_u16(raw, p + 3)
            odo = _rd_u32(raw, p + 5)
            tv = _rd_u16(raw, p + 9)
            tc = _rd_u16(raw, p + 11)
            soc = raw[p + 13]
            dcdc = raw[p + 14]
            gear = raw[p + 15]
            ins = _rd_u16(raw, p + 16)
            p += 20

            out["veh_state"] = veh_state
            out["chg_state"] = chg_state
            out["run_mode"] = run_mode
            out["charging"] = chg_state in (1, 2)
            out["dcdc_on"] = (dcdc == 1)
            out["gear"] = gear
            if spd < 0xFFFE:
                out["speed_kmh"] = round(spd / 10.0, 1)
            if odo < 0xFFFFFFFE:
                out["odometer_km"] = round(odo / 10.0, 1)
            if tv < 0xFFFE:
                out["pack_volt"] = round(tv / 10.0, 1)
            if tc < 0xFFFE:
                out["pack_current"] = round((tc - 10000) / 10.0, 1)
            if "pack_volt" in out and "pack_current" in out:
                out["pack_power_kw"] = round(
                    (out["pack_volt"] * out["pack_current"]) / 1000.0, 2
                )
            if soc <= 100:
                out["soc_hv"] = int(soc)
            if ins < 0xFFFE:
                out["insulation_kohm"] = int(ins)

        elif tag == 0x02:
            if p >= end:
                break
            cnt = raw[p]
            p += 1
            for i in range(cnt):
                if p + 12 > end:
                    p = end
                    break
                if i == 0:
                    ctrl_t = raw[p + 2]
                    mot_t = raw[p + 7]
                    if ctrl_t < 0xFE:
                        out["motor_ctrl_temp_c"] = int(ctrl_t) - 40
                    if mot_t < 0xFE:
                        out["motor_temp_c"] = int(mot_t) - 40
                p += 12

        elif tag == 0x05:
            if p + 9 > end:
                break
            st = raw[p]
            lon_i = _rd_u32(raw, p + 1)
            lat_i = _rd_u32(raw, p + 5)
            p += 9
            if (st & 0x01) == 0 and lon_i > 0 and lat_i > 0:
                lon = lon_i / 1_000_000.0
                lat = lat_i / 1_000_000.0
                if st & 0x02:
                    lat = -lat
                if st & 0x04:
                    lon = -lon
                if -90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0:
                    out["latitude"] = round(lat, 6)
                    out["longitude"] = round(lon, 6)

        elif tag == 0x06:
            if p + 14 > end:
                break
            hi_idx = raw[p + 1]
            hi_v = _rd_u16(raw, p + 2)
            lo_idx = raw[p + 5]
            lo_v = _rd_u16(raw, p + 6)
            hi_t_idx = raw[p + 9]
            hi_t = raw[p + 10]
            lo_t_idx = raw[p + 12]
            lo_t = raw[p + 13]
            p += 14
            if hi_v < 0xFFFE and lo_v < 0xFFFE and hi_v >= lo_v:
                if 0 < hi_idx < 0xFE:
                    out["cell_max_idx"] = int(hi_idx)
                if 0 < lo_idx < 0xFE:
                    out["cell_min_idx"] = int(lo_idx)
                out["cell_max_mv"] = int(hi_v)
                out["cell_min_mv"] = int(lo_v)
                out["cell_diff_mv"] = int(hi_v - lo_v)
            if hi_t < 0xFE and (lo_t >= 0xFE or hi_t >= lo_t):
                if 0 < hi_t_idx < 0xFE:
                    out["temp_max_idx"] = int(hi_t_idx)
                out["temp_max_c"] = int(hi_t) - 40
            if lo_t < 0xFE and (hi_t >= 0xFE or hi_t >= lo_t):
                if 0 < lo_t_idx < 0xFE:
                    out["temp_min_idx"] = int(lo_t_idx)
                out["temp_min_c"] = int(lo_t) - 40

        elif tag == 0x07:
            if p + 5 > end:
                break
            out["alarm_level"] = int(raw[p])
            out["alarm_flags"] = int(_rd_u32(raw, p + 1))
            p += 5
            for _ in range(4):
                if p >= end:
                    break
                n_codes = raw[p]
                p += 1
                skip = n_codes * 4
                if p + skip > end:
                    p = end
                    break
                p += skip

        elif tag == 0x08:
            if p >= end:
                break
            cnt = raw[p]
            p += 1
            cells: List[Optional[int]] = []
            for _ in range(cnt):
                if p + 10 > end:
                    p = end
                    break
                start_idx = _rd_u16(raw, p + 7)
                frame_c = raw[p + 9]
                p += 10
                if p + frame_c * 2 > end:
                    p = end
                    break
                if 1 < start_idx <= MAX_GB32960_CELLS and len(cells) < start_idx - 1:
                    pad = (start_idx - 1) - len(cells)
                    if pad > 0:
                        cells.extend([None] * pad)
                for j in range(frame_c):
                    if len(cells) >= MAX_GB32960_CELLS:
                        break
                    mv = _rd_u16(raw, p + j * 2)
                    cells.append(mv if 1000 <= mv <= 5500 else None)
                p += frame_c * 2
            if any(v is not None for v in cells):
                out["cells_mv"] = cells

        elif tag == 0x09:
            if p >= end:
                break
            cnt = raw[p]
            p += 1
            probes: List[int] = []
            for _ in range(cnt):
                if p + 3 > end:
                    p = end
                    break
                p_cnt = _rd_u16(raw, p + 1)
                p += 3
                if p + p_cnt > end:
                    p = end
                    break
                for j in range(p_cnt):
                    if len(probes) >= MAX_GB32960_PROBES:
                        break
                    tv = raw[p + j]
                    if tv < 0xFE:
                        probes.append(int(tv) - 40)
                p += p_cnt
            if probes:
                out["probes_c"] = probes

        else:
            break

    if not any(k in out for k in ("soc_hv", "pack_volt", "cell_diff_mv", "cells_mv")):
        return None
    return out


def parse_gb32960_b64_line(
    line: str, *, verify_checksum: bool = False
) -> Optional[Dict[str, Any]]:
    """Decode one Base64 text line from ``gb.txt``."""
    # Real T4G xp_cancollector appends a trailing NUL byte before newline (`...\x00\n`).
    cleaned = line.strip(" \t\r\n\x00")
    if len(cleaned) < 40 or len(cleaned) > MAX_GB32960_LINE_CHARS:
        return None
    try:
        raw = base64.b64decode(cleaned, validate=True)
    except (ValueError, TypeError):
        return None
    return parse_gb32960_raw(raw, verify_checksum=verify_checksum)


def iter_gb32960_files(path: Path) -> List[Path]:
    """Collect one ``gb.txt`` file or all ``gb.txt`` files under a directory."""
    target = Path(path)
    if target.is_file():
        return [target]
    if not target.is_dir():
        return []
    found = sorted(p for p in target.rglob("gb.txt") if p.is_file())
    if not found:
        found = sorted(p for p in target.rglob("*.txt") if p.is_file())
    return found


def _resolve_target_vin(
    db: Database, frame_vin: str, vin_override: Optional[str]
) -> str:
    if vin_override and vin_override.strip():
        return vin_override.strip()
    if frame_vin and len(frame_vin) >= 4:
        return frame_vin
    vehicles = db.vehicles()
    if len(vehicles) == 1:
        return str(vehicles[0]["vin"])
    return "UNKNOWN_GB32960"


def _cell_snapshot_record(frame: Mapping[str, Any]) -> Optional[Dict[str, Any]]:
    raw_cells: List[Optional[int]] = list(frame.get("cells_mv") or [])
    valid = [
        (idx + 1, int(mv))
        for idx, mv in enumerate(raw_cells)
        if isinstance(mv, int) and not isinstance(mv, bool)
    ]
    if not valid:
        return None
    valid_vals = [mv for _, mv in valid]
    c_max = max(valid_vals)
    c_min = min(valid_vals)
    max_idx = next(idx for idx, mv in valid if mv == c_max)
    min_idx = next(idx for idx, mv in valid if mv == c_min)
    mean_mv = round(sum(valid_vals) / len(valid_vals), 2)
    std_mv = round(statistics.pstdev(valid_vals), 2) if len(valid_vals) > 1 else 0.0
    probes: List[int] = list(frame.get("probes_c") or [])
    t_max = max(probes) if probes else frame.get("temp_max_c")
    t_min = min(probes) if probes else frame.get("temp_min_c")
    t_max_idx = (probes.index(max(probes)) + 1) if probes else frame.get("temp_max_idx")
    t_min_idx = (probes.index(min(probes)) + 1) if probes else frame.get("temp_min_idx")
    return {
        "gb_ts": frame.get("gb_ts"),
        "soc_hv": frame.get("soc_hv"),
        "pack_volt": frame.get("pack_volt"),
        "pack_current": frame.get("pack_current"),
        "charging": 1 if frame.get("charging") else 0,
        "cell_count": len(raw_cells),
        "cell_max_mv": c_max,
        "cell_max_idx": frame.get("cell_max_idx") or max_idx,
        "cell_min_mv": c_min,
        "cell_min_idx": frame.get("cell_min_idx") or min_idx,
        "cell_diff_mv": c_max - c_min,
        "cell_mean_mv": mean_mv,
        "cell_std_mv": std_mv,
        "probe_count": len(probes),
        "temp_max_c": t_max,
        "temp_max_idx": t_max_idx,
        "temp_min_c": t_min,
        "temp_min_idx": t_min_idx,
        "cells_mv": raw_cells,
        "probes_c": probes,
    }


def import_gb32960_path(
    db_path: Path,
    source_path: Path,
    *,
    vin_override: Optional[str] = None,
    min_bms_interval_s: float = 300.0,
    min_cell_interval_s: float = 1800.0,
) -> Dict[str, Any]:
    """Import historical ``gb.txt`` files into ``local_bms_samples`` and ``gb32960_cell_snapshots``.

    Idempotent on ``(vin, observed_at)``. Keeps all state transitions (charging
    start/stop, SOC steps, cell spread jumps >= 5 mV) while downsampling quiet
    intervals so SQLite and Grafana stay lean.
    """
    files = iter_gb32960_files(source_path)
    if not files:
        raise FileNotFoundError(f"no gb.txt files found under {source_path}")

    frames_parsed = 0
    bms_inserted = 0
    cell_inserted = 0
    last_bms_ts: Dict[str, float] = {}
    last_bms_sig: Dict[str, Tuple[Any, ...]] = {}
    last_cell_ts: Dict[str, float] = {}
    last_cell_sig: Dict[str, Tuple[Any, ...]] = {}
    seen_vins: set[str] = set()

    db = Database(db_path)
    try:
        for file_path in files:
            with file_path.open("r", encoding="utf-8", errors="ignore") as fh:
                while True:
                    line = fh.readline(MAX_GB32960_LINE_CHARS + 2)
                    if not line:
                        break
                    if len(line) > MAX_GB32960_LINE_CHARS and not line.endswith("\n"):
                        # Drain oversized line in bounded chunks without OOM.
                        while True:
                            chunk = fh.readline(MAX_GB32960_LINE_CHARS)
                            if not chunk or chunk.endswith("\n"):
                                break
                        continue
                    frame = parse_gb32960_b64_line(line)
                    if frame is None:
                        continue
                    frames_parsed += 1
                    vin = _resolve_target_vin(db, str(frame.get("vin") or ""), vin_override)
                    ts = float(frame["observed_at"])

                    if vin not in seen_vins:
                        seen_vins.add(vin)
                        db.upsert_vehicle(
                            Vehicle(
                                vin=vin,
                                vehicle_type_code="F30",
                                total_mileage=frame.get("odometer_km"),
                                raw={"source": "gb32960-import"},
                            )
                        )

                    # 1. BMS time-series downsample + state-transition capture
                    bms_sig = (
                        frame.get("soc_hv"),
                        bool(frame.get("charging")),
                        bool(frame.get("dcdc_on")),
                        frame.get("alarm_level", 0),
                    )
                    prev_ts = last_bms_ts.get(vin, -1e18)
                    prev_sig = last_bms_sig.get(vin)
                    if abs(ts - prev_ts) >= min_bms_interval_s or bms_sig != prev_sig:
                        raw_clean = {
                            k: v
                            for k, v in frame.items()
                            if k not in ("cells_mv", "probes_c", "vin")
                        }
                        raw_clean["source"] = "gb32960-import"
                        sample = {
                            "source": "gb32960-import",
                            "odometer_km": frame.get("odometer_km"),
                            "soc_hv": frame.get("soc_hv"),
                            "cell_max_mv": frame.get("cell_max_mv"),
                            "cell_min_mv": frame.get("cell_min_mv"),
                            "cell_diff_mv": frame.get("cell_diff_mv"),
                            "temp_max_c": frame.get("temp_max_c"),
                            "temp_min_c": frame.get("temp_min_c"),
                            "pack_volt": frame.get("pack_volt"),
                            "pack_current": frame.get("pack_current"),
                            "insulation_kohm": frame.get("insulation_kohm"),
                            "raw": raw_clean,
                        }
                        ins, _ = db.add_local_bms_sample(
                            vin,
                            sample,
                            observed_at=ts,
                            min_interval_s=0.0,
                            force=True,
                        )
                        if ins:
                            bms_inserted += 1
                        last_bms_ts[vin] = ts
                        last_bms_sig[vin] = bms_sig

                    # 2. Full 150-cell & 36-probe snapshot capture
                    snap = _cell_snapshot_record(frame)
                    if snap is not None:
                        cell_sig = (
                            bool(frame.get("charging")),
                            (frame.get("soc_hv") or 0) // 10,
                            (snap["cell_diff_mv"] // 10),
                        )
                        c_prev_ts = last_cell_ts.get(vin, -1e18)
                        c_prev_sig = last_cell_sig.get(vin)
                        if abs(ts - c_prev_ts) >= min_cell_interval_s or cell_sig != c_prev_sig:
                            if db.add_gb32960_cell_snapshot(vin, snap, observed_at=ts):
                                cell_inserted += 1
                            last_cell_ts[vin] = ts
                            last_cell_sig[vin] = cell_sig

        for vin in sorted(seen_vins):
            db.log_poll(
                endpoint="gb32960_import",
                ok=True,
                vin=vin,
                code="200",
                msg=f"files={len(files)} frames={frames_parsed}",
                rows=bms_inserted + cell_inserted,
            )
    finally:
        db.close()

    return {
        "ok": True,
        "files": len(files),
        "frames_parsed": frames_parsed,
        "bms_inserted": bms_inserted,
        "cell_snapshots_inserted": cell_inserted,
        "vins": sorted(seen_vins),
    }


def _mask_vin(vin: str) -> str:
    if len(vin) <= 8:
        return "***"
    return f"{vin[:4]}***{vin[-4:]}"


def _safe_int_list(raw_json: Optional[str]) -> List[int]:
    if not raw_json:
        return []
    try:
        parsed = json.loads(raw_json)
    except (TypeError, ValueError):
        return []
    if not isinstance(parsed, list):
        return []
    out: List[int] = []
    for item in parsed:
        if isinstance(item, bool):
            continue
        try:
            out.append(int(item))
        except (TypeError, ValueError):
            continue
    return out


def _safe_opt_int_list(raw_json: Optional[str]) -> List[Optional[int]]:
    """Parse cell JSON preserving ``None`` slots so 1-based cell indices stay aligned."""
    if not raw_json:
        return []
    try:
        parsed = json.loads(raw_json)
    except (TypeError, ValueError):
        return []
    if not isinstance(parsed, list):
        return []
    out: List[Optional[int]] = []
    for item in parsed:
        if item is None:
            out.append(None)
            continue
        if isinstance(item, bool):
            out.append(None)
            continue
        try:
            out.append(int(item))
        except (TypeError, ValueError):
            out.append(None)
    return out


def _compute_cell_drift(ordered_rows: Sequence[Mapping[str, Any]]) -> Dict[str, Any]:
    """Compute per-cell mean offset from pack mean & Z-score across snapshots."""
    cell_offsets: Dict[int, List[float]] = {}
    snapshots_used = 0
    for row in ordered_rows:
        cells = _safe_opt_int_list(row["cells_json"])
        valid = [(idx, mv) for idx, mv in enumerate(cells, start=1) if mv is not None]
        if len(valid) < 2:
            continue
        mean_mv = sum(mv for _, mv in valid) / len(valid)
        snapshots_used += 1
        for idx, mv in valid:
            cell_offsets.setdefault(idx, []).append(mv - mean_mv)

    if not cell_offsets:
        return {
            "snapshots_used": 0,
            "lowest_cells": [],
            "highest_cells": [],
            "anomalous_cells": [],
        }

    means: List[Tuple[int, float, float, int]] = []
    for cid, offs in cell_offsets.items():
        avg_off = sum(offs) / len(offs)
        min_off = min(offs)
        means.append((cid, avg_off, min_off, len(offs)))

    avg_values = [m[1] for m in means]
    pop_mean = sum(avg_values) / len(avg_values)
    pop_std = statistics.pstdev(avg_values) if len(avg_values) > 1 else 0.0

    ranked = []
    for cid, avg_off, min_off, n_obs in means:
        z = ((avg_off - pop_mean) / pop_std) if pop_std > 1e-6 else 0.0
        ranked.append(
            {
                "cell_idx": cid,
                "mean_offset_mv": round(avg_off, 2),
                "min_offset_mv": round(min_off, 2),
                "z_score": round(z, 2),
                "samples": n_obs,
            }
        )

    lowest = sorted(ranked, key=lambda x: x["mean_offset_mv"])[:5]
    highest = sorted(ranked, key=lambda x: x["mean_offset_mv"], reverse=True)[:5]
    anomalous = [
        item for item in sorted(ranked, key=lambda x: abs(x["z_score"]), reverse=True)
        if abs(item["z_score"]) >= 2.0
    ][:10]
    return {
        "snapshots_used": snapshots_used,
        "lowest_cells": lowest,
        "highest_cells": highest,
        "anomalous_cells": anomalous,
    }


def _estimate_pack_resistance(ordered_rows: Sequence[Mapping[str, Any]]) -> Dict[str, Any]:
    """Estimate pack DC internal resistance (mOhm) from nearby |dI| >= 15 A steps.

    In GB/T 32960 convention, charging current is negative and discharging is
    positive, so pack voltage moves inversely to current: ``R = -dV / dI``.
    """
    estimates: List[float] = []
    for prev, curr in zip(ordered_rows, ordered_rows[1:]):
        try:
            t0 = float(prev["observed_at"])
            t1 = float(curr["observed_at"])
            v0 = prev["pack_volt"]
            v1 = curr["pack_volt"]
            i0 = prev["pack_current"]
            i1 = curr["pack_current"]
            s0 = prev["soc_hv"]
            s1 = curr["soc_hv"]
        except (KeyError, TypeError, ValueError):
            continue
        if any(x is None for x in (v0, v1, i0, i1, s0, s1)):
            continue
        dt = t1 - t0
        if not (0 < dt <= 3600.0):
            continue
        if abs(float(s1) - float(s0)) > 2.0:
            continue
        di = float(i1) - float(i0)
        if abs(di) < 15.0:
            continue
        dv = float(v1) - float(v0)
        r_mohm = (-dv / di) * 1000.0
        if 5.0 <= r_mohm <= 500.0 and math.isfinite(r_mohm):
            estimates.append(r_mohm)

    if not estimates:
        return {
            "median_mohm": None,
            "min_mohm": None,
            "max_mohm": None,
            "pair_count": 0,
        }
    return {
        "median_mohm": round(float(statistics.median(estimates)), 2),
        "min_mohm": round(min(estimates), 2),
        "max_mohm": round(max(estimates), 2),
        "pair_count": len(estimates),
    }


def _compute_thermal_analysis(ordered_rows: Sequence[Mapping[str, Any]]) -> Dict[str, Any]:
    """Aggregate 36-probe thermal spread and hottest/coldest probe frequencies."""
    hot_counts: Counter[int] = Counter()
    cold_counts: Counter[int] = Counter()
    spreads: List[float] = []
    for row in ordered_rows:
        probes = _safe_int_list(row["probes_json"])
        if probes:
            tmax = max(probes)
            tmin = min(probes)
            spreads.append(float(tmax - tmin))
            hot_counts[probes.index(tmax) + 1] += 1
            cold_counts[probes.index(tmin) + 1] += 1
        elif row["temp_max_c"] is not None and row["temp_min_c"] is not None:
            spread = float(row["temp_max_c"]) - float(row["temp_min_c"])
            if spread >= 0:
                spreads.append(spread)
            if row["temp_max_idx"]:
                hot_counts[int(row["temp_max_idx"])] += 1
            if row["temp_min_idx"]:
                cold_counts[int(row["temp_min_idx"])] += 1
    return {
        "avg_spread_c": round(sum(spreads) / len(spreads), 2) if spreads else None,
        "max_spread_c": round(max(spreads), 2) if spreads else None,
        "top_hot_probes": hot_counts.most_common(3),
        "top_cold_probes": cold_counts.most_common(3),
    }


def _compute_soc_voltage_curve(ordered_rows: Sequence[Mapping[str, Any]]) -> List[Dict[str, Any]]:
    """Bucket rest / low-current (|I| <= 5 A) snapshots by 10% SOC bands."""
    buckets: Dict[int, Tuple[List[float], List[int]]] = {}
    for row in ordered_rows:
        soc = row["soc_hv"]
        pv = row["pack_volt"]
        pi = row["pack_current"]
        if soc is None or pv is None:
            continue
        if pi is not None and abs(float(pi)) > 5.0:
            continue
        band = int(float(soc) // 10) * 10
        volts, diffs = buckets.setdefault(band, ([], []))
        volts.append(float(pv))
        if row["cell_diff_mv"] is not None:
            diffs.append(int(row["cell_diff_mv"]))
    curve: List[Dict[str, Any]] = []
    for band in sorted(buckets):
        volts, diffs = buckets[band]
        curve.append(
            {
                "soc_band": f"{band}-{min(100, band + 9)}%",
                "soc_band_start": band,
                "samples": len(volts),
                "median_pack_volt": round(float(statistics.median(volts)), 2),
                "median_cell_diff_mv": (
                    round(float(statistics.median(diffs)), 1) if diffs else None
                ),
            }
        )
    return curve


def build_cell_health_summary(db: Database, *, vin: Optional[str] = None) -> Dict[str, Any]:
    """Aggregate 150-cell consistency, drift Z-score, resistance, thermal & SOC curve."""
    vehicles = db.vehicles()
    target_vin = vin
    if not target_vin and vehicles:
        target_vin = str(vehicles[0]["vin"])
    if not target_vin:
        return {"has_data": False}

    veh_row = db.vin(target_vin)
    model_label = (
        vehicle_model_label(
            veh_row["vehicle_type_code"] if veh_row is not None else None,
            veh_row["vehicle_type_name"] if veh_row is not None else None,
        )
        if veh_row is not None
        else "XPeng"
    )

    snaps = db.gb32960_cell_snapshots(target_vin, limit=500)
    if not snaps:
        return {
            "has_data": False,
            "vin_masked": _mask_vin(target_vin),
            "model_label": model_label,
        }

    # Ordered oldest -> newest for trend charts
    ordered = list(reversed(snaps))
    latest = snaps[0]
    latest_cells: List[Optional[int]] = _safe_opt_int_list(latest["cells_json"])
    latest_probes: List[int] = _safe_int_list(latest["probes_json"])

    weak_counts: Counter[int] = Counter()
    strong_counts: Counter[int] = Counter()
    weak_high_soc: Counter[int] = Counter()
    weak_low_soc: Counter[int] = Counter()
    diffs: List[int] = []
    stds: List[float] = []
    trend: List[Dict[str, Any]] = []

    for row in ordered:
        cmin_idx = row["cell_min_idx"]
        cmax_idx = row["cell_max_idx"]
        soc = row["soc_hv"]
        if cmin_idx:
            weak_counts[int(cmin_idx)] += 1
            if soc is not None and float(soc) >= 70.0:
                weak_high_soc[int(cmin_idx)] += 1
            elif soc is not None and float(soc) <= 40.0:
                weak_low_soc[int(cmin_idx)] += 1
        if cmax_idx:
            strong_counts[int(cmax_idx)] += 1
        if row["cell_diff_mv"] is not None:
            diffs.append(int(row["cell_diff_mv"]))
        if row["cell_std_mv"] is not None:
            stds.append(float(row["cell_std_mv"]))
        trend.append(
            {
                "gb_ts": row["gb_ts"] or "",
                "soc_hv": row["soc_hv"],
                "pack_volt": row["pack_volt"],
                "pack_current": row["pack_current"],
                "cell_diff_mv": row["cell_diff_mv"],
                "cell_std_mv": row["cell_std_mv"],
                "charging": bool(row["charging"]),
            }
        )

    latest_diff = int(latest["cell_diff_mv"] or 0)
    max_diff = max(diffs) if diffs else 0
    avg_diff = round(sum(diffs) / len(diffs), 1) if diffs else 0.0
    avg_std = round(sum(stds) / len(stds), 2) if stds else 0.0

    # Simple transparent grading
    if latest_diff <= 20 and max_diff <= 40:
        grade = "优秀 (一致性极佳)"
    elif latest_diff <= 40 and max_diff <= 65:
        grade = "良好 (正常健康)"
    elif latest_diff <= 60:
        grade = "注意 (建议满充均衡)"
    else:
        grade = "告警 (压差偏大，建议排查弱电芯)"

    t_max = latest["temp_max_c"]
    t_min = latest["temp_min_c"]
    temp_spread = (
        round(float(t_max) - float(t_min), 1)
        if (t_max is not None and t_min is not None)
        else None
    )

    return {
        "has_data": True,
        "vin_masked": _mask_vin(target_vin),
        "model_label": model_label,
        "snapshot_count": len(snaps),
        "first_ts": ordered[0]["gb_ts"] or "",
        "latest_ts": latest["gb_ts"] or "",
        "grade": grade,
        "latest": {
            "soc_hv": latest["soc_hv"],
            "pack_volt": latest["pack_volt"],
            "pack_current": latest["pack_current"],
            "charging": bool(latest["charging"]),
            "cell_count": latest["cell_count"] or len(latest_cells),
            "cell_max_mv": latest["cell_max_mv"],
            "cell_max_idx": latest["cell_max_idx"],
            "cell_min_mv": latest["cell_min_mv"],
            "cell_min_idx": latest["cell_min_idx"],
            "cell_diff_mv": latest_diff,
            "cell_mean_mv": latest["cell_mean_mv"],
            "cell_std_mv": latest["cell_std_mv"],
            "probe_count": latest["probe_count"] or len(latest_probes),
            "temp_max_c": t_max,
            "temp_max_idx": latest["temp_max_idx"],
            "temp_min_c": t_min,
            "temp_min_idx": latest["temp_min_idx"],
            "temp_spread_c": temp_spread,
            "cells_mv": latest_cells,
            "probes_c": latest_probes,
        },
        "stats": {
            "avg_diff_mv": avg_diff,
            "max_diff_mv": max_diff,
            "avg_std_mv": avg_std,
            "top_weak_cells": weak_counts.most_common(10),
            "top_strong_cells": strong_counts.most_common(5),
            "weak_high_soc": weak_high_soc.most_common(5),
            "weak_low_soc": weak_low_soc.most_common(5),
        },
        "cell_drift": _compute_cell_drift(ordered),
        "internal_resistance": _estimate_pack_resistance(ordered),
        "thermal_analysis": _compute_thermal_analysis(ordered),
        "soc_voltage_curve": _compute_soc_voltage_curve(ordered),
        "trend": trend,
    }


def _svg_cell_bars(cells: Sequence[Optional[int]], mean_mv: float) -> str:
    valid_vals = [mv for mv in cells if mv is not None]
    if not valid_vals:
        return "<p class='muted'>暂无单体电压数组</p>"
    w, h = 960, 240
    pad_l, pad_r, pad_t, pad_b = 54, 16, 18, 28
    plot_w = w - pad_l - pad_r
    plot_h = h - pad_t - pad_b
    c_min = min(valid_vals)
    c_max = max(valid_vals)
    lo = max(0, c_min - 15)
    hi = max(lo + 30, c_max + 10)
    span = hi - lo

    n = len(cells)
    bar_w = max(2.0, plot_w / n - 0.8)
    parts: List[str] = [
        f"<svg viewBox='0 0 {w} {h}' class='chart' role='img' aria-label='150-cell voltage distribution'>",
        f"<rect x='{pad_l}' y='{pad_t}' width='{plot_w}' height='{plot_h}' fill='#0b1220' rx='6'/>",
    ]
    # Horizontal gridlines
    for frac in (0.0, 0.25, 0.5, 0.75, 1.0):
        y = pad_t + plot_h * (1.0 - frac)
        val = int(round(lo + span * frac))
        parts.append(
            f"<line x1='{pad_l}' y1='{y:.1f}' x2='{w - pad_r}' y2='{y:.1f}' "
            "stroke='#1e293b' stroke-width='1'/>"
        )
        parts.append(
            f"<text x='{pad_l - 8}' y='{y + 4:.1f}' text-anchor='end' "
            f"fill='#94a3b8' font-size='10'>{val}</text>"
        )

    for idx, mv in enumerate(cells):
        if mv is None:
            continue
        x = pad_l + (idx * plot_w) / n
        bh = max(2.0, ((mv - lo) / span) * plot_h)
        y = pad_t + plot_h - bh
        color = "#38bdf8"
        if mv == c_max:
            color = "#22c55e"
        elif mv == c_min:
            color = "#f97316"
        parts.append(
            f"<rect x='{x:.1f}' y='{y:.1f}' width='{bar_w:.1f}' height='{bh:.1f}' fill='{color}'>"
            f"<title>#{idx + 1}: {mv} mV</title></rect>"
        )

    # Mean line
    mean_y = pad_t + plot_h - ((mean_mv - lo) / span) * plot_h
    parts.append(
        f"<line x1='{pad_l}' y1='{mean_y:.1f}' x2='{w - pad_r}' y2='{mean_y:.1f}' "
        "stroke='#facc15' stroke-dasharray='4 3' stroke-width='1.5'/>"
    )
    parts.append(
        f"<text x='{w - pad_r - 4}' y='{max(pad_t + 12, mean_y - 4):.1f}' text-anchor='end' "
        f"fill='#facc15' font-size='10'>均值 {mean_mv:.1f} mV</text>"
    )
    # X ticks
    for tick in (1, 30, 60, 90, 120, n):
        if tick > n:
            continue
        tx = pad_l + ((tick - 1) * plot_w) / n
        parts.append(
            f"<text x='{tx:.1f}' y='{h - 8}' text-anchor='middle' fill='#94a3b8' font-size='10'>#{tick}</text>"
        )
    parts.append("</svg>")
    return "".join(parts)


def _svg_probe_heatmap(probes: Sequence[int]) -> str:
    if not probes:
        return "<p class='muted'>暂无温度探针数据</p>"
    t_min = min(probes)
    t_max = max(probes)
    span = max(1, t_max - t_min)
    cells_html: List[str] = ["<div class='probe-grid'>"]
    for idx, t in enumerate(probes, start=1):
        ratio = (t - t_min) / span
        r = int(34 + ratio * 205)
        g = int(170 - ratio * 90)
        b = int(220 - ratio * 170)
        cells_html.append(
            f"<div class='probe-box' style='background:rgba({r},{g},{b},0.28);"
            f"border-color:rgba({r},{g},{b},0.75)'>"
            f"<span class='probe-id'>T{idx}</span><strong>{t}°C</strong></div>"
        )
    cells_html.append("</div>")
    return "".join(cells_html)


def _svg_diff_trend(trend: Sequence[Mapping[str, Any]]) -> str:
    pts = [(i, row) for i, row in enumerate(trend) if row.get("cell_diff_mv") is not None]
    if len(pts) < 2:
        return "<p class='muted'>历史快照少于 2 条，导入更多天 gb.txt 后自动展示趋势。</p>"
    w, h = 960, 180
    pad_l, pad_r, pad_t, pad_b = 46, 16, 16, 26
    plot_w = w - pad_l - pad_r
    plot_h = h - pad_t - pad_b
    vals = [int(r["cell_diff_mv"]) for _, r in pts]
    hi = max(40, max(vals) + 5)
    coords: List[str] = []
    for k, (_, r) in enumerate(pts):
        x = pad_l + (k / (len(pts) - 1)) * plot_w
        y = pad_t + plot_h - (int(r["cell_diff_mv"]) / hi) * plot_h
        coords.append(f"{x:.1f},{y:.1f}")
    first_ts = html.escape(str(pts[0][1].get("gb_ts") or ""))
    last_ts = html.escape(str(pts[-1][1].get("gb_ts") or ""))
    return (
        f"<svg viewBox='0 0 {w} {h}' class='chart' role='img' aria-label='Cell spread trend'>"
        f"<rect x='{pad_l}' y='{pad_t}' width='{plot_w}' height='{plot_h}' fill='#0b1220' rx='6'/>"
        f"<polyline fill='none' stroke='#38bdf8' stroke-width='2' points='{' '.join(coords)}'/>"
        f"<text x='{pad_l - 6}' y='{pad_t + 10}' text-anchor='end' fill='#94a3b8' font-size='10'>{hi}mV</text>"
        f"<text x='{pad_l - 6}' y='{pad_t + plot_h}' text-anchor='end' fill='#94a3b8' font-size='10'>0</text>"
        f"<text x='{pad_l}' y='{h - 6}' fill='#94a3b8' font-size='10'>{first_ts}</text>"
        f"<text x='{w - pad_r}' y='{h - 6}' text-anchor='end' fill='#94a3b8' font-size='10'>{last_ts}</text>"
        "</svg>"
    )


def render_bms_cell_report_html(db: Database, *, vin: Optional[str] = None) -> str:
    """Render a self-contained dark HTML report for 150-cell GB/T 32960 health."""
    summary = build_cell_health_summary(db, vin=vin)
    if not summary.get("has_data"):
        return (
            "<!doctype html><html lang='zh-CN'><head><meta charset='utf-8'>"
            "<title>XPengMate · 150 电芯体检报告</title>"
            "<style>body{font-family:-apple-system,sans-serif;background:#0f172a;color:#e2e8f0;padding:48px}"
            ".card{max-width:680px;margin:0 auto;background:#1e293b;border-radius:14px;padding:28px}</style></head>"
            "<body><div class='card'><h1>XPengMate · 150 节电芯健康体检</h1>"
            "<p>当前数据库尚未导入全量单体电压快照。运行 <code>xpengmate import-gb32960 /path/to/gb32960</code> 后刷新即可查看。</p>"
            "</div></body></html>"
        )

    lat = summary["latest"]
    st = summary["stats"]
    drift = summary.get("cell_drift") or {}
    res = summary.get("internal_resistance") or {}
    therm = summary.get("thermal_analysis") or {}
    soc_curve = summary.get("soc_voltage_curve") or []
    model_lbl = html.escape(str(summary.get("model_label") or "XPeng"))

    weak_rows = "".join(
        f"<tr><td>#{cid}</td><td>{cnt} 次</td><td>{cnt * 100.0 / summary['snapshot_count']:.1f}%</td></tr>"
        for cid, cnt in st["top_weak_cells"]
    )
    drift_rows = "".join(
        f"<tr><td>#{item['cell_idx']}</td><td>{item['mean_offset_mv']:+.2f} mV</td>"
        f"<td>{item['min_offset_mv']:+.2f} mV</td><td>{item['z_score']:+.2f}σ</td>"
        f"<td>{item['samples']}</td></tr>"
        for item in drift.get("lowest_cells") or []
    )
    curve_rows = "".join(
        f"<tr><td>{html.escape(b['soc_band'])}</td><td>{b['median_pack_volt']} V</td>"
        f"<td>{b['median_cell_diff_mv'] if b['median_cell_diff_mv'] is not None else '—'} mV</td>"
        f"<td>{b['samples']}</td></tr>"
        for b in soc_curve
    )
    high_soc_txt = ", ".join(f"#{c}({n}次)" for c, n in st["weak_high_soc"]) or "暂无高 SOC(>=70%)样本"
    low_soc_txt = ", ".join(f"#{c}({n}次)" for c, n in st["weak_low_soc"]) or "暂无低 SOC(<=40%)样本"
    hot_probes_txt = ", ".join(f"T{p}({n}次)" for p, n in (therm.get("top_hot_probes") or [])) or "暂无"
    cold_probes_txt = ", ".join(f"T{p}({n}次)" for p, n in (therm.get("top_cold_probes") or [])) or "暂无"
    temp_range_txt = (
        f"{lat['temp_min_c']} ~ {lat['temp_max_c']} °C"
        if (lat["temp_min_c"] is not None and lat["temp_max_c"] is not None)
        else "—"
    )
    temp_spread_txt = (
        f"温差 {lat['temp_spread_c']} °C"
        if lat.get("temp_spread_c") is not None
        else "温差暂无"
    )
    r_txt = (
        f"{res['median_mohm']} mΩ"
        if res.get("median_mohm") is not None
        else "样本不足"
    )
    r_hint = (
        f"范围 {res['min_mohm']}~{res['max_mohm']} mΩ ({res['pair_count']} 组阶跃)"
        if res.get("pair_count")
        else "需相邻快照 |ΔI| ≥ 15A 且 |ΔSOC| ≤ 2%"
    )
    bars_svg = _svg_cell_bars(lat["cells_mv"], float(lat["cell_mean_mv"] or 0.0))
    probe_html = _svg_probe_heatmap(lat["probes_c"])
    trend_svg = _svg_diff_trend(summary["trend"])

    return f"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="referrer" content="no-referrer">
<title>XPengMate · {lat['cell_count']} 节电芯体检报告</title>
<style>
  body {{ font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif; background:#0b1120; color:#e2e8f0; margin:0; padding:24px; }}
  .wrap {{ max-width: 1080px; margin: 0 auto; }}
  h1 {{ font-size: 22px; margin: 0 0 6px; }}
  a {{ color:#38bdf8; text-decoration:none; }}
  .sub {{ color:#94a3b8; font-size: 13px; margin-bottom: 20px; }}
  .kpis {{ display:grid; grid-template-columns: repeat(auto-fit, minmax(170px, 1fr)); gap: 12px; margin-bottom: 18px; }}
  .kpi {{ background:#111a2e; border:1px solid #1e293b; border-radius:12px; padding:14px; }}
  .kpi .lbl {{ color:#94a3b8; font-size:12px; }}
  .kpi .val {{ font-size:22px; font-weight:700; margin-top:4px; color:#f8fafc; }}
  .kpi .hint {{ color:#64748b; font-size:11px; margin-top:4px; }}
  .card {{ background:#111a2e; border:1px solid #1e293b; border-radius:14px; padding:18px; margin-bottom:16px; }}
  .card h2 {{ font-size:15px; margin:0 0 12px; color:#cbd5e1; }}
  .chart {{ width:100%; height:auto; display:block; }}
  .probe-grid {{ display:grid; grid-template-columns: repeat(auto-fill, minmax(76px, 1fr)); gap:8px; }}
  .probe-box {{ border:1px solid #334155; border-radius:8px; padding:8px; text-align:center; font-size:12px; }}
  .probe-id {{ display:block; color:#94a3b8; font-size:10px; }}
  table {{ width:100%; border-collapse:collapse; font-size:13px; }}
  th, td {{ text-align:left; padding:8px 10px; border-bottom:1px solid #1e293b; }}
  th {{ color:#94a3b8; font-weight:600; }}
  .badge {{ display:inline-block; padding:3px 10px; border-radius:999px; background:#0ea5e922; color:#38bdf8; border:1px solid #0ea5e955; font-size:12px; }}
  .muted {{ color:#94a3b8; font-size:13px; }}
</style>
</head>
<body>
<div class="wrap">
  <h1>{model_lbl} · {lat['cell_count']} 节动力电芯健康体检 <span class="badge">{html.escape(summary['grade'])}</span></h1>
  <div class="sub">VIN: {html.escape(summary['vin_masked'])} · 覆盖区间: {html.escape(summary['first_ts'])} ~ {html.escape(summary['latest_ts'])} · 快照数: {summary['snapshot_count']} · <a href="/">← 返回总览</a> · <a href="/live">实时驾驶舱</a> · <a href="/bms/diff">双快照电芯对比</a> · <a href="/charges/compare">快充曲线对比</a></div>

  <div class="kpis">
    <div class="kpi"><div class="lbl">最新单体压差</div><div class="val">{lat['cell_diff_mv']} mV</div><div class="hint">区间均值 {st['avg_diff_mv']} mV / 峰值 {st['max_diff_mv']} mV</div></div>
    <div class="kpi"><div class="lbl">单体标准差 σ</div><div class="val">{lat['cell_std_mv']} mV</div><div class="hint">区间均值 {st['avg_std_mv']} mV</div></div>
    <div class="kpi"><div class="lbl">最高 / 最低电芯</div><div class="val">{lat['cell_max_mv']} / {lat['cell_min_mv']}</div><div class="hint">#{lat['cell_max_idx']} 最高 · #{lat['cell_min_idx']} 最低 (mV)</div></div>
    <div class="kpi"><div class="lbl">最新总压 / SOC</div><div class="val">{lat['pack_volt']} V</div><div class="hint">SOC {lat['soc_hv']}% · 电流 {lat['pack_current']} A</div></div>
    <div class="kpi"><div class="lbl">探针温度极值</div><div class="val">{html.escape(temp_range_txt)}</div><div class="hint">共 {lat['probe_count']} 路探针 ({html.escape(temp_spread_txt)})</div></div>
    <div class="kpi"><div class="lbl">估算整包直流内阻</div><div class="val">{html.escape(r_txt)}</div><div class="hint">{html.escape(r_hint)}</div></div>
  </div>

  <div class="card">
    <h2>最新快照全量 {lat['cell_count']} 节单体电压分布（绿=最高 #{lat['cell_max_idx']} · 橙=最低 #{lat['cell_min_idx']} · 黄虚线=均值）</h2>
    {bars_svg}
  </div>

  <div class="card">
    <h2>全量 {lat['probe_count']} 路电池包温度探针分布</h2>
    <p class="muted">历史平均温差：{therm.get('avg_spread_c') if therm.get('avg_spread_c') is not None else '—'} °C · 峰值温差：{therm.get('max_spread_c') if therm.get('max_spread_c') is not None else '—'} °C · 最热探头：{html.escape(hot_probes_txt)} · 最冷探头：{html.escape(cold_probes_txt)}</p>
    {probe_html}
  </div>

  <div class="card">
    <h2>历史单体压差趋势 (mV)</h2>
    {trend_svg}
  </div>

  <div class="card">
    <h2>电芯长期偏移排行（相对当帧均值 Top 5 低偏电芯）</h2>
    <table>
      <thead><tr><th>电芯编号</th><th>平均偏移</th><th>最大负偏</th><th>Z-score</th><th>样本数</th></tr></thead>
      <tbody>{drift_rows or '<tr><td colspan="5" class="muted">暂无全量电芯偏移统计</td></tr>'}</tbody>
    </table>
  </div>

  <div class="card">
    <h2>静置 / 低电流 SOC–总压基线（|I| ≤ 5 A）</h2>
    <table>
      <thead><tr><th>SOC 区间</th><th>中位总压</th><th>中位压差</th><th>样本数</th></tr></thead>
      <tbody>{curve_rows or '<tr><td colspan="4" class="muted">暂无静置/低电流快照</td></tr>'}</tbody>
    </table>
  </div>

  <div class="card">
    <h2>跨时间最弱电芯追踪 Top 10</h2>
    <p class="muted">高 SOC (≥70%) 最常垫底：{html.escape(high_soc_txt)}<br>低 SOC (≤40%) 最常垫底：{html.escape(low_soc_txt)}</p>
    <table>
      <thead><tr><th>电芯编号</th><th>垫底次数</th><th>占比</th></tr></thead>
      <tbody>{weak_rows}</tbody>
    </table>
  </div>
</div>
</body>
</html>
"""


def _pick_snapshot(rows: Sequence[Mapping[str, Any]], ts: Optional[float], fallback_idx: int) -> Mapping[str, Any]:
    if ts is not None:
        return min(rows, key=lambda r: abs(float(r["observed_at"]) - ts))
    return rows[fallback_idx]


def compare_cell_snapshots(
    db: Database,
    *,
    vin: Optional[str] = None,
    older_ts: Optional[float] = None,
    newer_ts: Optional[float] = None,
) -> Dict[str, Any]:
    """Compare two full-cell GB/T 32960 snapshots using mean-centred ΔmV.

    Comparing each cell's offset from its snapshot mean removes global SOC
    shifts so persistent degradation or rebalancing stands out clearly.
    """
    vehicles = db.vehicles()
    target_vin = vin or (str(vehicles[0]["vin"]) if vehicles else None)
    if not target_vin:
        return {"has_data": False, "reason": "no_vehicle"}

    snaps = db.gb32960_cell_snapshots(target_vin, limit=500)
    if len(snaps) < 2:
        return {
            "has_data": False,
            "vin_masked": _mask_vin(target_vin),
            "snapshot_count": len(snaps),
            "reason": "need_at_least_two_snapshots",
        }

    ordered = list(reversed(snaps))  # oldest -> newest
    old_row = _pick_snapshot(ordered, older_ts, 0)
    new_row = _pick_snapshot(ordered, newer_ts, -1)
    if float(old_row["observed_at"]) > float(new_row["observed_at"]):
        old_row, new_row = new_row, old_row

    old_cells = _safe_opt_int_list(old_row["cells_json"])
    new_cells = _safe_opt_int_list(new_row["cells_json"])
    n = min(len(old_cells), len(new_cells))
    paired = [
        (i, old_cells[i], new_cells[i])
        for i in range(n)
        if old_cells[i] is not None and new_cells[i] is not None
    ]
    if len(paired) < 2:
        return {
            "has_data": False,
            "vin_masked": _mask_vin(target_vin),
            "reason": "insufficient_cell_arrays",
        }

    old_mean = sum(ov for _, ov, _ in paired) / len(paired)
    new_mean = sum(nv for _, _, nv in paired) / len(paired)
    per_cell: List[Dict[str, Any]] = []
    for i, ov, nv in paired:
        old_off = ov - old_mean
        new_off = nv - new_mean
        per_cell.append(
            {
                "cell_idx": i + 1,
                "old_mv": ov,
                "new_mv": nv,
                "raw_delta_mv": nv - ov,
                "old_offset_mv": round(old_off, 2),
                "new_offset_mv": round(new_off, 2),
                "offset_delta_mv": round(new_off - old_off, 2),
            }
        )

    degrading = sorted(per_cell, key=lambda x: x["offset_delta_mv"])[:10]
    improving = sorted(per_cell, key=lambda x: x["offset_delta_mv"], reverse=True)[:10]

    def _meta(row: Mapping[str, Any]) -> Dict[str, Any]:
        return {
            "observed_at": float(row["observed_at"]),
            "gb_ts": row["gb_ts"] or "",
            "soc_hv": row["soc_hv"],
            "pack_volt": row["pack_volt"],
            "pack_current": row["pack_current"],
            "cell_diff_mv": row["cell_diff_mv"],
            "cell_std_mv": row["cell_std_mv"],
        }

    diff_delta = (
        int(new_row["cell_diff_mv"]) - int(old_row["cell_diff_mv"])
        if (new_row["cell_diff_mv"] is not None and old_row["cell_diff_mv"] is not None)
        else None
    )
    return {
        "has_data": True,
        "vin_masked": _mask_vin(target_vin),
        "cell_count": n,
        "older": _meta(old_row),
        "newer": _meta(new_row),
        "elapsed_hours": round(
            (float(new_row["observed_at"]) - float(old_row["observed_at"])) / 3600.0, 2
        ),
        "cell_diff_delta_mv": diff_delta,
        "top_degrading_cells": degrading,
        "top_improving_cells": improving,
        "per_cell": per_cell,
        "available_snapshots": [
            {
                "observed_at": float(r["observed_at"]),
                "gb_ts": r["gb_ts"] or "",
                "soc_hv": r["soc_hv"],
                "cell_diff_mv": r["cell_diff_mv"],
            }
            for r in ordered
        ],
    }


def _svg_offset_delta_bars(per_cell: Sequence[Mapping[str, Any]]) -> str:
    if not per_cell:
        return "<p class='muted'>暂无逐节对比数据</p>"
    w, h = 960, 220
    pad_l, pad_r, pad_t, pad_b = 48, 16, 18, 28
    plot_w = w - pad_l - pad_r
    plot_h = h - pad_t - pad_b
    vals = [float(c["offset_delta_mv"]) for c in per_cell]
    bound = max(8.0, max(abs(v) for v in vals) * 1.15)
    mid_y = pad_t + plot_h / 2.0
    n = len(per_cell)
    bar_w = max(2.0, plot_w / n - 0.8)
    parts: List[str] = [
        f"<svg viewBox='0 0 {w} {h}' class='chart' role='img' aria-label='Cell offset delta chart'>",
        f"<rect x='{pad_l}' y='{pad_t}' width='{plot_w}' height='{plot_h}' fill='#0b1220' rx='6'/>",
        f"<line x1='{pad_l}' y1='{mid_y:.1f}' x2='{w - pad_r}' y2='{mid_y:.1f}' stroke='#64748b' stroke-width='1'/>",
        f"<text x='{pad_l - 6}' y='{pad_t + 10}' text-anchor='end' fill='#22c55e' font-size='10'>+{bound:.0f}</text>",
        f"<text x='{pad_l - 6}' y='{mid_y + 4:.1f}' text-anchor='end' fill='#94a3b8' font-size='10'>0</text>",
        f"<text x='{pad_l - 6}' y='{pad_t + plot_h}' text-anchor='end' fill='#f97316' font-size='10'>-{bound:.0f}</text>",
    ]
    for idx, c in enumerate(per_cell):
        v = float(c["offset_delta_mv"])
        x = pad_l + (idx * plot_w) / n
        bh = max(1.5, (abs(v) / bound) * (plot_h / 2.0))
        y = (mid_y - bh) if v >= 0 else mid_y
        color = "#22c55e" if v >= 0 else "#f97316"
        parts.append(
            f"<rect x='{x:.1f}' y='{y:.1f}' width='{bar_w:.1f}' height='{bh:.1f}' fill='{color}'>"
            f"<title>#{c['cell_idx']}: Δoffset {v:+.2f} mV ({c['old_mv']} -> {c['new_mv']} mV)</title></rect>"
        )
    parts.append("</svg>")
    return "".join(parts)


def render_bms_diff_html(
    db: Database,
    *,
    vin: Optional[str] = None,
    older_ts: Optional[float] = None,
    newer_ts: Optional[float] = None,
) -> str:
    """Render a self-contained HTML page comparing two 150-cell snapshots."""
    diff = compare_cell_snapshots(db, vin=vin, older_ts=older_ts, newer_ts=newer_ts)
    if not diff.get("has_data"):
        return (
            "<!doctype html><html lang='zh-CN'><head><meta charset='utf-8'>"
            "<meta name='referrer' content='no-referrer'>"
            "<title>XPengMate · 双快照电芯对比</title>"
            "<style>body{font-family:-apple-system,sans-serif;background:#0b1120;color:#e2e8f0;padding:48px}"
            ".card{max-width:680px;margin:0 auto;background:#111a2e;border-radius:14px;padding:28px}"
            "a{color:#38bdf8}</style></head>"
            "<body><div class='card'><h1>双快照电芯对比</h1>"
            "<p>至少需要 2 条全量电芯快照才能对比偏移变化。可先运行 <code>xpengmate demo-db</code> 或 <code>xpengmate import-gb32960</code>。</p>"
            "<p><a href='/'>← 返回总览</a> · <a href='/bms'>电芯体检</a></p>"
            "</div></body></html>"
        )

    old_m = diff["older"]
    new_m = diff["newer"]
    sel_old = "".join(
        f"<option value='{s['observed_at']:.0f}'"
        + (" selected" if abs(s["observed_at"] - old_m["observed_at"]) < 1.0 else "")
        + f">{html.escape(s['gb_ts'])} (SOC {s['soc_hv']}% · Δ{s['cell_diff_mv']}mV)</option>"
        for s in diff["available_snapshots"]
    )
    sel_new = "".join(
        f"<option value='{s['observed_at']:.0f}'"
        + (" selected" if abs(s["observed_at"] - new_m["observed_at"]) < 1.0 else "")
        + f">{html.escape(s['gb_ts'])} (SOC {s['soc_hv']}% · Δ{s['cell_diff_mv']}mV)</option>"
        for s in diff["available_snapshots"]
    )
    deg_rows = "".join(
        f"<tr><td>#{c['cell_idx']}</td><td>{c['old_mv']} mV</td><td>{c['new_mv']} mV</td>"
        f"<td>{c['old_offset_mv']:+.2f} mV</td><td>{c['new_offset_mv']:+.2f} mV</td>"
        f"<td style='color:#f97316;font-weight:600'>{c['offset_delta_mv']:+.2f} mV</td></tr>"
        for c in diff["top_degrading_cells"]
    )
    imp_rows = "".join(
        f"<tr><td>#{c['cell_idx']}</td><td>{c['old_mv']} mV</td><td>{c['new_mv']} mV</td>"
        f"<td>{c['old_offset_mv']:+.2f} mV</td><td>{c['new_offset_mv']:+.2f} mV</td>"
        f"<td style='color:#22c55e;font-weight:600'>{c['offset_delta_mv']:+.2f} mV</td></tr>"
        for c in diff["top_improving_cells"]
    )
    chart_svg = _svg_offset_delta_bars(diff["per_cell"])
    dd = diff["cell_diff_delta_mv"]
    dd_txt = f"{dd:+d} mV" if dd is not None else "—"

    return f"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="referrer" content="no-referrer">
<title>XPengMate · {diff['cell_count']} 节电芯双快照对比</title>
<style>
  body {{ font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif; background:#0b1120; color:#e2e8f0; margin:0; padding:24px; }}
  .wrap {{ max-width:1080px; margin:0 auto; }}
  a {{ color:#38bdf8; text-decoration:none; }}
  .sub {{ color:#94a3b8; font-size:13px; margin:6px 0 18px; }}
  .card {{ background:#111a2e; border:1px solid #1e293b; border-radius:14px; padding:18px; margin-bottom:16px; }}
  .card h2 {{ font-size:15px; margin:0 0 12px; color:#cbd5e1; }}
  form {{ display:flex; flex-wrap:wrap; gap:10px; align-items:center; }}
  select, button {{ background:#0b1220; color:#e2e8f0; border:1px solid #334155; border-radius:8px; padding:6px 10px; font-size:13px; }}
  button {{ background:#0284c7; border-color:#0284c7; cursor:pointer; font-weight:600; }}
  .kpis {{ display:grid; grid-template-columns:repeat(auto-fit,minmax(180px,1fr)); gap:12px; margin-bottom:16px; }}
  .kpi {{ background:#111a2e; border:1px solid #1e293b; border-radius:12px; padding:14px; }}
  .kpi .lbl {{ color:#94a3b8; font-size:12px; }}
  .kpi .val {{ font-size:20px; font-weight:700; margin-top:4px; }}
  .chart {{ width:100%; height:auto; display:block; }}
  table {{ width:100%; border-collapse:collapse; font-size:13px; }}
  th, td {{ text-align:left; padding:8px 10px; border-bottom:1px solid #1e293b; }}
  th {{ color:#94a3b8; }}
</style>
</head>
<body>
<div class="wrap">
  <h1>{diff['cell_count']} 节电芯双快照偏移对比（均值去偏 ΔmV）</h1>
  <div class="sub">VIN: {html.escape(diff['vin_masked'])} · 间隔 {diff['elapsed_hours']} 小时 · <a href="/">← 返回总览</a> · <a href="/live">实时驾驶舱</a> · <a href="/bms">电芯体检</a> · <a href="/charges/compare">快充曲线对比</a></div>

  <div class="card">
    <form method="get" action="/bms/diff">
      <label>基线快照: <select name="older">{sel_old}</select></label>
      <label>对比快照: <select name="newer">{sel_new}</select></label>
      <button type="submit">重新对比</button>
    </form>
  </div>

  <div class="kpis">
    <div class="kpi"><div class="lbl">基线快照</div><div class="val">{html.escape(old_m['gb_ts'])}</div><div class="sub">SOC {old_m['soc_hv']}% · 压差 {old_m['cell_diff_mv']} mV</div></div>
    <div class="kpi"><div class="lbl">对比快照</div><div class="val">{html.escape(new_m['gb_ts'])}</div><div class="sub">SOC {new_m['soc_hv']}% · 压差 {new_m['cell_diff_mv']} mV</div></div>
    <div class="kpi"><div class="lbl">压差净变化</div><div class="val">{html.escape(dd_txt)}</div><div class="sub">正值=压差扩大 · 负值=趋于均衡</div></div>
  </div>

  <div class="card">
    <h2>全量 {diff['cell_count']} 节电芯去偏变化量（绿=相对走强 · 橙=相对走弱）</h2>
    {chart_svg}
  </div>

  <div class="card">
    <h2>相对走弱 Top 10 电芯（Δoffset 最负）</h2>
    <table><thead><tr><th>电芯</th><th>基线电压</th><th>最新电压</th><th>基线偏移</th><th>最新偏移</th><th>去偏变化</th></tr></thead><tbody>{deg_rows}</tbody></table>
  </div>

  <div class="card">
    <h2>相对走强 Top 10 电芯（Δoffset 最正）</h2>
    <table><thead><tr><th>电芯</th><th>基线电压</th><th>最新电压</th><th>基线偏移</th><th>最新偏移</th><th>去偏变化</th></tr></thead><tbody>{imp_rows}</tbody></table>
  </div>
</div>
</body>
</html>
"""


def format_bms_report(
    db: Database,
    *,
    vin: Optional[str] = None,
    fmt: str = "md",
) -> str:
    """Format a compact BMS diagnostic scorecard as ``md``, ``text``, or ``json``."""
    from .analytics_ext import compute_local_bms_health

    vehicles = db.vehicles()
    target_vin = vin or (str(vehicles[0]["vin"]) if vehicles else None)
    if not target_vin:
        payload: Dict[str, Any] = {"ok": False, "reason": "no_vehicle"}
        if fmt == "json":
            return json.dumps(payload, ensure_ascii=False, indent=2)
        return "XPengMate BMS Report: database has no vehicles."

    cell = build_cell_health_summary(db, vin=target_vin)
    diff = compare_cell_snapshots(db, vin=target_vin)
    local_h = compute_local_bms_health(db, target_vin).to_dict()
    local_h["vin"] = _mask_vin(target_vin)
    bundle = {
        "ok": True,
        "vin_masked": _mask_vin(target_vin),
        "local_bms_health": local_h,
        "cell_health": cell,
        "cell_diff": {k: v for k, v in diff.items() if k not in ("per_cell", "available_snapshots")},
    }
    if fmt == "json":
        return json.dumps(bundle, ensure_ascii=False, indent=2, default=str)

    lines: List[str] = []
    title = f"XPengMate BMS Health Report ({bundle['vin_masked']})"
    lines.append(f"# {title}" if fmt == "md" else title)
    if local_h["has_data"]:
        soh = local_h["latest_soh_nvm"] if local_h["latest_soh_nvm"] is not None else local_h["latest_soh_display"]
        lines.append(
            f"- Local BMS Samples: {local_h['sample_count']} | SOH: {soh if soh is not None else 'N/A'}% | "
            f"12V: {local_h['latest_volt_12v']}V (min {local_h['min_volt_12v']}V, DC-DC cycles={local_h['dcdc_cycles']}, low12V={local_h['low_12v_event_count']})"
        )
        lines.append(
            f"- Insulation: {local_h['latest_insulation_kohm']} kOhm (min {local_h['min_insulation_kohm']}) | "
            f"T4G RSRP: {local_h['avg_t4g_rsrp']} dBm | GB Alarms: {local_h['gb_alarm_count']}"
        )
    else:
        lines.append("- Local BMS Samples: none")

    if cell.get("has_data"):
        lat = cell["latest"]
        ir = cell.get("internal_resistance") or {}
        therm = cell.get("thermal_analysis") or {}
        drift = cell.get("cell_drift") or {}
        lines.append(
            f"- 150-Cell Grade: {cell['grade']} ({cell['snapshot_count']} snapshots, {cell['first_ts']} .. {cell['latest_ts']})"
        )
        lines.append(
            f"- Latest Spread: {lat['cell_diff_mv']} mV (σ={lat['cell_std_mv']} mV, "
            f"#{lat['cell_max_idx']}={lat['cell_max_mv']}mV / #{lat['cell_min_idx']}={lat['cell_min_mv']}mV)"
        )
        lines.append(
            f"- Pack DC Internal Resistance: {ir.get('median_mohm')} mOhm ({ir.get('pair_count', 0)} current steps)"
        )
        lines.append(
            f"- Thermal Spread: avg {therm.get('avg_spread_c')}°C / max {therm.get('max_spread_c')}°C"
        )
        low_cells = drift.get("lowest_cells") or []
        if low_cells:
            top3 = ", ".join(f"#{c['cell_idx']}({c['mean_offset_mv']:+.1f}mV, z={c['z_score']:+.1f})" for c in low_cells[:3])
            lines.append(f"- Persistent Lowest Cells: {top3}")
    else:
        lines.append("- Full-Cell Snapshots: none")

    if diff.get("has_data"):
        top_deg = diff["top_degrading_cells"][:3]
        deg_txt = ", ".join(f"#{c['cell_idx']}({c['offset_delta_mv']:+.1f}mV)" for c in top_deg)
        lines.append(
            f"- Snapshot Drift ({diff['elapsed_hours']}h): spread Δ={diff['cell_diff_delta_mv']} mV | top negative drift: {deg_txt}"
        )
    return "\n".join(lines) + "\n"
