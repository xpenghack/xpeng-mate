"""Deep contract tests for ``custom_components/xpeng_mate``.

Standalone-importable WITHOUT ``homeassistant`` installed:
- Pure-Python HA component modules (``const``, ``models``, ``status_merge``,
  ``control_gate``, ``transport``, ``car_link``, ``diagnostics``, ``repairs``)
  are loaded via ``importlib.util.spec_from_file_location`` into an isolated
  private package namespace so running pytest in isolation or as part of the
  full suite never pollutes ``sys.modules``.
- Entity platform modules and ``xpeng_client`` are exercised inside a context
  manager that installs temporary minimal HA stubs and restores ``sys.modules``
  unconditionally on exit.

All fixtures are 100% synthetic (no real VINs, plates, tokens, paths, or GPS
coordinates).
"""

from __future__ import annotations

import ast
import asyncio
import importlib.util
import json
import re
import sqlite3
import sys
import tempfile
import time
import types
import unittest
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from enum import Enum, IntFlag
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from xpengmate.demo_data import DEFAULT_DEMO_VIN, generate_demo_db
from xpengmate.models import VehicleState
from xpengmate.storage import Database

try:
    from enum import StrEnum
except ImportError:  # Python < 3.11

    class StrEnum(str, Enum):
        pass


REPO_ROOT = Path(__file__).resolve().parents[1]
COMPONENT_DIR = REPO_ROOT / "custom_components" / "xpeng_mate"

# ---------------------------------------------------------------------------
# Isolated standalone loader for HA modules that do NOT require homeassistant
# ---------------------------------------------------------------------------
_STANDALONE_PKG = "_xpeng_ha_deep_standalone"


def _load_standalone_pkg() -> dict[str, types.ModuleType]:
    """Load HA pure/standalone modules via spec_from_file_location."""
    pkg = types.ModuleType(_STANDALONE_PKG)
    pkg.__path__ = [str(COMPONENT_DIR)]  # type: ignore[attr-defined]
    pkg.__package__ = _STANDALONE_PKG
    sys.modules[_STANDALONE_PKG] = pkg

    loaded: dict[str, types.ModuleType] = {}
    for mod_name in (
        "const",
        "models",
        "status_merge",
        "control_gate",
        "transport",
        "car_link",
        "diagnostics",
        "repairs",
    ):
        fqname = f"{_STANDALONE_PKG}.{mod_name}"
        spec = importlib.util.spec_from_file_location(
            fqname,
            COMPONENT_DIR / f"{mod_name}.py",
        )
        assert spec is not None and spec.loader is not None, f"missing {mod_name}.py"
        mod = importlib.util.module_from_spec(spec)
        mod.__package__ = _STANDALONE_PKG
        sys.modules[fqname] = mod
        spec.loader.exec_module(mod)
        setattr(pkg, mod_name, mod)
        loaded[mod_name] = mod
    return loaded


_SA = _load_standalone_pkg()
DOMAIN = _SA["const"].DOMAIN
VehicleStatus = _SA["models"].VehicleStatus
merge_status = _SA["status_merge"].merge_status
is_fresh = _SA["status_merge"].is_fresh
dedupe_update = _SA["status_merge"].dedupe_update
dedupe_updates = _SA["status_merge"].dedupe_updates
ControlGate = _SA["control_gate"].ControlGate
COMMAND_IDS = _SA["control_gate"].COMMAND_IDS
CONTROL_ALIASES = _SA["control_gate"]._ALIASES
SqliteBridgeTransport = _SA["transport"].SqliteBridgeTransport
OfflineTransport = _SA["transport"].OfflineTransport
extract_raw_telemetry = _SA["transport"].extract_raw_telemetry
CarLink = _SA["car_link"].CarLink
CommandResult = _SA["car_link"].CommandResult
EXPECT_NONZERO = _SA["car_link"].EXPECT_NONZERO
EXPECT_ZERO = _SA["car_link"].EXPECT_ZERO
EXPECT_TARGET = _SA["car_link"].EXPECT_TARGET
TEMPERATURE_CONFIRM_TOLERANCE = _SA["car_link"].TEMPERATURE_CONFIRM_TOLERANCE
matches_expect = _SA["car_link"].matches_expect
normalize_confirm_value = _SA["car_link"].normalize_confirm_value
TO_REDACT = _SA["diagnostics"].TO_REDACT
redact_diagnostics = _SA["diagnostics"].redact_diagnostics
async_get_config_entry_diagnostics = _SA["diagnostics"].async_get_config_entry_diagnostics
DEFAULT_STALE_HOURS = _SA["repairs"].DEFAULT_STALE_HOURS
ISSUE_STALE_TELEMETRY = _SA["repairs"].ISSUE_STALE_TELEMETRY
ISSUE_GB32960_ALARM = _SA["repairs"].ISSUE_GB32960_ALARM
evaluate_health_issues = _SA["repairs"].evaluate_health_issues


# ---------------------------------------------------------------------------
# Temporary minimal HA stub context for loading entity platforms & xpeng_client
# ---------------------------------------------------------------------------


def _build_ha_stubs() -> dict[str, types.ModuleType]:
    mods: dict[str, types.ModuleType] = {}

    def _mod(name: str) -> types.ModuleType:
        m = types.ModuleType(name)
        m.__path__ = []  # type: ignore[attr-defined]
        mods[name] = m
        return m

    for name in (
        "homeassistant",
        "homeassistant.config_entries",
        "homeassistant.const",
        "homeassistant.core",
        "homeassistant.exceptions",
        "homeassistant.data_entry_flow",
        "homeassistant.helpers",
        "homeassistant.helpers.device_registry",
        "homeassistant.helpers.entity_platform",
        "homeassistant.helpers.issue_registry",
        "homeassistant.helpers.update_coordinator",
        "homeassistant.components",
        "homeassistant.components.sensor",
        "homeassistant.components.binary_sensor",
        "homeassistant.components.device_tracker",
        "homeassistant.components.climate",
        "homeassistant.components.lock",
        "homeassistant.components.switch",
    ):
        _mod(name)

    class _Platform(StrEnum):
        SENSOR = "sensor"
        LOCK = "lock"
        CLIMATE = "climate"
        BINARY_SENSOR = "binary_sensor"
        SWITCH = "switch"
        DEVICE_TRACKER = "device_tracker"

    class _SensorDeviceClass(StrEnum):
        BATTERY = "battery"
        DISTANCE = "distance"
        TEMPERATURE = "temperature"
        POWER = "power"
        DURATION = "duration"
        VOLTAGE = "voltage"
        CURRENT = "current"
        SPEED = "speed"
        SIGNAL_STRENGTH = "signal_strength"

    class _SensorStateClass(StrEnum):
        MEASUREMENT = "measurement"
        TOTAL_INCREASING = "total_increasing"

    class _BinarySensorDeviceClass(StrEnum):
        LOCK = "lock"
        BATTERY_CHARGING = "battery_charging"
        PLUG = "plug"
        OPENING = "opening"
        DOOR = "door"
        WINDOW = "window"
        SAFETY = "safety"
        RUNNING = "running"
        CONNECTIVITY = "connectivity"
        POWER = "power"
        PROBLEM = "problem"

    class _SourceType(StrEnum):
        GPS = "gps"

    class _HVACMode(StrEnum):
        OFF = "off"
        COOL = "cool"
        HEAT = "heat"
        HEAT_COOL = "heat_cool"

    class _ClimateEntityFeature(IntFlag):
        TARGET_TEMPERATURE = 1
        TURN_ON = 128
        TURN_OFF = 256

    class _LockEntityFeature(IntFlag):
        OPEN = 1

    class _IssueSeverity(StrEnum):
        WARNING = "warning"
        ERROR = "error"
        CRITICAL = "critical"

    class _CoordinatorEntity:
        def __init__(self, coordinator=None, *args: Any, **kwargs: Any) -> None:
            self.coordinator = coordinator

    const = mods["homeassistant.const"]
    const.Platform = _Platform
    const.PERCENTAGE = "%"
    const.ATTR_TEMPERATURE = "temperature"
    const.SIGNAL_STRENGTH_DECIBELS_MILLIWATT = "dBm"
    const.UnitOfLength = type("UnitOfLength", (), {"KILOMETERS": "km"})
    const.UnitOfTemperature = type("UnitOfTemperature", (), {"CELSIUS": "°C"})
    const.UnitOfPower = type("UnitOfPower", (), {"KILO_WATT": "kW"})
    const.UnitOfTime = type("UnitOfTime", (), {"MINUTES": "min"})
    const.UnitOfElectricPotential = type(
        "UnitOfElectricPotential", (), {"VOLT": "V", "MILLIVOLT": "mV"}
    )
    const.UnitOfElectricCurrent = type("UnitOfElectricCurrent", (), {"AMPERE": "A"})
    const.UnitOfSpeed = type("UnitOfSpeed", (), {"KILOMETERS_PER_HOUR": "km/h"})

    mods["homeassistant.config_entries"].ConfigEntry = type("ConfigEntry", (), {})
    mods["homeassistant.core"].HomeAssistant = type("HomeAssistant", (), {})
    mods["homeassistant.exceptions"].HomeAssistantError = type(
        "HomeAssistantError", (Exception,), {}
    )
    mods["homeassistant.data_entry_flow"].FlowResult = type("FlowResult", (), {})
    mods["homeassistant.helpers.device_registry"].DeviceInfo = dict
    mods["homeassistant.helpers.entity_platform"].AddEntitiesCallback = type(
        "AddEntitiesCallback", (), {}
    )
    ir_mod = mods["homeassistant.helpers.issue_registry"]
    ir_mod.IssueSeverity = _IssueSeverity
    ir_mod.async_create_issue = lambda *a, **kw: None
    ir_mod.async_delete_issue = lambda *a, **kw: None
    mods["homeassistant.helpers"].issue_registry = ir_mod

    uc = mods["homeassistant.helpers.update_coordinator"]
    uc.DataUpdateCoordinator = type("DataUpdateCoordinator", (), {})
    uc.CoordinatorEntity = _CoordinatorEntity
    uc.UpdateFailed = type("UpdateFailed", (Exception,), {})

    sensor = mods["homeassistant.components.sensor"]
    sensor.SensorDeviceClass = _SensorDeviceClass
    sensor.SensorStateClass = _SensorStateClass
    sensor.SensorEntity = type("SensorEntity", (), {})

    bs = mods["homeassistant.components.binary_sensor"]
    bs.BinarySensorDeviceClass = _BinarySensorDeviceClass
    bs.BinarySensorEntity = type("BinarySensorEntity", (), {})

    dt = mods["homeassistant.components.device_tracker"]
    dt.SourceType = _SourceType
    dt.TrackerEntity = type("TrackerEntity", (), {})

    cl = mods["homeassistant.components.climate"]
    cl.ClimateEntity = type("ClimateEntity", (), {})
    cl.ClimateEntityFeature = _ClimateEntityFeature
    cl.HVACMode = _HVACMode

    lk = mods["homeassistant.components.lock"]
    lk.LockEntity = type("LockEntity", (), {})
    lk.LockEntityFeature = _LockEntityFeature

    sw = mods["homeassistant.components.switch"]
    sw.SwitchEntity = type("SwitchEntity", (), {})

    return mods


