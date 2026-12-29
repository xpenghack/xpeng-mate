"""Zero-CDN interactive live cockpit HTML (``GET /live``).

Served by ``xpengmate serve`` without breaking the zero-JS static report
contract of ``xpengmate html`` / ``GET /``. All CSS, SVG, Canvas drawing and
JSON polling stay strictly same-origin with zero external requests.
"""

from __future__ import annotations

__all__ = ["render_live_cockpit_html"]


def render_live_cockpit_html() -> str:
    """Return a self-contained zero-CDN interactive cockpit document."""
    return """<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="referrer" content="no-referrer">
<title>XPengMate · 实时交互驾驶舱</title>
<style>
  :root {
    --bg:#090e1a; --panel:#111827; --panel2:#182234; --line:#243044;
    --fg:#e5edf7; --muted:#94a3b8; --accent:#38bdf8; --green:#22c55e;
    --amber:#f59e0b; --red:#ef4444; --mono:ui-monospace,SFMono-Regular,Menlo,monospace;
  }
  * { box-sizing:border-box; }
  body { margin:0; background:var(--bg); color:var(--fg); font:14px/1.55 -apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif; }
  a { color:var(--accent); text-decoration:none; }
  .wrap { max-width:1180px; margin:0 auto; padding:20px 18px 48px; }
  header { display:flex; flex-wrap:wrap; justify-content:space-between; align-items:center; gap:12px; margin-bottom:18px; }
  h1 { font-size:20px; margin:0; }
  .nav { display:flex; gap:8px; flex-wrap:wrap; align-items:center; }
  .pill { background:var(--panel2); border:1px solid var(--line); border-radius:999px; padding:5px 12px; font-size:12px; color:var(--fg); }
  .pill.live { border-color:#22c55e66; color:var(--green); }
  .kpis { display:grid; grid-template-columns:repeat(auto-fit,minmax(168px,1fr)); gap:12px; margin-bottom:16px; }
  .kpi { background:var(--panel); border:1px solid var(--line); border-radius:12px; padding:14px; }
  .kpi .lbl { color:var(--muted); font-size:12px; }
  .kpi .val { font-size:22px; font-weight:700; margin-top:4px; font-family:var(--mono); }
  .kpi .hint { color:var(--muted); font-size:11px; margin-top:4px; }
  .grid2 { display:grid; grid-template-columns:1.2fr 1fr; gap:16px; margin-bottom:16px; }
  @media (max-width:900px) { .grid2 { grid-template-columns:1fr; } }
  .card { background:var(--panel); border:1px solid var(--line); border-radius:14px; padding:16px; margin-bottom:16px; }
  .card h2 { font-size:15px; margin:0 0 10px; color:#cbd5e1; display:flex; justify-content:space-between; align-items:center; gap:8px; }
  canvas { width:100%; height:220px; display:block; background:#0b1220; border-radius:8px; border:1px solid #1e293b; }
  .controls { display:flex; gap:8px; flex-wrap:wrap; margin-bottom:10px; align-items:center; }
  input, select, button { background:#0b1220; color:var(--fg); border:1px solid #334155; border-radius:8px; padding:5px 10px; font-size:12px; }
  button { background:#0284c7; border-color:#0284c7; cursor:pointer; font-weight:600; }
  table { width:100%; border-collapse:collapse; font-size:12px; }
  th, td { text-align:left; padding:7px 8px; border-bottom:1px solid var(--line); white-space:nowrap; }
  th { color:var(--muted); }
  tbody tr { cursor:pointer; }
  tbody tr:hover, tbody tr.active { background:#1e293b; }
  .table-wrap { overflow-x:auto; max-height:280px; }
  .muted { color:var(--muted); font-size:12px; }
  #cellTip { font-family:var(--mono); font-size:12px; color:var(--accent); }
</style>
</head>
<body>
<div class="wrap">
  <header>
    <div>
      <h1>XPengMate · 实时交互驾驶舱</h1>
      <div class="muted" id="metaLine">正在连接本地 API…</div>
    </div>
    <nav class="nav">
      <span class="pill live" id="syncBadge">● 轮询中</span>
      <a class="pill" href="/">静态总览</a>
      <a class="pill" href="/bms">150 电芯体检</a>
      <a class="pill" href="/bms/diff">双快照对比</a>
      <a class="pill" href="/charges/compare">快充曲线对比</a>
      <button id="refreshBtn" type="button">立即刷新</button>
    </nav>
  </header>

  <section class="kpis" id="kpiGrid"></section>

  <div class="grid2">
    <section class="card">
      <h2>150 节单体电压分布 <span id="cellTip">悬停查看单节电压</span></h2>
      <canvas id="cellCanvas" width="700" height="220"></canvas>
    </section>
    <section class="card">
      <h2>选中行程轨迹（离线 Canvas）<span class="muted" id="trackMeta">点击下方行程</span></h2>
      <canvas id="trackCanvas" width="520" height="220"></canvas>
    </section>
  </div>

  <section class="card">
    <h2>行程浏览器 <span class="muted" id="tripCount"></span></h2>
    <div class="controls">
      <label class="muted">最小距离: <input id="minDist" type="number" step="1" min="0" value="0" style="width:72px"></label>
      <label class="muted">显示条数:
        <select id="tripLimit"><option value="25">25</option><option value="50" selected>50</option><option value="100">100</option></select>
      </label>
      <button id="filterBtn" type="button">筛选</button>
    </div>
    <div class="table-wrap">
      <table>
        <thead><tr><th>开始时间 (UTC)</th><th>里程</th><th>均速</th><th>极速</th><th>能耗</th><th>智驾里程</th><th>起终点</th></tr></thead>
        <tbody id="tripRows"></tbody>
      </table>
    </div>
  </section>
</div>
<script>
(function(){
  let latestCells = [];
  let tripsCache = [];
  let selectedTripId = null;

  function el(id){ return document.getElementById(id); }
  function fmt(v, suffix){ return (v === null || v === undefined) ? "—" : (v + (suffix || "")); }

  function renderKpis(statusData, bmsData){
    const v = (statusData.vehicles && statusData.vehicles[0]) || null;
    const st = (v && v.latest_state) || {};
    const bms = (v && v.latest_local_bms) || {};
    const cellLat = (bmsData.cell_health && bmsData.cell_health.latest) || {};
    const lh = bmsData.local_bms_health || {};
    const items = [
      {lbl:"电量 SOC", val:fmt(st.battery_soc, "%"), hint:"续航 " + fmt(st.available_distance, " km")},
      {lbl:"总里程", val:fmt(st.total_mileage, " km"), hint:v ? (v.model_label || v.vin) : "无车辆"},
      {lbl:"真实 BMS SOH", val:fmt(bms.soh_nvm ?? bms.soh_display, "%"), hint:"NVM / 表显健康度"},
      {lbl:"单体压差", val:fmt(cellLat.cell_diff_mv ?? bms.cell_diff_mv, " mV"), hint:"标准差 " + fmt(cellLat.cell_std_mv, " mV")},
      {lbl:"12V 蓄电池", val:fmt(bms.volt_12v, " V"), hint:"DC-DC 补电 " + fmt(lh.dcdc_cycles, " 次")},
      {lbl:"高压绝缘", val:fmt(bms.insulation_kohm, " kΩ"), hint:"国标告警 " + fmt(lh.gb_alarm_count, " 次")}
    ];
    const grid = el("kpiGrid");
    grid.textContent = "";
    items.forEach(k => {
      const card = document.createElement("div");
      card.className = "kpi";
      const lbl = document.createElement("div");
      lbl.className = "lbl";
      lbl.textContent = String(k.lbl);
      const val = document.createElement("div");
      val.className = "val";
      val.textContent = String(k.val);
      const hint = document.createElement("div");
      hint.className = "hint";
      hint.textContent = String(k.hint);
      card.appendChild(lbl);
      card.appendChild(val);
      card.appendChild(hint);
      grid.appendChild(card);
    });
    el("metaLine").textContent = "版本 v" + statusData.version + " · 更新于 " + statusData.generated_at + (v ? (" · 车辆 " + v.vin) : "");
  }

  function drawCells(cells){
    latestCells = cells || [];
    const cv = el("cellCanvas");
    const ctx = cv.getContext("2d");
    ctx.clearRect(0, 0, cv.width, cv.height);
    const validCells = latestCells.filter(v => typeof v === "number" && Number.isFinite(v));
    if (!validCells.length){
      ctx.fillStyle = "#94a3b8";
      ctx.font = "13px sans-serif";
      ctx.fillText("暂无 150 节单体电压快照（运行 import-gb32960 或 demo-db）", 20, 110);
      return;
    }
    const padL = 44, padR = 12, padT = 16, padB = 22;
    const pw = cv.width - padL - padR, ph = cv.height - padT - padB;
    const cMin = Math.min(...validCells), cMax = Math.max(...validCells);
    const lo = Math.max(0, cMin - 15), hi = Math.max(lo + 30, cMax + 10);
    const bw = Math.max(2, pw / latestCells.length - 0.6);
    latestCells.forEach((mv, i) => {
      if (typeof mv !== "number" || !Number.isFinite(mv)) return;
      const x = padL + (i * pw) / latestCells.length;
      const bh = Math.max(2, ((mv - lo) / (hi - lo)) * ph);
      ctx.fillStyle = (mv === cMax) ? "#22c55e" : (mv === cMin ? "#f97316" : "#38bdf8");
      ctx.fillRect(x, padT + ph - bh, bw, bh);
    });
    ctx.fillStyle = "#94a3b8";
    ctx.font = "10px monospace";
    ctx.fillText(hi + "mV", 4, padT + 10);
    ctx.fillText(lo + "mV", 4, padT + ph);
  }

  el("cellCanvas").addEventListener("mousemove", function(ev){
    if (!latestCells.length) return;
    const rect = this.getBoundingClientRect();
    const rx = (ev.clientX - rect.left) / rect.width;
    const idx = Math.max(0, Math.min(latestCells.length - 1, Math.floor(rx * latestCells.length)));
    el("cellTip").textContent = "电芯 #" + (idx + 1) + ": " + latestCells[idx] + " mV";
  });

  function drawTrack(trip){
    const cv = el("trackCanvas");
    const ctx = cv.getContext("2d");
    ctx.clearRect(0, 0, cv.width, cv.height);
    const pts = (trip && trip.track_points) || [];
    if (pts.length < 2){
      el("trackMeta").textContent = trip ? ("行程 #" + trip.trip_id + " 无轨迹点") : "点击下方行程";
      ctx.fillStyle = "#94a3b8";
      ctx.font = "13px sans-serif";
      ctx.fillText("该行程暂无离线轨迹坐标点", 20, 110);
      return;
    }
    el("trackMeta").textContent = "行程 #" + trip.trip_id + " · " + pts.length + " 点";
    const xs = pts.map(p => p[0]), ys = pts.map(p => p[1]);
    const minX = Math.min(...xs), maxX = Math.max(...xs), minY = Math.min(...ys), maxY = Math.max(...ys);
    const span = Math.max(1e-6, Math.max(maxX - minX, maxY - minY));
    const pad = 22, w = cv.width - pad * 2, h = cv.height - pad * 2;
    const mapPt = p => [pad + ((p[0] - minX) / span) * w, cv.height - pad - ((p[1] - minY) / span) * h];
    ctx.strokeStyle = "#38bdf8";
    ctx.lineWidth = 2.5;
    ctx.beginPath();
    pts.forEach((p, idx) => {
      const [x, y] = mapPt(p);
      if (idx === 0) ctx.moveTo(x, y); else ctx.lineTo(x, y);
    });
    ctx.stroke();
    const [sx, sy] = mapPt(pts[0]), [ex, ey] = mapPt(pts[pts.length - 1]);
    ctx.fillStyle = "#22c55e"; ctx.beginPath(); ctx.arc(sx, sy, 5, 0, Math.PI * 2); ctx.fill();
    ctx.fillStyle = "#f59e0b"; ctx.beginPath(); ctx.arc(ex, ey, 5, 0, Math.PI * 2); ctx.fill();
  }

  function renderTrips(){
    const minD = parseFloat(el("minDist").value) || 0;
    const filtered = tripsCache.filter(t => (t.distance || 0) >= minD);
    el("tripCount").textContent = filtered.length + " / " + tripsCache.length + " 趟";
    const tbody = el("tripRows");
    tbody.textContent = "";
    filtered.forEach(t => {
      const tr = document.createElement("tr");
      if (t.trip_id === selectedTripId) tr.className = "active";
      const ts = t.start_ts_ms ? new Date(t.start_ts_ms).toISOString().slice(0, 16).replace("T", " ") : "—";
      const route = ((t.start_location || "") + " → " + (t.end_location || "")).trim();
      [ts, fmt(t.distance), fmt(t.avg_speed), fmt(t.max_speed), fmt(t.energy_per_distance), fmt(t.assisted_distance), route || "—"].forEach(txt => {
        const td = document.createElement("td"); td.textContent = txt; tr.appendChild(td);
      });
      tr.addEventListener("click", () => { selectedTripId = t.trip_id; renderTrips(); drawTrack(t); });
      tbody.appendChild(tr);
    });
    if (filtered.length && selectedTripId === null){
      selectedTripId = filtered[0].trip_id;
      drawTrack(filtered[0]);
    }
  }

  async function refreshAll(){
    try {
      const lim = el("tripLimit").value || "50";
      const [sRes, bRes, tRes] = await Promise.all([
        fetch("/api/status"), fetch("/api/bms"), fetch("/api/trips?limit=" + encodeURIComponent(lim))
      ]);
      const [sData, bData, tData] = await Promise.all([sRes.json(), bRes.json(), tRes.json()]);
      renderKpis(sData, bData);
      drawCells((bData.cell_health && bData.cell_health.latest && bData.cell_health.latest.cells_mv) || []);
      tripsCache = tData.trips || [];
      renderTrips();
      el("syncBadge").textContent = "● 在线";
    } catch (err) {
      el("syncBadge").textContent = "● 离线";
    }
  }

  el("refreshBtn").addEventListener("click", refreshAll);
  el("filterBtn").addEventListener("click", refreshAll);
  refreshAll();
  setInterval(refreshAll, 30000);
})();
</script>
</body>
</html>
"""
