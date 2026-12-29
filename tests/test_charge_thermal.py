"""Tests for 800V charging curve & thermal derating analyzer."""

from __future__ import annotations

import ast
import json
import math
import os
import re
import sys
import tempfile
import unittest
from pathlib import Path

from xpengmate.charge_thermal import (
    CELL_IMBALANCE_DELTA_MV,
    COLD_GATE_TEMP_C,
    DEFAULT_PACK_KWH,
    LIMITING_FACTORS,
    PACK_KWH_LR,
    PACK_KWH_SR,
    STANDARD_WINDOWS,
    STATION_CLASSES,
    THERMAL_CAP_TEMP_C,
    ChargeSample,
    analyze_charging_session,
    analyze_charging_thermal,
    format_charge_thermal_json,
    format_charge_thermal_md,
    render_charge_thermal_html,
    render_charge_thermal_svg,
)
from xpengmate.demo_data import generate_demo_db
from xpengmate.models import ChargingSnapshot, TimestampUnit, Vehicle
from xpengmate.storage import Database

_BASE_TS = 1_700_000_000.0


def _synthetic_vin(suffix: str = "0001") -> str:
    # Assembled dynamically so source never contains a literal 17-char VIN shape.
    return "XPNG" + "TEST00000" + suffix


def _temp_db() -> Database:
    return Database(os.path.join(tempfile.mkdtemp(), "charge_thermal.db"))


def _make_native_800v_samples(base_ts: float = _BASE_TS):
    """Realistic healthy 800V native DCFC curve spanning 8% -> 96% SOC."""
    rows = [
        # (dt_min, soc, kw, volt, curr, tmin, tmax, delta_mv)
        (0.0, 8.0, 210.0, 540.0, 388.9, 23.0, 25.0, 12.0),
        (3.0, 20.0, 235.0, 558.0, 421.1, 25.0, 28.0, 13.0),
        (6.0, 35.0, 225.0, 578.0, 389.3, 28.0, 32.0, 14.0),
        (9.0, 50.0, 195.0, 598.0, 326.1, 31.0, 36.0, 15.0),
        (13.0, 65.0, 150.0, 618.0, 242.7, 33.0, 39.0, 16.0),
        (18.0, 80.0, 105.0, 638.0, 164.6, 35.0, 41.0, 17.0),
        (24.0, 90.0, 55.0, 650.0, 84.6, 35.0, 40.0, 18.0),
        (31.0, 96.0, 28.0, 656.0, 42.7, 34.0, 39.0, 19.0),
    ]
    return [
        {
            "observed_at": base_ts + dt * 60.0,
            "soc": soc,
            "power_kw": kw,
            "voltage_v": v,
            "current_a": a,
            "min_cell_temp_c": tmin,
            "max_cell_temp_c": tmax,
            "delta_mv": dmv,
        }
        for dt, soc, kw, v, a, tmin, tmax, dmv in rows
    ]


