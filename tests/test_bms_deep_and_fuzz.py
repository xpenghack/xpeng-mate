"""Deep BMS analytics, binary GB/T 32960 fuzzing, and local-ingest hardening tests."""

from __future__ import annotations

import base64
import concurrent.futures
import json
import random
import sqlite3
import struct
import time
from pathlib import Path

from xpengmate import analytics_ext, gb32960, local_ingest, server, webreport
from xpengmate.models import Vehicle, VehicleState
from xpengmate.storage import Database


def _make_gb_frame(
    *,
    vin: str = "SYNTH_TEST_VIN01",
    ts_tuple: tuple[int, int, int, int, int, int] = (26, 12, 28, 10, 0, 0),
    soc: int = 70,
    pack_v: float = 590.0,
    pack_i: float = 0.0,
    cells: list[int] | None = None,
    probes: list[int] | None = None,
    enc_flag: int = 0x01,
    hi_idx: int = 1,
    lo_idx: int = 2,
    hi_t: int = 60,
    lo_t: int = 55,
) -> bytes:
    body = bytearray(ts_tuple)
    # 0x01 vehicle
    body.append(0x01)
    body += bytes([1, 1 if pack_i < -1.0 else 3, 1])
    body += struct.pack(">H", 0)
    body += struct.pack(">I", 240000)
    body += struct.pack(">H", int(round(pack_v * 10)))
    body += struct.pack(">H", int(round(pack_i * 10 + 10000)))
    body += bytes([soc, 1, 0x0F])
    body += struct.pack(">H", 15000)
    body += bytes([0, 0])

    if cells is None:
        cells = [3930 + (i % 5) for i in range(150)]
    body.append(0x06)
    body += bytes([1, hi_idx]) + struct.pack(">H", max(cells))
    body += bytes([1, lo_idx]) + struct.pack(">H", min(cells))
    body += bytes([1, 3, hi_t, 1, 7, lo_t])

    # 0x08 cells
    body.append(0x08)
    body.append(1)
    body += bytes([1]) + struct.pack(">H", int(round(pack_v * 10)))
    body += struct.pack(">H", int(round(pack_i * 10 + 10000)))
    body += struct.pack(">H", len(cells)) + struct.pack(">H", 1) + bytes([min(255, len(cells))])
    for mv in cells[:255]:
        body += struct.pack(">H", mv)

    # 0x09 probes
    if probes is None:
        probes = [15 + (i % 4) for i in range(36)]
    body.append(0x09)
    body.append(1)
    body += bytes([1]) + struct.pack(">H", len(probes))
    body += bytes(max(0, min(253, t + 40)) for t in probes)

    hdr = bytearray(b"##")
    hdr += bytes([0x02, 0xFE])
    hdr += vin.encode("ascii")[:17].ljust(17, b"0")
    hdr.append(enc_flag)
    hdr += struct.pack(">H", len(body))
    return bytes(hdr + body + b"\x00")


def test_gb32960_fuzz_malformed_and_oversized_inputs() -> None:
    rng = random.Random(20261229)

    # Oversized line / binary frame rejected cleanly
    huge_line = "A" * (gb32960.MAX_GB32960_LINE_CHARS + 10)
    assert gb32960.parse_gb32960_b64_line(huge_line) is None
    assert gb32960.parse_gb32960_raw(b"##" + b"\x00" * (gb32960.MAX_GB32960_FRAME_BYTES + 10)) is None

    # Non-plaintext encryption flag rejected
    enc_frame = _make_gb_frame(enc_flag=0x02)
    assert gb32960.parse_gb32960_raw(enc_frame) is None

    # Invalid calendar date rejected (Feb 30)
    bad_date = _make_gb_frame(ts_tuple=(26, 2, 30, 12, 0, 0))
    assert gb32960.parse_gb32960_raw(bad_date) is None

    # Invalid sentinel indices (0xFE / 0xFF) and inverted temps filtered
    weird = _make_gb_frame(hi_idx=0xFF, lo_idx=0xFE, hi_t=45, lo_t=60)
    parsed = gb32960.parse_gb32960_raw(weird)
    assert parsed is not None
    assert "cell_max_idx" not in parsed
    assert "cell_min_idx" not in parsed
    assert "temp_max_c" not in parsed
    assert "temp_min_c" not in parsed

    # Truncation fuzzing on a valid frame must never raise
    valid = _make_gb_frame()
    for cut in range(len(valid)):
        gb32960.parse_gb32960_raw(valid[:cut])

    # Random corrupted byte payloads must never raise
    for _ in range(300):
        size = rng.randint(0, 400)
        blob = bytearray(rng.getrandbits(8) for _ in range(size))
        if size >= 24 and rng.random() < 0.7:
            blob[0:2] = b"##"
            blob[2] = rng.choice([0x02, 0x03, 0x04])
            blob[21] = 0x01
        gb32960.parse_gb32960_raw(bytes(blob))
        gb32960.parse_gb32960_b64_line(base64.b64encode(bytes(blob)).decode("ascii"))


