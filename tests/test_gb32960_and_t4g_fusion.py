"""Tests for GB/T 32960 150-cell import/report and T4G-to-XPengMate HA fusion."""

from __future__ import annotations

import base64
import json
import struct
import time
from pathlib import Path

from xpengmate.gb32960 import (
    build_cell_health_summary,
    import_gb32960_path,
    parse_gb32960_b64_line,
    render_bms_cell_report_html,
)
from xpengmate.local_ingest import ingest_local_payload
from xpengmate.models import Vehicle, VehicleState
from xpengmate.server import dispatch_request
from xpengmate.storage import Database


def _build_gb_b64(
    *,
    vin: str = "MOCK_VIN_0001",
    day: int = 28,
    hour: int = 1,
    minute: int = 6,
    second: int = 16,
    soc: int = 74,
    chg_state: int = 3,
    pack_v: float = 602.4,
    pack_i: float = 0.4,
    cell_count: int = 150,
    weak_idx: int = 107,
    probe_count: int = 36,
) -> str:
    body = bytearray()
    body += bytes([26, 12, day, hour, minute, second])
    # 0x01 vehicle (20B)
    body.append(0x01)
    body += bytes([1, chg_state, 1])
    body += struct.pack(">H", 0)  # speed 0.0
    body += struct.pack(">I", 240142)  # 24014.2 km
    body += struct.pack(">H", int(round(pack_v * 10)))
    body += struct.pack(">H", int(round(pack_i * 10 + 10000)))
    body += bytes([soc, 1, 0x0F])
    body += struct.pack(">H", 10000)
    body += bytes([0, 0])
    # 0x06 extremes (14B)
    cells = [4012 + (i % 10) for i in range(cell_count)]
    cells[weak_idx - 1] = 3992
    cells[10] = 4028
    body.append(0x06)
    body += bytes([1, 11]) + struct.pack(">H", max(cells))
    body += bytes([1, weak_idx]) + struct.pack(">H", min(cells))
    body += bytes([1, 5, 48, 1, 2, 46])
    # 0x08 full cells
    body.append(0x08)
    body.append(1)  # 1 subsystem
    body += bytes([1]) + struct.pack(">H", int(round(pack_v * 10)))
    body += struct.pack(">H", int(round(pack_i * 10 + 10000)))
    body += struct.pack(">H", cell_count) + struct.pack(">H", 1) + bytes([cell_count])
    for mv in cells:
        body += struct.pack(">H", mv)
    # 0x09 full probes
    probes = [6 + (i % 3) for i in range(probe_count)]
    body.append(0x09)
    body.append(1)
    body += bytes([1]) + struct.pack(">H", probe_count)
    body += bytes(t + 40 for t in probes)

    hdr = bytearray(b"##")
    hdr += bytes([0x02, 0xFE])
    hdr += vin.encode("ascii")[:17].ljust(17, b"0")
    hdr.append(0x01)
    hdr += struct.pack(">H", len(body))
    raw = bytes(hdr + body + b"\x00")
    return base64.b64encode(raw).decode("ascii")


def test_gb32960_150_cell_parse_import_and_report(tmp_path: Path) -> None:
    line1 = _build_gb_b64(hour=1, minute=0, second=0, soc=75, chg_state=1, pack_i=-12.5)
    line2 = _build_gb_b64(hour=1, minute=40, second=0, soc=80, chg_state=3, pack_i=0.0, weak_idx=107)

    parsed = parse_gb32960_b64_line(line1)
    assert parsed is not None
    assert parsed["soc_hv"] == 75
    assert parsed["charging"] is True
    assert len(parsed["cells_mv"]) == 150
    assert len(parsed["probes_c"]) == 36
    assert parsed["cell_diff_mv"] == 36

    # Real T4G xp_cancollector writes a trailing NUL byte before newline.
    parsed_nul = parse_gb32960_b64_line(line1 + "\x00\n")
    assert parsed_nul is not None
    assert parsed_nul["soc_hv"] == 75

    gb_dir = tmp_path / "2026_12_28"
    gb_dir.mkdir()
    (gb_dir / "gb.txt").write_text(line1 + "\n" + line2 + "\n", encoding="utf-8")

    db_path = tmp_path / "xpengmate.db"
    res1 = import_gb32960_path(db_path, tmp_path)
    assert res1["ok"] is True
    assert res1["frames_parsed"] == 2
    assert res1["bms_inserted"] == 2
    assert res1["cell_snapshots_inserted"] == 2

    # Idempotent re-import
    res2 = import_gb32960_path(db_path, tmp_path)
    assert res2["bms_inserted"] == 0
    assert res2["cell_snapshots_inserted"] == 0

    db = Database(db_path, read_only=True)
    try:
        summary = build_cell_health_summary(db)
        assert summary["has_data"] is True
        assert summary["latest"]["cell_count"] == 150
        assert summary["latest"]["probe_count"] == 36
        assert summary["stats"]["top_weak_cells"][0][0] == 107
        doc = render_bms_cell_report_html(db)
        assert "150 节动力电芯健康体检" in doc
        assert "<svg" in doc
    finally:
        db.close()

    status, ctype, body = dispatch_request(db_path, "/bms")
    assert status == 200
    assert "text/html" in ctype
    assert b"150" in body