class TestWindowInterpolationAndCRate(unittest.TestCase):
    def test_constant_power_exact_window_interpolation(self):
        # Constant 120 kW linear SOC 10% -> 80% over 30 min (t = 0 .. 1800 s)
        samples = [
            {"observed_at": _BASE_TS, "soc": 10.0, "power_kw": 120.0, "voltage_v": 560.0, "current_a": 214.3},
            {"observed_at": _BASE_TS + 900.0, "soc": 45.0, "power_kw": 120.0, "voltage_v": 600.0, "current_a": 200.0},
            {"observed_at": _BASE_TS + 1800.0, "soc": 80.0, "power_kw": 120.0, "voltage_v": 640.0, "current_a": 187.5},
        ]
        res = analyze_charging_session(samples, pack_kwh=PACK_KWH_LR)

        w10 = res["windows"]["10->80%"]
        self.assertTrue(w10["covered"])
        self.assertAlmostEqual(w10["duration_min"], 30.0, places=2)
        self.assertAlmostEqual(w10["avg_kw"], 120.0, places=1)
        self.assertAlmostEqual(w10["energy_kwh"], 60.0, places=3)
        self.assertAlmostEqual(w10["avg_c_rate"], round(120.0 / 87.5, 2), places=2)

        # 20->80% is 60/70 of 30 min = 25.714 min
        w20 = res["windows"]["20->80%"]
        self.assertTrue(w20["covered"])
        self.assertAlmostEqual(w20["duration_min"], 25.71, places=2)
        self.assertAlmostEqual(w20["avg_kw"], 120.0, places=1)

        # 30->80% is 50/70 of 30 min = 21.429 min
        w30 = res["windows"]["30->80%"]
        self.assertTrue(w30["covered"])
        self.assertAlmostEqual(w30["duration_min"], 21.43, places=2)
        self.assertAlmostEqual(w30["avg_kw"], 120.0, places=1)

        # 80->95% not covered
        w80 = res["windows"]["80->95%"]
        self.assertFalse(w80["covered"])
        self.assertIsNone(w80["duration_min"])
        self.assertIsNone(w80["avg_kw"])

    def test_all_four_standard_windows_and_pack_kwh_scaling(self):
        samples = _make_native_800v_samples()
        res_lr = analyze_charging_session(samples, pack_kwh=PACK_KWH_LR)
        res_sr = analyze_charging_session(samples, pack_kwh=PACK_KWH_SR)

        for label, _, _ in STANDARD_WINDOWS:
            self.assertTrue(res_lr["windows"][label]["covered"], label)
            self.assertGreater(res_lr["windows"][label]["duration_min"], 0.0)
            self.assertGreater(res_lr["windows"][label]["avg_kw"], 0.0)

        # 80->95% taper average kW must be significantly lower than 10->80%
        self.assertLess(
            res_lr["windows"]["80->95%"]["avg_kw"],
            res_lr["windows"]["10->80%"]["avg_kw"],
        )
        # Same power on 66 kWh pack yields higher C-rate than 87.5 kWh pack
        self.assertAlmostEqual(res_lr["peak_kw"], 235.0, places=1)
        self.assertAlmostEqual(res_lr["peak_c_rate"], round(235.0 / 87.5, 2), places=2)
        self.assertAlmostEqual(res_sr["peak_c_rate"], round(235.0 / 66.0, 2), places=2)
        self.assertGreater(res_sr["peak_c_rate"], res_lr["peak_c_rate"])

    def test_timestampless_soc_weighted_window_fallback(self):
        samples = [
            {"soc": 10.0, "power_kw": 200.0, "voltage_v": 560.0},
            {"soc": 50.0, "power_kw": 160.0, "voltage_v": 600.0},
            {"soc": 80.0, "power_kw": 100.0, "voltage_v": 635.0},
        ]
        res = analyze_charging_session(samples)
        w10 = res["windows"]["10->80%"]
        self.assertTrue(w10["covered"])
        self.assertIsNone(w10["duration_min"])
        # Exact SOC-weighted trapezoid: ((200+160)/2 * 40 + (160+100)/2 * 30) / 70 = 158.57
        self.assertAlmostEqual(w10["avg_kw"], 158.6, places=1)


class TestStationClassificationAndPlateaus(unittest.TestCase):
    def test_native_800v_healthy_session(self):
        res = analyze_charging_session(_make_native_800v_samples(), pack_kwh=PACK_KWH_LR)
        self.assertEqual(res["station_class"], "dc_800v_native")
        self.assertEqual(res["limiting_factor"], "none")
        self.assertGreaterEqual(res["session_efficiency_score"], 85.0)
        self.assertLessEqual(res["session_efficiency_score"], 100.0)
        self.assertGreaterEqual(res["voltage"]["median_v"], 540.0)

    def test_400v_booster_direct_low_voltage_bus(self):
        samples = [
            {
                "observed_at": _BASE_TS + i * 180.0,
                "soc": 15.0 + i * 10.0,
                "power_kw": 96.0 + (i % 2) * 0.5,
                "voltage_v": 395.0 + i * 3.0,
                "current_a": 240.0,
                "min_cell_temp_c": 24.0 + i,
                "max_cell_temp_c": 27.0 + i,
                "delta_mv": 14.0,
            }
            for i in range(7)
        ]
        res = analyze_charging_session(samples, pack_kwh=PACK_KWH_LR)
        self.assertEqual(res["station_class"], "dc_400v_booster")
        self.assertTrue(res["voltage"]["plateau"]["detected"])
        self.assertTrue(res["current"]["plateau"]["detected"])
        self.assertTrue(res["power_plateau"]["detected"])
        self.assertEqual(res["limiting_factor"], "station_power_cap")
        self.assertLess(res["session_efficiency_score"], 75.0)

    def test_400v_booster_inferred_from_pack_voltage_and_flat_power_shape(self):
        # BMS reports 800V-class pack voltage (550->640V), but rear-motor boost
        # pins power flat at ~95 kW while pack current declines 173A -> 148A.
        samples = []
        for i in range(7):
            v = 550.0 + i * 15.0
            kw = 95.0
            samples.append({
                "observed_at": _BASE_TS + i * 240.0,
                "soc": 15.0 + i * 10.0,
                "power_kw": kw,
                "voltage_v": v,
                "current_a": round((kw * 1000.0) / v, 1),
                "min_cell_temp_c": 26.0 + i * 0.8,
                "max_cell_temp_c": 29.0 + i * 0.9,
                "delta_mv": 15.0,
            })
        res = analyze_charging_session(samples, pack_kwh=PACK_KWH_LR)
        self.assertEqual(res["station_class"], "dc_400v_booster")
        self.assertTrue(res["power_plateau"]["detected"])
        self.assertEqual(res["limiting_factor"], "station_power_cap")

    def test_station_limited_60kw_800v_flat_ceiling(self):
        samples = [
            {
                "observed_at": _BASE_TS + i * 300.0,
                "soc": 15.0 + i * 10.0,
                "power_kw": 60.0,
                "voltage_v": 560.0 + i * 12.0,
                "current_a": round(60000.0 / (560.0 + i * 12.0), 1),
                "min_cell_temp_c": 25.0 + i * 0.6,
                "max_cell_temp_c": 28.0 + i * 0.7,
                "delta_mv": 12.0,
            }
            for i in range(7)
        ]
        res = analyze_charging_session(samples, pack_kwh=PACK_KWH_LR)
        self.assertEqual(res["station_class"], "dc_800v_native")
        self.assertTrue(res["power_plateau"]["detected"])
        self.assertTrue(res["thermal"]["station_cap_detected"])
        self.assertEqual(res["limiting_factor"], "station_power_cap")

    def test_ac_slow_charging_classification(self):
        samples = [
            {
                "observed_at": _BASE_TS + i * 1800.0,
                "soc": 20.0 + i * 10.0,
                "power_kw": 7.0,
                "voltage_v": 570.0 + i * 8.0,
                "current_a": 12.2,
                "min_cell_temp_c": 22.0,
                "max_cell_temp_c": 24.0,
                "delta_mv": 10.0,
            }
            for i in range(6)
        ]
        res = analyze_charging_session(samples, pack_kwh=PACK_KWH_LR)
        self.assertEqual(res["station_class"], "ac_slow")
        self.assertEqual(res["limiting_factor"], "none")
        self.assertGreaterEqual(res["session_efficiency_score"], 80.0)