def test_deep_bms_drift_resistance_thermal_and_soc_curve(tmp_path: Path) -> None:
    db_path = tmp_path / "deep.db"
    db = Database(db_path)
    try:
        db.upsert_vehicle(Vehicle(vin="SYNTH_DEEP_VIN01", vehicle_type_code="F30"))
        # Build 4 snapshots:
        # - Cell #42 consistently -25 mV below pack mean (outlier)
        # - Step from 0 A (590.0 V) to +50 A discharge (586.0 V) => R = 4.0 / 50 * 1000 = 80 mOhm
        # - Step from 0 A (600.0 V) to -40 A charge (603.6 V) => R = 3.6 / 40 * 1000 = 90 mOhm
        scenarios = [
            (1_766_800_000.0, "2026-12-28 08:00:00", 70, 590.0, 0.0),
            (1_766_800_600.0, "2026-12-28 08:10:00", 69, 586.0, 50.0),
            (1_766_804_500.0, "2026-12-28 09:15:00", 80, 600.0, 0.0),
            (1_766_805_100.0, "2026-12-28 09:25:00", 81, 603.6, -40.0),
        ]
        for ts, gb_ts, soc, pv, pi in scenarios:
            cells = [3950 for _ in range(150)]
            cells[41] = 3920  # cell #42 persistent weak cell (-30 mV)
            cells[9] = 3960   # cell #10 slightly high (+10 mV)
            probes = [16 for _ in range(36)]
            probes[11] = 22   # T12 hottest
            probes[2] = 13    # T3 coldest
            snap = {
                "gb_ts": gb_ts,
                "soc_hv": soc,
                "pack_volt": pv,
                "pack_current": pi,
                "charging": 1 if pi < -1.0 else 0,
                "cell_count": 150,
                "cell_max_mv": max(cells),
                "cell_max_idx": 10,
                "cell_min_mv": min(cells),
                "cell_min_idx": 42,
                "cell_diff_mv": max(cells) - min(cells),
                "cell_mean_mv": round(sum(cells) / len(cells), 2),
                "cell_std_mv": 3.2,
                "probe_count": 36,
                "temp_max_c": 22,
                "temp_max_idx": 12,
                "temp_min_c": 13,
                "temp_min_idx": 3,
                "cells_mv": cells,
                "probes_c": probes,
            }
            db.add_gb32960_cell_snapshot("SYNTH_DEEP_VIN01", snap, observed_at=ts)

        summary = gb32960.build_cell_health_summary(db, vin="SYNTH_DEEP_VIN01")
        assert summary["has_data"] is True
        assert summary["model_label"] == "G6"

        # Cell drift identifies #42 as lowest & anomalous Z-score
        drift = summary["cell_drift"]
        assert drift["snapshots_used"] == 4
        assert drift["lowest_cells"][0]["cell_idx"] == 42
        assert drift["lowest_cells"][0]["mean_offset_mv"] < -25.0
        assert any(c["cell_idx"] == 42 for c in drift["anomalous_cells"])

        # Internal resistance estimates median of [80, 90] = 85 mOhm
        ir = summary["internal_resistance"]
        assert ir["pair_count"] == 2
        assert ir["median_mohm"] == 85.0

        # Thermal analysis tracks T12 hottest & T3 coldest with 9°C spread
        therm = summary["thermal_analysis"]
        assert therm["avg_spread_c"] == 9.0
        assert therm["top_hot_probes"][0][0] == 12
        assert therm["top_cold_probes"][0][0] == 3

        # SOC-voltage curve keeps only |I| <= 5 A rest samples (70% and 80% bands)
        curve = summary["soc_voltage_curve"]
        bands = {b["soc_band_start"]: b for b in curve}
        assert set(bands) == {70, 80}
        assert bands[70]["median_pack_volt"] == 590.0
        assert bands[80]["median_pack_volt"] == 600.0

        # Corrupted cells_json row does not crash summary or HTML
        with db.transaction() as c:
            c.execute(
                "UPDATE gb32960_cell_snapshots SET cells_json='{bad', probes_json='{bad' "
                "WHERE observed_at = ?",
                (1_766_800_000.0,),
            )
        summary_corrupt = gb32960.build_cell_health_summary(db, vin="SYNTH_DEEP_VIN01")
        assert summary_corrupt["has_data"] is True
        html_doc = gb32960.render_bms_cell_report_html(db, vin="SYNTH_DEEP_VIN01")
        assert "85.0 mΩ" in html_doc
        assert "电芯长期偏移排行" in html_doc
        assert "SOC–总压基线" in html_doc
        assert 'href="/"' in html_doc
    finally:
        db.close()


