"""Multi-session DC fast-charge curve comparison (``GET /charges/compare``).

Joins ``charging_sessions`` with ``charging_samples`` via :class:`Database`
public methods to overlay multiple SOC-vs-power charging curves in a zero-CDN
dark-mode HTML + inline SVG view and a companion JSON endpoint.
"""

from __future__ import annotations

import html
import json
import math
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from .storage import Database

__all__ = [
    "build_charge_comparison",
    "render_charge_compare_html",
]

_PALETTE: tuple[str, ...] = (
    "#38bdf8",
    "#22c55e",
    "#f59e0b",
    "#a78bfa",
    "#fb7185",
    "#2dd4bf",
    "#f97316",
    "#e879f9",
)


def _mask_vin(vin: Optional[str]) -> str:
    if not vin:
        return "UNKNOWN"
    if len(vin) <= 8:
        return "***"
    return f"{vin[:4]}***{vin[-4:]}"


def _iso_utc(ts: Optional[float]) -> str:
    if ts is None:
        return ""
    try:
        return datetime.fromtimestamp(float(ts), tz=timezone.utc).strftime(
            "%Y-%m-%d %H:%M UTC"
        )
    except (OSError, OverflowError, ValueError):
        return ""


def _finite(val: Any) -> Optional[float]:
    if val is None:
        return None
    try:
        num = float(val)
    except (TypeError, ValueError):
        return None
    return num if math.isfinite(num) else None


def build_charge_comparison(
    db: Database,
    *,
    vin: Optional[str] = None,
    limit: int = 8,
    redact: bool = False,
) -> Dict[str, Any]:
    """Compare up to ``limit`` recent charging sessions and their SOC–power curves."""
    lim = max(1, min(20, int(limit)))
    vehicles = db.vehicles()
    target_vin = vin or (str(vehicles[0]["vin"]) if vehicles else None)

    out: Dict[str, Any] = {
        "vin": (_mask_vin(target_vin) if redact else target_vin) if target_vin else None,
        "vin_masked": _mask_vin(target_vin),
        "session_count": 0,
        "overall_peak_power": None,
        "best_10_80_avg_power": None,
        "sessions": [],
    }
    if not target_vin:
        return out

    rows = db.charging_sessions(target_vin, limit=lim)
    sessions_out: List[Dict[str, Any]] = []
    overall_peak: Optional[float] = None
    best_10_80: Optional[float] = None

    for idx, row in enumerate(rows):
        sid = int(row["id"])
        started_at = _finite(row["started_at"])
        ended_at = _finite(row["ended_at"])
        start_soc = _finite(row["start_soc"])
        end_soc = _finite(row["end_soc"])
        peak_power = _finite(row["peak_power"])
        energy_added = _finite(row["energy_added"])
        if energy_added is None and row["raw_json"]:
            try:
                raw_obj = json.loads(row["raw_json"])
                if isinstance(raw_obj, dict):
                    energy_added = _finite(raw_obj.get("energy_added_kwh"))
            except (TypeError, ValueError):
                pass

        points: List[Dict[str, float]] = []
        if started_at is not None:
            hi = (ended_at if ended_at is not None else started_at + 86400.0) + 120.0
            sample_rows = db.aggregate(
                "SELECT soc, power, voltage, current, observed_at "
                "FROM charging_samples "
                "WHERE vin=? AND observed_at >= ? AND observed_at <= ? "
                "ORDER BY observed_at ASC",
                (target_vin, started_at - 120.0, hi),
            ).fetchall()
            for sr in sample_rows:
                soc_v = _finite(sr["soc"])
                pwr_v = _finite(sr["power"])
                if soc_v is None or pwr_v is None or pwr_v < 0:
                    continue
                pt: Dict[str, float] = {
                    "soc": round(soc_v, 1),
                    "power": round(pwr_v, 1),
                }
                v_val = _finite(sr["voltage"])
                c_val = _finite(sr["current"])
                if v_val is not None:
                    pt["voltage"] = round(v_val, 1)
                if c_val is not None:
                    pt["current"] = round(c_val, 1)
                points.append(pt)

        if points:
            sample_peak = max(p["power"] for p in points)
            peak_power = max(peak_power or 0.0, sample_peak)

        mid_powers = [p["power"] for p in points if 10.0 <= p["soc"] <= 80.0 and p["power"] > 0]
        avg_10_80 = round(sum(mid_powers) / len(mid_powers), 1) if mid_powers else None

        duration_min = (
            round((ended_at - started_at) / 60.0, 1)
            if (started_at is not None and ended_at is not None and ended_at >= started_at)
            else None
        )
        soc_delta = (
            round(end_soc - start_soc, 1)
            if (start_soc is not None and end_soc is not None)
            else None
        )

        if peak_power is not None:
            overall_peak = peak_power if overall_peak is None else max(overall_peak, peak_power)
        if avg_10_80 is not None:
            best_10_80 = avg_10_80 if best_10_80 is None else max(best_10_80, avg_10_80)

        sessions_out.append(
            {
                "session_id": sid,
                "color": _PALETTE[idx % len(_PALETTE)],
                "started_at": started_at,
                "ended_at": ended_at,
                "started_iso": _iso_utc(started_at),
                "duration_min": duration_min,
                "start_soc": start_soc,
                "end_soc": end_soc,
                "soc_delta": soc_delta,
                "peak_power": round(peak_power, 1) if peak_power is not None else None,
                "avg_power_10_80": avg_10_80,
                "energy_added": round(energy_added, 2) if energy_added is not None else None,
                "sample_count": len(points),
                "points": points,
            }
        )

    out["session_count"] = len(sessions_out)
    out["overall_peak_power"] = round(overall_peak, 1) if overall_peak is not None else None
    out["best_10_80_avg_power"] = round(best_10_80, 1) if best_10_80 is not None else None
    out["sessions"] = sessions_out
    return out


