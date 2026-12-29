"""Tests for v0.7.0 features: demo-db, /live, /bms/diff, /api/trips, bms-report, temp/charge analytics, HA diagnostics."""

from __future__ import annotations

import asyncio
import importlib.util
import json
import sys
from pathlib import Path

from xpengmate import analytics_ext, cli, demo_data, gb32960, ha_dashboard, server
from xpengmate.storage import Database


def test_demo_db_generates_complete_deterministic_dataset(tmp_path: Path) -> None:
    db_path = tmp_path / "demo.db"
    res = demo_data.generate_demo_db(db_path, days=14, seed=42, now_ts=1_766_900_000.0)
    assert res["ok"] is True
    assert res["states"] >= 40
    assert res["trips"] == 14
    assert res["charging_sessions"] >= 1
    assert res["local_bms_samples"] >= 40
    assert res["cell_snapshots"] >= 10

    db = Database(db_path, read_only=True)
    try:
        # Temp-range efficiency & charge curve profile work on synthetic data
        temp_eff = analytics_ext.compute_temp_range_efficiency(db, res["vin"])
        assert temp_eff["baseline_full_range_km"] is not None
        assert len(temp_eff["bands"]) >= 2

        chg_curve = analytics_ext.compute_charge_curve_profile(db, res["vin"])
        assert chg_curve["total_samples"] > 0
        assert chg_curve["peak_power"] is not None
        assert chg_curve["avg_10_to_80_power"] is not None

        # Snapshot diff detects gradual aging on cell #107
        diff = gb32960.compare_cell_snapshots(db, vin=res["vin"])
        assert diff["has_data"] is True
        assert diff["cell_count"] == 150
        assert diff["elapsed_hours"] > 200
        top_deg_ids = [c["cell_idx"] for c in diff["top_degrading_cells"][:3]]
        assert 107 in top_deg_ids

        # BMS report formats cleanly in md/text/json
        md_rep = gb32960.format_bms_report(db, vin=res["vin"], fmt="md")
        assert "XPengMate BMS Health Report" in md_rep
        assert "150-Cell Grade" in md_rep
        json_rep = json.loads(gb32960.format_bms_report(db, vin=res["vin"], fmt="json"))
        assert json_rep["ok"] is True
        assert json_rep["cell_health"]["has_data"] is True
        assert json_rep["cell_diff"]["has_data"] is True
    finally:
        db.close()


def test_live_cockpit_bms_diff_and_trips_routes(tmp_path: Path) -> None:
    db_path = tmp_path / "demo_srv.db"
    demo_data.generate_demo_db(db_path, days=10, seed=7, now_ts=1_766_900_000.0)

    # /live zero-CDN HTML
    code, ctype, body = server.dispatch_request(db_path, "/live")
    assert code == 200
    assert "text/html" in ctype
    html_live = body.decode("utf-8")
    assert "实时交互驾驶舱" in html_live
    assert "http://" not in html_live and "https://" not in html_live

    # /bms/diff HTML
    code, ctype, body = server.dispatch_request(db_path, "/bms/diff")
    assert code == 200
    assert "text/html" in ctype
    html_diff = body.decode("utf-8")
    assert "双快照偏移对比" in html_diff
    assert "<svg" in html_diff
    assert "http://" not in html_diff and "https://" not in html_diff

    # /api/bms/diff JSON
    code, ctype, body = server.dispatch_request(db_path, "/api/bms/diff")
    assert code == 200
    data_diff = json.loads(body)
    assert data_diff["ok"] is True
    assert data_diff["diff"]["has_data"] is True

    # /api/trips respects redact=True (strips locations & track coordinates & VIN)
    code, _, raw_plain = server.dispatch_request(db_path, "/api/trips?limit=5", redact=False)
    assert code == 200
    plain = json.loads(raw_plain)
    assert len(plain["trips"]) == 5
    assert len(plain["trips"][0]["track_points"]) > 5

    code, _, raw_red = server.dispatch_request(db_path, "/api/trips?limit=5", redact=True)
    assert code == 200
    red = json.loads(raw_red)
    assert red["vin"] == "XPEN***0001"
    assert red["trips"][0]["start_location"] is None
    assert red["trips"][0]["track_points"] == []
    assert demo_data.DEFAULT_DEMO_VIN not in raw_red.decode("utf-8")


def test_cli_demo_db_and_bms_report_commands(tmp_path: Path, capsys) -> None:
    db_path = tmp_path / "cli_demo.db"
    rc = cli.main(["demo-db", "--out", str(db_path), "--days", "7"])
    assert rc == 0
    out1 = json.loads(capsys.readouterr().out)
    assert out1["ok"] is True
    assert db_path.is_file()

    rc2 = cli.main(["--db", str(db_path), "bms-report", "--format", "json"])
    assert rc2 == 0
    out2 = json.loads(capsys.readouterr().out)
    assert out2["ok"] is True
    assert out2["local_bms_health"]["has_data"] is True


def test_ha_dashboard_optional_bms_tab() -> None:
    cfg = ha_dashboard.build_lovelace_dashboard(
        include_bms_view=True,
        include_eva_view=True,
        storage_envelope=False,
    )
    paths = [v["path"] for v in cfg["views"]]
    assert paths == ["overview", "controls", "diagnostics", "bms", "eva"]
    bms_view = cfg["views"][3]
    assert bms_view["title"] == "BMS 电芯"
    serialized = json.dumps(bms_view, ensure_ascii=False)
    assert "sensor.xpeng_vehicle_cell_voltage_spread" in serialized
    assert "binary_sensor.xpeng_vehicle_12v_dc_dc_active" in serialized


def test_ha_diagnostics_redacts_sensitive_fields() -> None:
    diag_path = Path("custom_components/xpeng_mate/diagnostics.py")
    spec = importlib.util.spec_from_file_location("_test_xp_diagnostics", diag_path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules["_test_xp_diagnostics"] = mod
    spec.loader.exec_module(mod)

    class _FakeCoord:
        last_update_success = True
        data = {
            "battery_level": 78,
            "vin": "SECRET_VIN_123456",
            "latitude": 31.2345,
            "longitude": 121.4567,
            "cell_diff_mv": 18,
        }

    class _FakeEntry:
        entry_id = "entry_1"
        title = "XPeng"
        version = 1
        data = {"transport": "sqlite", "db_path": "/secret/path.db", "vin": "SECRET_VIN_123456"}
        options = {"access_token": "tok_secret"}

    class _FakeHass:
        data = {"xpeng_mate": {"entry_1": {"coordinator": _FakeCoord()}}}

    out = asyncio.run(mod.async_get_config_entry_diagnostics(_FakeHass(), _FakeEntry()))
    blob = json.dumps(out, ensure_ascii=False)
    assert "SECRET_VIN_123456" not in blob
    assert "tok_secret" not in blob
    assert "/secret/path.db" not in blob
    assert "31.2345" not in blob
    assert out["coordinator"]["snapshot"]["battery_level"] == 78
    assert out["coordinator"]["snapshot"]["cell_diff_mv"] == 18
