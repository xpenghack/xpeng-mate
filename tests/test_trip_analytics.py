"""Tests for ``xpengmate.trip_analytics`` (speed buckets, assisted driving,
recurring commute corridors, summary API, and offline HTML report).
"""

from __future__ import annotations

import ast
import json
import sqlite3
import tempfile
import time
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any, Dict, List, Optional

from xpengmate.demo_data import DEFAULT_DEMO_VIN, generate_demo_db
from xpengmate.models import TimestampUnit, Trip, Vehicle
from xpengmate.storage import Database
from xpengmate.trip_analytics import (
    SPEED_BUCKETS,
    UNKNOWN_UNIT,
    _fmt_duration,
    _render_speed_bar_svg,
    build_trip_analytics_summary,
    cluster_recurring_routes,
    compute_assisted_driving_breakdown,
    compute_speed_efficiency_buckets,
    render_trip_analytics_html,
)

REPO = Path(__file__).resolve().parents[1]
SYNTH_VIN = "TESTVIN001"


def _make_demo(tmp_dir: str) -> Path:
    db_path = Path(tmp_dir) / "demo.db"
    generate_demo_db(db_path, days=30, seed=20261229, now_ts=1_798_500_000.0)
    return db_path


def _make_trip(
    trip_id: int,
    *,
    start_ts_ms: int = 1_798_000_000_000,
    duration_ms: Optional[int] = 1_800_000,
    distance: Any = 30.0,
    assisted: Any = 15.0,
    avg_speed: Any = 50.0,
    energy: Any = 0.16,
    start_location: Optional[str] = None,
    end_location: Optional[str] = None,
    track_points: Optional[List[Dict[str, Any]]] = None,
) -> Trip:
    return Trip(
        trip_id=trip_id,
        start_ts_ms=start_ts_ms,
        start_ts_unit=TimestampUnit.MILLISECONDS,
        end_ts_ms=start_ts_ms + (duration_ms or 0),
        end_ts_unit=TimestampUnit.MILLISECONDS,
        duration_ms=duration_ms,
        drive_mileage=distance,
        ad_mileage=assisted,
        avg_speed=avg_speed,
        max_speed=(avg_speed + 20.0) if isinstance(avg_speed, (int, float)) else None,
        avg_energy_power_by_distance=energy,
        start_location=start_location,
        end_location=end_location,
        track_points=track_points or [],
    )