def _render_curve_svg(sessions: List[Dict[str, Any]]) -> str:
    width, height = 860, 320
    pad_l, pad_r, pad_t, pad_b = 54, 24, 20, 40
    pw = width - pad_l - pad_r
    ph = height - pad_t - pad_b

    curves = [s for s in sessions if len(s["points"]) >= 2]
    if not curves:
        return (
            '<div class="empty">暂无包含采样点曲线的充电会话（可运行 '
            "<code>xpengmate demo-db</code> 生成多段 800V 快充示例数据）。</div>"
        )

    max_kw = max(
        max(p["power"] for p in s["points"]) for s in curves
    )
    y_max = max(50.0, math.ceil(max_kw / 25.0) * 25.0)

    def map_x(soc: float) -> float:
        clamped = max(0.0, min(100.0, soc))
        return pad_l + (clamped / 100.0) * pw

    def map_y(kw: float) -> float:
        clamped = max(0.0, min(y_max, kw))
        return pad_t + ph - (clamped / y_max) * ph

    elems: List[str] = [
        f'<svg viewBox="0 0 {width} {height}" role="img" '
        'aria-label="Multi-session charging SOC vs power comparison">',
        f'<rect x="0" y="0" width="{width}" height="{height}" rx="10" fill="#0b1220"/>',
    ]

    # Gridlines: SOC 0..100 every 20%, Power 5 steps
    for soc_tick in (0, 20, 40, 60, 80, 100):
        x = map_x(soc_tick)
        elems.append(
            f'<line x1="{x:.1f}" y1="{pad_t}" x2="{x:.1f}" y2="{pad_t + ph}" '
            'stroke="#1e293b" stroke-width="1"/>'
        )
        elems.append(
            f'<text x="{x:.1f}" y="{height - 14}" fill="#94a3b8" font-size="11" '
            f'text-anchor="middle">{soc_tick}%</text>'
        )

    for step in range(5):
        kw_val = (y_max * step) / 4.0
        y = map_y(kw_val)
        elems.append(
            f'<line x1="{pad_l}" y1="{y:.1f}" x2="{pad_l + pw}" y2="{y:.1f}" '
            'stroke="#1e293b" stroke-width="1"/>'
        )
        elems.append(
            f'<text x="{pad_l - 8}" y="{y + 4:.1f}" fill="#94a3b8" font-size="11" '
            f'text-anchor="end">{kw_val:.0f}</text>'
        )

    # Shaded 10% -> 80% fast-charge sweet spot band
    x10, x80 = map_x(10.0), map_x(80.0)
    elems.append(
        f'<rect x="{x10:.1f}" y="{pad_t}" width="{x80 - x10:.1f}" height="{ph}" '
        'fill="#38bdf8" fill-opacity="0.06"/>'
    )

    for s in curves:
        pts_sorted = sorted(s["points"], key=lambda p: p["soc"])
        coords = " ".join(
            f"{map_x(p['soc']):.1f},{map_y(p['power']):.1f}" for p in pts_sorted
        )
        color = s["color"]
        elems.append(
            f'<polyline fill="none" stroke="{color}" stroke-width="2.5" '
            f'stroke-linejoin="round" stroke-linecap="round" points="{coords}"/>'
        )
        for p in pts_sorted:
            elems.append(
                f'<circle cx="{map_x(p["soc"]):.1f}" cy="{map_y(p["power"]):.1f}" '
                f'r="3" fill="{color}"/>'
            )

    elems.append(
        f'<text x="{pad_l + pw / 2:.1f}" y="{height - 2}" fill="#64748b" '
        'font-size="10" text-anchor="middle">SOC (%)</text>'
    )
    elems.append(
        '<text x="14" y="14" fill="#64748b" font-size="10">kW</text>'
    )
    elems.append("</svg>")
    return "\n".join(elems)