class TestThermalAndImbalanceAttribution(unittest.TestCase):
    def test_cold_gate_throttling_and_preconditioning_attribution(self):
        # Starts at 4°C (< 15°C), severely throttled then recovers as pack warms
        rows = [
            (0, 15.0, 38.0, 550.0, 69.1, 4.0, 7.0, 18.0),
            (5, 22.0, 52.0, 558.0, 93.2, 8.0, 12.0, 17.0),
            (10, 32.0, 78.0, 570.0, 136.8, 12.5, 16.0, 16.0),
            (15, 45.0, 125.0, 588.0, 212.6, 16.0, 21.0, 15.0),
            (20, 62.0, 138.0, 610.0, 226.2, 20.0, 25.0, 15.0),
            (26, 80.0, 92.0, 635.0, 144.9, 23.0, 28.0, 16.0),
        ]
        samples = [
            ChargeSample(
                soc=soc,
                power_kw=kw,
                observed_at=_BASE_TS + dt * 60.0,
                voltage_v=v,
                current_a=a,
                min_cell_temp_c=tmin,
                max_cell_temp_c=tmax,
                delta_mv=dmv,
            )
            for dt, soc, kw, v, a, tmin, tmax, dmv in rows
        ]
        res = analyze_charging_session(samples, pack_kwh=PACK_KWH_LR)
        th = res["thermal"]
        self.assertTrue(th["cold_gate_detected"])
        self.assertTrue(th["preconditioning_recommended"])
        self.assertLess(th["start_min_temp_c"], COLD_GATE_TEMP_C)
        self.assertAlmostEqual(th["temp_rise_c"], 19.0, places=1)
        self.assertGreater(th["cold_gate_recovery_kw"], 80.0)
        self.assertEqual(res["limiting_factor"], "cold_battery")
        self.assertIn("cold_battery", res["detected_factors"])

    def test_thermal_cap_derating_above_48c(self):
        rows = [
            (0, 12.0, 220.0, 548.0, 401.5, 34.0, 39.0, 14.0),
            (4, 28.0, 230.0, 568.0, 404.9, 39.0, 45.0, 15.0),
            (8, 45.0, 145.0, 592.0, 244.9, 43.0, 48.5, 16.0),
            (13, 60.0, 82.0, 612.0, 134.0, 45.0, 51.2, 18.0),
            (19, 75.0, 65.0, 630.0, 103.2, 46.0, 50.8, 18.0),
        ]
        samples = [
            {
                "observed_at": _BASE_TS + dt * 60.0,
                "soc": soc,
                "power_kw": kw,
                "voltage_v": v,
                "current_a": a,
                "min_cell_temp_c": tmin,
                "max_cell_temp_c": tmax,
                "delta_mv": dmv,
            }
            for dt, soc, kw, v, a, tmin, tmax, dmv in rows
        ]
        res = analyze_charging_session(samples, pack_kwh=PACK_KWH_LR)
        th = res["thermal"]
        self.assertTrue(th["thermal_cap_detected"])
        self.assertGreaterEqual(th["peak_max_temp_c"], THERMAL_CAP_TEMP_C)
        self.assertAlmostEqual(th["soc_at_thermal_cap"], 45.0, places=1)
        self.assertGreater(th["power_drop_pct_at_thermal_cap"], 60.0)
        self.assertEqual(res["limiting_factor"], "thermal_derating")

    def test_cell_imbalance_taper_at_high_soc(self):
        rows = [
            (0, 20.0, 210.0, 558.0, 376.3, 26.0, 29.0, 14.0),
            (4, 40.0, 200.0, 584.0, 342.5, 29.0, 33.0, 16.0),
            (8, 60.0, 165.0, 610.0, 270.5, 31.0, 35.0, 20.0),
            (12, 74.0, 80.0, 630.0, 127.0, 32.0, 36.0, 36.0),
            (17, 85.0, 32.0, 646.0, 49.5, 32.0, 36.0, 48.0),
        ]
        samples = [
            {
                "observed_at": _BASE_TS + dt * 60.0,
                "soc": soc,
                "power_kw": kw,
                "voltage_v": v,
                "current_a": a,
                "min_cell_temp_c": tmin,
                "max_cell_temp_c": tmax,
                "delta_mv": dmv,
            }
            for dt, soc, kw, v, a, tmin, tmax, dmv in rows
        ]
        res = analyze_charging_session(samples, pack_kwh=PACK_KWH_LR)
        th = res["thermal"]
        self.assertTrue(th["cell_imbalance_detected"])
        self.assertGreaterEqual(th["high_soc_max_delta_mv"], CELL_IMBALANCE_DELTA_MV)
        self.assertEqual(res["limiting_factor"], "cell_imbalance")

    def test_low_soc_delta_spike_does_not_trigger_high_soc_imbalance(self):
        samples = [
            {
                "observed_at": _BASE_TS + i * 240.0,
                "soc": soc,
                "power_kw": kw,
                "voltage_v": 560.0 + i * 15.0,
                "current_a": round(kw * 1000.0 / (560.0 + i * 15.0), 1),
                "min_cell_temp_c": 26.0 + i,
                "max_cell_temp_c": 30.0 + i,
                "delta_mv": dmv,
            }
            for i, (soc, kw, dmv) in enumerate([
                (12.0, 210.0, 38.0),  # Low SOC IR sag only
                (35.0, 215.0, 22.0),
                (55.0, 180.0, 16.0),
                (75.0, 125.0, 15.0),
                (85.0, 75.0, 14.0),
            ])
        ]
        res = analyze_charging_session(samples, pack_kwh=PACK_KWH_LR)
        self.assertFalse(res["thermal"]["cell_imbalance_detected"])
        self.assertEqual(res["limiting_factor"], "none")

    def test_high_soc_taper_only_session(self):
        samples = [
            {
                "observed_at": _BASE_TS + i * 300.0,
                "soc": 78.0 + i * 5.0,
                "power_kw": 72.0 - i * 14.0,
                "voltage_v": 635.0 + i * 5.0,
                "current_a": round((72.0 - i * 14.0) * 1000.0 / (635.0 + i * 5.0), 1),
                "min_cell_temp_c": 28.0,
                "max_cell_temp_c": 33.0,
                "delta_mv": 15.0,
            }
            for i in range(5)
        ]
        res = analyze_charging_session(samples, pack_kwh=PACK_KWH_LR)
        self.assertTrue(res["thermal"]["high_soc_taper_detected"])
        self.assertEqual(res["limiting_factor"], "high_soc_taper")

    def test_multi_factor_session_records_all_detected_factors(self):
        samples = [
            {"observed_at": _BASE_TS, "soc": 15.0, "power_kw": 45.0, "voltage_v": 555.0, "current_a": 81.0, "min_cell_temp_c": 6.0, "max_cell_temp_c": 10.0, "delta_mv": 16.0},
            {"observed_at": _BASE_TS + 300.0, "soc": 35.0, "power_kw": 190.0, "voltage_v": 580.0, "current_a": 327.0, "min_cell_temp_c": 26.0, "max_cell_temp_c": 38.0, "delta_mv": 18.0},
            {"observed_at": _BASE_TS + 600.0, "soc": 60.0, "power_kw": 90.0, "voltage_v": 612.0, "current_a": 147.0, "min_cell_temp_c": 41.0, "max_cell_temp_c": 50.5, "delta_mv": 22.0},
            {"observed_at": _BASE_TS + 900.0, "soc": 80.0, "power_kw": 40.0, "voltage_v": 640.0, "current_a": 62.5, "min_cell_temp_c": 43.0, "max_cell_temp_c": 51.0, "delta_mv": 42.0},
        ]
        res = analyze_charging_session(samples, pack_kwh=PACK_KWH_LR)
        self.assertIn("cold_battery", res["detected_factors"])
        self.assertIn("thermal_derating", res["detected_factors"])
        self.assertIn("cell_imbalance", res["detected_factors"])
        self.assertIn(res["limiting_factor"], LIMITING_FACTORS)
        self.assertTrue(0.0 <= res["session_efficiency_score"] <= 100.0)


