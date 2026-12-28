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

__all__ = [
    "parse_gb32960_raw",
    "parse_gb32960_b64_line",
    "iter_gb32960_files",
    "import_gb32960_path",
    "build_cell_health_summary",
    "render_bms_cell_report_html",
]

_TZ_CN = timezone(timedelta(hours=8))


def _rd_u16(raw: bytes, pos: int) -> int:
    return struct.unpack_from(">H", raw, pos)[0]


def _rd_u32(raw: bytes, pos: int) -> int:
    return struct.unpack_from(">I", raw, pos)[0]


def parse_gb32960_raw(raw: bytes) -> Optional[Dict[str, Any]]:
    """Decode one plaintext GB/T 32960 binary frame (0x02 live / 0x03 backfill)."""
    if len(raw) < 30 or raw[0:2] != b"##":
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
                out["cell_max_idx"] = int(hi_idx)
                out["cell_max_mv"] = int(hi_v)
                out["cell_min_idx"] = int(lo_idx)
                out["cell_min_mv"] = int(lo_v)
                out["cell_diff_mv"] = int(hi_v - lo_v)
            if hi_t < 0xFE:
                out["temp_max_idx"] = int(hi_t_idx)
                out["temp_max_c"] = int(hi_t) - 40
            if lo_t < 0xFE:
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
            cells: List[int] = []
            for _ in range(cnt):
                if p + 10 > end:
                    p = end
                    break
                frame_c = raw[p + 9]
                p += 10
                if p + frame_c * 2 > end:
                    p = end
                    break
                for j in range(frame_c):
                    mv = _rd_u16(raw, p + j * 2)
                    if 1000 <= mv <= 5500:
                        cells.append(mv)
                p += frame_c * 2
            if cells:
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


def parse_gb32960_b64_line(line: str) -> Optional[Dict[str, Any]]:
    """Decode one Base64 text line from ``gb.txt``."""
    cleaned = line.strip()
    if len(cleaned) < 40:
        return None
    try:
        raw = base64.b64decode(cleaned, validate=False)
    except (ValueError, TypeError):
        return None
    return parse_gb32960_raw(raw)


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
    cells: List[int] = list(frame.get("cells_mv") or [])
    if not cells:
        return None
    c_max = max(cells)
    c_min = min(cells)
    max_idx = cells.index(c_max) + 1
    min_idx = cells.index(c_min) + 1
    mean_mv = round(sum(cells) / len(cells), 2)
    std_mv = round(statistics.pstdev(cells), 2) if len(cells) > 1 else 0.0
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
        "cell_count": len(cells),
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
        "cells_mv": cells,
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
                for line in fh:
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
                    if (ts - prev_ts) >= min_bms_interval_s or bms_sig != prev_sig:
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
                        if (ts - c_prev_ts) >= min_cell_interval_s or cell_sig != c_prev_sig:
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


def build_cell_health_summary(db: Database, *, vin: Optional[str] = None) -> Dict[str, Any]:
    """Aggregate 150-cell consistency, weakest cells across SOC bands, and probes."""
    vehicles = db.vehicles()
    target_vin = vin
    if not target_vin and vehicles:
        target_vin = str(vehicles[0]["vin"])
    if not target_vin:
        return {"has_data": False}

    snaps = db.gb32960_cell_snapshots(target_vin, limit=500)
    if not snaps:
        return {"has_data": False, "vin_masked": _mask_vin(target_vin)}

    # Ordered oldest -> newest for trend charts
    ordered = list(reversed(snaps))
    latest = snaps[0]
    latest_cells: List[int] = json.loads(latest["cells_json"] or "[]")
    latest_probes: List[int] = json.loads(latest["probes_json"] or "[]")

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

    return {
        "has_data": True,
        "vin_masked": _mask_vin(target_vin),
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
            "temp_max_c": latest["temp_max_c"],
            "temp_max_idx": latest["temp_max_idx"],
            "temp_min_c": latest["temp_min_c"],
            "temp_min_idx": latest["temp_min_idx"],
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
        "trend": trend,
    }