class TestTripAnalyticsDemoDB(unittest.TestCase):
    def test_demo_db_speed_buckets_and_assisted_and_routes(self):
        with tempfile.TemporaryDirectory() as td:
            db_path = _make_demo(td)
            db = Database(db_path, read_only=True)
            try:
                sb = compute_speed_efficiency_buckets(db, DEFAULT_DEMO_VIN)
                self.assertEqual(sb["total_trips"], 30)
                self.assertEqual(sb["bucketed_trips"], 30)
                self.assertEqual(sb["unbucketed_trips"], 0)
                self.assertEqual(
                    [b["bucket"] for b in sb["buckets"]],
                    [label for label, _, _ in SPEED_BUCKETS],
                )
                self.assertEqual(
                    sum(b["trip_count"] for b in sb["buckets"]), 30
                )
                self.assertEqual(sb["speed_unit"], UNKNOWN_UNIT)
                self.assertEqual(sb["distance_unit"], UNKNOWN_UNIT)
                self.assertEqual(sb["energy_unit"], UNKNOWN_UNIT)
                self.assertIsNotNone(sb["best_efficiency_bucket"])

                # Demo trips run at ~34-55 km/h so 30-60 bucket carries the bulk
                b30_60 = next(b for b in sb["buckets"] if b["bucket"] == "30-60")
                self.assertGreaterEqual(b30_60["trip_count"], 20)
                self.assertGreater(b30_60["total_distance"], 0.0)
                self.assertIsNotNone(b30_60["weighted_energy_per_distance"])
                self.assertIsNotNone(b30_60["avg_assisted_share"])
                self.assertGreater(b30_60["avg_assisted_share"], 0.0)
                self.assertLessEqual(b30_60["avg_assisted_share"], 1.0)

                # Assisted breakdown
                ab = compute_assisted_driving_breakdown(db, DEFAULT_DEMO_VIN)
                self.assertEqual(ab["total_trips"], 30)
                self.assertEqual(ab["classified_trips"], 30)
                self.assertEqual(ab["unclassified_trips"], 0)
                self.assertEqual(
                    ab["high_assisted"]["trip_count"] + ab["low_assisted"]["trip_count"],
                    30,
                )
                self.assertGreater(ab["overall_total_distance"], 0.0)
                self.assertGreater(ab["overall_assisted_distance"], 0.0)
                self.assertIsNotNone(ab["overall_assisted_share"])
                self.assertEqual(len(ab["top_assisted_trips"]), 5)
                top_dists = [t["assisted_distance"] for t in ab["top_assisted_trips"]]
                self.assertEqual(top_dists, sorted(top_dists, reverse=True))

                # Recurring routes: default 500m merges the 3 closely spaced demo tracks
                routes_wide = cluster_recurring_routes(
                    db, DEFAULT_DEMO_VIN, radius_m=500.0, min_trips=2, redact=True
                )
                self.assertEqual(len(routes_wide), 1)
                r1 = routes_wide[0]
                self.assertEqual(r1["label"], "Route #1")
                self.assertEqual(r1["trip_count"], 30)
                self.assertLessEqual(r1["best_consumption"], r1["avg_consumption"])
                self.assertLessEqual(r1["avg_consumption"], r1["worst_consumption"])
                self.assertGreater(r1["avg_duration_ms"], 0.0)

                # Tighter 100m radius splits the 3 demo offsets (~222m apart) cleanly
                routes_tight = cluster_recurring_routes(
                    db, DEFAULT_DEMO_VIN, radius_m=100.0, min_trips=2, redact=True
                )
                self.assertEqual(len(routes_tight), 3)
                self.assertEqual(
                    [r["label"] for r in routes_tight],
                    ["Route #1", "Route #2", "Route #3"],
                )
                self.assertEqual(sum(r["trip_count"] for r in routes_tight), 30)

                # Strict JSON check: no NaN/Inf anywhere
                summary_redacted = build_trip_analytics_summary(db, redact=True)
                raw_json = json.dumps(summary_redacted, allow_nan=False)
                self.assertNotIn(DEFAULT_DEMO_VIN, raw_json)
                self.assertNotIn("Home Zone", raw_json)
                self.assertNotIn("Office Park", raw_json)
                self.assertEqual(summary_redacted["trip_count"], 30)
                self.assertTrue(summary_redacted["redacted"])

                summary_open = build_trip_analytics_summary(db, redact=False)
                self.assertEqual(summary_open["vin"], DEFAULT_DEMO_VIN)
                self.assertFalse(summary_open["redacted"])
                self.assertIn("start_center", summary_open["recurring_routes"][0])
                self.assertIn("end_center", summary_open["recurring_routes"][0])
                self.assertEqual(
                    summary_open["recurring_routes"][0]["label"],
                    "Home Zone -> Office Park",
                )
            finally:
                db.close()

    def test_demo_db_html_rendering_offline_and_redacted(self):
        with tempfile.TemporaryDirectory() as td:
            db_path = _make_demo(td)
            db = Database(db_path, read_only=True)
            try:
                page = render_trip_analytics_html(db)
                self.assertIn("<!doctype html>", page)
                self.assertIn("<svg", page)
                self.assertIn("<rect", page)
                self.assertIn("Route #1", page)
                self.assertIn("30-60", page)
                self.assertNotIn("http://", page)
                self.assertNotIn("https://", page)
                self.assertNotIn(DEFAULT_DEMO_VIN, page)
                self.assertNotIn("Home Zone", page)
                self.assertNotIn("Office Park", page)

                # Extract inline SVG fragment and verify well-formed XML
                svg_start = page.index("<svg")
                svg_end = page.index("</svg>") + len("</svg>")
                svg_root = ET.fromstring(page[svg_start:svg_end])
                self.assertEqual(svg_root.tag, "svg")
            finally:
                db.close()