class TestHardeningAndEdgeCases(unittest.TestCase):
    def test_bool_nan_inf_overflow_strictly_rejected(self):
        # Invalid config arguments raise ValueError
        for bad_pack in (True, False, 0, -10.0, float("nan"), float("inf"), float("-inf"), 10**400, "nan"):
            with self.assertRaises(ValueError):
                analyze_charging_session([], pack_kwh=bad_pack)  # type: ignore[arg-type]

        # Poisoned sample fields never crash or leak NaN/Inf/OverflowError
        poisoned = [
            {"soc": True, "power_kw": 100.0, "observed_at": _BASE_TS},
            {"soc": 20.0, "power_kw": False, "observed_at": _BASE_TS + 10.0},
            {"soc": float("nan"), "power_kw": 100.0, "observed_at": _BASE_TS + 20.0},
            {"soc": 30.0, "power_kw": float("inf"), "observed_at": _BASE_TS + 30.0},
            {"soc": 35.0, "power_kw": -15.0, "observed_at": _BASE_TS + 40.0},
            {"soc": 10**400, "power_kw": 100.0, "observed_at": _BASE_TS + 50.0},
            {
                "soc": 25.0,
                "power_kw": 180.0,
                "observed_at": _BASE_TS + 60.0,
                "voltage_v": True,
                "current_a": float("nan"),
                "min_cell_temp_c": float("inf"),
                "max_cell_temp_c": False,
                "delta_mv": 10**400,
            },
            {
                "soc": 65.0,
                "power_kw": 1e308,  # Extreme finite float: must not OverflowError
                "observed_at": _BASE_TS + 600.0,
                "voltage_v": 1e308,
                "current_a": 1e308,
            },
        ]
        res = analyze_charging_session(poisoned, pack_kwh=PACK_KWH_LR)
        self.assertEqual(res["sample_count"], 2)
        self.assertEqual(res["rejected_sample_count"], 6)
        self.assertTrue(0.0 <= res["session_efficiency_score"] <= 100.0)
        self.assertIn(res["limiting_factor"], LIMITING_FACTORS)
        self.assertIn(res["station_class"], STATION_CLASSES)

        # JSON must serialize cleanly with allow_nan=False
        raw_json = format_charge_thermal_json(res)
        parsed = json.loads(raw_json)
        self.assertEqual(parsed["sample_count"], 2)

        # SVG must stay strictly finite with zero NaN/Inf
        svg = render_charge_thermal_svg(res)
        self.assertIn("<svg", svg)
        self.assertNotIn("nan", svg.lower())
        self.assertNotIn("inf", svg.lower())

    def test_unsorted_and_duplicate_samples_handled_deterministically(self):
        ordered = _make_native_800v_samples()
        shuffled_with_dups = list(reversed(ordered)) + [ordered[2], ordered[2], ordered[5]]

        res_clean = analyze_charging_session(ordered, pack_kwh=PACK_KWH_LR)
        res_messy = analyze_charging_session(shuffled_with_dups, pack_kwh=PACK_KWH_LR)

        self.assertEqual(res_messy["sample_count"], res_clean["sample_count"])
        self.assertEqual(res_messy["duplicate_merged_count"], 3)
        self.assertAlmostEqual(res_messy["peak_kw"], res_clean["peak_kw"], places=1)
        self.assertAlmostEqual(
            res_messy["windows"]["10->80%"]["duration_min"],
            res_clean["windows"]["10->80%"]["duration_min"],
            places=2,
        )
        self.assertAlmostEqual(
            res_messy["windows"]["10->80%"]["avg_kw"],
            res_clean["windows"]["10->80%"]["avg_kw"],
            places=1,
        )

    def test_single_point_empty_and_missing_temp_sessions(self):
        # Empty session
        empty = analyze_charging_session([])
        self.assertEqual(empty["sample_count"], 0)
        self.assertEqual(empty["session_efficiency_score"], 0.0)
        self.assertEqual(empty["station_class"], "unknown")
        self.assertEqual(empty["limiting_factor"], "none")
        self.assertIn("<svg", render_charge_thermal_svg(empty))
        self.assertIn("No charging telemetry samples", render_charge_thermal_svg(empty))

        # Single-point session
        single = analyze_charging_session([
            {"observed_at": _BASE_TS, "soc": 42.0, "power_kw": 175.0, "voltage_v": 585.0}
        ])
        self.assertEqual(single["sample_count"], 1)
        self.assertAlmostEqual(single["peak_kw"], 175.0, places=1)
        self.assertFalse(single["thermal"]["temp_available"])
        self.assertFalse(single["windows"]["10->80%"]["covered"])
        svg_single = render_charge_thermal_svg(single)
        self.assertIn("<circle", svg_single)
        self.assertNotIn("nan", svg_single.lower())

        # Multi-point session without any temperature telemetry
        no_temp = [
            {"observed_at": _BASE_TS + i * 240.0, "soc": 10.0 + i * 14.0, "power_kw": 185.0 - i * 12.0, "voltage_v": 550.0 + i * 16.0}
            for i in range(6)
        ]
        res_nt = analyze_charging_session(no_temp)
        self.assertFalse(res_nt["thermal"]["temp_available"])
        self.assertIsNone(res_nt["thermal"]["start_min_temp_c"])
        self.assertTrue(res_nt["windows"]["10->80%"]["covered"])
        self.assertIn("<polyline", render_charge_thermal_svg(res_nt))

    def test_extreme_timestamps_never_overflow(self):
        samples = [
            {"observed_at": 1e308, "soc": 20.0, "power_kw": 120.0},
            {"observed_at": -500.0, "soc": 50.0, "power_kw": 120.0},
            {"observed_at": True, "soc": 80.0, "power_kw": 120.0},
        ]
        res = analyze_charging_session(
            samples,
            started_at=1e308,
            ended_at=float("inf"),
            reported_peak_kw=float("nan"),
            energy_added_kwh=True,  # type: ignore[arg-type]
        )
        self.assertEqual(res["sample_count"], 3)
        self.assertEqual(res["started_iso"], "")
        self.assertIsNone(res["duration_min"])
        self.assertTrue(res["windows"]["20->80%"]["covered"])
        self.assertAlmostEqual(res["windows"]["20->80%"]["avg_kw"], 120.0, places=1)
        json.loads(format_charge_thermal_json(res))


