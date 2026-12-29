"""Deterministic synthetic telemetry generator (``xpengmate demo-db``).

Populates a self-contained SQLite database with realistic, 100% synthetic
telemetry (vehicles, states, trips, tracks, charging sessions/curves, energy
reports, local BMS/12V/T4G samples, and 150-cell GB/T 32960 snapshots) so new
users can explore ``/``, ``/live``, ``/bms``, ``/bms/diff``, Grafana, and Home
Assistant in seconds without credentials.

Pure Python standard library only.
"""

from __future__ import annotations

import math
import random
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List

from .models import ChargingSnapshot, EnergyReport, TimestampUnit, Trip, Vehicle, VehicleState
from .storage import Database

__all__ = ["DEFAULT_DEMO_VIN", "generate_demo_db"]

DEFAULT_DEMO_VIN = "XPENGDEMO00000001"


def generate_demo_db(
    db_path: Path,
    *,
    days: int = 30,
    seed: int = 20261229,
    vin: str = DEFAULT_DEMO_VIN,
    now_ts: float | None = None,
) -> Dict[str, Any]:
    """Generate a deterministic synthetic telemetry SQLite database."""
    days = max(3, min(365, int(days)))
    rng = random.Random(seed)
    now = float(now_ts) if now_ts is not None else time.time()
    start_ts = now - days * 86400.0

    target = Path(db_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    db = Database(target)

    states_written = 0
    trips_written = 0
    charges_written = 0
    bms_written = 0
    cell_snaps_written = 0

    try:
        odo = 18_420.0
        soc = 78.0
        full_range_base = 560.0

        db.upsert_vehicle(
            Vehicle(
                vin=vin,
                vehicle_type_code="F30",
                vehicle_type_name="G6 755 Max (Demo)",
                plate_no=None,
                total_mileage=odo,
                raw={"source": "demo-db", "synthetic": True},
            )
        )

        trip_id = 1000
        # Walk day by day
        for day_idx in range(days):
            day_start = start_ts + day_idx * 86400.0
            day_dt = datetime.fromtimestamp(day_start, tz=timezone.utc)
            date_str = day_dt.strftime("%Y-%m-%d")

            # Ambient temp swings gently across the window (-2°C to 26°C)
            ambient_c = round(12.0 + 11.0 * math.sin((day_idx / max(1, days)) * 2.0 * math.pi), 1)
            temp_factor = 0.84 if ambient_c < 2.0 else (0.93 if ambient_c < 12.0 else 1.0)
            eff_full_range = full_range_base * temp_factor

            # 1) Parked overnight states (demonstrates vampire drain + 12V resting / DC-DC cycle)
            sentry_on = (day_idx % 4 == 0)
            park_drain_per_step = 0.35 if sentry_on else 0.08
            for step in range(4):
                ts = day_start + step * 7200.0
                soc = max(18.0, soc - park_drain_per_step)
                avail = round(eff_full_range * (soc / 100.0), 1)
                db.add_state(
                    vin,
                    VehicleState(
                        total_mileage=round(odo, 1),
                        available_distance=avail,
                        range_type=1,
                        battery_soc=round(soc, 1),
                        fast_charge_port_status=0,
                        driver_door_lock_st=1,
                        hvac_on=0,
                        latitude=round(0.1 + rng.uniform(-2, 2) * 1e-4, 6),
                        longitude=round(0.2 + rng.uniform(-2, 2) * 1e-4, 6),
                        raw={
                            "source": "demo-db",
                            "instant": {
                                "hvac": {"hvac_inner_temp_float": round(ambient_c + 2.0, 1)},
                                "door": {"driver_door_ajar_st": 0, "trunk_ajar_st_new": 1},
                                "ext": {"sentinel_mode_sensitivity": 2 if sentry_on else 0},
                            },
                        },
                    ),
                    observed_at=ts,
                )
                states_written += 1

                # Tire reading once per day
                if step == 0:
                    db.add_tire_reading(
                        vin,
                        {
                            "tire_fl": round(250.0 + rng.uniform(-3.0, 3.0), 1),
                            "tire_fr": round(249.0 + rng.uniform(-3.0, 3.0), 1),
                            "tire_rl": round(252.0 + rng.uniform(-3.0, 3.0), 1),
                            "tire_rr": round(251.0 + rng.uniform(-3.0, 3.0), 1),
                        },
                        observed_at=ts,
                    )

                # Local BMS / T4G sample (12V resting -> periodic DC-DC top-up sawtooth)
                dcdc_on = (step == 2 and day_idx % 2 == 0)
                v12 = 14.15 if dcdc_on else round(12.65 - step * 0.14 + rng.uniform(-0.04, 0.04), 2)
                pack_v = round(510.0 + soc * 1.18, 1)
                cell_diff = int(16 + (day_idx % 9) + (6 if soc < 30 else 0))
                inserted, _ = db.add_local_bms_sample(
                    vin,
                    {
                        "source": "xp-t4g-node",
                        "odometer_km": round(odo, 1),
                        "soc_hv": round(soc, 1),
                        "soh_display": 100.0,
                        "soh_calc": 99.6,
                        "soh_nvm": round(99.0 - day_idx * 0.004, 2),
                        "cell_max_mv": int(pack_v * 1000 / 150 + cell_diff / 2),
                        "cell_min_mv": int(pack_v * 1000 / 150 - cell_diff / 2),
                        "cell_diff_mv": cell_diff,
                        "temp_max_c": round(ambient_c + 4.0, 1),
                        "temp_min_c": round(ambient_c + 1.0, 1),
                        "pack_volt": pack_v,
                        "pack_current": 0.2,
                        "insulation_kohm": 18_500 - day_idx * 15,
                        "volt_12v": v12,
                        "soc_12v": 86 if dcdc_on else max(68, 82 - step * 3),
                        "emmc_life": 10,
                        "dtc_active_count": 0,
                        "raw": {
                            "source": "xp-t4g-node",
                            "dcdc_on": dcdc_on,
                            "cdcu_awake": step == 3,
                            "t4g_rsrp": int(-88 + rng.randint(-6, 4)),
                            "t4g_temp_c": round(ambient_c + 14.0, 1),
                            "alarm_level": 0,
                        },
                    },
                    observed_at=ts,
                    min_interval_s=0.0,
                    force=True,
                )
                if inserted:
                    bms_written += 1

            # 2) Daily commute trip + track points
            drive_km = round(rng.uniform(22.0, 58.0), 1)
            drive_start = day_start + 9 * 3600.0
            drive_dur_s = int(drive_km / rng.uniform(34.0, 55.0) * 3600.0)
            drive_end = drive_start + drive_dur_s
            assisted_km = round(drive_km * rng.uniform(0.45, 0.78), 1)
            energy_per_km = round(rng.uniform(0.135, 0.175) / temp_factor, 3)

            trip_id += 1
            pts = []
            for seq in range(24):
                theta = (seq / 23.0) * math.pi
                lat = 0.1 + 0.045 * math.sin(theta) + (day_idx % 3) * 0.002
                lon = 0.2 + 0.060 * (seq / 23.0)
                pts.append({"x": round(lon, 6), "y": round(lat, 6)})
            trip_obj = Trip.from_payload(
                {
                    "tripId": trip_id,
                    "startTs": int(drive_start * 1000),
                    "endTs": int(drive_end * 1000),
                    "tripDuration": drive_dur_s * 1000,
                    "driveMileage": drive_km,
                    "avgSpeed": round(drive_km / max(0.1, drive_dur_s / 3600.0), 1),
                    "maxSpeed": round(rng.uniform(82.0, 118.0), 1),
                    "avgEnergyPowerByDistance": energy_per_km,
                    "accLccMileage": round(assisted_km * 0.35, 1),
                    "adMileage": round(assisted_km * 0.65, 1),
                    "startLocation": "Home Zone",
                    "endLocation": "Office Park",
                }
            )
            trip_obj.track_points = pts
            db.upsert_trip(vin, trip_obj, detail=True)
            trips_written += 1

            odo += drive_km
            soc_used = (drive_km * energy_per_km / 87.5) * 100.0
            soc = max(14.0, soc - soc_used)

            db.add_state(
                vin,
                VehicleState(
                    total_mileage=round(odo, 1),
                    available_distance=round(eff_full_range * (soc / 100.0), 1),
                    range_type=1,
                    battery_soc=round(soc, 1),
                    fast_charge_port_status=0,
                    driver_door_lock_st=1,
                    hvac_on=1 if ambient_c < 8.0 or ambient_c > 24.0 else 0,
                    latitude=0.14,
                    longitude=0.26,
                    raw={
                        "source": "demo-db",
                        "instant": {
                            "hvac": {"hvac_inner_temp_float": round(ambient_c + 6.0, 1)},
                            "ext": {"sentinel_mode_sensitivity": 0},
                        },
                    },
                ),
                observed_at=drive_end,
            )
            states_written += 1

            # 3) Fast charging session whenever SOC drops below 35%
            if soc < 35.0:
                chg_start = drive_end + 1800.0
                start_soc = round(soc, 1)
                target_soc = 88.0 if day_idx % 2 == 0 else 80.0
                sid = db.open_charging_session(vin, chg_start, start_soc)
                peak_kw = 0.0
                cur_soc = start_soc
                sample_t = chg_start
                while cur_soc < target_soc:
                    # Realistic 800V DC fast-charge taper curve
                    if cur_soc < 50.0:
                        kw = round(rng.uniform(165.0, 215.0), 1)
                    elif cur_soc < 75.0:
                        kw = round(rng.uniform(95.0, 145.0), 1)
                    else:
                        kw = round(rng.uniform(35.0, 72.0), 1)
                    peak_kw = max(peak_kw, kw)
                    pv = round(530.0 + cur_soc * 1.15, 1)
                    pi = round((kw * 1000.0) / pv, 1)
                    db.add_charging_sample(
                        vin,
                        ChargingSnapshot(
                            ts_ms=int(sample_t * 1000),
                            ts_unit=TimestampUnit.MILLISECONDS,
                            soc=round(cur_soc, 1),
                            power=kw,
                            current=pi,
                            voltage=pv,
                        ),
                        observed_at=sample_t,
                    )
                    cur_soc = min(target_soc, cur_soc + 7.5)
                    sample_t += 180.0
                energy_kwh = round(((target_soc - start_soc) / 100.0) * 87.5, 2)
                db.update_charging_session(
                    sid,
                    soc=target_soc,
                    power=peak_kw,
                    close=True,
                    ended_at=sample_t,
                    raw={"estimated_cost": round(energy_kwh * 0.68, 2), "energy_added_kwh": energy_kwh, "source": "demo-db"},
                )
                soc = target_soc
                charges_written += 1

            # 4) Daily energy report
            db.upsert_energy_report(
                vin,
                date_str,
                EnergyReport.from_payload(
                    {
                        "totalConsumption": round(drive_km * energy_per_km + 1.1, 2),
                        "driveTotalConsumption": round(drive_km * energy_per_km, 2),
                        "parkingTotalConsumption": 1.1,
                        "recycledEnergy": round(drive_km * 0.025, 2),
                    }
                ),
            )

            # 5) Full 150-cell & 36-probe GB/T 32960 snapshots (every 2 days, pair of rest + load for IR)
            if day_idx % 2 == 0 or day_idx == days - 1:
                for load_step, load_i in ((0, 0.0), (1, 45.0 if day_idx % 4 == 0 else -38.0)):
                    snap_ts = drive_end + 600.0 + load_step * 300.0
                    # Pack IR ~ 82 mOhm -> dV = -R * I
                    pack_v_base = 515.0 + soc * 1.18
                    pack_v = round(pack_v_base - 0.082 * load_i, 1)
                    mean_mv = int(round((pack_v * 1000.0) / 150.0))
                    cells: List[int] = []
                    # Slight gradual aging on persistent weak cell #107 across 30 days
                    weak_107_drop = int(16 + (day_idx / max(1, days)) * 10)
                    for idx in range(1, 151):
                        delta = (idx % 7) - 3
                        if idx == 107:
                            delta = -weak_107_drop
                        elif idx == 42:
                            delta = -11
                        elif idx == 12:
                            delta = 9
                        cells.append(mean_mv + delta)
                    probes = [
                        int(round(ambient_c + 3.0 + (p % 4) + (2 if p in (11, 12) else 0)))
                        for p in range(1, 37)
                    ]
                    snap = {
                        "gb_ts": datetime.fromtimestamp(snap_ts, tz=timezone(timedelta(hours=8))).strftime("%Y-%m-%d %H:%M:%S"),
                        "soc_hv": int(round(soc)),
                        "pack_volt": pack_v,
                        "pack_current": load_i,
                        "charging": 1 if load_i < -1.0 else 0,
                        "cell_count": 150,
                        "cell_max_mv": max(cells),
                        "cell_max_idx": cells.index(max(cells)) + 1,
                        "cell_min_mv": min(cells),
                        "cell_min_idx": cells.index(min(cells)) + 1,
                        "cell_diff_mv": max(cells) - min(cells),
                        "cell_mean_mv": round(sum(cells) / len(cells), 2),
                        "cell_std_mv": round(
                            math.sqrt(sum((c - sum(cells) / len(cells)) ** 2 for c in cells) / len(cells)),
                            2,
                        ),
                        "probe_count": 36,
                        "temp_max_c": max(probes),
                        "temp_max_idx": probes.index(max(probes)) + 1,
                        "temp_min_c": min(probes),
                        "temp_min_idx": probes.index(min(probes)) + 1,
                        "cells_mv": cells,
                        "probes_c": probes,
                    }
                    if db.add_gb32960_cell_snapshot(vin, snap, observed_at=snap_ts):
                        cell_snaps_written += 1

        # Refresh final vehicle mileage
        db.upsert_vehicle(
            Vehicle(
                vin=vin,
                vehicle_type_code="F30",
                vehicle_type_name="G6 755 Max (Demo)",
                total_mileage=round(odo, 1),
                raw={"source": "demo-db", "synthetic": True},
            )
        )
    finally:
        db.close()

    return {
        "ok": True,
        "db": str(target),
        "vin": vin,
        "days": days,
        "states": states_written,
        "trips": trips_written,
        "charging_sessions": charges_written,
        "local_bms_samples": bms_written,
        "cell_snapshots": cell_snaps_written,
    }
