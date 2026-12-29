"""Tests for parked 12V/DC-DC power & cloud-poll wakeup audit."""

from __future__ import annotations

import ast
import inspect
import sqlite3
from pathlib import Path

import pytest

from xpengmate import power_audit
from xpengmate.demo_data import DEFAULT_DEMO_VIN, generate_demo_db
from xpengmate.models import Vehicle, VehicleState
from xpengmate.power_audit import (
    analyze_parked_power,
    format_power_audit_md,
    render_power_audit_html,
)
from xpengmate.storage import Database

# Synthetic VIN containing 'O' (outside real ISO-3779 VIN charset) for safe public tests.
TEST_VIN = "XPENGDEMO00000001"
BASE_TS = 1_760_000_000.0  # 2025-10-09T08:53:20Z


def _make_db(tmp_path: Path, name: str = "audit.db", *, register_vehicle: bool = True) -> Database:
    db = Database(tmp_path / name)
    if register_vehicle:
        db.upsert_vehicle(
            Vehicle(
                vin=TEST_VIN,
                vehicle_type_code="F30",
                vehicle_type_name="G6 Demo",
                total_mileage=18420.0,
            )
        )
    return db


def _add_bms(
    db: Database,
    ts: float,
    *,
    dcdc_on: bool = False,
    pack_volt: float = 600.0,
    pack_current: float = 0.0,
    volt_12v: float = 12.6,
    odo: float = 18420.0,
    speed_kmh: float | None = 0.0,
    charging: bool = False,
    gb_stale: bool = False,
    t4g_event: str | None = None,
    extra_raw: dict | None = None,
) -> None:
    raw = {
        "source": "xp-t4g-node",
        "dcdc_on": dcdc_on,
        "charging": charging,
        "gb_stale": gb_stale,
    }
    if speed_kmh is not None:
        raw["speed_kmh"] = speed_kmh
    if t4g_event is not None:
        raw["t4g_event"] = t4g_event
    if extra_raw:
        raw.update(extra_raw)
    db.add_local_bms_sample(
        TEST_VIN,
        {
            "source": "xp-t4g-node",
            "odometer_km": odo,
            "soc_hv": 70.0,
            "pack_volt": pack_volt,
            "pack_current": pack_current,
            "volt_12v": volt_12v,
            "soc_12v": 85 if dcdc_on else 78,
            "raw": raw,
        },
        observed_at=ts,
        min_interval_s=0.0,
        force=True,
    )


def _add_cloud_poll(db: Database, ts: float, *, source: str | None = "cloud_live") -> None:
    raw = {"source": source} if source is not None else {}
    db.add_state(
        TEST_VIN,
        VehicleState(
            total_mileage=18420.0,
            available_distance=380.0,
            battery_soc=70.0,
            fast_charge_port_status=0,
            driver_door_lock_st=1,
            hvac_on=0,
            raw=raw,
        ),
        observed_at=ts,
    )