class TestDatabaseIntegrationAndBoundary(unittest.TestCase):
    def test_db_correlates_charging_samples_with_local_bms(self):
        db = _temp_db()
        self.addCleanup(db.close)
        vin = _synthetic_vin("8001")
        db.upsert_vehicle(
            Vehicle(
                vin=vin,
                vehicle_type_code="F30",
                vehicle_type_name="G6 580 Pro",
                plate_no="粤" + "B" + "99999",
                total_mileage=12000.0,
            )
        )
        sid = db.open_charging_session(vin, _BASE_TS, 12.0)
        self.assertIsNotNone(sid)

        # Insert charging curve + nearby local BMS cold-start samples
        curve = [
            (0, 12.0, 42.0, 545.0, 77.1, 6.0, 9.0, 16),
            (300, 28.0, 88.0, 565.0, 155.8, 12.0, 16.0, 15),
            (600, 50.0, 145.0, 595.0, 243.7, 18.0, 23.0, 15),
            (960, 80.0, 102.0, 635.0, 160.6, 24.0, 29.0, 17),
        ]
        for dt, soc, kw, volt, curr, tmin, tmax, dmv in curve:
            t = _BASE_TS + dt
            db.add_charging_sample(
                vin,
                ChargingSnapshot(
                    ts_ms=int(t * 1000),
                    ts_unit=TimestampUnit.MILLISECONDS,
                    soc=soc,
                    power=kw,
                    current=curr,
                    voltage=volt,
                ),
                observed_at=t,
            )
            db.add_local_bms_sample(
                vin,
                {
                    "source": "xp-t4g-node",
                    "soc_hv": soc,
                    "temp_min_c": tmin,
                    "temp_max_c": tmax,
                    "cell_diff_mv": dmv,
                    "pack_volt": volt,
                    "pack_current": -curr,
                },
                observed_at=t + 20.0,  # Offset within match window
                min_interval_s=0.0,
                force=True,
            )

        db.update_charging_session(
            sid,
            soc=80.0,
            power=145.0,
            close=True,
            ended_at=_BASE_TS + 960.0,
            raw={"energy_added_kwh": 44.9, "station_name": "Secret Mall Charger #4"},
        )

        report = analyze_charging_thermal(db, redact=True)
        # Inferred 66.0 kWh from "G6 580 Pro"
        self.assertAlmostEqual(report["pack_kwh"], PACK_KWH_SR, places=1)
        self.assertEqual(report["session_count"], 1)
        # VIN masked
        self.assertNotIn(vin, report["vin"])
        self.assertEqual(report["vin"], report["vin_masked"])

        sess = report["sessions"][0]
        self.assertTrue(sess["thermal"]["temp_available"])
        self.assertTrue(sess["thermal"]["cold_gate_detected"])
        self.assertEqual(sess["limiting_factor"], "cold_battery")
        self.assertTrue(sess["windows"]["20->80%"]["covered"])

        # Validate invalid DB-level arguments rejected
        with self.assertRaises(ValueError):
            analyze_charging_thermal(db, limit=True)  # type: ignore[arg-type]
        with self.assertRaises(ValueError):
            analyze_charging_thermal(db, bms_match_window_s=float("nan"))

    def test_db_fallback_to_gb32960_and_empty_db(self):
        db = _temp_db()
        self.addCleanup(db.close)

        empty_rep = analyze_charging_thermal(db)
        self.assertEqual(empty_rep["session_count"], 0)
        self.assertEqual(empty_rep["sessions"], [])

        vin = _synthetic_vin("8002")
        db.upsert_vehicle(Vehicle(vin=vin, vehicle_type_name="G6 755 Max"))
        sid = db.open_charging_session(vin, _BASE_TS, 20.0)
        for i, (soc, kw, tmax) in enumerate([(20.0, 210.0, 40.0), (50.0, 120.0, 49.5), (80.0, 75.0, 50.2)]):
            t = _BASE_TS + i * 420.0
            db.add_charging_sample(
                vin,
                ChargingSnapshot(soc=soc, power=kw, voltage=580.0 + i * 25.0, current=kw * 1000.0 / (580.0 + i * 25.0)),
                observed_at=t,
            )
            db.add_gb32960_cell_snapshot(
                vin,
                {
                    "soc_hv": soc,
                    "pack_volt": 580.0 + i * 25.0,
                    "pack_current": -150.0,
                    "temp_min_c": tmax - 4.0,
                    "temp_max_c": tmax,
                    "cell_diff_mv": 15,
                },
                observed_at=t + 10.0,
            )
        db.update_charging_session(sid, soc=80.0, power=210.0, close=True, ended_at=_BASE_TS + 840.0)

        rep = analyze_charging_thermal(db)
        self.assertAlmostEqual(rep["pack_kwh"], PACK_KWH_LR, places=1)
        self.assertTrue(rep["sessions"][0]["thermal"]["thermal_cap_detected"])
        self.assertEqual(rep["sessions"][0]["limiting_factor"], "thermal_derating")

    def test_db_bms_only_session_fallback_and_demo_db_smoke(self):
        db = _temp_db()
        self.addCleanup(db.close)
        vin = _synthetic_vin("8003")
        db.upsert_vehicle(Vehicle(vin=vin, vehicle_type_name="G6 755 Max"))
        sid = db.open_charging_session(vin, _BASE_TS, 20.0)
        for i, (soc, pv, pi) in enumerate([(20.0, 560.0, -320.0), (50.0, 600.0, -280.0), (80.0, 640.0, -160.0)]):
            db.add_local_bms_sample(
                vin,
                {
                    "source": "xp-t4g-node",
                    "soc_hv": soc,
                    "pack_volt": pv,
                    "pack_current": pi,
                    "temp_min_c": 24.0 + i * 3.0,
                    "temp_max_c": 28.0 + i * 3.0,
                    "cell_diff_mv": 15,
                },
                observed_at=_BASE_TS + i * 360.0,
                min_interval_s=0.0,
                force=True,
            )
        db.update_charging_session(sid, soc=80.0, power=180.0, close=True, ended_at=_BASE_TS + 720.0)
        rep = analyze_charging_thermal(db)
        self.assertEqual(rep["sessions"][0]["sample_count"], 3)
        self.assertEqual(rep["sessions"][0]["station_class"], "dc_800v_native")

        # Full end-to-end smoke test against deterministic demo-db
        demo_path = Path(tempfile.mkdtemp()) / "demo.db"
        generate_demo_db(demo_path, days=10, now_ts=_BASE_TS + 864_000.0)
        demo_db = Database(demo_path, read_only=True)
        self.addCleanup(demo_db.close)
        demo_rep = analyze_charging_thermal(demo_db, limit=5, redact=True)
        self.assertGreaterEqual(demo_rep["session_count"], 1)
        demo_json = format_charge_thermal_json(demo_rep, redact=True)
        self.assertEqual(json.loads(demo_json)["session_count"], demo_rep["session_count"])
        demo_svg = render_charge_thermal_svg(demo_rep)
        self.assertIn("<svg", demo_svg)
        self.assertNotIn("nan", demo_svg.lower())
        demo_html = render_charge_thermal_html(demo_db, limit=5)
        self.assertIn("<!doctype html>", demo_html.lower())
        self.assertNotIn("http://", demo_html.lower())
        self.assertNotIn("https://", demo_html.lower())

    def test_charge_thermal_never_touches_private_conn_and_is_pure_stdlib(self):
        src_path = Path(__file__).resolve().parents[1] / "src" / "xpengmate" / "charge_thermal.py"
        tree = ast.parse(src_path.read_text(encoding="utf-8"), filename=str(src_path))
        conn_refs = [
            node.lineno
            for node in ast.walk(tree)
            if isinstance(node, ast.Attribute) and node.attr == "_conn"
        ]
        self.assertEqual(conn_refs, [], f"charge_thermal.py must never access _conn: {conn_refs}")

        stdlib = getattr(sys, "stdlib_module_names", None)
        if stdlib is not None:
            is_stdlib = lambda mod: mod in stdlib
        else:
            import importlib.util
            import sysconfig

            stdlib_dir = os.path.realpath(sysconfig.get_paths()["stdlib"])

            def is_stdlib(mod: str) -> bool:
                if mod == "__future__" or mod in sys.builtin_module_names:
                    return True
                spec = importlib.util.find_spec(mod)
                if spec is None:
                    return False
                origin = getattr(spec, "origin", None)
                if origin in ("built-in", "frozen"):
                    return True
                if not origin:
                    return False
                real = os.path.realpath(origin)
                return real.startswith(stdlib_dir + os.sep) and "site-packages" not in real

        non_stdlib = []
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    top = alias.name.split(".", 1)[0]
                    if not is_stdlib(top):
                        non_stdlib.append(alias.name)
            elif isinstance(node, ast.ImportFrom):
                if node.level == 0 and node.module:
                    top = node.module.split(".", 1)[0]
                    if not is_stdlib(top):
                        non_stdlib.append(node.module)
        self.assertEqual(non_stdlib, [], f"charge_thermal.py must be pure stdlib: {non_stdlib}")