def _fmt(val: Any, suffix: str = "") -> str:
    if val is None or val == "":
        return "—"
    return f"{val}{suffix}"


def render_charge_compare_html(
    db: Database,
    *,
    vin: Optional[str] = None,
    limit: int = 8,
) -> str:
    """Render a zero-CDN offline HTML comparison of fast-charge SOC–power curves."""
    data = build_charge_comparison(db, vin=vin, limit=limit, redact=True)
    sessions = data["sessions"]
    svg = _render_curve_svg(sessions)

    legend_html = "".join(
        f'<span class="leg"><i style="background:{s["color"]}"></i>'
        f'#{s["session_id"]} ({html.escape(s["started_iso"][:10] or "?")})</span>'
        for s in sessions
        if s["sample_count"] >= 2
    )

    rows_html = ""
    for s in sessions:
        soc_range = f"{_fmt(s['start_soc'], '%')} → {_fmt(s['end_soc'], '%')}"
        rows_html += (
            "<tr>"
            f'<td><span class="dot" style="background:{s["color"]}"></span>#{s["session_id"]}</td>'
            f"<td>{html.escape(s['started_iso'] or '—')}</td>"
            f"<td>{html.escape(soc_range)}</td>"
            f"<td>{_fmt(s['duration_min'], ' min')}</td>"
            f"<td>{_fmt(s['peak_power'], ' kW')}</td>"
            f"<td>{_fmt(s['avg_power_10_80'], ' kW')}</td>"
            f"<td>{_fmt(s['energy_added'], ' kWh')}</td>"
            f"<td>{s['sample_count']}</td>"
            "</tr>"
        )
    if not rows_html:
        rows_html = '<tr><td colspan="8" class="muted">暂无充电记录</td></tr>'

    return f"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="referrer" content="no-referrer">
<title>XPengMate · 多段快充曲线对比</title>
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
  h1 {{ font-size:20px; margin:0; }}
  .sub {{ color:var(--muted); font-size:12px; margin-top:4px; }}
  .nav {{ display:flex; gap:8px; flex-wrap:wrap; }}
  .pill {{ background:var(--panel2); border:1px solid var(--line); border-radius:999px; padding:5px 12px; font-size:12px; color:var(--fg); }}
  .kpis {{ display:grid; grid-template-columns:repeat(auto-fit,minmax(180px,1fr)); gap:12px; margin-bottom:16px; }}
  .kpi {{ background:var(--panel); border:1px solid var(--line); border-radius:12px; padding:14px; }}
  .kpi .lbl {{ color:var(--muted); font-size:12px; }}
  .kpi .val {{ font-size:22px; font-weight:700; margin-top:4px; font-family:var(--mono); }}
  .card {{ background:var(--panel); border:1px solid var(--line); border-radius:14px; padding:16px; margin-bottom:16px; }}
  .card h2 {{ font-size:15px; margin:0 0 10px; color:#cbd5e1; }}
  .legend {{ display:flex; flex-wrap:wrap; gap:12px; margin:10px 0 6px; font-size:12px; color:var(--muted); }}
  .leg {{ display:inline-flex; align-items:center; gap:6px; }}
  .leg i, .dot {{ display:inline-block; width:10px; height:10px; border-radius:50%; margin-right:6px; vertical-align:middle; }}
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
      <h1>XPengMate · 多段快充曲线对比</h1>
      <div class="sub">VIN: {html.escape(data['vin_masked'])} · 阴影区为 10%–80% 快充核心区间 · 零 CDN 离线 SVG</div>
    </div>
    <nav class="nav">
      <a class="pill" href="/">← 静态总览</a>
      <a class="pill" href="/live">实时驾驶舱</a>
      <a class="pill" href="/bms">150 电芯体检</a>
      <a class="pill" href="/bms/diff">双快照对比</a>
    </nav>
  </header>

  <section class="kpis">
    <div class="kpi"><div class="lbl">对比充电次数</div><div class="val">{data['session_count']}</div></div>
    <div class="kpi"><div class="lbl">历史最高峰值功率</div><div class="val">{_fmt(data['overall_peak_power'], ' kW')}</div></div>
    <div class="kpi"><div class="lbl">最佳 10–80% 均功</div><div class="val">{_fmt(data['best_10_80_avg_power'], ' kW')}</div></div>
  </section>

  <section class="card">
    <h2>SOC vs 充电功率叠加曲线</h2>
    {svg}
    <div class="legend">{legend_html}</div>
  </section>

  <section class="card">
    <h2>充电会话明细</h2>
    <div class="table-wrap">
      <table>
        <thead>
          <tr>
            <th>会话</th><th>开始时间</th><th>SOC 区间</th><th>时长</th>
            <th>峰值功率</th><th>10–80% 均功</th><th>充入电量</th><th>采样点</th>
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