def test_healthy_low_drain_sleep(tmp_path: Path) -> None:
    db = _make_db(tmp_path, "healthy.db")
    try:
        # Two days of quiet sleep with two brief 10-min 12V top-ups per day (0.15 kW < 0.25 kW),
        # spaced ~10h apart, plus one natural bootup unrelated to any cloud poll.
        day0 = BASE_TS - (BASE_TS % 86400.0)
        for day in range(2):
            for hour in (2.0, 12.0):
                ep_start = day0 + day * 86400.0 + hour * 3600.0
                _add_bms(db, ep_start - 300.0, dcdc_on=False, volt_12v=12.4, pack_current=0.0)
                for offset in (0.0, 300.0, 600.0):
                    _add_bms(
                        db,
                        ep_start + offset,
                        dcdc_on=True,
                        pack_volt=600.0,
                        pack_current=0.25,  # 0.15 kW -> 12V top-up
                        volt_12v=14.1,
                    )
                _add_bms(db, ep_start + 900.0, dcdc_on=False, volt_12v=12.7, pack_current=0.0)

        # Unrelated cloud poll 5 minutes away from a natural bootup (outside +5..25s window)
        _add_cloud_poll(db, day0 + 3600.0)
        _add_bms(db, day0 + 3900.0, gb_stale=True, dcdc_on=False, t4g_event="bootup")

        report = analyze_parked_power(db, vin=TEST_VIN, days=14)
        assert report["has_data"] is True
        assert report["verdict"] == "healthy"
        assert report["episode_count"] == 4
        assert report["12v_topup_min"] == pytest.approx(40.0, abs=0.01)
        assert report["awake_load_min"] == 0.0
        assert report["est_hv_kwh"] == pytest.approx(0.10, abs=0.002)
        assert report["median_gap_hours"] is not None
        assert report["median_gap_hours"] >= 9.5
        assert report["total_bootups"] == 1
        assert report["cloud_triggered_bootups"] == 0
        assert report["cloud_trigger_ratio"] == 0.0
        assert len(report["daily"]) == 2
        for d in report["daily"]:
            assert d["12v_topup_min"] == pytest.approx(20.0, abs=0.01)
            assert d["awake_load_min"] == 0.0
            assert d["episode_count"] == 2
            assert d["median_gap_hours"] == pytest.approx(9.83, abs=0.05)

        md = format_power_audit_md(report)
        assert "[HEALTHY]" in md
        assert "XPEN***0001" in md
        assert TEST_VIN not in md
    finally:
        db.close()


def test_cloud_poll_wakeup_storm_detection(tmp_path: Path) -> None:
    db = _make_db(tmp_path, "storm.db")
    try:
        t0 = BASE_TS - (BASE_TS % 86400.0) + 3600.0
        # 10 cloud polls spaced 15 min apart, each followed +12s later by a T4G bootup
        # (carrying gb_stale=True, matching real T4G bootup frames) and a 3-min DC-DC pulse.
        for i in range(10):
            poll_ts = t0 + i * 900.0
            _add_cloud_poll(db, poll_ts)
            _add_bms(
                db,
                poll_ts + 12.0,
                gb_stale=True,
                dcdc_on=False,
                t4g_event="bootup",
            )
            for off in (20.0, 110.0, 200.0):
                _add_bms(
                    db,
                    poll_ts + off,
                    gb_stale=False,
                    dcdc_on=True,
                    pack_volt=600.0,
                    pack_current=0.3,  # 0.18 kW
                    volt_12v=14.1,
                )
            _add_bms(db, poll_ts + 260.0, gb_stale=False, dcdc_on=False, volt_12v=12.6)

        # Out-of-window bootups (+3s too early, +30s too late) must NOT be counted as cloud-triggered.
        _add_cloud_poll(db, t0 + 12000.0)
        _add_bms(db, t0 + 12003.0, gb_stale=True, t4g_event="bootup")
        _add_bms(db, t0 + 12030.0, gb_stale=True, t4g_event="bootup")

        # Local-ingest mirror row in vehicle_states must NOT falsely trigger cloud correlation.
        _add_cloud_poll(db, t0 + 15000.0, source="xp-t4g-node")
        _add_bms(db, t0 + 15012.0, gb_stale=True, t4g_event="bootup")

        report = analyze_parked_power(db, vin=TEST_VIN, days=14)
        assert report["total_bootups"] == 13
        assert report["cloud_triggered_bootups"] == 10
        assert report["cloud_trigger_ratio"] == pytest.approx(10 / 13, abs=0.002)
        assert report["median_trigger_lag_s"] == pytest.approx(12.0, abs=0.01)
        assert report["episode_count"] == 10
        assert report["median_gap_hours"] is not None
        assert report["median_gap_hours"] < 0.3
        assert report["verdict"] == "high_drain"
        assert any("Cloud-poll wakeup storm" in r for r in report["reasons"])
    finally:
        db.close()