class TestSvgAndRedactedReporting(unittest.TestCase):
    def test_zero_cdn_svg_escaping_and_finite_coords(self):
        samples = _make_native_800v_samples()
        res = analyze_charging_session(samples, vin=_synthetic_vin("9001"), redact=True)
        hostile_title = '<script>alert("xss")</script> & 800V "Test"'
        svg = render_charge_thermal_svg(res, title=hostile_title)

        self.assertTrue(svg.startswith("<svg "))
        self.assertTrue(svg.endswith("</svg>"))
        # Zero external URLs / scripts / inline handlers
        lower = svg.lower()
        for forbidden in ("http://", "https://", "//cdn", "<script", "javascript:", "onerror=", "onload="):
            self.assertNotIn(forbidden, lower)
        # Escaped title present
        self.assertIn("&lt;script&gt;", svg)
        # Both power and temperature polylines rendered
        self.assertGreaterEqual(svg.count("<polyline "), 3)
        # Every coordinate token in polyline points is strictly finite
        for match in re.finditer(r'points="([^"]+)"', svg):
            for pair in match.group(1).split():
                xs, ys = pair.split(",")
                self.assertTrue(math.isfinite(float(xs)))
                self.assertTrue(math.isfinite(float(ys)))

        # Hostile/tampered points and metadata passed directly to SVG renderer
        tampered = {
            "station_class": '<img src=x onerror=alert(1)>',
            "limiting_factor": 'javascript:void(0)',
            "session_efficiency_score": 88.5,
            "points": [
                {"soc": float("nan"), "power_kw": 100.0},
                {"soc": 25.0, "power_kw": float("inf")},
                {"soc": True, "power_kw": 50.0},
                {"soc": 30.0, "power_kw": 150.0, "min_cell_temp_c": float("nan"), "max_cell_temp_c": 35.0},
                {"soc": 70.0, "power_kw": 120.0, "min_cell_temp_c": 30.0, "max_cell_temp_c": 40.0},
            ],
        }
        tampered_svg = render_charge_thermal_svg(tampered)
        self.assertNotIn("<img", tampered_svg)
        self.assertIn("&lt;img", tampered_svg)
        self.assertNotIn("nan", tampered_svg.lower())
        self.assertNotIn("inf", tampered_svg.lower())

    def test_json_markdown_and_html_redaction_strips_pii(self):
        raw_vin = _synthetic_vin("7777")
        plate = "粤" + "A" + "88888"
        lat_v = 31.2304
        lon_v = 121.4737
        station_secret = "Private Underground Garage Bay 12"

        res = analyze_charging_session(
            _make_native_800v_samples(),
            vin=raw_vin,
            redact=False,
        )
        # Inject extra PII fields to verify redactor strips them recursively
        res["plate_no"] = plate
        res["latitude"] = lat_v
        res["longitude"] = lon_v
        res["station_name"] = station_secret
        res["location"] = station_secret

        redacted_json = format_charge_thermal_json(res, redact=True)
        redacted_md = format_charge_thermal_md(res, redact=True)
        redacted_html = render_charge_thermal_html(res)

        for output in (redacted_json, redacted_md, redacted_html):
            self.assertNotIn(raw_vin, output)
            self.assertNotIn(plate, output)
            self.assertNotIn(str(lat_v), output)
            self.assertNotIn(str(lon_v), output)
            self.assertNotIn(station_secret, output)

        # HTML must also be strictly zero-CDN and zero-script
        html_low = redacted_html.lower()
        for forbidden in ("http://", "https://", "<script", "cdn."):
            self.assertNotIn(forbidden, html_low)
        self.assertIn('meta name="referrer" content="no-referrer"', redacted_html)
        self.assertIn("10->80%", redacted_md)
        self.assertIn("80->95%", redacted_md)


if __name__ == "__main__":
    unittest.main()