class TestTripAnalyticsEdgeCases(unittest.TestCase):
    def test_empty_db_and_unknown_vin_graceful(self):
        with tempfile.TemporaryDirectory() as td:
            db = Database(Path(td) / "empty.db")
            try:
                summary = build_trip_analytics_summary(db)
                self.assertIsNone(summary["vin"])
                self.assertEqual(summary["vin_masked"], "UNKNOWN")
                self.assertEqual(summary["trip_count"], 0)
                self.assertEqual(summary["total_distance"], 0.0)
                self.assertIsNone(summary["weighted_consumption"])
                self.assertEqual(len(summary["speed_buckets"]["buckets"]), 5)
                self.assertEqual(summary["recurring_routes"], [])

                page = render_trip_analytics_html(db)
                self.assertIn("暂无包含平均车速与能耗的行程样本", page)
                self.assertIn("暂无高频重复通勤走廊", page)
                self.assertNotIn("http://", page)
                self.assertNotIn("https://", page)

                # Explicit unknown VIN
                sb = compute_speed_efficiency_buckets(db, "MISSINGVIN")
                self.assertEqual(sb["total_trips"], 0)
                ab = compute_assisted_driving_breakdown(db, "MISSINGVIN")
                self.assertEqual(ab["total_trips"], 0)
                self.assertEqual(cluster_recurring_routes(db, "MISSINGVIN"), [])
            finally:
                db.close()

    def test_speed_bucket_boundaries_and_weighted_average(self):
        with tempfile.TemporaryDirectory() as td:
            db = Database(Path(td) / "bounds.db")
            try:
                db.upsert_vehicle(Vehicle(vin=SYNTH_VIN))
                trips = [
                    # <30: boundary 0.0 and 29.9, test weighted vs unweighted
                    _make_trip(1, distance=10.0, assisted=2.0, avg_speed=0.0, energy=0.30),
                    _make_trip(2, distance=90.0, assisted=18.0, avg_speed=29.9, energy=0.10),
                    # 30-60: exact 30.0
                    _make_trip(3, distance=40.0, assisted=20.0, avg_speed=30.0, energy=0.14),
                    # 60-90: exact 60.0
                    _make_trip(4, distance=50.0, assisted=30.0, avg_speed=60.0, energy=0.15),
                    # 90-120: exact 90.0
                    _make_trip(5, distance=60.0, assisted=45.0, avg_speed=90.0, energy=0.18),
                    # 120+: exact 120.0 and 135.0
                    _make_trip(6, distance=80.0, assisted=60.0, avg_speed=120.0, energy=0.22),
                    _make_trip(7, distance=20.0, assisted=10.0, avg_speed=135.0, energy=0.27),
                    # Unbucketed: None and negative speed
                    _make_trip(8, distance=15.0, assisted=5.0, avg_speed=None, energy=0.16),
                    _make_trip(9, distance=15.0, assisted=5.0, avg_speed=-10.0, energy=0.16),
                ]
                for t in trips:
                    db.upsert_trip(SYNTH_VIN, t)

                sb = compute_speed_efficiency_buckets(db, SYNTH_VIN)
                self.assertEqual(sb["total_trips"], 9)
                self.assertEqual(sb["bucketed_trips"], 7)
                self.assertEqual(sb["unbucketed_trips"], 2)

                by_name = {b["bucket"]: b for b in sb["buckets"]}
                self.assertEqual(by_name["<30"]["trip_count"], 2)
                # (10*0.30 + 90*0.10) / 100 = 0.12 vs unweighted 0.20
                self.assertAlmostEqual(
                    by_name["<30"]["weighted_energy_per_distance"], 0.12, places=4
                )
                self.assertAlmostEqual(
                    by_name["<30"]["unweighted_energy_per_distance"], 0.20, places=4
                )
                self.assertAlmostEqual(
                    by_name["<30"]["avg_assisted_share"], 0.20, places=4
                )

                self.assertEqual(by_name["30-60"]["trip_count"], 1)
                self.assertEqual(by_name["60-90"]["trip_count"], 1)
                self.assertEqual(by_name["90-120"]["trip_count"], 1)
                self.assertEqual(by_name["120+"]["trip_count"], 2)
                # (80*0.22 + 20*0.27) / 100 = 0.23
                self.assertAlmostEqual(
                    by_name["120+"]["weighted_energy_per_distance"], 0.23, places=4
                )
                self.assertEqual(sb["best_efficiency_bucket"], "<30")
            finally:
                db.close()

    def test_zero_distance_and_nan_inf_sanitization(self):
        with tempfile.TemporaryDirectory() as td:
            db = Database(Path(td) / "dirty.db")
            try:
                # Deliberately omit upsert_vehicle to verify fallback VIN resolution
                bad_trips = [
                    # Zero distance -> must not cause ZeroDivisionError or pollute assisted classification
                    _make_trip(10, distance=0.0, assisted=0.0, avg_speed=40.0, energy=0.20),
                    # Negative distance
                    _make_trip(11, distance=-5.0, assisted=2.0, avg_speed=40.0, energy=0.20),
                    # NaN & Inf speeds, distances, energies, assisted
                    _make_trip(
                        12,
                        distance=float("inf"),
                        assisted=float("nan"),
                        avg_speed=float("inf"),
                        energy=float("nan"),
                    ),
                    _make_trip(
                        13,
                        distance=25.0,
                        assisted=float("inf"),
                        avg_speed=float("-inf"),
                        energy=float("-inf"),
                    ),
                    # Textual NaN / Infinity values persisted in SQLite REAL columns
                    _make_trip(
                        15,
                        distance="NaN",
                        assisted="Infinity",
                        avg_speed="NaN",
                        energy="Infinity",
                    ),
                    # One clean trip so we verify good rows survive alongside dirty rows
                    _make_trip(14, distance=50.0, assisted=30.0, avg_speed=70.0, energy=0.16),
                ]
                for t in bad_trips:
                    db.upsert_trip(SYNTH_VIN, t)

                summary = build_trip_analytics_summary(db, vin=None, redact=False)
                self.assertEqual(summary["vin"], SYNTH_VIN)
                # Strict JSON serialisation proves zero NaN/Inf survived anywhere
                json.dumps(summary, allow_nan=False)

                sb = summary["speed_buckets"]
                self.assertEqual(sb["total_trips"], 6)
                self.assertEqual(sb["bucketed_trips"], 3)  # trips 10, 11, 14
                self.assertEqual(sb["unbucketed_trips"], 3)  # trips 12, 13, 15

                by_name = {b["bucket"]: b for b in sb["buckets"]}
                # Bucket 30-60 has trips 10 & 11 with <=0 distance -> weighted_energy must be None
                self.assertEqual(by_name["30-60"]["trip_count"], 2)
                self.assertEqual(by_name["30-60"]["total_distance"], 0.0)
                self.assertIsNone(by_name["30-60"]["weighted_energy_per_distance"])
                self.assertIsNone(by_name["30-60"]["avg_assisted_share"])

                # Bucket 60-90 has the clean trip 14
                self.assertEqual(by_name["60-90"]["trip_count"], 1)
                self.assertAlmostEqual(
                    by_name["60-90"]["weighted_energy_per_distance"], 0.16, places=4
                )

                ab = summary["assisted_breakdown"]
                self.assertEqual(ab["classified_trips"], 1)
                self.assertEqual(ab["unclassified_trips"], 5)
                self.assertEqual(ab["high_assisted"]["trip_count"], 1)
                self.assertEqual(ab["low_assisted"]["trip_count"], 0)
                self.assertIsNone(ab["consumption_delta"])
            finally:
                db.close()

    def test_assisted_driving_50_percent_boundary_and_delta(self):
        with tempfile.TemporaryDirectory() as td:
            db = Database(Path(td) / "assist.db")
            try:
                db.upsert_vehicle(Vehicle(vin=SYNTH_VIN))
                # Exact 50% -> high_assisted
                db.upsert_trip(
                    SYNTH_VIN,
                    _make_trip(1, distance=100.0, assisted=50.0, avg_speed=80.0, energy=0.14),
                )
                # 49.9% -> low_assisted
                db.upsert_trip(
                    SYNTH_VIN,
                    _make_trip(2, distance=100.0, assisted=49.9, avg_speed=40.0, energy=0.19),
                )

                ab = compute_assisted_driving_breakdown(db, SYNTH_VIN)
                self.assertEqual(ab["high_assisted"]["trip_count"], 1)
                self.assertEqual(ab["low_assisted"]["trip_count"], 1)
                self.assertAlmostEqual(ab["high_assisted"]["assisted_share"], 0.5, places=4)
                self.assertAlmostEqual(ab["low_assisted"]["assisted_share"], 0.499, places=4)
                # 0.14 - 0.19 = -0.05 (high assisted uses less energy)
                self.assertAlmostEqual(ab["consumption_delta"], -0.05, places=4)
            finally:
                db.close()

    def test_recurring_routes_directionality_invalid_pts_and_redact(self):
        with tempfile.TemporaryDirectory() as td:
            db = Database(Path(td) / "routes.db")
            try:
                db.upsert_vehicle(Vehicle(vin=SYNTH_VIN))
                # Corridor A -> B (2 trips, plus noisy leading/trailing NaN/out-of-range points)
                pts_ab_1 = [
                    {"x": float("nan"), "y": 999.0},
                    {"x": 1.2, "y": 0.5},
                    {"x": 1.25, "y": 0.55},
                    {"x": 1.3, "y": 0.6},
                    {"x": -250.0, "y": float("inf")},
                ]
                pts_ab_2 = [
                    {"x": 1.2 + 0.0005, "y": 0.5 + 0.0005},
                    {"x": 1.3 + 0.0005, "y": 0.6 + 0.0005},
                ]
                # Reverse corridor B -> A (2 trips, distinct energy profile)
                pts_ba_1 = [
                    {"x": 1.3, "y": 0.6},
                    {"x": 1.2, "y": 0.5},
                ]
                pts_ba_2 = [
                    {"x": 1.3 - 0.0004, "y": 0.6 - 0.0004},
                    {"x": 1.2 - 0.0004, "y": 0.5 - 0.0004},
                ]
                # Single-trip outlier & single-point degenerate track
                pts_solo = [{"x": 5.0, "y": 5.0}, {"x": 5.2, "y": 5.2}]
                pts_one = [{"x": 1.2, "y": 0.5}]

                db.upsert_trip(
                    SYNTH_VIN,
                    _make_trip(
                        1,
                        distance=20.0,
                        energy=0.14,
                        duration_ms=1_200_000,
                        start_location="Secret Villa",
                        end_location="Private Office",
                        track_points=pts_ab_1,
                    ),
                )
                db.upsert_trip(
                    SYNTH_VIN,
                    _make_trip(
                        2,
                        distance=22.0,
                        energy=0.18,
                        duration_ms=1_500_000,
                        start_location="Secret Villa",
                        end_location="Private Office",
                        track_points=pts_ab_2,
                    ),
                )
                db.upsert_trip(
                    SYNTH_VIN,
                    _make_trip(
                        3,
                        distance=21.0,
                        energy=0.21,
                        duration_ms=1_400_000,
                        start_location="Private Office",
                        end_location="Secret Villa",
                        track_points=pts_ba_1,
                    ),
                )
                db.upsert_trip(
                    SYNTH_VIN,
                    _make_trip(
                        4,
                        distance=21.0,
                        energy=0.25,
                        duration_ms=1_600_000,
                        start_location="Private Office",
                        end_location="Secret Villa",
                        track_points=pts_ba_2,
                    ),
                )
                db.upsert_trip(
                    SYNTH_VIN,
                    _make_trip(5, distance=40.0, energy=0.17, track_points=pts_solo),
                )
                db.upsert_trip(
                    SYNTH_VIN,
                    _make_trip(6, distance=5.0, energy=0.17, track_points=pts_one),
                )

                redacted = cluster_recurring_routes(
                    db, SYNTH_VIN, radius_m=500.0, min_trips=2, redact=True
                )
                self.assertEqual(len(redacted), 2)
                self.assertEqual([r["label"] for r in redacted], ["Route #1", "Route #2"])

                # Strictly zero coordinate keys or address strings when redact=True
                blob = json.dumps(redacted, allow_nan=False)
                self.assertNotIn("Secret Villa", blob)
                self.assertNotIn("Private Office", blob)
                for route in redacted:
                    self.assertNotIn("start_center", route)
                    self.assertNotIn("end_center", route)
                    self.assertNotIn("start_location", route)
                    self.assertNotIn("end_location", route)

                # Unredacted keeps coordinates and locations
                unredacted = cluster_recurring_routes(
                    db, SYNTH_VIN, radius_m=500.0, min_trips=2, redact=False
                )
                labels = {r["label"] for r in unredacted}
                self.assertEqual(
                    labels,
                    {
                        "Secret Villa -> Private Office",
                        "Private Office -> Secret Villa",
                    },
                )
                for route in unredacted:
                    self.assertIn("start_center", route)
                    self.assertIn("end_center", route)

                # Parameter validation
                with self.assertRaises(ValueError):
                    cluster_recurring_routes(db, SYNTH_VIN, radius_m=0.0)
                with self.assertRaises(ValueError):
                    cluster_recurring_routes(db, SYNTH_VIN, radius_m=float("nan"))
                with self.assertRaises(ValueError):
                    cluster_recurring_routes(db, SYNTH_VIN, min_trips=0)
            finally:
                db.close()

    def test_extreme_float_overflow_guard_and_svg_no_crash(self):
        with tempfile.TemporaryDirectory() as td:
            db = Database(Path(td) / "overflow.db")
            try:
                db.upsert_vehicle(Vehicle(vin=SYNTH_VIN))
                db.upsert_trip(
                    SYNTH_VIN,
                    _make_trip(
                        1,
                        distance=1e200,
                        assisted=1e200,
                        avg_speed=100.0,
                        energy=1e200,
                        track_points=[{"x": 116.397, "y": 39.908}, {"x": 116.45, "y": 39.95}],
                    ),
                )
                db.upsert_trip(
                    SYNTH_VIN,
                    _make_trip(
                        2,
                        distance=1e308,
                        assisted=5e307,
                        avg_speed=100.0,
                        energy=0.20,
                        track_points=[{"x": 116.397, "y": 39.908}, {"x": 116.45, "y": 39.95}],
                    ),
                )
                db.upsert_trip(
                    SYNTH_VIN,
                    _make_trip(
                        3,
                        distance=30.0,
                        assisted=15.0,
                        avg_speed=70.0,
                        energy=0.16,
                    ),
                )

                summary = build_trip_analytics_summary(db, vin=SYNTH_VIN)
                # Strict JSON serialisation proves zero inf/nan values anywhere
                json.dumps(summary, allow_nan=False)

                page = render_trip_analytics_html(db, vin=SYNTH_VIN)
                svg_start = page.index("<svg")
                svg_end = page.index("</svg>") + len("</svg>")
                svg_root = ET.fromstring(page[svg_start:svg_end])
                self.assertEqual(svg_root.tag, "svg")

                # Direct extreme-float SVG render must never raise OverflowError
                svg_extreme = _render_speed_bar_svg(
                    [
                        {
                            "bucket": "90-120",
                            "trip_count": 1,
                            "weighted_energy_per_distance": 1e308,
                        }
                    ]
                )
                ET.fromstring(svg_extreme)
            finally:
                db.close()

    def test_fmt_duration_carry_and_invalid_inputs(self):
        self.assertEqual(_fmt_duration(7_176_000), "2h 00m*")
        self.assertEqual(_fmt_duration(3_576_000), "1h 00m*")
        self.assertEqual(_fmt_duration(3_600_000), "1h 00m*")
        self.assertEqual(_fmt_duration(5_400_000), "1h 30m*")
        self.assertEqual(_fmt_duration(1_800_000), "30.0 min*")
        self.assertEqual(_fmt_duration(None), "—")
        self.assertEqual(_fmt_duration(float("nan")), "—")
        self.assertEqual(_fmt_duration(-100.0), "—")

    def test_energy_trip_count_matches_unweighted_on_zero_distance(self):
        with tempfile.TemporaryDirectory() as td:
            db = Database(Path(td) / "zero_dist_energy.db")
            try:
                db.upsert_vehicle(Vehicle(vin=SYNTH_VIN))
                db.upsert_trip(
                    SYNTH_VIN,
                    _make_trip(1, distance=0.0, assisted=0.0, avg_speed=40.0, energy=0.22),
                )
                db.upsert_trip(
                    SYNTH_VIN,
                    _make_trip(2, distance=None, assisted=None, avg_speed=45.0, energy=0.25),
                )
                sb = compute_speed_efficiency_buckets(db, SYNTH_VIN)
                b30_60 = next(b for b in sb["buckets"] if b["bucket"] == "30-60")
                self.assertEqual(b30_60["trip_count"], 2)
                self.assertEqual(b30_60["energy_trip_count"], 0)
                self.assertIsNone(b30_60["weighted_energy_per_distance"])
                self.assertIsNone(b30_60["unweighted_energy_per_distance"])

                # Adding one valid positive-distance trip updates both consistently
                db.upsert_trip(
                    SYNTH_VIN,
                    _make_trip(3, distance=25.0, assisted=10.0, avg_speed=42.0, energy=0.15),
                )
                sb2 = compute_speed_efficiency_buckets(db, SYNTH_VIN)
                b30_60_2 = next(b for b in sb2["buckets"] if b["bucket"] == "30-60")
                self.assertEqual(b30_60_2["energy_trip_count"], 1)
                self.assertAlmostEqual(b30_60_2["weighted_energy_per_distance"], 0.15, places=4)
                self.assertAlmostEqual(b30_60_2["unweighted_energy_per_distance"], 0.15, places=4)
            finally:
                db.close()

    def test_assisted_distance_exceeding_distance_capped_to_100_percent(self):
        with tempfile.TemporaryDirectory() as td:
            db = Database(Path(td) / "over_assisted.db")
            try:
                db.upsert_vehicle(Vehicle(vin=SYNTH_VIN))
                pts = [{"x": 116.397, "y": 39.908}, {"x": 116.450, "y": 39.950}]
                db.upsert_trip(
                    SYNTH_VIN,
                    _make_trip(1, distance=20.0, assisted=21.5, avg_speed=80.0, energy=0.15, track_points=pts),
                )
                db.upsert_trip(
                    SYNTH_VIN,
                    _make_trip(2, distance=20.0, assisted=22.0, avg_speed=82.0, energy=0.16, track_points=pts),
                )

                summary = build_trip_analytics_summary(db, vin=SYNTH_VIN)
                b60_90 = next(
                    b for b in summary["speed_buckets"]["buckets"] if b["bucket"] == "60-90"
                )
                self.assertLessEqual(b60_90["avg_assisted_share"], 1.0)
                self.assertAlmostEqual(b60_90["avg_assisted_share"], 1.0, places=4)

                ab = summary["assisted_breakdown"]
                self.assertAlmostEqual(ab["overall_assisted_share"], 1.0, places=4)
                self.assertAlmostEqual(ab["high_assisted"]["assisted_share"], 1.0, places=4)
                self.assertAlmostEqual(ab["high_assisted"]["assisted_distance"], 40.0, places=2)
                for tr in ab["top_assisted_trips"]:
                    self.assertLessEqual(tr["assisted_share"], 1.0)
                    self.assertLessEqual(tr["assisted_distance"], tr["distance"])

                self.assertEqual(len(summary["recurring_routes"]), 1)
                self.assertAlmostEqual(
                    summary["recurring_routes"][0]["avg_assisted_share"], 1.0, places=4
                )

                page = render_trip_analytics_html(db, vin=SYNTH_VIN)
                self.assertIn("100.0%", page)
                self.assertNotIn("107.5%", page)
                self.assertNotIn("110.0%", page)
            finally:
                db.close()

    def test_spatial_grid_mid_latitude_and_antimeridian_accuracy(self):
        with tempfile.TemporaryDirectory() as td:
            db = Database(Path(td) / "grid_geo.db")
            try:
                db.upsert_vehicle(Vehicle(vin=SYNTH_VIN))
                # Beijing (~40N): 0.004 deg lon is ~341m (<500m), even though 0.004 > cell_lat at ~400m
                db.upsert_trip(
                    SYNTH_VIN,
                    _make_trip(
                        1,
                        track_points=[{"x": 116.3970, "y": 39.9080}, {"x": 116.4500, "y": 39.9500}],
                    ),
                )
                db.upsert_trip(
                    SYNTH_VIN,
                    _make_trip(
                        2,
                        track_points=[{"x": 116.4010, "y": 39.9080}, {"x": 116.4540, "y": 39.9500}],
                    ),
                )
                # Antimeridian crossing: +179.999 and -179.999 at equator (~222m apart)
                db.upsert_trip(
                    SYNTH_VIN,
                    _make_trip(
                        3,
                        track_points=[{"x": 179.9990, "y": 0.0}, {"x": 179.9500, "y": 0.05}],
                    ),
                )
                db.upsert_trip(
                    SYNTH_VIN,
                    _make_trip(
                        4,
                        track_points=[{"x": -179.9990, "y": 0.0}, {"x": 179.9505, "y": 0.05}],
                    ),
                )

                routes = cluster_recurring_routes(
                    db, SYNTH_VIN, radius_m=500.0, min_trips=2, redact=True
                )
                self.assertEqual(len(routes), 2)
                tid_sets = {tuple(r["trip_ids"]) for r in routes}
                self.assertEqual(tid_sets, {(1, 2), (3, 4)})
            finally:
                db.close()

    def test_5000_trips_1500_corridors_performance(self):
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "perf5k.db"
            db = Database(db_path)
            db.upsert_vehicle(Vehicle(vin=SYNTH_VIN))
            db.close()

            # Bulk-insert 5,000 trips x 50 points across 1,500 distinct corridors
            n_trips = 5000
            n_corridors = 1500
            pts_per_trip = 50
            conn = sqlite3.connect(str(db_path))
            try:
                now = 1_798_000_000.0
                trip_rows = []
                pt_rows = []
                for i in range(n_trips):
                    cid = i % n_corridors
                    row_idx = cid // 40
                    col_idx = cid % 40
                    # Corridors spaced ~0.02 deg (~2.2 km) apart; trips within each corridor jittered < 80m
                    jitter = ((i // n_corridors) % 4) * 0.0002
                    s_lat = 30.0 + row_idx * 0.02 + jitter
                    s_lon = 120.0 + col_idx * 0.02 + jitter
                    e_lat = s_lat + 0.05
                    e_lon = s_lon + 0.05
                    tid = i + 1
                    trip_rows.append(
                        (
                            SYNTH_VIN,
                            tid,
                            int((now + i * 600) * 1000),
                            "ms",
                            int((now + i * 600 + 1800) * 1000),
                            "ms",
                            1_800_000,
                            25.0,
                            12.5,
                            55.0,
                            90.0,
                            0.155,
                            None,
                            None,
                            1,
                            now,
                            now,
                            "{}",
                        )
                    )
                    for seq in range(pts_per_trip):
                        frac = seq / (pts_per_trip - 1)
                        pt_rows.append(
                            (
                                SYNTH_VIN,
                                tid,
                                seq,
                                s_lon + (e_lon - s_lon) * frac,
                                s_lat + (e_lat - s_lat) * frac,
                            )
                        )
                conn.executemany(
                    "INSERT INTO trips (vin, trip_id, start_ts_ms, start_ts_unit, "
                    "end_ts_ms, end_ts_unit, duration_ms, distance, assisted_distance, "
                    "avg_speed, max_speed, energy_per_distance, start_location, "
                    "end_location, detail_fetched, first_seen_at, last_seen_at, raw_json) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    trip_rows,
                )
                conn.executemany(
                    "INSERT INTO trip_track_points (vin, trip_id, seq, x, y) VALUES (?,?,?,?,?)",
                    pt_rows,
                )
                conn.commit()
            finally:
                conn.close()

            db_ro = Database(db_path, read_only=True)
            try:
                t_start = time.perf_counter()
                summary = build_trip_analytics_summary(db_ro, vin=SYNTH_VIN, redact=True)
                elapsed = time.perf_counter() - t_start
                self.assertEqual(summary["trip_count"], n_trips)
                self.assertEqual(len(summary["recurring_routes"]), n_corridors)
                self.assertLess(
                    elapsed,
                    1.0,
                    f"5,000 trips x 50 pts (1,500 corridors) took {elapsed:.3f}s (target < 1.0s)",
                )
            finally:
                db_ro.close()

    def test_5000_trips_hub_and_spoke_performance(self):
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "perf5k_hub.db"
            db = Database(db_path)
            db.upsert_vehicle(Vehicle(vin=SYNTH_VIN))
            db.close()

            # All 5,000 trips share the same start (Home) and fan out to 1,500 destinations.
            n_trips = 5000
            n_corridors = 1500
            pts_per_trip = 50
            conn = sqlite3.connect(str(db_path))
            try:
                now = 1_798_000_000.0
                trip_rows = []
                pt_rows = []
                for i in range(n_trips):
                    cid = i % n_corridors
                    row_idx = cid // 40
                    col_idx = cid % 40
                    jitter = ((i // n_corridors) % 4) * 0.0002
                    s_lat = 30.0 + jitter
                    s_lon = 120.0 + jitter
                    e_lat = 30.05 + row_idx * 0.02 + jitter
                    e_lon = 120.05 + col_idx * 0.02 + jitter
                    tid = i + 1
                    trip_rows.append(
                        (
                            SYNTH_VIN,
                            tid,
                            int((now + i * 600) * 1000),
                            "ms",
                            int((now + i * 600 + 1800) * 1000),
                            "ms",
                            1_800_000,
                            25.0,
                            12.5,
                            55.0,
                            90.0,
                            0.155,
                            None,
                            None,
                            1,
                            now,
                            now,
                            "{}",
                        )
                    )
                    for seq in range(pts_per_trip):
                        frac = seq / (pts_per_trip - 1)
                        pt_rows.append(
                            (
                                SYNTH_VIN,
                                tid,
                                seq,
                                s_lon + (e_lon - s_lon) * frac,
                                s_lat + (e_lat - s_lat) * frac,
                            )
                        )
                conn.executemany(
                    "INSERT INTO trips (vin, trip_id, start_ts_ms, start_ts_unit, "
                    "end_ts_ms, end_ts_unit, duration_ms, distance, assisted_distance, "
                    "avg_speed, max_speed, energy_per_distance, start_location, "
                    "end_location, detail_fetched, first_seen_at, last_seen_at, raw_json) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    trip_rows,
                )
                conn.executemany(
                    "INSERT INTO trip_track_points (vin, trip_id, seq, x, y) VALUES (?,?,?,?,?)",
                    pt_rows,
                )
                conn.commit()
            finally:
                conn.close()

            db_ro = Database(db_path, read_only=True)
            try:
                t_start = time.perf_counter()
                summary = build_trip_analytics_summary(db_ro, vin=SYNTH_VIN, redact=True)
                elapsed = time.perf_counter() - t_start
                self.assertEqual(summary["trip_count"], n_trips)
                self.assertEqual(len(summary["recurring_routes"]), n_corridors)
                self.assertLess(
                    elapsed,
                    1.0,
                    f"5,000 hub-and-spoke trips took {elapsed:.3f}s (target < 1.0s)",
                )
            finally:
                db_ro.close()

    def test_public_database_api_only_no_private_conn(self):
        src = (REPO / "src" / "xpengmate" / "trip_analytics.py").read_text(
            encoding="utf-8"
        )
        tree = ast.parse(src)
        for node in ast.walk(tree):
            if isinstance(node, ast.Attribute):
                self.assertNotEqual(
                    node.attr,
                    "_conn",
                    "trip_analytics.py must never access db._conn directly",
                )


if __name__ == "__main__":
    unittest.main()