def test_local_bms_health_12v_dcdc_cycles_and_api_bms(tmp_path: Path) -> None:
    db_path = tmp_path / "bms_health.db"
    base_ts = 1_766_800_000.0

    samples = [
        # Parked resting 12V -> low 12V alert -> DC-DC top-up cycle 1 -> resting -> cycle 2
        {"observed_at": base_ts + 0, "volt_12v": 12.4, "dcdc_on": False, "soh_nvm": 98.9, "cell_diff_mv": 18, "insulation_kohm": 18000, "t4g_rsrp": -92, "t4g_temp_c": 24, "cdcu_awake": False, "alarm_level": 0},
        {"observed_at": base_ts + 120, "volt_12v": 12.05, "dcdc_on": False, "soh_nvm": 98.9, "cell_diff_mv": 20, "insulation_kohm": 17500, "t4g_rsrp": -94, "t4g_temp_c": 25, "cdcu_awake": False, "alarm_level": 0},
        {"observed_at": base_ts + 240, "volt_12v": 14.1, "dcdc_on": True, "soh_nvm": 98.9, "cell_diff_mv": 22, "insulation_kohm": 17000, "t4g_rsrp": -90, "t4g_temp_c": 29, "cdcu_awake": True, "alarm_level": 0},
        {"observed_at": base_ts + 360, "volt_12v": 12.6, "dcdc_on": False, "soh_nvm": 98.9, "cell_diff_mv": 19, "insulation_kohm": 17200, "t4g_rsrp": -91, "t4g_temp_c": 26, "cdcu_awake": False, "alarm_level": 1},
        {"observed_at": base_ts + 480, "volt_12v": 14.2, "dcdc_on": True, "soh_nvm": 98.9, "cell_diff_mv": 24, "insulation_kohm": 16900, "t4g_rsrp": -88, "t4g_temp_c": 31, "cdcu_awake": True, "alarm_level": 0},
    ]
    for s in samples:
        payload = {"vin": "SYNTH_BMS_12V001", "source": "xp-t4g-node", "force": True, **s}
        res = local_ingest.ingest_local_payload(db_path, payload)
        assert res["bms_inserted"] is True

    db = Database(db_path, read_only=True)
    try:
        health = analytics_ext.compute_local_bms_health(db, "SYNTH_BMS_12V001")
        assert health.has_data is True
        assert health.sample_count == 5
        assert health.min_volt_12v == 12.05
        assert health.low_12v_event_count == 1
        assert health.dcdc_cycles == 2
        assert health.dcdc_active_samples == 2
        assert health.cdcu_awake_ratio == 0.4
        assert health.gb_alarm_count == 1
        assert health.min_insulation_kohm == 16900

        # Webreport integrates real BMS card without external URLs
        page = webreport.render_html(db, vin="SYNTH_BMS_12V001", days=0)
        assert "车端真实 BMS 与 T4G 健康" in page
        assert "98.9%" in page
        assert "DC-DC 补电 2 次" in page
        assert "http://" not in page and "https://" not in page
    finally:
        db.close()

    # /api/bms respects redact=True
    code, ctype, raw_body = server.dispatch_request(db_path, "/api/bms", redact=True)
    assert code == 200
    assert "application/json" in ctype
    body = json.loads(raw_body)
    assert body["ok"] is True
    assert body["vin"] == "SYNT***V001"
    assert body["local_bms_health"]["vin"] == "SYNT***V001"
    assert body["local_bms_health"]["dcdc_cycles"] == 2
    assert "SYNTH_BMS_12V001" not in raw_body.decode("utf-8")