def _svg_cell_bars(cells: Sequence[int], mean_mv: float) -> str:
    if not cells:
        return "<p class='muted'>暂无单体电压数组</p>"
    w, h = 960, 240
    pad_l, pad_r, pad_t, pad_b = 54, 16, 18, 28
    plot_w = w - pad_l - pad_r
    plot_h = h - pad_t - pad_b
    c_min = min(cells)
    c_max = max(cells)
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
    weak_rows = "".join(
        f"<tr><td>#{cid}</td><td>{cnt} 次</td><td>{cnt * 100.0 / summary['snapshot_count']:.1f}%</td></tr>"
        for cid, cnt in st["top_weak_cells"]
    )
    high_soc_txt = ", ".join(f"#{c}({n}次)" for c, n in st["weak_high_soc"]) or "暂无高 SOC(>=70%)样本"
    low_soc_txt = ", ".join(f"#{c}({n}次)" for c, n in st["weak_low_soc"]) or "暂无低 SOC(<=40%)样本"
    bars_svg = _svg_cell_bars(lat["cells_mv"], float(lat["cell_mean_mv"] or 0.0))
    probe_html = _svg_probe_heatmap(lat["probes_c"])
    trend_svg = _svg_diff_trend(summary["trend"])

    return f"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>XPengMate · {lat['cell_count']} 节电芯体检报告</title>
<style>
  body {{ font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif; background:#0b1120; color:#e2e8f0; margin:0; padding:24px; }}
  .wrap {{ max-width: 1080px; margin: 0 auto; }}
  h1 {{ font-size: 22px; margin: 0 0 6px; }}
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
  <h1>小鹏 G6 · {lat['cell_count']} 节动力电芯健康体检 <span class="badge">{html.escape(summary['grade'])}</span></h1>
  <div class="sub">VIN: {html.escape(summary['vin_masked'])} · 覆盖区间: {html.escape(summary['first_ts'])} ~ {html.escape(summary['latest_ts'])} · 快照数: {summary['snapshot_count']}</div>

  <div class="kpis">
    <div class="kpi"><div class="lbl">最新单体压差</div><div class="val">{lat['cell_diff_mv']} mV</div><div class="hint">区间均值 {st['avg_diff_mv']} mV / 峰值 {st['max_diff_mv']} mV</div></div>
    <div class="kpi"><div class="lbl">单体标准差 σ</div><div class="val">{lat['cell_std_mv']} mV</div><div class="hint">区间均值 {st['avg_std_mv']} mV</div></div>
    <div class="kpi"><div class="lbl">最高 / 最低电芯</div><div class="val">{lat['cell_max_mv']} / {lat['cell_min_mv']}</div><div class="hint">#{lat['cell_max_idx']} 最高 · #{lat['cell_min_idx']} 最低 (mV)</div></div>
    <div class="kpi"><div class="lbl">最新总压 / SOC</div><div class="val">{lat['pack_volt']} V</div><div class="hint">SOC {lat['soc_hv']}% · 电流 {lat['pack_current']} A</div></div>
    <div class="kpi"><div class="lbl">探针温度极值</div><div class="val">{lat['temp_min_c']} ~ {lat['temp_max_c']} °C</div><div class="hint">共 {lat['probe_count']} 路探针 (温差 {(lat['temp_max_c'] or 0) - (lat['temp_min_c'] or 0)} °C)</div></div>
  </div>

  <div class="card">
    <h2>最新快照全量 {lat['cell_count']} 节单体电压分布（绿=最高 #{lat['cell_max_idx']} · 橙=最低 #{lat['cell_min_idx']} · 黄虚线=均值）</h2>
    {bars_svg}
  </div>

  <div class="card">
    <h2>全量 {lat['probe_count']} 路电池包温度探针分布</h2>
    {probe_html}
  </div>

  <div class="card">
    <h2>历史单体压差趋势 (mV)</h2>
    {trend_svg}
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