@contextmanager
def _with_ha_platforms():
    """Temporarily stub ``homeassistant`` and load the component platforms cleanly."""
    stubs = _build_ha_stubs()
    saved: dict[str, Any] = {}
    pkg_name = "_xpeng_ha_deep_stubbed_pkg"
    prefixes = ("homeassistant", pkg_name)
    for k in list(sys.modules):
        if any(k == p or k.startswith(p + ".") for p in prefixes):
            saved[k] = sys.modules[k]
    try:
        sys.modules.update(stubs)
        pkg = types.ModuleType(pkg_name)
        pkg.__path__ = [str(COMPONENT_DIR)]  # type: ignore[attr-defined]
        pkg.__package__ = pkg_name
        sys.modules[pkg_name] = pkg

        loaded: dict[str, types.ModuleType] = {}
        for mod_name in (
            "const",
            "models",
            "status_merge",
            "control_gate",
            "transport",
            "car_link",
            "entity",
            "xpeng_client",
            "sensor",
            "binary_sensor",
            "climate",
            "lock",
            "switch",
            "device_tracker",
        ):
            fqname = f"{pkg_name}.{mod_name}"
            spec = importlib.util.spec_from_file_location(
                fqname,
                COMPONENT_DIR / f"{mod_name}.py",
            )
            assert spec is not None and spec.loader is not None
            mod = importlib.util.module_from_spec(spec)
            mod.__package__ = pkg_name
            sys.modules[fqname] = mod
            spec.loader.exec_module(mod)
            setattr(pkg, mod_name, mod)
            loaded[mod_name] = mod
        yield loaded
    finally:
        for k in list(sys.modules):
            if any(k == p or k.startswith(p + ".") for p in prefixes):
                sys.modules.pop(k, None)
        sys.modules.update(saved)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _run(coro: Any) -> Any:
    return asyncio.run(coro)


def _flatten_leaf_strings(obj: Any, prefix: str = "") -> dict[str, str]:
    out: dict[str, str] = {}
    if isinstance(obj, dict):
        for k, v in obj.items():
            path = f"{prefix}.{k}" if prefix else str(k)
            if isinstance(v, dict):
                out.update(_flatten_leaf_strings(v, path))
            else:
                out[path] = str(v)
    return out


# ===========================================================================
# 1. SqliteBridgeTransport real SQLite DB loading + all 36 entities + edge cases
# ===========================================================================