def test_multihour_parked_awake_load(tmp_path: Path) -> None:
    db = _make_db(tmp_path, "awake.db")
    try:
        t0 = BASE_TS - (BASE_TS % 86400.0) + 7200.0
        # 3 hours continuous parked awake load at 600V * 0.8A = 0.48 kW (>= 0.25 kW)
        for step in range(37):  # 36 intervals * 5 min = 180 min
            _add_bms(
                db,
                t0 + step * 300.0,
                dcdc_on=True,
                pack_volt=600.0,
                pack_current=0.8,
                volt_12v=14.2,
                odo=18420.0,
                speed_kmh=0.0,
            )

        report = analyze_parked_power(db, vin=TEST_VIN, days=14)
        assert report["episode_count"] == 1
        assert report["12v_topup_min"] == 0.0
        assert report["awake_load_min"] == pytest.approx(180.0, abs=0.01)
        assert report["total_dcdc_min"] == pytest.approx(180.0, abs=0.01)
        assert report["est_hv_kwh"] == pytest.approx(1.44, abs=0.005)
        assert report["verdict"] == "high_drain"
        assert any("2.5h/day" in r or "awake load" in r.lower() for r in report["reasons"])
        assert report["episodes"][0]["kind"] == "awake_load"

        md = format_power_audit_md(report)
        assert "[HIGH_DRAIN]" in md
        assert "180.0" in md
    finally:
        db.close()


def test_watch_verdict_moderate_load(tmp_path: Path) -> None:
    db = _make_db(tmp_path, "watch.db")
    try:
        t0 = BASE_TS - (BASE_TS % 86400.0) + 7200.0
        # 75 min parked 12V top-up (< 150 min high_drain, >= 60 min watch)
        for step in range(16):  # 15 * 5 min = 75 min
            _add_bms(
                db,
                t0 + step * 300.0,
                dcdc_on=True,
                pack_volt=600.0,
                pack_current=0.25,  # 0.15 kW
                volt_12v=14.0,
            )

        report = analyze_parked_power(db, vin=TEST_VIN, days=14)
        assert report["verdict"] == "watch"
        assert report["12v_topup_min"] == pytest.approx(75.0, abs=0.01)
        assert report["awake_load_min"] == 0.0
    finally:
        db.close()


def test_excludes_charging_driving_and_odo_movement(tmp_path: Path) -> None:
    db = _make_db(tmp_path, "filters.db")
    try:
        t0 = BASE_TS - (BASE_TS % 86400.0) + 3600.0

        # 1) Charging session with DC-DC active -> must be ignored
        for s in range(4):
            _add_bms(
                db,
                t0 + s * 120.0,
                dcdc_on=True,
                charging=True,
                pack_volt=620.0,
                pack_current=-60.0,
                volt_12v=14.3,
            )

        # 2) Driving with speed_kmh > 2.0 -> must be ignored
        t1 = t0 + 3600.0
        for s in range(4):
            _add_bms(
                db,
                t1 + s * 120.0,
                dcdc_on=True,
                speed_kmh=42.0,
                odo=18420.0 + s * 1.2,
                pack_volt=600.0,
                pack_current=25.0,
                volt_12v=14.2,
            )

        # 3) Moving by odometer without speed_kmh field (dOdo > 0.2) -> must be ignored
        t2 = t1 + 3600.0
        for s in range(4):
            _add_bms(
                db,
                t2 + s * 60.0,
                dcdc_on=True,
                speed_kmh=None,
                odo=18430.0 + s * 0.8,
                pack_volt=600.0,
                pack_current=12.0,
                volt_12v=14.2,
            )

        # 4) Valid parked episode at boundary speed_kmh=2.0 and dOdo=0.2 (float precision!)
        t3 = t2 + 3600.0
        _add_bms(
            db,
            t3,
            dcdc_on=True,
            speed_kmh=2.0,
            odo=18440.0,
            pack_volt=600.0,
            pack_current=0.2,  # 0.12 kW
            volt_12v=14.1,
        )
        _add_bms(
            db,
            t3 + 600.0,
            dcdc_on=True,
            speed_kmh=0.0,
            odo=18440.2,  # exactly 0.2 km tolerance
            pack_volt=600.0,
            pack_current=0.2,
            volt_12v=14.1,
        )

        report = analyze_parked_power(db, vin=TEST_VIN, days=14)
        assert report["episode_count"] == 1
        assert report["12v_topup_min"] == pytest.approx(10.0, abs=0.01)
        assert report["awake_load_min"] == 0.0
    finally:
        db.close()


