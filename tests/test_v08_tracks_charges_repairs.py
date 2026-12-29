"""Tests for v0.8.0: GPX/KML/GeoJSON track exports, fast-charge curve comparison,
HA Repairs health alerts, translation parity, and ``python -m xpengmate``.
"""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
import tempfile
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path
from types import SimpleNamespace

from xpengmate.charge_compare import (
    build_charge_comparison,
    render_charge_compare_html,
)
from xpengmate.cli import main
from xpengmate.demo_data import DEFAULT_DEMO_VIN, generate_demo_db
from xpengmate.server import CloudPiggybackTrigger, dispatch_post_request, dispatch_request
from xpengmate.storage import Database
from xpengmate.track_export import (
    build_trips_geojson,
    render_trips_gpx,
    render_trips_kml,
)

REPO = Path(__file__).resolve().parents[1]


def _load_ha_module(name: str, rel_path: str):
    spec = importlib.util.spec_from_file_location(name, REPO / rel_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


_HA_MODELS = _load_ha_module("_test_ha_models_v08", "custom_components/xpeng_mate/models.py")
_HA_REPAIRS = _load_ha_module("_test_ha_repairs_v08", "custom_components/xpeng_mate/repairs.py")
VehicleStatus = _HA_MODELS.VehicleStatus
ISSUE_GB32960_ALARM = _HA_REPAIRS.ISSUE_GB32960_ALARM
ISSUE_STALE_TELEMETRY = _HA_REPAIRS.ISSUE_STALE_TELEMETRY
evaluate_health_issues = _HA_REPAIRS.evaluate_health_issues


def _make_demo(tmp_dir: str) -> Path:
    db_path = Path(tmp_dir) / "demo.db"
    generate_demo_db(db_path, days=30, seed=20261229, now_ts=1_798_500_000.0)
    return db_path


def _flatten_keys(obj: object, prefix: str = "") -> set[str]:
    keys: set[str] = set()
    if isinstance(obj, dict):
        for k, v in obj.items():
            path = f"{prefix}.{k}" if prefix else str(k)
            keys.add(path)
            keys |= _flatten_keys(v, path)
    return keys


class TestTrackExports(unittest.TestCase):
    def test_geojson_gpx_kml_generation_and_xml_validity(self):
        with tempfile.TemporaryDirectory() as td:
            db_path = _make_demo(td)
            db = Database(db_path, read_only=True)
            try:
                fc = build_trips_geojson(db, DEFAULT_DEMO_VIN)
                self.assertEqual(fc["type"], "FeatureCollection")
                self.assertGreaterEqual(len(fc["features"]), 10)
                first = fc["features"][0]
                self.assertEqual(first["geometry"]["type"], "LineString")
                self.assertGreaterEqual(len(first["geometry"]["coordinates"]), 20)
                first_tid = int(first["properties"]["trip_id"])

                gpx_text = render_trips_gpx(db, DEFAULT_DEMO_VIN, trip_id=first_tid)
                gpx_root = ET.fromstring(gpx_text)
                self.assertTrue(gpx_root.tag.endswith("gpx"))
                trks = [el for el in gpx_root.iter() if el.tag.endswith("trk")]
                pts = [el for el in gpx_root.iter() if el.tag.endswith("trkpt")]
                self.assertEqual(len(trks), 1)
                self.assertGreaterEqual(len(pts), 20)

                kml_text = render_trips_kml(db, DEFAULT_DEMO_VIN, trip_id=first_tid)
                kml_root = ET.fromstring(kml_text)
                self.assertTrue(kml_root.tag.endswith("kml"))
                pms = [el for el in kml_root.iter() if el.tag.endswith("Placemark")]
                self.assertEqual(len(pms), 1)
            finally:
                db.close()

    def test_cli_export_gpx_kml_geojson_and_dataset_guard(self):
        with tempfile.TemporaryDirectory() as td:
            db_path = _make_demo(td)
            for fmt in ("gpx", "kml", "geojson"):
                out_file = Path(td) / f"tracks.{fmt}"
                rc = main(
                    [
                        "--db",
                        str(db_path),
                        "export",
                        "--dataset",
                        "trips",
                        "--format",
                        fmt,
                        "--out",
                        str(out_file),
                    ]
                )
                self.assertEqual(rc, 0, fmt)
                self.assertTrue(out_file.is_file(), fmt)
                self.assertGreater(out_file.stat().st_size, 100, fmt)

            rc_bad = main(
                [
                    "--db",
                    str(db_path),
                    "export",
                    "--dataset",
                    "charging",
                    "--format",
                    "gpx",
                    "--out",
                    str(Path(td) / "bad.gpx"),
                ]
            )
            self.assertEqual(rc_bad, 2)

    def test_server_trip_track_endpoints_and_redact_guard(self):
        with tempfile.TemporaryDirectory() as td:
            db_path = _make_demo(td)
            code, _, body = dispatch_request(db_path, "/api/trips?limit=5", redact=False)
            self.assertEqual(code, 200)
            tid = json.loads(body)["trips"][0]["trip_id"]

            code_gpx, ctype_gpx, body_gpx = dispatch_request(
                db_path, f"/api/trips/{tid}.gpx", redact=False
            )
            self.assertEqual(code_gpx, 200)
            self.assertIn("gpx+xml", ctype_gpx)
            self.assertTrue(ET.fromstring(body_gpx.decode("utf-8")).tag.endswith("gpx"))

            code_kml, ctype_kml, body_kml = dispatch_request(
                db_path, f"/api/trips/{tid}.kml", redact=False
            )
            self.assertEqual(code_kml, 200)
            self.assertIn("kml+xml", ctype_kml)
            self.assertTrue(ET.fromstring(body_kml.decode("utf-8")).tag.endswith("kml"))

            code_geo, ctype_geo, body_geo = dispatch_request(
                db_path, f"/api/trips/{tid}.geojson", redact=False
            )
            self.assertEqual(code_geo, 200)
            self.assertIn("geo+json", ctype_geo)
            fc = json.loads(body_geo)
            self.assertEqual(len(fc["features"]), 1)

            # Redacted mode MUST block GPS track export with 403
            for ext in ("gpx", "kml", "geojson"):
                code_r, _, body_r = dispatch_request(
                    db_path, f"/api/trips/{tid}.{ext}", redact=True
                )
                self.assertEqual(code_r, 403, ext)
                self.assertEqual(json.loads(body_r)["error"], "redacted")

            code_404, _, _ = dispatch_request(
                db_path, "/api/trips/9999999.gpx", redact=False
            )
            self.assertEqual(code_404, 404)


class TestChargeCompare(unittest.TestCase):
    def test_multi_session_charge_compare_api_and_html(self):
        with tempfile.TemporaryDirectory() as td:
            db_path = _make_demo(td)
            db = Database(db_path, read_only=True)
            try:
                comp = build_charge_comparison(db, limit=6)
                self.assertGreaterEqual(comp["session_count"], 2)
                self.assertIsNotNone(comp["overall_peak_power"])
                self.assertIsNotNone(comp["best_10_80_avg_power"])
                self.assertGreater(comp["overall_peak_power"], 100.0)

                page = render_charge_compare_html(db, limit=6)
                self.assertIn("<svg", page)
                self.assertIn("<polyline", page)
                self.assertNotIn("http://", page)
                self.assertNotIn("https://", page)
                self.assertNotIn(DEFAULT_DEMO_VIN, page)
            finally:
                db.close()

            code_h, ctype_h, body_h = dispatch_request(
                db_path, "/charges/compare", redact=True
            )
            self.assertEqual(code_h, 200)
            self.assertIn("text/html", ctype_h)
            self.assertIn("多段快充曲线对比", body_h.decode("utf-8"))

            code_j, _, body_j = dispatch_request(
                db_path, "/api/charges/compare?limit=5", redact=True
            )
            self.assertEqual(code_j, 200)
            data = json.loads(body_j)
            self.assertTrue(data["ok"])
            self.assertNotEqual(data["comparison"]["vin"], DEFAULT_DEMO_VIN)
            self.assertGreaterEqual(data["comparison"]["session_count"], 2)


class TestHARepairsAndTranslations(unittest.TestCase):
    def test_evaluate_health_issues_stale_and_alarm_and_clear(self):
        now = 1_800_000_000.0
        healthy = VehicleStatus(
            battery_level=72,
            last_update=now - 600.0,
            gb_alarm=False,
            gb_alarm_level=0,
        )
        self.assertEqual(evaluate_health_issues(healthy, now_ts=now), [])

        stale = VehicleStatus(
            battery_level=72,
            last_update=now - 40.5 * 3600.0,
            gb_alarm=False,
            gb_alarm_level=0,
        )
        stale_issues = evaluate_health_issues(stale, now_ts=now)
        self.assertEqual(len(stale_issues), 1)
        self.assertEqual(stale_issues[0].translation_key, ISSUE_STALE_TELEMETRY)
        self.assertEqual(stale_issues[0].placeholders["hours"], "40.5")

        # 18h quiet deep sleep must NOT raise a false stale warning
        deep_sleep = VehicleStatus(
            battery_level=72,
            last_update=now - 18.0 * 3600.0,
            gb_alarm=False,
            gb_alarm_level=0,
        )
        self.assertEqual(evaluate_health_issues(deep_sleep, now_ts=now), [])

        alarm = VehicleStatus(
            battery_level=50,
            last_update=now - 120.0,
            gb_alarm=True,
            gb_alarm_level=2,
        )
        alarm_issues = evaluate_health_issues(alarm, now_ts=now)
        self.assertEqual(len(alarm_issues), 1)
        self.assertEqual(alarm_issues[0].translation_key, ISSUE_GB32960_ALARM)
        self.assertEqual(alarm_issues[0].severity, "error")
        self.assertEqual(alarm_issues[0].placeholders["level"], "2")

        # Empty/offline snapshot with no timestamps should not spuriously warn
        self.assertEqual(evaluate_health_issues(VehicleStatus(), now_ts=now), [])

    def test_ha_translation_key_parity(self):
        base = REPO / "custom_components" / "xpeng_mate"
        strings = json.loads((base / "strings.json").read_text(encoding="utf-8"))
        en = json.loads((base / "translations" / "en.json").read_text(encoding="utf-8"))
        zh = json.loads((base / "translations" / "zh-Hans.json").read_text(encoding="utf-8"))

        keys_strings = _flatten_keys(strings)
        keys_en = _flatten_keys(en)
        keys_zh = _flatten_keys(zh)

        self.assertEqual(keys_strings, keys_en, "strings.json vs translations/en.json mismatch")
        self.assertEqual(keys_strings, keys_zh, "strings.json vs translations/zh-Hans.json mismatch")
        self.assertIn(f"issues.{ISSUE_STALE_TELEMETRY}.title", keys_strings)
        self.assertIn(f"issues.{ISSUE_GB32960_ALARM}.title", keys_strings)

    def test_python_m_xpengmate_entrypoint(self):
        proc = subprocess.run(
            [sys.executable, "-m", "xpengmate", "--version"],
            cwd=REPO,
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertRegex(proc.stdout.strip(), r"^\d+\.\d+\.\d+")


class TestCloudPiggybackAndOnDemandOpenVPN(unittest.TestCase):
    def test_piggyback_ignores_stale_and_respects_cooldowns(self):
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "test.db"
            env_path = Path(td) / "dummy.env"
            env_path.write_text("XPENG_UID=1\n", encoding="utf-8")
            calls: list[int] = []
            trig = CloudPiggybackTrigger(
                db_path,
                env_path,
                park_cooldown_s=7200.0,
                active_cooldown_s=300.0,
                poll_fn=lambda: calls.append(1),
            )
            # Stale heartbeat MUST NEVER trigger
            self.assertFalse(
                trig.maybe_trigger(
                    {"gb_stale": True, "dcdc_on": False, "t4g_event": "bootup"},
                    now_ts=1000.0,
                    background=False,
                )
            )
            self.assertEqual(len(calls), 0)

            # Fresh parked DC-DC wakeup triggers once, then respects 2h cooldown
            fresh_parked = {"gb_stale": False, "dcdc_on": True, "pack_current": 0.4, "t4g_event": "gb_active"}
            self.assertTrue(trig.maybe_trigger(fresh_parked, now_ts=2000.0, background=False))
            self.assertEqual(len(calls), 1)
            self.assertFalse(trig.maybe_trigger(fresh_parked, now_ts=5000.0, background=False))
            self.assertTrue(trig.maybe_trigger(fresh_parked, now_ts=9500.0, background=False))
            self.assertEqual(len(calls), 2)

            # Driving / active uses shorter 5-min cooldown
            driving = {"gb_stale": False, "speed_kmh": 42.0, "pack_current": 25.0}
            self.assertFalse(trig.maybe_trigger(driving, now_ts=9600.0, background=False))
            self.assertTrue(trig.maybe_trigger(driving, now_ts=9850.0, background=False))
            self.assertEqual(len(calls), 3)

    def test_dispatch_post_want_openvpn_and_piggyback_flags(self):
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "test.db"
            flag = Path(td) / "want-ovpn"
            calls: list[int] = []
            trig = CloudPiggybackTrigger(
                db_path,
                Path(td) / "dummy.env",
                park_cooldown_s=7200.0,
                poll_fn=lambda: calls.append(1),
            )
            payload = json.dumps(
                {
                    "vin": "XPENGDEMO00000001",
                    "source": "xp-t4g-node",
                    "gb_stale": True,
                    "soc_hv": 73,
                    "t4g_event": "bootup",
                }
            ).encode("utf-8")

            code, _, body = dispatch_post_request(
                db_path,
                "/api/ingest/local",
                payload,
                allow_local_ingest=True,
                piggyback=trig,
                want_openvpn_file=flag,
            )
            self.assertEqual(code, 200)
            res = json.loads(body)
            self.assertFalse(res["cloud_piggyback_triggered"])
            self.assertFalse(res["want_openvpn"])

            flag.write_text("1", encoding="utf-8")
            code2, _, body2 = dispatch_post_request(
                db_path,
                "/api/ingest/local",
                payload,
                allow_local_ingest=True,
                piggyback=trig,
                want_openvpn_file=flag,
            )
            self.assertEqual(code2, 200)
            res2 = json.loads(body2)
            self.assertTrue(res2["want_openvpn"])


if __name__ == "__main__":
    unittest.main()