def test_local_ingest_autobinds_sole_vehicle_and_preserves_cloud_state(tmp_path: Path) -> None:
    db_path = tmp_path / "xpengmate.db"
    db = Database(db_path)
    try:
        db.upsert_vehicle(Vehicle(vin="MOCK_VIN_0001", vehicle_type_code="F30", total_mileage=24014.0))
        db.add_state(
            "MOCK_VIN_0001",
            VehicleState(
                total_mileage=24014.0,
                available_distance=420.0,
                battery_soc=74.0,
                driver_door_lock_st=1,
                hvac_on=0,
                raw={
                    "instant": {
                        "hvac": {"hvac_inner_temp_float": 18.5, "hvac_temp": 22.0},
                        "door": {"driver_door_ajar_st": 0, "trunk_ajar_st_new": 1},
                        "ext": {"sentinel_mode_sensitivity": 0},
                    }
                },
            ),
            observed_at=1_700_000_000.0,
        )
    finally:
        db.close()

    # T4G privacy-mode payload omits vin, sends vehicle alias only
    res = ingest_local_payload(
        db_path,
        {
            "vehicle": "xpeng_g6",
            "source": "xp-t4g-node",
            "observed_at": 1_700_000_120.0,
            "gb_ts": "2026-12-28 01:06:16",
            "gb_stale": False,
            "soc_hv": 75,
            "odometer_km": 24014.2,
            "pack_volt": 602.4,
            "pack_current": 0.4,
            "pack_power_kw": 0.24,
            "cell_max_mv": 4024,
            "cell_min_mv": 3996,
            "cell_diff_mv": 28,
            "temp_max_c": 8,
            "temp_min_c": 6,
            "insulation_kohm": 10000,
            "motor_temp_c": 8,
            "dcdc_on": True,
            "cdcu_awake": False,
            "t4g_rsrp": -92,
            "t4g_temp_c": 13,
        },
    )
    assert res["ok"] is True
    assert res["vin"] == "MOCK_VIN_0001"
    assert res["bms_inserted"] is True

    db = Database(db_path, read_only=True)
    try:
        # Must NOT create a second ghost vehicle
        assert len(db.vehicles()) == 1
        latest = db.latest_state("MOCK_VIN_0001")
        assert latest is not None
        assert latest["battery_soc"] == 75.0
        # Preserved cloud fields
        assert latest["available_distance"] == 420.0
        assert latest["driver_door_lock_st"] == 1
    finally:
        db.close()