def test_gap_split_separates_episodes_without_off_row(tmp_path: Path) -> None:
    db = _make_db(tmp_path, "gap_split.db")
    try:
        t0 = BASE_TS - (BASE_TS % 86400.0) + 3600.0
        # Episode 1: t0 .. t0+300 (5 min)
        _add_bms(db, t0, dcdc_on=True, pack_volt=600.0, pack_current=0.2, volt_12v=14.1)
        _add_bms(db, t0 + 300.0, dcdc_on=True, pack_volt=600.0, pack_current=0.2, volt_12v=14.1)
        # Gap = 1800s (> 900s), no dcdc_on=False row in between
        # Episode 2: t0+2100 .. t0+2400 (5 min)
        _add_bms(db, t0 + 2100.0, dcdc_on=True, pack_volt=600.0, pack_current=0.2, volt_12v=14.1)
        _add_bms(db, t0 + 2400.0, dcdc_on=True, pack_volt=600.0, pack_current=0.2, volt_12v=14.1)

        report = analyze_parked_power(db, vin=TEST_VIN, days=14, gap_split_s=900.0)
        assert report["episode_count"] == 2
        assert report["12v_topup_min"] == pytest.approx(10.0, abs=0.01)
        assert report["median_gap_hours"] == pytest.approx(0.5, abs=0.01)
    finally:
        db.close()


def test_empty_db_and_missing_vehicle(tmp_path: Path) -> None:
    db = _make_db(tmp_path, "empty.db", register_vehicle=False)
    try:
        report = analyze_parked_power(db)
        assert report["has_data"] is False
        assert report["vin"] is None
        assert report["vin_masked"] == "UNKNOWN"
        assert report["episode_count"] == 0
        assert report["12v_topup_min"] == 0.0
        assert report["awake_load_min"] == 0.0
        assert report["est_hv_kwh"] == 0.0
        assert report["median_gap_hours"] is None
        assert report["total_bootups"] == 0
        assert report["cloud_triggered_bootups"] == 0
        assert report["cloud_trigger_ratio"] is None
        assert report["verdict"] == "healthy"
        assert report["daily"] == []
        assert report["episodes"] == []

        md = format_power_audit_md(report)
        assert "[HEALTHY]" in md
        html_doc = render_power_audit_html(db)
        assert "<!doctype html>" in html_doc.lower()
        assert "http://" not in html_doc
        assert "https://" not in html_doc
    finally:
        db.close()


def test_single_sample_edge_cases(tmp_path: Path) -> None:
    db1 = _make_db(tmp_path, "single_off.db")
    try:
        _add_bms(db1, BASE_TS, dcdc_on=False, volt_12v=12.5)
        r1 = analyze_parked_power(db1, vin=TEST_VIN)
        assert r1["has_data"] is True
        assert r1["episode_count"] == 0
        assert r1["median_gap_hours"] is None
        assert r1["verdict"] == "healthy"
    finally:
        db1.close()

    db2 = _make_db(tmp_path, "single_on.db")
    try:
        _add_bms(db2, BASE_TS, dcdc_on=True, pack_volt=600.0, pack_current=0.3, volt_12v=14.1)
        r2 = analyze_parked_power(db2, vin=TEST_VIN)
        assert r2["has_data"] is True
        assert r2["episode_count"] == 1
        assert r2["12v_topup_min"] == 0.0
        assert r2["awake_load_min"] == 0.0
        assert r2["est_hv_kwh"] == 0.0
        assert r2["median_gap_hours"] is None
        assert r2["verdict"] == "healthy"
    finally:
        db2.close()


def test_stale_only_samples_ignored(tmp_path: Path) -> None:
    db = _make_db(tmp_path, "stale.db")
    try:
        for i in range(6):
            _add_bms(
                db,
                BASE_TS + i * 300.0,
                gb_stale=True,
                dcdc_on=True,
                pack_volt=600.0,
                pack_current=1.2,
                volt_12v=14.3,
            )

        report = analyze_parked_power(db, vin=TEST_VIN)
        assert report["has_data"] is False
        assert report["samples_analyzed"] == 0
        assert report["stale_samples_ignored"] == 6
        assert report["episode_count"] == 0
        assert report["12v_topup_min"] == 0.0
        assert report["awake_load_min"] == 0.0
        assert report["est_hv_kwh"] == 0.0
        assert report["verdict"] == "healthy"
    finally:
        db.close()