class TestSqliteBridgeTransportDeep(unittest.TestCase):
    def test_demo_db_loads_and_refuses_mutating_routes(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "demo.db"
            now = time.time()
            generate_demo_db(db_path, days=4, seed=20261229, now_ts=now)

            transport = SqliteBridgeTransport(db_path, vin=DEFAULT_DEMO_VIN)
            snap = _run(
                transport.request("POST", "/xp-cs-app-boot/app/vehicle/status")
            )

            self.assertEqual(snap["source"], "sqlite")
            self.assertFalse(snap["sendable"])
            self.assertIsNotNone(snap.get("batteryLevel"))
            self.assertIsNotNone(snap.get("remainRange"))
            self.assertIsNotNone(snap.get("total_mileage"))
            self.assertIsNotNone(snap.get("cabin_temp"))
            self.assertIsNotNone(snap.get("pack_voltage"))
            self.assertIsNotNone(snap.get("cell_diff_mv"))
            self.assertIsNotNone(snap.get("battery_temp_max_c"))
            self.assertIsNotNone(snap.get("insulation_kohm"))
            self.assertIsNotNone(snap.get("t4g_rsrp"))
            self.assertIsNotNone(snap.get("t4g_temp_c"))
            self.assertIn("gb_alarm", snap)
            self.assertIn("gb_alarm_level", snap)

            # Mutating control route MUST fail closed
            mut = _run(
                transport.request(
                    "POST",
                    "/xp-cs-app-boot/app/vehicle/control",
                    json_data={"command": "CAR_LOCK"},
                )
            )
            self.assertTrue(mut["dry_run"])
            self.assertEqual(mut["network"], "disabled")
            self.assertFalse(mut["sendable"])

    def test_all_36_entities_populated_from_real_sqlite_db(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "full36.db"
            now = time.time()
            generate_demo_db(db_path, days=3, seed=20261229, now_ts=now - 300.0)

            db = Database(db_path)
            try:
                cloud_raw = {
                    "source": "cloud-st19",
                    "instant": {
                        "odometer": {"total_mileage": 19123.4},
                        "charge": {
                            "charge_gun_status": 1,
                            "time_to_complete_charge_min": 28,
                        },
                        "hvac": {
                            "hvac_temp": 22.5,
                            "hvac_inner_temp_float": 21.8,
                        },
                        "door": {
                            "driver_door_ajar_st": 0,
                            "passenger_door_ajar_st": 0,
                            "rear_left_door_ajar_st": 0,
                            "rear_right_door_ajar_st": 0,
                            "trunk_ajar_st_new": 1,
                        },
                        "window": {
                            "front_left_window_position": 100,
                            "front_right_window_position": 100,
                            "rear_left_window_position": 100,
                            "rear_right_window_position": 100,
                        },
                        "ext": {"sentinel_mode_sensitivity": 2},
                    },
                    "interval": {
                        "charge": {
                            "power": 82.5,
                            "voltage": 642.0,
                            "electricity": 128.5,
                        },
                        "drive": {
                            "coordType": 2,
                            "coordValid": 1,
                            "latitude": 0.114567,
                            "longitude": 0.228901,
                        },
                    },
                }
                db.add_state(
                    DEFAULT_DEMO_VIN,
                    VehicleState(
                        total_mileage=19123.4,
                        available_distance=410.0,
                        range_type=1,
                        battery_soc=74.0,
                        fast_charge_port_status=1,
                        driver_door_lock_st=1,
                        hvac_on=1,
                        latitude=0.111234,
                        longitude=0.222345,
                        raw=cloud_raw,
                    ),
                    observed_at=now - 5.0,
                )
                # Mark charging=1 on latest row and stamp all 4 tire pressures
                with db.transaction() as conn:
                    conn.execute(
                        "UPDATE vehicle_states SET charging = 1 "
                        "WHERE vin = ? AND observed_at = ?",
                        (DEFAULT_DEMO_VIN, now - 5.0),
                    )
                db.add_tire_reading(
                    DEFAULT_DEMO_VIN,
                    {
                        "tire_fl": 250.0,
                        "tire_fr": 249.5,
                        "tire_rl": 252.0,
                        "tire_rr": 251.5,
                    },
                    observed_at=now - 5.0,
                )
                db.add_local_bms_sample(
                    DEFAULT_DEMO_VIN,
                    {
                        "source": "xp-t4g-node",
                        "pack_volt": 642.4,
                        "pack_current": -125.0,
                        "cell_max_mv": 4291,
                        "cell_min_mv": 4273,
                        "cell_diff_mv": 18,
                        "temp_max_c": 31.5,
                        "temp_min_c": 27.0,
                        "insulation_kohm": 19200,
                        "volt_12v": 13.9,
                        "soc_12v": 100,
                        "raw": {
                            "gb_ts": "2026-12-29 09:30:00",
                            "gb_stale": False,
                            "pack_volt": 642.4,
                            "pack_current": -125.0,
                            "pack_power_kw": -80.3,
                            "speed_kmh": 0.0,
                            "dcdc_on": True,
                            "charging": True,
                            "cdcu_awake": True,
                            "volt_12v": 13.9,
                            "soc_12v": 100,
                            "curr_12v": 0.2,
                            "dcdc_out_v": 14.0,
                            "dcdc_out_a": 12,
                            "ebs_error": False,
                            "dcdc_error": False,
                            "motor_temp_c": 36.0,
                            "motor_ctrl_temp_c": 33.5,
                            "t4g_rsrp": -84,
                            "t4g_rssi": -61,
                            "t4g_net_type": 5,
                            "t4g_temp_c": 41.2,
                            "t4g_pa_temp_c": 38.7,
                            "t4g_mem_avail_kb": 184320,
                            "t4g_rmnet5_kb": 4096,
                            "alarm_level": 0,
                            "alarm_flags": 0,
                        },
                    },
                    observed_at=now - 3.0,
                    min_interval_s=0.0,
                    force=True,
                )
            finally:
                db.close()

            with _with_ha_platforms() as ha:
                transport = ha["transport"].SqliteBridgeTransport(
                    db_path, vin=DEFAULT_DEMO_VIN
                )
                client = ha["xpeng_client"].XPengClient(
                    session=None,
                    data_dir=td,
                    transport=transport,
                    require_tokens=False,
                )
                status = _run(client.async_update())

                entry = SimpleNamespace(entry_id="entry_full36", data={}, options={})
                coord = SimpleNamespace(data=status)
                hass = SimpleNamespace(
                    data={
                        ha["const"].DOMAIN: {
                            entry.entry_id: {
                                "client": client,
                                "coordinator": coord,
                            }
                        }
                    }
                )

                collected: list[Any] = []
                for plat in (
                    "sensor",
                    "binary_sensor",
                    "climate",
                    "lock",
                    "switch",
                    "device_tracker",
                ):
                    _run(
                        ha[plat].async_setup_entry(
                            hass, entry, collected.extend
                        )
                    )

                self.assertEqual(len(collected), 39)
                unique_ids = [e._attr_unique_id for e in collected]
                self.assertEqual(len(unique_ids), len(set(unique_ids)))

                # Verify every single one of the 39 entities has a populated value
                for ent in collected:
                    cls_name = type(ent).__name__
                    if hasattr(ent, "native_value"):
                        self.assertIsNotNone(
                            ent.native_value, f"{cls_name}.native_value is None"
                        )
                    elif cls_name == "XPengClimate":
                        self.assertIsNotNone(ent.hvac_mode)
                        self.assertEqual(ent.target_temperature, 22.5)
                        self.assertEqual(ent.current_temperature, 21.8)
                    elif cls_name == "XPengDoorLock":
                        self.assertIs(ent.is_locked, True)
                    elif cls_name == "XPengVehicleTracker":
                        self.assertAlmostEqual(ent.latitude, 0.111234, places=6)
                        self.assertAlmostEqual(ent.longitude, 0.222345, places=6)
                        attrs = ent.extra_state_attributes
                        self.assertAlmostEqual(attrs["gcj02_latitude"], 0.114567, places=6)
                        self.assertAlmostEqual(attrs["gcj02_longitude"], 0.228901, places=6)
                        self.assertIn("last_update", attrs)
                    elif hasattr(ent, "is_on"):
                        self.assertIsNotNone(
                            ent.is_on, f"{cls_name}.is_on is None"
                        )
                    else:
                        self.fail(f"Unhandled entity type: {cls_name}")

    def test_two_minute_staleness_zeroing_age_and_flag(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "stale.db"
            now = time.time()
            db = Database(db_path)
            try:
                db.add_state(
                    DEFAULT_DEMO_VIN,
                    VehicleState(battery_soc=65.0, available_distance=350.0),
                    observed_at=now - 200.0,
                )
                # Case 1: 180s old (> 120s timeout) with active current/power/speed
                db.add_local_bms_sample(
                    DEFAULT_DEMO_VIN,
                    {
                        "pack_volt": 612.3,
                        "pack_current": 48.5,
                        "cell_max_mv": 4100,
                        "cell_min_mv": 4088,
                        "cell_diff_mv": 12,
                        "temp_max_c": 29.0,
                        "temp_min_c": 25.0,
                        "insulation_kohm": 17500,
                        "raw": {
                            "gb_stale": False,
                            "pack_power_kw": 29.7,
                            "speed_kmh": 76.4,
                            "dcdc_on": True,
                            "charging": False,
                            "t4g_rsrp": -90,
                        },
                    },
                    observed_at=now - 180.0,
                    min_interval_s=0.0,
                    force=True,
                )
            finally:
                db.close()

            transport = SqliteBridgeTransport(db_path, vin=DEFAULT_DEMO_VIN)
            snap_old = _run(
                transport.request("POST", "/xp-cs-app-boot/app/vehicle/status")
            )
            self.assertTrue(snap_old["gb_stale"])
            self.assertEqual(snap_old["pack_current"], 0.0)
            self.assertEqual(snap_old["pack_power_kw"], 0.0)
            self.assertEqual(snap_old["vehicle_speed_kmh"], 0.0)
            self.assertIs(snap_old["dcdc_active"], False)
            # Slow/persistent metrics MUST remain intact
            self.assertEqual(snap_old["pack_voltage"], 612.3)
            self.assertEqual(snap_old["cell_diff_mv"], 12)
            self.assertEqual(snap_old["insulation_kohm"], 17500)
            self.assertEqual(snap_old["t4g_rsrp"], -90)

            # Case 2: fresh timestamp (< 120s) but explicit gb_stale=True
            db = Database(db_path)
            try:
                db.add_local_bms_sample(
                    DEFAULT_DEMO_VIN,
                    {
                        "pack_volt": 615.0,
                        "pack_current": 33.0,
                        "raw": {
                            "gb_stale": True,
                            "pack_power_kw": 20.3,
                            "speed_kmh": 55.0,
                            "dcdc_on": True,
                        },
                    },
                    observed_at=now - 5.0,
                    min_interval_s=0.0,
                    force=True,
                )
            finally:
                db.close()

            snap_flagged = _run(
                transport.request("POST", "/xp-cs-app-boot/app/vehicle/status")
            )
            self.assertTrue(snap_flagged["gb_stale"])
            self.assertEqual(snap_flagged["pack_current"], 0.0)
            self.assertEqual(snap_flagged["pack_power_kw"], 0.0)
            self.assertEqual(snap_flagged["vehicle_speed_kmh"], 0.0)
            self.assertIs(snap_flagged["dcdc_active"], False)

            # Case 3: fresh timestamp (< 120s) + gb_stale=False preserves live power/speed
            db = Database(db_path)
            try:
                db.add_local_bms_sample(
                    DEFAULT_DEMO_VIN,
                    {
                        "pack_volt": 620.0,
                        "pack_current": -90.0,
                        "raw": {
                            "gb_stale": False,
                            "speed_kmh": 0.0,
                            "dcdc_on": True,
                            "charging": True,
                        },
                    },
                    observed_at=now - 2.0,
                    min_interval_s=0.0,
                    force=True,
                )
            finally:
                db.close()

            snap_fresh = _run(
                transport.request("POST", "/xp-cs-app-boot/app/vehicle/status")
            )
            self.assertFalse(snap_fresh["gb_stale"])
            self.assertEqual(snap_fresh["pack_current"], -90.0)
            self.assertEqual(snap_fresh["pack_power_kw"], -55.8)
            self.assertEqual(snap_fresh["charge_power_kw"], 55.8)
            self.assertEqual(snap_fresh["charge_voltage"], 620.0)
            self.assertEqual(snap_fresh["charge_current"], 90.0)
            self.assertIs(snap_fresh["dcdc_active"], True)

    def test_sentinel_value_filtering_minus1_701_255(self) -> None:
        # Direct raw telemetry sentinel checks: -1 and 255
        raw_sentinels = {
            "instant": {
                "odometer": {"total_mileage": -1},
                "hvac": {"hvac_inner_temp": -1},
                "charge": {"time_to_complete_charge_min": -1},
                "door": {
                    "driver_door_ajar_st": -1,
                    "passenger_door_ajar_st": 255,
                    "trunk_ajar_st": -1,
                    "trunk_ajar_st_new": 0,
                },
                "window": {
                    "front_left_window_position": 255,
                    "front_right_window_position": 255,
                    "rear_left_window_position": -1,
                    "rear_right_window_position": 101,
                },
                "ext": {"sentinel_mode_sensitivity": -1},
            },
            "interval": {
                "charge": {"power": -1, "charge_rate": -1, "voltage": -1, "electricity": -1}
            },
        }
        extracted = extract_raw_telemetry(raw_sentinels)
        self.assertEqual(extracted, {})

        # Real sub-zero cabin temp via hvac_inner_temp_float MUST be preserved
        winter = extract_raw_telemetry(
            {"instant": {"hvac": {"hvac_inner_temp_float": -1.5, "hvac_inner_temp": -1}}}
        )
        self.assertEqual(winter["cabin_temp"], -1.5)

        # Window mix: 255 sentinel ignored while valid 100 (closed) / 80 (ajar) respected
        win_closed = extract_raw_telemetry(
            {
                "instant": {
                    "window": {
                        "front_left_window_position": 255,
                        "front_right_window_position": 100,
                    }
                }
            }
        )
        self.assertIs(win_closed["windows_open"], False)
        win_open = extract_raw_telemetry(
            {
                "instant": {
                    "window": {
                        "front_left_window_position": 255,
                        "front_right_window_position": 80,
                    }
                }
            }
        )
        self.assertIs(win_open["windows_open"], True)

        # TPMS 701 invalid sentinel filtered at SQLite write boundary & read cleanly
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "tpms701.db"
            db = Database(db_path)
            try:
                now = time.time()
                db.add_state(
                    DEFAULT_DEMO_VIN,
                    VehicleState(battery_soc=80.0, raw=raw_sentinels),
                    observed_at=now,
                )
                db.add_tire_reading(
                    DEFAULT_DEMO_VIN,
                    {
                        "tire_fl": 701,
                        "tire_fr": 248.0,
                        "tire_rl": 701.0,
                        "tire_rr": 251.0,
                    },
                    observed_at=now,
                )
            finally:
                db.close()

            snap = _run(
                SqliteBridgeTransport(db_path, vin=DEFAULT_DEMO_VIN).request(
                    "POST", "/xp-cs-app-boot/app/vehicle/status"
                )
            )
            self.assertNotIn("tire_fl", snap)
            self.assertNotIn("tire_rl", snap)
            self.assertEqual(snap["tire_fr"], 248.0)
            self.assertEqual(snap["tire_rr"], 251.0)
            self.assertNotIn("cabin_temp", snap)
            self.assertNotIn("windows_open", snap)
            self.assertNotIn("doors_open", snap)
            self.assertNotIn("trunk_open", snap)
            self.assertNotIn("sentry_mode", snap)

    def test_missing_empty_and_corrupt_db_fail_closed(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            # 1) Missing file -> fail closed, does NOT create file
            missing = Path(td) / "does_not_exist.db"
            res_missing = _run(
                SqliteBridgeTransport(missing).request(
                    "POST", "/xp-cs-app-boot/app/vehicle/status"
                )
            )
            self.assertEqual(res_missing, {"source": "sqlite", "sendable": False})
            self.assertFalse(missing.exists())

            # 2) Valid SQLite DB with no vehicle_states table
            empty_db = Path(td) / "empty.db"
            sqlite3.connect(empty_db).close()
            res_empty = _run(
                SqliteBridgeTransport(empty_db).request(
                    "POST", "/xp-cs-app-boot/app/vehicle/status"
                )
            )
            self.assertEqual(res_empty, {"source": "sqlite", "sendable": False})

            # 3) Corrupt non-SQLite bytes
            corrupt = Path(td) / "corrupt.db"
            corrupt.write_bytes(b"not a valid sqlite database payload!!!")
            res_corrupt = _run(
                SqliteBridgeTransport(corrupt).request(
                    "POST", "/xp-cs-app-boot/app/vehicle/status"
                )
            )
            self.assertEqual(res_corrupt, {"source": "sqlite", "sendable": False})

            # 4) Valid schema, unmatched VIN filter -> fail closed
            vin_db = Path(td) / "vin_mismatch.db"
            generate_demo_db(vin_db, days=3, seed=1, now_ts=time.time())
            res_no_vin = _run(
                SqliteBridgeTransport(vin_db, vin="XPENGDEMO99999999").request(
                    "POST", "/xp-cs-app-boot/app/vehicle/status"
                )
            )
            self.assertEqual(res_no_vin, {"source": "sqlite", "sendable": False})

    def test_gcj02_vs_wgs84_preservation_and_cloud_backfill(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "coords.db"
            now = time.time()
            db = Database(db_path)
            try:
                # Older cloud st=19 row with distinct WGS-84 and GCJ-02 coordinates
                db.add_state(
                    DEFAULT_DEMO_VIN,
                    VehicleState(
                        battery_soc=60.0,
                        latitude=0.120001,
                        longitude=0.240002,
                        raw={
                            "instant": {
                                "hvac": {"hvac_inner_temp_float": 23.4},
                                "charge": {"charge_gun_status": 1},
                                "ext": {"sentinel_mode_sensitivity": 1},
                            },
                            "interval": {
                                "drive": {
                                    "coordType": 2,
                                    "coordValid": 1,
                                    "latitude": 0.123456,
                                    "longitude": 0.245678,
                                }
                            },
                        },
                    ),
                    observed_at=now - 60.0,
                )
                # Newer local/T4G row without "instant" (simulates T4G ingest)
                db.add_state(
                    DEFAULT_DEMO_VIN,
                    VehicleState(
                        battery_soc=61.0,
                        latitude=0.120001,
                        longitude=0.240002,
                        raw={"source": "xp-t4g-node", "soc_hv": 61.0},
                    ),
                    observed_at=now - 10.0,
                )
            finally:
                db.close()

            snap = _run(
                SqliteBridgeTransport(db_path, vin=DEFAULT_DEMO_VIN).request(
                    "POST", "/xp-cs-app-boot/app/vehicle/status"
                )
            )
            # Newer local SOC wins; WGS-84 stays WGS-84; GCJ-02 + cloud fields backfilled
            self.assertEqual(snap["batteryLevel"], 61.0)
            self.assertAlmostEqual(snap["latitude"], 0.120001, places=6)
            self.assertAlmostEqual(snap["longitude"], 0.240002, places=6)
            self.assertAlmostEqual(snap["gcj02_latitude"], 0.123456, places=6)
            self.assertAlmostEqual(snap["gcj02_longitude"], 0.245678, places=6)
            self.assertEqual(snap["cabin_temp"], 23.4)
            self.assertEqual(snap["plugStatus"], 1)
            self.assertIs(snap["sentry_mode"], True)

            # Invalid coordValid=0 or (0, 0) must NOT emit GCJ-02
            db2_path = Path(td) / "coords_invalid.db"
            db2 = Database(db2_path)
            try:
                db2.add_state(
                    DEFAULT_DEMO_VIN,
                    VehicleState(
                        latitude=0.120001,
                        longitude=0.240002,
                        raw={
                            "instant": {},
                            "interval": {
                                "drive": {
                                    "coordType": 2,
                                    "coordValid": 0,
                                    "latitude": 0.123456,
                                    "longitude": 0.245678,
                                }
                            },
                        },
                    ),
                    observed_at=now,
                )
            finally:
                db2.close()

            snap2 = _run(
                SqliteBridgeTransport(db2_path, vin=DEFAULT_DEMO_VIN).request(
                    "POST", "/xp-cs-app-boot/app/vehicle/status"
                )
            )
            self.assertNotIn("gcj02_latitude", snap2)
            self.assertNotIn("gcj02_longitude", snap2)

    def test_sqlite_observed_at_enables_stale_repair_and_clears_transient_fields(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "stale_e2e.db"
            now = time.time()
            old_ts = now - 40.0 * 3600.0
            db = Database(db_path)
            try:
                db.add_state(
                    DEFAULT_DEMO_VIN,
                    VehicleState(
                        battery_soc=70.0,
                        available_distance=340.0,
                        raw={
                            "instant": {
                                "charge": {"time_to_complete_charge_min": 30},
                            },
                            "interval": {
                                "charge": {"power": 66.0, "electricity": 100.0}
                            },
                        },
                    ),
                    observed_at=old_ts,
                )
            finally:
                db.close()

            with _with_ha_platforms() as ha:
                transport = ha["transport"].SqliteBridgeTransport(
                    db_path, vin=DEFAULT_DEMO_VIN
                )
                client = ha["xpeng_client"].XPengClient(
                    session=None,
                    data_dir=td,
                    transport=transport,
                    require_tokens=False,
                )
                status = _run(client.async_update())
                self.assertAlmostEqual(status.last_update, old_ts, places=2)
                self.assertEqual(status.charge_power_kw, 66.0)
                self.assertEqual(status.charge_minutes_remaining, 30)

                # Repairs >36h stale telemetry MUST now fire in live runtime
                issues = evaluate_health_issues(status, now_ts=now)
                self.assertEqual(len(issues), 1)
                self.assertEqual(issues[0].translation_key, ISSUE_STALE_TELEMETRY)
                self.assertEqual(issues[0].placeholders["hours"], "40.0")

                # If the DB subsequently vanishes, prior last_update is preserved
                # (never overwritten with fresh time.time()) so stale alert persists.
                db_path.unlink()
                status_missing = _run(client.async_update())
                self.assertAlmostEqual(status_missing.last_update, old_ts, places=2)
                issues_after_unlink = evaluate_health_issues(status_missing, now_ts=now)
                self.assertEqual(len(issues_after_unlink), 1)
                self.assertEqual(issues_after_unlink[0].translation_key, ISSUE_STALE_TELEMETRY)

                # Brand-new client against missing DB stays None (no spurious alert)
                fresh_client = ha["xpeng_client"].XPengClient(
                    session=None,
                    data_dir=td,
                    transport=transport,
                    require_tokens=False,
                )
                empty_status = _run(fresh_client.async_update())
                self.assertIsNone(empty_status.last_update)
                self.assertEqual(evaluate_health_issues(empty_status, now_ts=now), [])

                # Subsequent fresh SQLite row without transient charge fields clears them
                db2_path = Path(td) / "transient_clear.db"
                db2 = Database(db2_path)
                try:
                    db2.add_state(
                        DEFAULT_DEMO_VIN,
                        VehicleState(
                            battery_soc=75.0,
                            raw={
                                "instant": {"charge": {"time_to_complete_charge_min": 25}},
                                "interval": {"charge": {"power": 80.0}},
                            },
                        ),
                        observed_at=now - 60.0,
                    )
                finally:
                    db2.close()

                t2 = ha["transport"].SqliteBridgeTransport(db2_path, vin=DEFAULT_DEMO_VIN)
                c2 = ha["xpeng_client"].XPengClient(
                    session=None, data_dir=td, transport=t2, require_tokens=False
                )
                s_chg = _run(c2.async_update())
                self.assertEqual(s_chg.charge_power_kw, 80.0)
                self.assertEqual(s_chg.charge_minutes_remaining, 25)

                db2 = Database(db2_path)
                try:
                    db2.add_state(
                        DEFAULT_DEMO_VIN,
                        VehicleState(
                            battery_soc=80.0,
                            raw={"instant": {"odometer": {"total_mileage": 1000.0}}},
                        ),
                        observed_at=now - 5.0,
                    )
                finally:
                    db2.close()

                s_idle = _run(c2.async_update())
                self.assertEqual(s_idle.battery_level, 80.0)
                self.assertIsNone(s_idle.charge_power_kw)
                self.assertIsNone(s_idle.charge_minutes_remaining)

                # OfflineTransport (no observed_at) still stamps wall-clock last_update
                c_off = ha["xpeng_client"].XPengClient(
                    session=None,
                    data_dir=td,
                    transport=ha["transport"].OfflineTransport(),
                    require_tokens=False,
                )
                s_off = _run(c_off.async_update())
                self.assertIsNotNone(s_off.last_update)
                self.assertLess(abs(s_off.last_update - time.time()), 10.0)

    def test_read_side_tpms_701_and_hvac_temp_sentinel_filtering(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "raw_sentinels.db"
            conn = sqlite3.connect(db_path)
            try:
                conn.execute(
                    """
                    CREATE TABLE vehicle_states (
                        vin TEXT, observed_at REAL, battery_soc REAL,
                        tire_fl REAL, tire_fr REAL, tire_rl REAL, tire_rr REAL,
                        raw_json TEXT
                    )
                    """
                )
                conn.execute(
                    "INSERT INTO vehicle_states VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        DEFAULT_DEMO_VIN,
                        time.time() - 10.0,
                        81.0,
                        701.0,   # invalid TPMS sentinel written directly to SQLite
                        -1.0,    # negative sentinel
                        0.0,     # valid zero reading must be preserved
                        245.5,   # valid kPa reading
                        json.dumps({"instant": {"hvac": {"hvac_temp": -1}}}),
                    ),
                )
                conn.commit()
            finally:
                conn.close()

            snap = _run(
                SqliteBridgeTransport(db_path, vin=DEFAULT_DEMO_VIN).request(
                    "POST", "/xp-cs-app-boot/app/vehicle/status"
                )
            )
            self.assertNotIn("tire_fl", snap)
            self.assertNotIn("tire_fr", snap)
            self.assertEqual(snap["tire_rl"], 0.0)
            self.assertEqual(snap["tire_rr"], 245.5)
            self.assertNotIn("acTemperature", snap)

            # Client-side _parse_status also rejects 701, negatives, NaN, Inf, bools
            with _with_ha_platforms() as ha:
                client = ha["xpeng_client"].XPengClient(
                    session=None, data_dir=td, require_tokens=False
                )
                vs_bad = client._parse_status(
                    {
                        "tire_fl": 701,
                        "tpms_pressure_fr": 701.0,
                        "tire_rl": -2.5,
                        "tpms_pressure_rr": float("nan"),
                        "acTemperature": -1,
                    }
                )
                self.assertIsNone(vs_bad.tire_fl)
                self.assertIsNone(vs_bad.tire_fr)
                self.assertIsNone(vs_bad.tire_rl)
                self.assertIsNone(vs_bad.tire_rr)
                self.assertIsNone(vs_bad.climate_temp)

                vs_bad_more = client._parse_status(
                    {
                        "tire_fl": True,
                        "tire_fr": float("inf"),
                        "tire_rl": 0.701,
                        "tire_rr": 0,
                        "targetTemp": float("nan"),
                    }
                )
                self.assertIsNone(vs_bad_more.tire_fl)
                self.assertIsNone(vs_bad_more.tire_fr)
                self.assertEqual(vs_bad_more.tire_rl, 0.701)
                self.assertEqual(vs_bad_more.tire_rr, 0)
                self.assertIsNone(vs_bad_more.climate_temp)

                vs_out_of_bounds_hvac = client._parse_status({"acTemperature": 255})
                self.assertIsNone(vs_out_of_bounds_hvac.climate_temp)
                vs_valid_hvac = client._parse_status({"acTemperature": 23.5})
                self.assertEqual(vs_valid_hvac.climate_temp, 23.5)

    def test_stale_bms_zeros_charge_power_and_current(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "stale_chg.db"
            now = time.time()
            db = Database(db_path)
            try:
                # Old cloud row (>120s) had charge_power_kw=82.5; stale BMS had charging=True
                db.add_state(
                    DEFAULT_DEMO_VIN,
                    VehicleState(
                        battery_soc=72.0,
                        raw={
                            "instant": {"charge": {"charge_gun_status": 1}},
                            "interval": {"charge": {"power": 82.5, "electricity": 128.5}},
                        },
                    ),
                    observed_at=now - 300.0,
                )
                db.add_local_bms_sample(
                    DEFAULT_DEMO_VIN,
                    {
                        "pack_volt": 640.0,
                        "pack_current": -120.0,
                        "raw": {
                            "gb_stale": False,
                            "pack_power_kw": -76.8,
                            "charging": True,
                            "dcdc_on": True,
                        },
                    },
                    observed_at=now - 240.0,
                    min_interval_s=0.0,
                    force=True,
                )
            finally:
                db.close()

            snap = _run(
                SqliteBridgeTransport(db_path, vin=DEFAULT_DEMO_VIN).request(
                    "POST", "/xp-cs-app-boot/app/vehicle/status"
                )
            )
            self.assertTrue(snap["gb_stale"])
            self.assertEqual(snap["pack_current"], 0.0)
            self.assertEqual(snap["pack_power_kw"], 0.0)
            self.assertEqual(snap["charge_power_kw"], 0.0)
            self.assertEqual(snap["charge_current"], 0.0)

            # When a fresh (<120s) vehicle_states row actively reports charging=1,
            # its fresh cloud charge_power_kw is NOT clobbered by an older BMS row.
            db = Database(db_path)
            try:
                db.add_state(
                    DEFAULT_DEMO_VIN,
                    VehicleState(
                        battery_soc=74.0,
                        raw={
                            "instant": {"charge": {"charge_gun_status": 1}},
                            "interval": {"charge": {"power": 64.0, "electricity": 100.0}},
                        },
                    ),
                    observed_at=now - 10.0,
                )
                with db.transaction() as conn:
                    conn.execute(
                        "UPDATE vehicle_states SET charging = 1 WHERE vin = ? AND observed_at = ?",
                        (DEFAULT_DEMO_VIN, now - 10.0),
                    )
            finally:
                db.close()

            snap_fresh_cloud = _run(
                SqliteBridgeTransport(db_path, vin=DEFAULT_DEMO_VIN).request(
                    "POST", "/xp-cs-app-boot/app/vehicle/status"
                )
            )
            self.assertTrue(snap_fresh_cloud["gb_stale"])
            self.assertEqual(snap_fresh_cloud["charge_power_kw"], 64.0)
            self.assertEqual(snap_fresh_cloud["charge_current"], 100.0)


# ===========================================================================
# 2. ControlGate & CarLink deep contracts
# ===========================================================================


class TestControlGateAndCarLinkDeep(unittest.TestCase):
    def test_control_gate_fail_closed_defaults_and_env_parsing(self) -> None:
        gate = ControlGate()
        self.assertFalse(gate.enabled)
        self.assertEqual(gate.allowed, frozenset())
        for cmd in COMMAND_IDS:
            with self.assertRaises(PermissionError):
                gate.check(cmd)

        # Enabled via env with empty allowlist STILL blocks every command
        enabled_empty = ControlGate.from_env(
            {"XPENG_CONTROL_ENABLED": "true", "XPENG_CONTROL_ALLOW": " , , "}
        )
        self.assertTrue(enabled_empty.enabled)
        for cmd in COMMAND_IDS:
            with self.assertRaises(PermissionError):
                enabled_empty.check(cmd)

        # Disabled via env even with allowlist blocks every command
        for disabled_val in ("", "0", "false", "no", "off", "maybe"):
            g = ControlGate.from_env(
                {"XPENG_CONTROL_ENABLED": disabled_val, "XPENG_CONTROL_ALLOW": "lock"}
            )
            self.assertFalse(g.enabled)
            with self.assertRaises(PermissionError):
                g.check("lock")

        # Truthy values accepted case-insensitively
        for truthy_val in ("1", "true", "TRUE", "Yes", " ON "):
            g = ControlGate.from_env(
                {"XPENG_CONTROL_ENABLED": truthy_val, "XPENG_CONTROL_ALLOW": "lock"}
            )
            self.assertTrue(g.enabled)
            g.check("lock")

    def test_control_gate_allowlist_aliases_and_unknown_rejection(self) -> None:
        # Every wire alias must map to a canonical COMMAND_IDS member
        for alias, canon in CONTROL_ALIASES.items():
            self.assertIn(canon, COMMAND_IDS, f"alias {alias} -> {canon}")

        # Allowlisting wire alias releases canonical & alias, nothing else
        gate = ControlGate.from_env(
            {
                "XPENG_CONTROL_ENABLED": "1",
                "XPENG_CONTROL_ALLOW": "CAR_LOCK, set_temperature, self_destruct",
            }
        )
        gate.check("lock")
        gate.check("CAR_LOCK")
        gate.check("set_temperature")

        for blocked in COMMAND_IDS - {"lock", "set_temperature"}:
            with self.assertRaises(PermissionError):
                gate.check(blocked)

        # Unknown command is NEVER released even if explicitly listed in allowlist
        with self.assertRaisesRegex(PermissionError, "unknown command"):
            gate.check("self_destruct")
        with self.assertRaisesRegex(PermissionError, "unknown command"):
            gate.check("CAR_NONEXISTENT")

    def test_car_link_receipt_direction_tolerance_and_timeout_lifecycle(self) -> None:
        now = [100.0]
        link = CarLink(clock=lambda: now[0], receipt_timeout_s=30.0)

        # Duplicate pending msg_id rejected
        mid = link.begin(
            "lock",
            msg_id="m-1",
            confirm_fields=("lockStatus",),
            expected={"lockStatus": True},
        )
        self.assertEqual(mid, "m-1")
        self.assertEqual(link.pending_count, 1)
        with self.assertRaises(ValueError):
            link.begin("lock", msg_id="m-1", confirm_fields=("is_locked",))

        # Wrong direction (unlocked=0) stays pending, never settles SUCCESS
        self.assertIsNone(link.on_receipt("m-1", {"lockStatus": 0}))
        self.assertEqual(link.pending_count, 1)

        # None receipt does not settle or overwrite
        self.assertIsNone(link.on_receipt("m-1", {"lockStatus": None}))
        self.assertEqual(link.pending_count, 1)

        # Matching direction settles SUCCESS and removes pending entry
        outcome = link.on_receipt("m-1", {"lockStatus": 1})
        self.assertIsNotNone(outcome)
        assert outcome is not None
        self.assertIs(outcome.result, CommandResult.SUCCESS)
        self.assertEqual(outcome.fields["is_locked"], 1)
        self.assertEqual(link.pending_count, 0)
        # Re-delivering receipt for already-terminal id returns None
        self.assertIsNone(link.on_receipt("m-1", {"lockStatus": 1}))

        # Temperature tolerance (+/- 0.5 C) and unresolved EXPECT_TARGET
        self.assertFalse(matches_expect("climate_temp", 22.0, EXPECT_TARGET))
        self.assertTrue(matches_expect("climate_temp", 22.0 + TEMPERATURE_CONFIRM_TOLERANCE, 22.0))
        self.assertFalse(matches_expect("climate_temp", 22.51, 22.0))
        self.assertTrue(matches_expect("charge_power_kw", 12.5, EXPECT_NONZERO))
        self.assertFalse(matches_expect("charge_power_kw", True, EXPECT_NONZERO))
        self.assertTrue(matches_expect("charge_power_kw", 0, EXPECT_ZERO))
        self.assertIs(normalize_confirm_value("chargeStatus", 1), True)
        self.assertIs(normalize_confirm_value("chargeStatus", 0), False)

        t_mid = link.begin(
            "set_temperature",
            confirm_fields=("acTemperature",),
            expected={"climate_temp": 23.0},
        )
        self.assertIsNone(link.on_receipt(t_mid, {"acTemperature": 21.0}))
        t_out = link.on_receipt(t_mid, {"acTemperature": 23.4})
        self.assertIsNotNone(t_out)
        assert t_out is not None
        self.assertIs(t_out.result, CommandResult.SUCCESS)

        # Timeout boundary: elapsed == 30.0 is NOT expired; 30.01 IS expired
        e1 = link.begin("climate_on", confirm_fields=("is_climate_on",), expected={"is_climate_on": True})
        now[0] = 130.0
        self.assertEqual(link.poll_timeouts(), [])
        self.assertEqual(link.pending_count, 1)

        now[0] = 130.01
        expired = link.poll_timeouts()
        self.assertEqual(len(expired), 1)
        self.assertEqual(expired[0].msg_id, e1)
        self.assertIs(expired[0].result, CommandResult.UNCONFIRMED)
        self.assertEqual(link.pending_count, 0)

        # expire(), fail(), fail_all()
        f1 = link.begin("unlock", confirm_fields=("is_locked",), expected={"is_locked": False})
        f2 = link.begin("start_charging", confirm_fields=("is_charging",), expected={"is_charging": True})
        f3 = link.begin("stop_charging", confirm_fields=("is_charging",), expected={"is_charging": False})

        out_exp = link.expire(f1)
        assert out_exp is not None
        self.assertIs(out_exp.result, CommandResult.UNCONFIRMED)
        self.assertIsNone(link.expire(f1))

        out_fail = link.fail(f2)
        assert out_fail is not None
        self.assertIs(out_fail.result, CommandResult.FAILED)

        rest = link.fail_all()
        self.assertEqual([o.msg_id for o in rest], [f3])
        self.assertIs(rest[0].result, CommandResult.FAILED)
        self.assertEqual(link.pending_count, 0)


# ===========================================================================
# 3. status_merge.py edge cases
# ===========================================================================


class TestStatusMergeDeep(unittest.TestCase):
    def test_partial_cloud_and_local_merge_never_overwrites_with_none(self) -> None:
        cloud = {
            "battery_level": 78,
            "cabin_temp": 22.5,
            "is_locked": True,
            "doors_open": False,
            "sentry_mode": True,
            "pack_voltage": None,
        }
        local_partial = {
            "battery_level": 77,
            "cabin_temp": None,
            "is_locked": None,
            "doors_open": None,
            "sentry_mode": False,  # explicit False MUST win
            "pack_voltage": 625.4,
            "vehicle_speed_kmh": 0.0,  # explicit 0.0 MUST win
        }
        cloud_copy = dict(cloud)
        local_copy = dict(local_partial)

        merged = merge_status(cloud, local_partial)
        self.assertEqual(merged["battery_level"], 77)
        self.assertEqual(merged["cabin_temp"], 22.5)
        self.assertIs(merged["is_locked"], True)
        self.assertIs(merged["doors_open"], False)
        self.assertIs(merged["sentry_mode"], False)
        self.assertEqual(merged["pack_voltage"], 625.4)
        self.assertEqual(merged["vehicle_speed_kmh"], 0.0)
        # Pure: neither input mutated
        self.assertEqual(cloud, cloud_copy)
        self.assertEqual(local_partial, local_copy)

        # Dataclass VehicleStatus merge
        base_vs = VehicleStatus(
            battery_level=80,
            is_locked=True,
            cabin_temp=21.0,
            pack_voltage=None,
        )
        upd_vs = VehicleStatus(
            battery_level=None,
            is_locked=False,
            cabin_temp=None,
            pack_voltage=630.2,
            pack_current=0.0,
        )
        merged_vs = merge_status(base_vs, upd_vs)
        self.assertIsInstance(merged_vs, VehicleStatus)
        self.assertEqual(merged_vs.battery_level, 80)
        self.assertIs(merged_vs.is_locked, False)
        self.assertEqual(merged_vs.cabin_temp, 21.0)
        self.assertEqual(merged_vs.pack_voltage, 630.2)
        self.assertEqual(merged_vs.pack_current, 0.0)
        # Inputs untouched
        self.assertIs(base_vs.is_locked, True)
        self.assertIsNone(base_vs.pack_voltage)

        # None base returns independent copy
        from_none = merge_status(None, local_partial)
        self.assertEqual(from_none, local_partial)
        self.assertIsNot(from_none, local_partial)

        # Mixing mapping and object raises TypeError
        with self.assertRaises(TypeError):
            merge_status(cloud, upd_vs)

    def test_is_fresh_and_dedupe_edge_cases(self) -> None:
        self.assertTrue(is_fresh(100.0, 400.0, window_s=300.0))  # inclusive
        self.assertFalse(is_fresh(99.9, 400.0, window_s=300.0))
        self.assertFalse(is_fresh(None, 400.0, window_s=300.0))
        self.assertFalse(is_fresh(401.0, 400.0, window_s=300.0))  # future clock skew
        with self.assertRaises(ValueError):
            is_fresh(100.0, 200.0, window_s=-1.0)

        t0 = datetime(2026, 12, 29, 9, 0, 0, tzinfo=timezone.utc)
        self.assertTrue(is_fresh(t0, t0 + timedelta(seconds=300), window_s=300.0))
        self.assertFalse(is_fresh(t0, t0 + timedelta(seconds=301), window_s=300.0))
        with self.assertRaises(TypeError):
            is_fresh(t0, 100.0, window_s=300.0)

        seen = {"m1"}
        self.assertIsNone(dedupe_update({"msg_id": "m1", "x": 1}, seen))
        self.assertEqual(dedupe_update({"msgId": "m2", "x": 2}, seen), {"msgId": "m2", "x": 2})
        self.assertEqual(dedupe_update({"x": 3}, seen), {"x": 3})
        self.assertEqual(seen, {"m1"})  # pure: seen not mutated

        seq = [
            {"msg_id": "m1", "v": 1},
            {"msgId": "m2", "v": 2},
            {"msg_id": "m2", "v": 3},
            {"v": 4},
            SimpleNamespace(msg_id="m3", v=5),
            SimpleNamespace(msgId="m3", v=6),
        ]
        kept = dedupe_updates(seq, seen_ids=seen)
        self.assertEqual(len(kept), 3)
        self.assertEqual(kept[0]["v"], 2)
        self.assertEqual(kept[1]["v"], 4)
        self.assertEqual(kept[2].v, 5)
        self.assertEqual(seen, {"m1"})


# ===========================================================================
# 4. diagnostics.py deep redaction
# ===========================================================================


class TestDiagnosticsDeepRedaction(unittest.TestCase):
    def test_recursive_redaction_strips_tokens_vins_plates_coords_and_paths(self) -> None:
        # Assemble synthetic shapes at runtime so the source file itself stays redline-clean
        fake_jwt = "ey" + "J" + "a" * 12 + "." + "b" * 12 + "." + "c" * 12
        fake_vin = DEFAULT_DEMO_VIN
        fake_plate = "京" + "A" + "00000"
        fake_phone = "000-555-0199"
        fake_email = "driver@example.invalid"
        fake_dir = "/var/tmp/xpeng_secret_dir"
        fake_db = "/var/tmp/xpeng_secret_dir/xpengmate.db"

        nested = {
            "Access_Token": fake_jwt,
            "refresh_token": "refresh-secret-val",
            "ptoken": "ptoken-secret-val",
            "device_id": "device-id-secret-val",
            "token": "bearer-secret-val",
            "password": "pw-secret-val",
            "secret": "shh-secret-val",
            "authorization": "Bearer " + fake_jwt,
            "xp_authorization": "xp-auth-secret",
            "VIN": fake_vin,
            "plate_no": fake_plate,
            "plate": fake_plate,
            "uid": "uid-secret-999",
            "phone": fake_phone,
            "mobile": fake_phone,
            "email": fake_email,
            "iccid": "89860000000000000000",
            "imsi": "460000000000000",
            "imei": "860000000000000",
            "address": "123 Secret Road",
            "db_path": fake_db,
            "data_dir": fake_dir,
            "none_token": None,
            "access_token": None,  # None stays None, not "**REDACTED**"
            "coords_list": [
                {
                    "latitude": 0.123456,
                    "longitude": 0.234567,
                    "gcj02_latitude": 0.125678,
                    "gcj02_longitude": 0.239876,
                    "lat": 0.111,
                    "lon": 0.222,
                    "lng": 0.333,
                    "safe_metric": 42.5,
                }
            ],
            "coords_tuple": ({"vin": fake_vin, "battery_level": 88},),
        }

        redacted = redact_diagnostics(nested)
        self.assertIsNone(redacted["access_token"])
        self.assertEqual(redacted["Access_Token"], "**REDACTED**")
        self.assertEqual(redacted["VIN"], "**REDACTED**")
        self.assertEqual(redacted["plate_no"], "**REDACTED**")
        self.assertEqual(redacted["db_path"], "**REDACTED**")
        self.assertEqual(redacted["data_dir"], "**REDACTED**")
        self.assertEqual(redacted["coords_list"][0]["latitude"], "**REDACTED**")
        self.assertEqual(redacted["coords_list"][0]["gcj02_longitude"], "**REDACTED**")
        self.assertEqual(redacted["coords_list"][0]["safe_metric"], 42.5)
        self.assertEqual(redacted["coords_tuple"][0]["vin"], "**REDACTED**")
        self.assertEqual(redacted["coords_tuple"][0]["battery_level"], 88)

        dumped = json.dumps(redacted, ensure_ascii=False)
        for leak in (
            fake_jwt,
            "refresh-secret-val",
            "ptoken-secret-val",
            "device-id-secret-val",
            "bearer-secret-val",
            "pw-secret-val",
            "shh-secret-val",
            "xp-auth-secret",
            fake_vin,
            fake_plate,
            "uid-secret-999",
            fake_phone,
            fake_email,
            "89860000000000000000",
            "460000000000000",
            "860000000000000",
            "123 Secret Road",
            fake_dir,
            fake_db,
            "0.123456",
            "0.234567",
            "0.125678",
            "0.239876",
        ):
            self.assertNotIn(leak, dumped, f"leaked {leak!r} in diagnostics output")

        # Sanity-check expected keys are in TO_REDACT
        for expected_key in (
            "access_token",
            "refresh_token",
            "ptoken",
            "device_id",
            "token",
            "vin",
            "plate",
            "plate_no",
            "mobile",
            "iccid",
            "imsi",
            "imei",
            "address",
            "latitude",
            "longitude",
            "gcj02_latitude",
            "gcj02_longitude",
            "db_path",
            "data_dir",
        ):
            self.assertIn(expected_key, TO_REDACT)

    def test_async_get_config_entry_diagnostics_redacts_entry_and_snapshot(self) -> None:
        fake_vin = DEFAULT_DEMO_VIN
        fake_dir = "/var/tmp/xpeng_diag_dir"
        fake_db = "/var/tmp/xpeng_diag_dir/xpengmate.db"

        snap = VehicleStatus(
            battery_level=72,
            pack_voltage=620.5,
            latitude=0.119876,
            longitude=0.229876,
            gcj02_latitude=0.121111,
            gcj02_longitude=0.231111,
            raw={
                "vin": fake_vin,
                "access_token": "tok-super-secret",
                "interval": {"drive": {"latitude": 0.121111, "longitude": 0.231111}},
            },
        )
        entry = SimpleNamespace(
            entry_id="diag_entry_1",
            title="XPengMate (demo)",
            version=1,
            data={"data_dir": fake_dir, "db_path": fake_db, "vin": fake_vin, "transport": "sqlite"},
            options={"vin": fake_vin},
        )
        coord = SimpleNamespace(last_update_success=True, data=snap)
        hass = SimpleNamespace(
            data={DOMAIN: {"diag_entry_1": {"coordinator": coord}}}
        )

        diag = _run(async_get_config_entry_diagnostics(hass, entry))
        self.assertTrue(diag["coordinator"]["last_update_success"])
        self.assertEqual(diag["coordinator"]["snapshot"]["battery_level"], 72)
        self.assertEqual(diag["coordinator"]["snapshot"]["pack_voltage"], 620.5)
        self.assertEqual(diag["entry"]["data"]["transport"], "sqlite")
        self.assertEqual(diag["entry"]["data"]["db_path"], "**REDACTED**")
        self.assertEqual(diag["entry"]["data"]["vin"], "**REDACTED**")
        self.assertEqual(diag["coordinator"]["snapshot"]["latitude"], "**REDACTED**")
        self.assertEqual(
            diag["coordinator"]["snapshot"]["raw"]["access_token"], "**REDACTED**"
        )

        serialized = json.dumps(diag, ensure_ascii=False)
        for forbidden in (fake_vin, fake_dir, fake_db, "tok-super-secret", "0.119876", "0.121111"):
            self.assertNotIn(forbidden, serialized)


# ===========================================================================
# 5. repairs.py 36h stale threshold + GB32960 alarm levels 0/1/2/3 + auto-clear
# ===========================================================================


class TestRepairsDeepContracts(unittest.TestCase):
    def test_stale_36h_threshold_and_freshest_timestamp_selection(self) -> None:
        self.assertEqual(DEFAULT_STALE_HOURS, 36.0)
        now = 1_800_000_000.0

        # Exact 36.0h boundary is NOT stale (strict >)
        at_boundary = VehicleStatus(last_update=now - 36.0 * 3600.0)
        self.assertEqual(evaluate_health_issues(at_boundary, now_ts=now), [])

        # Just over 36.0h triggers warning with formatted hours
        just_stale = VehicleStatus(last_update=now - 36.2 * 3600.0)
        issues = evaluate_health_issues(just_stale, now_ts=now)
        self.assertEqual(len(issues), 1)
        self.assertEqual(issues[0].translation_key, ISSUE_STALE_TELEMETRY)
        self.assertEqual(issues[0].severity, "warning")
        self.assertEqual(issues[0].placeholders, {"hours": "36.2"})

        # Freshest of (last_update, bms_observed_at) wins
        bms_fresh = VehicleStatus(
            last_update=now - 48.0 * 3600.0,
            bms_observed_at=now - 1.0 * 3600.0,
        )
        self.assertEqual(evaluate_health_issues(bms_fresh, now_ts=now), [])

        both_stale = VehicleStatus(
            last_update=now - 60.0 * 3600.0,
            bms_observed_at=now - 40.0 * 3600.0,
        )
        both_issues = evaluate_health_issues(both_stale, now_ts=now)
        self.assertEqual(len(both_issues), 1)
        self.assertEqual(both_issues[0].placeholders["hours"], "40.0")

        # None / zero timestamps never raise spurious stale issues
        self.assertEqual(evaluate_health_issues(None, now_ts=now), [])
        self.assertEqual(evaluate_health_issues(VehicleStatus(last_update=0.0), now_ts=now), [])

    def test_gb32960_alarm_levels_0_1_2_3_and_flag_only(self) -> None:
        now = 1_800_000_000.0

        # Level 0 + gb_alarm=False -> clean
        lvl0 = VehicleStatus(last_update=now - 60.0, gb_alarm=False, gb_alarm_level=0)
        self.assertEqual(evaluate_health_issues(lvl0, now_ts=now), [])

        # Level 0 + gb_alarm=True (flag-only alarm) -> warning, level clamped to "1"
        flag_only = VehicleStatus(last_update=now - 60.0, gb_alarm=True, gb_alarm_level=0)
        res_flag = evaluate_health_issues(flag_only, now_ts=now)
        self.assertEqual(len(res_flag), 1)
        self.assertEqual(res_flag[0].translation_key, ISSUE_GB32960_ALARM)
        self.assertEqual(res_flag[0].severity, "warning")
        self.assertEqual(res_flag[0].placeholders, {"level": "1"})

        # Level 1 -> warning
        lvl1 = VehicleStatus(last_update=now - 60.0, gb_alarm=True, gb_alarm_level=1)
        res1 = evaluate_health_issues(lvl1, now_ts=now)
        self.assertEqual(res1[0].severity, "warning")
        self.assertEqual(res1[0].placeholders, {"level": "1"})

        # Level 2 -> error
        lvl2 = VehicleStatus(last_update=now - 60.0, gb_alarm=True, gb_alarm_level=2)
        res2 = evaluate_health_issues(lvl2, now_ts=now)
        self.assertEqual(res2[0].severity, "error")
        self.assertEqual(res2[0].placeholders, {"level": "2"})

        # Level 3 -> critical (highest GB/T 32960 thermal/insulation fault)
        lvl3 = VehicleStatus(last_update=now - 60.0, gb_alarm=False, gb_alarm_level=3)
        res3 = evaluate_health_issues(lvl3, now_ts=now)
        self.assertEqual(len(res3), 1)
        self.assertEqual(res3[0].severity, "critical")
        self.assertEqual(res3[0].placeholders, {"level": "3"})

        # bool / NaN / Inf timestamps and alarm levels MUST be rejected safely
        bad_types = VehicleStatus(
            last_update=True,  # type: ignore[arg-type]
            bms_observed_at=float("nan"),
            gb_alarm=False,
            gb_alarm_level=True,  # type: ignore[arg-type]
        )
        self.assertEqual(evaluate_health_issues(bad_types, now_ts=now), [])

        bad_inf = VehicleStatus(
            last_update=float("inf"),
            bms_observed_at=float("-inf"),
            gb_alarm=False,
            gb_alarm_level=float("nan"),  # type: ignore[arg-type]
        )
        self.assertEqual(evaluate_health_issues(bad_inf, now_ts=now), [])

        # Both stale AND alarm active at once
        both = VehicleStatus(last_update=now - 50.0 * 3600.0, gb_alarm=True, gb_alarm_level=3)
        res_both = evaluate_health_issues(both, now_ts=now)
        self.assertEqual(
            {i.translation_key for i in res_both},
            {ISSUE_STALE_TELEMETRY, ISSUE_GB32960_ALARM},
        )
        by_key = {i.translation_key: i for i in res_both}
        self.assertEqual(by_key[ISSUE_GB32960_ALARM].severity, "critical")

    def test_async_sync_creates_and_auto_clears_issues(self) -> None:
        repairs_mod = _SA["repairs"]
        created: dict[str, dict[str, Any]] = {}
        deleted: list[str] = []

        class _FakeSeverity(StrEnum):
            WARNING = "warning"
            ERROR = "error"
            CRITICAL = "critical"

        fake_ir = SimpleNamespace(
            IssueSeverity=_FakeSeverity,
            async_create_issue=lambda hass, domain, issue_id, **kw: created.__setitem__(
                issue_id, {"domain": domain, **kw}
            ),
            async_delete_issue=lambda hass, domain, issue_id: (
                created.pop(issue_id, None),
                deleted.append(issue_id),
            ),
        )

        orig_ir = repairs_mod.ir
        repairs_mod.ir = fake_ir
        try:
            now = 1_800_000_000.0
            hass = SimpleNamespace()
            entry = SimpleNamespace(entry_id="e42")

            # 1) Stale + level 3 alarm -> creates warning + critical issues
            bad = VehicleStatus(
                last_update=now - 42.0 * 3600.0,
                gb_alarm=True,
                gb_alarm_level=3,
            )
            repairs_mod.async_sync_repair_issues(hass, entry, bad, now_ts=now)
            self.assertIn("stale_telemetry_e42", created)
            self.assertIn("gb32960_alarm_active_e42", created)
            self.assertFalse(created["stale_telemetry_e42"]["is_fixable"])
            self.assertEqual(created["stale_telemetry_e42"]["severity"], _FakeSeverity.WARNING)
            self.assertEqual(created["stale_telemetry_e42"]["translation_placeholders"], {"hours": "42.0"})
            self.assertEqual(created["gb32960_alarm_active_e42"]["severity"], _FakeSeverity.CRITICAL)
            self.assertEqual(created["gb32960_alarm_active_e42"]["translation_placeholders"], {"level": "3"})

            # 2) Recovery -> auto-clears both issues
            deleted.clear()
            good = VehicleStatus(
                last_update=now - 30.0,
                gb_alarm=False,
                gb_alarm_level=0,
            )
            repairs_mod.async_sync_repair_issues(hass, entry, good, now_ts=now)
            self.assertEqual(created, {})
            self.assertEqual(
                set(deleted),
                {"stale_telemetry_e42", "gb32960_alarm_active_e42"},
            )

            # 3) Unload clear removes both issue IDs cleanly
            deleted.clear()
            repairs_mod.async_clear_repair_issues(hass, entry)
            self.assertEqual(
                set(deleted),
                {"stale_telemetry_e42", "gb32960_alarm_active_e42"},
            )
        finally:
            repairs_mod.ir = orig_ir


# ===========================================================================
# 6. manifest.json, hacs.json, services.yaml, strings.json, translations parity
# ===========================================================================


class TestManifestHacsServicesTranslationsParity(unittest.TestCase):
    def test_manifest_and_hacs_strict_schema(self) -> None:
        manifest = json.loads((COMPONENT_DIR / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["domain"], "xpeng_mate")
        self.assertEqual(manifest["name"], "XPengMate")
        self.assertIs(manifest["config_flow"], True)
        self.assertEqual(manifest["iot_class"], "local_polling")
        self.assertIsInstance(manifest["dependencies"], list)
        self.assertIsInstance(manifest["requirements"], list)
        self.assertTrue(manifest["codeowners"])
        self.assertTrue(all(o.startswith("@") for o in manifest["codeowners"]))
        self.assertTrue(manifest["documentation"].startswith("https://"))
        self.assertTrue(manifest["issue_tracker"].startswith("https://"))
        self.assertRegex(manifest["version"], r"^\d+\.\d+\.\d+")

        import xpengmate

        self.assertEqual(manifest["version"], xpengmate.__version__)

        hacs = json.loads((REPO_ROOT / "hacs.json").read_text(encoding="utf-8"))
        self.assertEqual(hacs, {"name": "XPengMate"})
        for deprecated_key in ("render_readme", "domains", "iot_class"):
            self.assertNotIn(deprecated_key, hacs)

    def test_services_yaml_code_and_translations_three_way_parity(self) -> None:
        # Parse services.yaml without requiring PyYAML
        yaml_services: set[str] = set()
        for raw_line in (COMPONENT_DIR / "services.yaml").read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#"):
                continue
            self.assertRegex(line, r"^[a-z_]+: \{\}$")
            yaml_services.add(line.split(":", 1)[0])

        # Parse _CONTROL_SERVICES from __init__.py AST
        tree = ast.parse((COMPONENT_DIR / "__init__.py").read_text(encoding="utf-8"))
        code_services: set[str] = set()
        for node in tree.body:
            if (
                isinstance(node, ast.AnnAssign)
                and isinstance(node.target, ast.Name)
                and node.target.id == "_CONTROL_SERVICES"
                and node.value is not None
            ):
                code_services = set(ast.literal_eval(node.value))

        self.assertTrue(code_services)
        self.assertEqual(yaml_services, code_services)

        for rel in ("strings.json", "translations/en.json", "translations/zh-Hans.json"):
            doc = json.loads((COMPONENT_DIR / rel).read_text(encoding="utf-8"))
            svc_map = doc.get("services", {})
            self.assertEqual(set(svc_map), code_services, f"services mismatch in {rel}")
            for name, meta in svc_map.items():
                self.assertTrue(meta.get("name", "").strip(), f"{rel}: services.{name}.name empty")
                self.assertTrue(
                    meta.get("description", "").strip(),
                    f"{rel}: services.{name}.description empty",
                )

    def test_translations_strict_key_and_placeholder_parity(self) -> None:
        strings = json.loads((COMPONENT_DIR / "strings.json").read_text(encoding="utf-8"))
        en = json.loads((COMPONENT_DIR / "translations" / "en.json").read_text(encoding="utf-8"))
        zh = json.loads((COMPONENT_DIR / "translations" / "zh-Hans.json").read_text(encoding="utf-8"))

        self.assertEqual(strings, en, "strings.json and translations/en.json diverged")

        flat_strings = _flatten_leaf_strings(strings)
        flat_en = _flatten_leaf_strings(en)
        flat_zh = _flatten_leaf_strings(zh)

        self.assertEqual(set(flat_strings), set(flat_en))
        self.assertEqual(set(flat_strings), set(flat_zh))

        # Every leaf string MUST be non-empty and carry the EXACT same {placeholders}
        ph_re = re.compile(r"\{([a-zA-Z0-9_]+)\}")
        for key, s_val in flat_strings.items():
            e_val = flat_en[key]
            z_val = flat_zh[key]
            self.assertTrue(s_val.strip(), f"empty strings.json value for {key}")
            self.assertTrue(z_val.strip(), f"empty zh-Hans.json value for {key}")
            self.assertEqual(
                set(ph_re.findall(s_val)),
                set(ph_re.findall(e_val)),
                f"placeholder mismatch strings vs en at {key}",
            )
            self.assertEqual(
                set(ph_re.findall(s_val)),
                set(ph_re.findall(z_val)),
                f"placeholder mismatch strings vs zh-Hans at {key}",
            )

        # Explicit Repairs placeholder checks ({hours} and {level} in all 3 files)
        for label, flat in (("strings", flat_strings), ("en", flat_en), ("zh-Hans", flat_zh)):
            self.assertIn("{hours}", flat["issues.stale_telemetry.description"], label)
            self.assertIn("{level}", flat["issues.gb32960_alarm_active.title"], label)
            self.assertIn("{level}", flat["issues.gb32960_alarm_active.description"], label)

        # Config-flow data & error keys parity across all 3 languages
        expected_cfg_data = {"data_dir", "scan_interval", "transport", "db_path", "vin"}
        expected_cfg_errors = {"invalid_data_dir", "invalid_db_path", "no_tokens", "unknown"}
        for label, doc in (("strings", strings), ("en", en), ("zh-Hans", zh)):
            self.assertEqual(set(doc["config"]["step"]["user"]["data"]), expected_cfg_data, label)
            self.assertEqual(set(doc["config"]["error"]), expected_cfg_errors, label)


# ===========================================================================
# 7. Entity polarity, bounds, and coordinate separation contracts
# ===========================================================================


class TestEntityPolarityAndBoundsContracts(unittest.TestCase):
    def test_binary_sensor_lock_polarity_and_three_state_semantics(self) -> None:
        with _with_ha_platforms() as ha:
            entry = SimpleNamespace(entry_id="pol1")
            BS = ha["binary_sensor"]
            VS = ha["models"].VehicleStatus

            # LOCK device class: on == unlocked (inverted from is_locked)
            locked_ent = BS.XPengIsLocked(SimpleNamespace(data=VS(is_locked=True)), entry)
            unlocked_ent = BS.XPengIsLocked(SimpleNamespace(data=VS(is_locked=False)), entry)
            unknown_ent = BS.XPengIsLocked(SimpleNamespace(data=VS(is_locked=None)), entry)
            self.assertIs(locked_ent.is_on, False)
            self.assertIs(unlocked_ent.is_on, True)
            self.assertIsNone(unknown_ent.is_on)

            # XPengSentryMode uses RUNNING (on = active/running), NEVER SAFETY (on = unsafe)
            sentry = BS.XPengSentryMode(SimpleNamespace(data=VS(sentry_mode=True)), entry)
            self.assertEqual(sentry._attr_device_class, BS.BinarySensorDeviceClass.RUNNING)
            self.assertNotEqual(sentry._attr_device_class, BS.BinarySensorDeviceClass.SAFETY)
            self.assertIs(sentry.is_on, True)

            # Direct 3-state sensors preserve None / False / True without collapsing
            for cls, field_name in (
                (BS.XPengIsCharging, "is_charging"),
                (BS.XPengIsPluggedIn, "is_plugged_in"),
                (BS.XPengTrunkOpen, "trunk_open"),
                (BS.XPengDoorsOpen, "doors_open"),
                (BS.XPengWindowsOpen, "windows_open"),
                (BS.XPengSentryMode, "sentry_mode"),
                (BS.XPengCdcuAwake, "cdcu_awake"),
                (BS.XPengDcdcActive, "dcdc_active"),
                (BS.XPengGbAlarm, "gb_alarm"),
            ):
                self.assertIsNone(cls(SimpleNamespace(data=VS(**{field_name: None})), entry).is_on)
                self.assertIs(cls(SimpleNamespace(data=VS(**{field_name: False})), entry).is_on, False)
                self.assertIs(cls(SimpleNamespace(data=VS(**{field_name: True})), entry).is_on, True)

    def test_climate_bounds_and_unknown_temperature_preservation(self) -> None:
        with _with_ha_platforms() as ha:
            entry = SimpleNamespace(entry_id="clm1")
            VS = ha["models"].VehicleStatus
            CL = ha["climate"]

            calls: list[tuple[str, Any]] = []

            class _FakeClient:
                async def async_set_temperature(self, temp: float) -> None:
                    calls.append(("set_temp", temp))

                async def async_climate_on(self, temp: float) -> None:
                    calls.append(("on", temp))

                async def async_climate_off(self) -> None:
                    calls.append(("off", None))

            class _FakeCoord:
                def __init__(self, data: Any) -> None:
                    self.data = data

                async def async_request_refresh(self) -> None:
                    calls.append(("refresh", None))

            coord = _FakeCoord(VS(is_climate_on=None, climate_temp=None, cabin_temp=None))
            clim = CL.XPengClimate(coord, entry, _FakeClient())
            self.assertIsNone(clim.hvac_mode)
            self.assertIsNone(clim.target_temperature)
            self.assertIsNone(clim.current_temperature)

            # Out-of-bounds, bool, and non-finite temperatures must raise ValueError
            for bad_temp in (
                CL.MIN_TEMP - 0.5,
                CL.MAX_TEMP + 0.5,
                True,
                False,
                float("nan"),
                float("inf"),
                float("-inf"),
            ):
                with self.assertRaises(ValueError):
                    _run(clim.async_set_temperature(temperature=bad_temp))
            self.assertEqual(calls, [])

            # In-bounds target temperature succeeds when not OFF
            coord.data = VS(is_climate_on=True, climate_temp=22.0, cabin_temp=25.5)
            _run(clim.async_set_temperature(temperature=21.5))
            self.assertEqual(calls, [("set_temp", 21.5), ("refresh", None)])


if __name__ == "__main__":
    unittest.main()