def test_sqlite_bridge_merges_bms_and_auto_zeroes_after_2min(tmp_path: Path) -> None:
    import importlib.util
    import sys

    db_path = tmp_path / "xpengmate.db"
    db = Database(db_path)
    try:
        db.upsert_vehicle(Vehicle(vin="MOCK_VIN_0001", vehicle_type_code="F30"))
        db.add_state(
            "MOCK_VIN_0001",
            VehicleState(
                total_mileage=24014.0,
                available_distance=420.0,
                battery_soc=74.0,
                driver_door_lock_st=1,
                raw={"instant": {"hvac": {"hvac_inner_temp_float": 16.5}}},
            ),
            observed_at=time.time() - 500,
        )
    finally:
        db.close()

    # Load transport module directly
    t_path = Path("custom_components/xpeng_mate/transport.py")
    spec = importlib.util.spec_from_file_location("_test_xp_transport", t_path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules["_test_xp_transport"] = mod
    spec.loader.exec_module(mod)

    # 1) Fresh T4G frame (10s ago) -> live non-zero current & DC-DC
    fresh_ts = time.time() - 10
    ingest_local_payload(
        db_path,
        {
            "vehicle": "xpeng_g6",
            "source": "xp-t4g-node",
            "observed_at": fresh_ts,
            "gb_ts": "2026-12-28 09:00:00",
            "gb_stale": False,
            "soc_hv": 74,
            "pack_volt": 602.4,
            "pack_current": 0.4,
            "pack_power_kw": 0.24,
            "speed_kmh": 12.5,
            "cell_diff_mv": 28,
            "dcdc_on": True,
            "cdcu_awake": True,
            "t4g_rsrp": -92,
            "t4g_temp_c": 14,
            "volt_12v": 13.9,
            "soc_12v": 100,
            "curr_12v": 0.1,
            "ebs_error": False,
            "dcdc_error": False,
            "dcdc_out_v": 13.9,
            "dcdc_out_a": 11,
            "alarm_level": 0,
            "alarm_flags": 0,
        },
    )
    bridge = mod.SqliteBridgeTransport(db_path, vin="MOCK_VIN_0001")
    snap = bridge._read_latest_status()
    assert snap["cabin_temp"] == 16.5  # backfilled from cloud row!
    assert snap["pack_voltage"] == 602.4
    assert snap["pack_current"] == 0.4
    assert snap["pack_power_kw"] == 0.24
    assert snap["vehicle_speed_kmh"] == 12.5
    assert snap["dcdc_active"] is True
    assert snap["gb_stale"] is False
    assert snap["t4g_rsrp"] == -92
    assert snap["battery_12v_voltage"] == 13.9
    assert snap["battery_12v_soc"] == 100
    assert snap["battery_12v_current"] == 0.1
    assert snap["dcdc_out_v"] == 13.9
    assert snap["dcdc_out_a"] == 11
    assert snap["ebs_error"] is False
    assert snap["dcdc_error"] is False

    # 2) Age BMS row beyond 2 min -> auto-zeroed without touching static fields
    db2 = Database(db_path)
    try:
        with db2.transaction() as c:
            c.execute("UPDATE local_bms_samples SET observed_at = ?", (time.time() - 300,))
    finally:
        db2.close()

    snap_stale = bridge._read_latest_status()
    assert snap_stale["gb_stale"] is True
    assert snap_stale["pack_current"] == 0.0
    assert snap_stale["pack_power_kw"] == 0.0
    assert snap_stale["vehicle_speed_kmh"] == 0.0
    assert snap_stale["dcdc_active"] is False
    assert snap_stale["pack_voltage"] == 602.4
    assert snap_stale["cell_diff_mv"] == 28
    assert snap_stale["battery_12v_voltage"] == 13.9
    assert snap_stale["battery_12v_soc"] == 100
    assert snap_stale["battery_12v_current"] == 0.0
    assert snap_stale["dcdc_out_v"] == 0.0
    assert snap_stale["dcdc_out_a"] == 0


def test_local_ingest_normalizes_gcj02_and_preserves_gb_wgs84(tmp_path):
    """Explicit coord_system=gcj02 and cold-boot pre-GB T4G frames normalize to WGS-84; GB WGS-84 stays intact."""
    from xpengmate.geofence import wgs84_to_gcj02
    from xpengmate.local_ingest import ingest_local_payload
    from xpengmate.storage import Database

    db_path = tmp_path / "coords.db"
    wgs_lat, wgs_lon = 31.0, 121.0
    gcj_lat, gcj_lon = wgs84_to_gcj02(wgs_lat, wgs_lon)

    # 1) Cold-boot xp-t4g-node packet (no gb_ts / gb_stale) carries CDU_TBOX/gps GCJ-02 -> converted to WGS-84
    ingest_local_payload(
        db_path,
        {
            "vin": "MOCK_COORD_0001",
            "source": "xp-t4g-node",
            "t4g_event": "gps_init",
            "observed_at": 1_798_500_000,
            "latitude": gcj_lat,
            "longitude": gcj_lon,
            "force": True,
        },
    )
    # 2) Post-GB xp-t4g-node packet (has gb_ts) already carries GB/T 32960 WGS-84 -> NOT double-converted
    ingest_local_payload(
        db_path,
        {
            "vin": "MOCK_COORD_0001",
            "source": "xp-t4g-node",
            "t4g_event": "gb_active",
            "gb_ts": "2026-12-29 22:20:31",
            "gb_stale": False,
            "observed_at": 1_798_500_100,
            "latitude": wgs_lat,
            "longitude": wgs_lon,
            "force": True,
        },
    )
    # 3) Explicit coord_system=gcj02 from any local source -> converted to WGS-84
    ingest_local_payload(
        db_path,
        {
            "vin": "MOCK_COORD_0001",
            "source": "g6-hub",
            "coord_system": "gcj02",
            "observed_at": 1_798_500_200,
            "latitude": gcj_lat,
            "longitude": gcj_lon,
            "force": True,
        },
    )

    db = Database(db_path, read_only=True)
    try:
        rows = db._conn.execute(
            "SELECT observed_at, latitude, longitude FROM vehicle_states ORDER BY observed_at ASC"
        ).fetchall()
    finally:
        db.close()

    assert len(rows) == 3
    for row in rows:
        assert abs(row["latitude"] - wgs_lat) < 1e-4
        assert abs(row["longitude"] - wgs_lon) < 1e-4