def test_local_ingest_hardening_and_concurrent_writes(tmp_path: Path) -> None:
    db_path = tmp_path / "harden.db"

    # Reject control characters in VIN
    for bad_vin in ("VIN\nINJECT", "VIN\r\t001", "ABC"):
        try:
            local_ingest.ingest_local_payload(db_path, {"vin": bad_vin, "soc_hv": 50})
            raise AssertionError(f"Expected ValueError for {bad_vin!r}")
        except ValueError:
            pass

    # Implausible timestamps fall back to current time; derived cell_diff_mv works;
    # inverted min/max are nulled out
    now = time.time()
    res = local_ingest.ingest_local_payload(
        db_path,
        {
            "vin": "SYNTH_HARDEN_001",
            "observed_at": 1e18,
            "cell_max_mv": 3950,
            "cell_min_mv": 3925,
            "temp_max_c": 10,
            "temp_min_c": 25,  # inverted -> both nulled
            "force": True,
        },
    )
    assert abs(res["observed_at"] - now) < 60.0
    db = Database(db_path, read_only=True)
    try:
        row = db.latest_local_bms("SYNTH_HARDEN_001")
        assert row is not None
        assert row["cell_diff_mv"] == 25
        assert row["temp_max_c"] is None
        assert row["temp_min_c"] is None
    finally:
        db.close()

    # Concurrent threads ingesting distinct timestamps do not crash SQLite
    def _worker(i: int) -> bool:
        out = local_ingest.ingest_local_payload(
            db_path,
            {
                "vin": "SYNTH_HARDEN_001",
                "observed_at": 1_766_900_000.0 + i * 10,
                "soc_hv": 50 + (i % 10),
                "cell_diff_mv": 15 + i,
                "force": True,
            },
        )
        return bool(out["ok"])

    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(_worker, range(12)))
    assert all(results)


def test_legacy_db_without_bms_tables_degrades_gracefully(tmp_path: Path) -> None:
    """Older SQLite DBs lacking local_bms_samples must not crash analytics or HA bridge."""
    import importlib.util
    import sys

    db_path = tmp_path / "legacy.db"
    conn = sqlite3.connect(str(db_path))
    try:
        conn.executescript(
            """
            CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT);
            INSERT INTO meta VALUES ('schema_version', '2');
            CREATE TABLE vehicles (
                vin TEXT PRIMARY KEY, vehicle_type_code TEXT, vehicle_type_name TEXT,
                plate_no TEXT, total_mileage REAL, relation_type INTEGER,
                is_owner INTEGER, first_seen_at REAL NOT NULL, last_seen_at REAL NOT NULL,
                raw_json TEXT
            );
            CREATE TABLE vehicle_states (
                id INTEGER PRIMARY KEY AUTOINCREMENT, vin TEXT NOT NULL,
                observed_at REAL NOT NULL, server_ts_ms INTEGER, server_ts_unit TEXT,
                total_mileage REAL, available_distance REAL, range_type INTEGER,
                battery_soc REAL, charging INTEGER, driver_door_lock_st INTEGER,
                hvac_on INTEGER, tire_fl REAL, tire_fr REAL, tire_rl REAL, tire_rr REAL,
                tire_updated_at REAL, latitude REAL, longitude REAL, raw_json TEXT
            );
            INSERT INTO vehicles VALUES ('LEGACY_VIN_0001','F30','G6',NULL,1000,1,1,1700000000,1700000000,NULL);
            INSERT INTO vehicle_states (vin, observed_at, total_mileage, available_distance, battery_soc, charging)
                VALUES ('LEGACY_VIN_0001', 1700000000, 1000, 350, 70, 0);
            """
        )
        conn.commit()
    finally:
        conn.close()

    db = Database(db_path, read_only=True)
    try:
        health = analytics_ext.compute_local_bms_health(db, "LEGACY_VIN_0001")
        assert health.has_data is False
        assert gb32960.build_cell_health_summary(db, vin="LEGACY_VIN_0001")["has_data"] is False
    finally:
        db.close()

    t_path = Path("custom_components/xpeng_mate/transport.py")
    spec = importlib.util.spec_from_file_location("_test_xp_transport_legacy", t_path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules["_test_xp_transport_legacy"] = mod
    spec.loader.exec_module(mod)
    bridge = mod.SqliteBridgeTransport(db_path, vin="LEGACY_VIN_0001")
    snap = bridge._read_latest_status()
    assert snap["batteryLevel"] == 70
    assert snap.get("pack_voltage") is None


def test_t4g_bms_cells_grafana_dashboard_is_valid() -> None:
    dash_path = Path("grafana/dashboards/t4g-bms-cells.json")
    assert dash_path.is_file()
    data = json.loads(dash_path.read_text(encoding="utf-8"))
    assert data["uid"] == "xpeng-cells"
    assert len(data["panels"]) >= 10
    for panel in data["panels"]:
        assert panel["datasource"]["uid"] == "xpeng-postgres"
        assert panel["targets"]
        assert "rawSql" in panel["targets"][0]