def test_malformed_raw_json_handled_gracefully(tmp_path: Path) -> None:
    db_path = tmp_path / "malformed.db"
    db = _make_db(tmp_path, "malformed.db")
    db.close()

    # Inject malformed raw_json rows directly via standalone sqlite3 connection.
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute(
            "INSERT INTO local_bms_samples "
            "(vin, observed_at, source, odometer_km, pack_volt, pack_current, volt_12v, raw_json) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (TEST_VIN, BASE_TS, "xp-t4g-node", 18420.0, 600.0, 0.25, 14.1, "{broken json"),
        )
        conn.execute(
            "INSERT INTO local_bms_samples "
            "(vin, observed_at, source, odometer_km, pack_volt, pack_current, volt_12v, raw_json) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (TEST_VIN, BASE_TS + 600.0, "xp-t4g-node", 18420.0, 600.0, 0.25, 14.1, "[1, 2, 3]"),
        )
        conn.execute(
            "INSERT INTO vehicle_states (vin, observed_at, raw_json) VALUES (?, ?, ?)",
            (TEST_VIN, BASE_TS - 12.0, "not-json"),
        )
        conn.commit()
    finally:
        conn.close()

    db_ro = Database(db_path, read_only=True)
    try:
        report = analyze_parked_power(db_ro, vin=TEST_VIN)
        # volt_12v >= 13.5 infers dcdc_on=True cleanly even when raw_json is malformed.
        assert report["has_data"] is True
        assert report["episode_count"] == 1
        assert report["12v_topup_min"] == pytest.approx(10.0, abs=0.01)
        assert report["cloud_poll_count"] == 1
    finally:
        db_ro.close()


def test_html_zero_external_urls_and_vin_redaction(tmp_path: Path) -> None:
    db = _make_db(tmp_path, "html.db")
    try:
        t0 = BASE_TS - (BASE_TS % 86400.0) + 3600.0
        # Day 1: 12V top-up + awake load
        for s in range(4):
            _add_bms(db, t0 + s * 300.0, dcdc_on=True, pack_volt=600.0, pack_current=0.2, volt_12v=14.0)
        for s in range(4):
            _add_bms(db, t0 + 3600.0 + s * 300.0, dcdc_on=True, pack_volt=600.0, pack_current=0.7, volt_12v=14.2)

        redacted = analyze_parked_power(db, vin=TEST_VIN, days=14, redact=True)
        assert redacted["vin"] == "XPEN***0001"
        assert redacted["vin_masked"] == "XPEN***0001"
        assert TEST_VIN not in str(redacted["vin"])

        doc = render_power_audit_html(db, vin=TEST_VIN, days=14)
        assert "<!doctype html>" in doc.lower()
        assert "<svg " in doc
        assert "http://" not in doc
        assert "https://" not in doc
        assert "cdn" not in doc.lower() or "零 cdn" in doc.lower()
        assert "XPEN***0001" in doc
        assert TEST_VIN not in doc
        assert "12V 补电" in doc
        assert "持续唤醒" in doc
        assert "<table>" in doc
    finally:
        db.close()


def test_demo_db_integration(tmp_path: Path) -> None:
    demo_path = tmp_path / "demo.db"
    generate_demo_db(demo_path, days=7, seed=42, now_ts=BASE_TS)
    db = Database(demo_path, read_only=True)
    try:
        report = analyze_parked_power(db, days=7)
        assert report["vin"] == DEFAULT_DEMO_VIN
        assert report["has_data"] is True
        assert report["verdict"] in ("healthy", "watch", "high_drain")
        html_doc = render_power_audit_html(db, days=7)
        assert DEFAULT_DEMO_VIN not in html_doc
        assert "http://" not in html_doc
        assert "https://" not in html_doc
    finally:
        db.close()


def test_parameter_validation(tmp_path: Path) -> None:
    db = _make_db(tmp_path, "val.db")
    try:
        for bad_gap in (0.0, -1.0, float("nan"), float("inf"), float("-inf"), True, False, "900"):
            with pytest.raises(ValueError):
                analyze_parked_power(db, gap_split_s=bad_gap)  # type: ignore[arg-type]
        for bad_kw in (-0.1, float("nan"), float("inf"), float("-inf"), True, False, "0.25"):
            with pytest.raises(ValueError):
                analyze_parked_power(db, awake_load_kw=bad_kw)  # type: ignore[arg-type]
    finally:
        db.close()


def test_midnight_crossing_utc_day_split_and_episode_count(tmp_path: Path) -> None:
    db = _make_db(tmp_path, "midnight.db")
    try:
        # 2025-10-09 23:55:00 UTC -> 2025-10-10 02:55:00 UTC (3h awake load @ 0.48 kW)
        # Note: 23:55 -> 00:05 intentionally straddles 00:00 UTC with no sample at midnight.
        midnight = 1_760_054_400.0  # 2025-10-10T00:00:00Z
        start = midnight - 300.0    # 2025-10-09T23:55:00Z
        # Sample at 23:55, then 00:05 (straddling 10-min interval), then every 5 min to 02:55.
        ts_points = [start, midnight + 300.0] + [
            midnight + 600.0 + i * 300.0 for i in range(34)
        ]
        for ts in ts_points:
            _add_bms(
                db,
                ts,
                dcdc_on=True,
                pack_volt=600.0,
                pack_current=0.8,  # 0.48 kW >= 0.25 kW
                volt_12v=14.2,
            )

        report = analyze_parked_power(db, vin=TEST_VIN, days=14)
        assert report["episode_count"] == 1
        assert report["awake_load_min"] == pytest.approx(180.0, abs=0.01)
        assert report["est_hv_kwh"] == pytest.approx(1.44, abs=0.005)

        by_day = {d["date"]: d for d in report["daily"]}
        assert set(by_day.keys()) == {"2025-10-09", "2025-10-10"}
        assert by_day["2025-10-09"]["awake_load_min"] == pytest.approx(5.0, abs=0.01)
        assert by_day["2025-10-09"]["total_dcdc_min"] == pytest.approx(5.0, abs=0.01)
        assert by_day["2025-10-09"]["est_hv_kwh"] == pytest.approx(0.04, abs=0.002)
        assert by_day["2025-10-09"]["episode_count"] == 1

        assert by_day["2025-10-10"]["awake_load_min"] == pytest.approx(175.0, abs=0.01)
        assert by_day["2025-10-10"]["total_dcdc_min"] == pytest.approx(175.0, abs=0.01)
        assert by_day["2025-10-10"]["est_hv_kwh"] == pytest.approx(1.40, abs=0.005)
        assert by_day["2025-10-10"]["episode_count"] == 1
    finally:
        db.close()


def test_source_classification_excludes_tire_local_and_demo_rows(tmp_path: Path) -> None:
    db = _make_db(tmp_path, "sources.db")
    try:
        t0 = BASE_TS - (BASE_TS % 86400.0) + 3600.0

        # 1) Tire-only row inserted before any state row -> raw_json IS NULL, server_ts_ms IS NULL
        db.add_tire_reading(TEST_VIN, {"tire_fl": 250.0, "tire_fr": 251.0}, observed_at=t0)
        _add_bms(db, t0 + 12.0, gb_stale=True, t4g_event="bootup")

        # 2) Local ingest rows with various non-prefixed / custom local source names
        for idx, src in enumerate(("g6_hub", "xpeng-g6-hub", "companion", "demo-db", "mqtt-inbound", "tire", "my_custom_box"), start=1):
            ts = t0 + idx * 600.0
            _add_cloud_poll(db, ts, source=src)
            _add_bms(db, ts + 12.0, gb_stale=True, t4g_event="bootup")

        # 3) Real cloud polls:
        #    (a) cloud_live.py style (server JSON without "source" key)
        c1 = t0 + 5000.0
        db.add_state(
            TEST_VIN,
            VehicleState(
                total_mileage=18420.0,
                battery_soc=70.0,
                raw={"instant": {"charge": {"battery_soc": 70.0}}},
            ),
            observed_at=c1,
        )
        _add_bms(db, c1 + 12.0, gb_stale=True, t4g_event="bootup")

        #    (b) StateCollector style (server_ts_ms set, raw_json without "source")
        c2 = t0 + 5600.0
        db.add_state(
            TEST_VIN,
            VehicleState(
                timer_ms=int(c2 * 1000),
                total_mileage=18420.0,
                battery_soc=70.0,
                raw={"totalMileage": 18420.0, "batterySoc": 70.0},
            ),
            observed_at=c2,
        )
        _add_bms(db, c2 + 12.0, gb_stale=True, t4g_event="bootup")

        #    (c) Explicit cloud_live source tag
        c3 = t0 + 6200.0
        _add_cloud_poll(db, c3, source="cloud_live")
        _add_bms(db, c3 + 12.0, gb_stale=True, t4g_event="bootup")

        report = analyze_parked_power(db, vin=TEST_VIN, days=14)
        assert report["total_bootups"] == 11
        assert report["cloud_poll_count"] == 3
        assert report["cloud_triggered_bootups"] == 3
    finally:
        db.close()


def test_time_weighted_avg_kw(tmp_path: Path) -> None:
    db = _make_db(tmp_path, "weighted_kw.db")
    try:
        t0 = BASE_TS
        # 3 rapid 1s samples at 0.1 kW (500V * 0.2A), then 600s interval ramping to 0.9 kW (500V * 1.8A)
        _add_bms(db, t0 + 0.0, dcdc_on=True, pack_volt=500.0, pack_current=0.2, volt_12v=14.1)
        _add_bms(db, t0 + 1.0, dcdc_on=True, pack_volt=500.0, pack_current=0.2, volt_12v=14.1)
        _add_bms(db, t0 + 2.0, dcdc_on=True, pack_volt=500.0, pack_current=0.2, volt_12v=14.1)
        _add_bms(db, t0 + 602.0, dcdc_on=True, pack_volt=500.0, pack_current=1.8, volt_12v=14.2)

        report = analyze_parked_power(db, vin=TEST_VIN, days=14)
        assert report["episode_count"] == 1
        ep = report["episodes"][0]
        # True time-weighted average: (0.1*1 + 0.1*1 + 0.5*600) / 602 = 0.4987 -> 0.499 kW
        assert ep["avg_kw"] == pytest.approx(0.499, abs=0.002)
        assert ep["peak_kw"] == pytest.approx(0.9, abs=0.001)
        # Consistent with est_hv_kwh / (duration_min / 60.0)
        derived_kw = ep["est_hv_kwh"] / (ep["duration_min"] / 60.0)
        assert ep["avg_kw"] == pytest.approx(derived_kw, abs=0.003)
    finally:
        db.close()


def test_corrupted_observed_at_does_not_poison_max_query(tmp_path: Path) -> None:
    db_path = tmp_path / "corrupt_ts.db"
    db = _make_db(tmp_path, "corrupt_ts.db")
    try:
        for i in range(4):
            _add_bms(
                db,
                BASE_TS + i * 300.0,
                dcdc_on=True,
                pack_volt=600.0,
                pack_current=0.25,
                volt_12v=14.1,
            )
    finally:
        db.close()

    # Inject corrupted TEXT and +Inf observed_at rows directly via sqlite3.
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute(
            "INSERT INTO local_bms_samples (vin, observed_at, raw_json) VALUES (?, ?, ?)",
            (TEST_VIN, "bad_ts", "{}"),
        )
        conn.execute(
            "INSERT INTO local_bms_samples (vin, observed_at, raw_json) VALUES (?, ?, ?)",
            (TEST_VIN, float("inf"), "{}"),
        )
        conn.execute(
            "INSERT INTO vehicle_states (vin, observed_at, raw_json) VALUES (?, ?, ?)",
            (TEST_VIN, "bad_ts", "{}"),
        )
        conn.commit()
    finally:
        conn.close()

    db_ro = Database(db_path, read_only=True)
    try:
        report = analyze_parked_power(db_ro, vin=TEST_VIN, days=14)
        assert report["has_data"] is True
        assert report["episode_count"] == 1
        assert report["12v_topup_min"] == pytest.approx(15.0, abs=0.01)
        assert report["window_end"] == pytest.approx(BASE_TS + 900.0, abs=0.01)
    finally:
        db_ro.close()


def test_html_all_history_window_label_and_demo_zero_cloud_polls(tmp_path: Path) -> None:
    demo_path = tmp_path / "demo_all.db"
    generate_demo_db(demo_path, days=5, seed=7, now_ts=BASE_TS)
    db = Database(demo_path, read_only=True)
    try:
        report = analyze_parked_power(db, days=0)
        assert report["cloud_poll_count"] == 0
        doc = render_power_audit_html(db, days=0)
        assert "全部历史" in doc
        assert "统计窗口: 0 天" not in doc
    finally:
        db.close()


def test_zero_pack_volt_and_volt_12v_not_overridden_by_fallback_keys(tmp_path: Path) -> None:
    db_path = tmp_path / "zero_fallback.db"
    db = _make_db(tmp_path, "zero_fallback.db")
    db.close()

    # Column values NULL; primary raw_json keys are explicitly 0.0 while legacy alias
    # keys carry non-zero values. Explicit 0.0 must win (no truthy ``or`` fallthrough).
    conn = sqlite3.connect(str(db_path))
    try:
        raw_zero_v12 = '{"volt_12v": 0.0, "battery_12v_v": 14.2, "pack_volt": 0.0, "pack_voltage_v": 600.0, "pack_current": 1.0}'
        conn.execute(
            "INSERT INTO local_bms_samples (vin, observed_at, source, odometer_km, raw_json) "
            "VALUES (?, ?, ?, ?, ?)",
            (TEST_VIN, BASE_TS, "xp-t4g-node", 18420.0, raw_zero_v12),
        )
        conn.execute(
            "INSERT INTO local_bms_samples (vin, observed_at, source, odometer_km, raw_json) "
            "VALUES (?, ?, ?, ?, ?)",
            (TEST_VIN, BASE_TS + 300.0, "xp-t4g-node", 18420.0, raw_zero_v12),
        )
        # Separate episode where dcdc_on=True explicitly, pack_volt=0.0 must stay 0.0 kW (not 0.6 kW)
        raw_zero_pack = '{"dcdc_on": true, "volt_12v": 14.1, "pack_volt": 0.0, "pack_voltage_v": 600.0, "pack_current": 1.0}'
        conn.execute(
            "INSERT INTO local_bms_samples (vin, observed_at, source, odometer_km, raw_json) "
            "VALUES (?, ?, ?, ?, ?)",
            (TEST_VIN, BASE_TS + 3600.0, "xp-t4g-node", 18420.0, raw_zero_pack),
        )
        conn.execute(
            "INSERT INTO local_bms_samples (vin, observed_at, source, odometer_km, raw_json) "
            "VALUES (?, ?, ?, ?, ?)",
            (TEST_VIN, BASE_TS + 3900.0, "xp-t4g-node", 18420.0, raw_zero_pack),
        )
        conn.commit()
    finally:
        conn.close()

    db_ro = Database(db_path, read_only=True)
    try:
        report = analyze_parked_power(db_ro, vin=TEST_VIN, days=14)
        # First pair has volt_12v=0.0 (not 14.2) -> dcdc_on inferred False -> not an episode.
        # Second pair has pack_volt=0.0 (not 600.0) -> avg_kw=0.0 (12v_topup, not awake_load).
        assert report["episode_count"] == 1
        ep = report["episodes"][0]
        assert ep["avg_kw"] == 0.0
        assert ep["kind"] == "12v_topup"
        assert ep["est_hv_kwh"] == 0.0
    finally:
        db_ro.close()


def test_power_audit_never_touches_private_conn() -> None:
    source = inspect.getsource(power_audit)
    tree = ast.parse(source)
    offenders = [
        node.lineno
        for node in ast.walk(tree)
        if isinstance(node, ast.Attribute) and node.attr == "_conn"
    ]
    assert offenders == []
