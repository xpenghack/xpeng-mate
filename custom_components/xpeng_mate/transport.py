"""Transport layer for XPengMate integration.

Defines the RequestTransport protocol, an OfflineTransport (dry-run preview
without sockets), and a read-only SqliteBridgeTransport that reads the latest
telemetry snapshot written by the ``xpengmate`` collector daemon.

No verified live HTTP transport is implemented here — that remains gated on
wire-verified control routes, signer, and device-window validation.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import sqlite3
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Protocol, runtime_checkable

_LOGGER = logging.getLogger(__name__)

_STATUS_PATH = "/xp-cs-app-boot/app/vehicle/status"
_TPMS_PRESSURE_INVALID = 701

_DOOR_AJAR_KEYS = (
    "driver_door_ajar_st",
    "passenger_door_ajar_st",
    "rear_left_door_ajar_st",
    "rear_right_door_ajar_st",
)
_WINDOW_POSITION_KEYS = (
    "front_left_window_position",
    "front_right_window_position",
    "rear_left_window_position",
    "rear_right_window_position",
)


def _is_finite_number(value: object) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(float(value))
    )


def _nonneg_float(value: object) -> float | None:
    if not _is_finite_number(value):
        return None
    num = float(value)  # type: ignore[arg-type]
    return num if num >= 0 else None


def _nonneg_int(value: object) -> int | None:
    if not _is_finite_number(value):
        return None
    num = float(value)  # type: ignore[arg-type]
    if num < 0 or not num.is_integer():
        return None
    return int(num)


def _cabin_temp(value: object) -> float | None:
    if not _is_finite_number(value):
        return None
    num = float(value)  # type: ignore[arg-type]
    if not (-60.0 <= num <= 100.0):
        return None
    return None if num == -1 else num


def _cabin_temp_float(value: object) -> float | None:
    """Parse high-precision ``hvac_inner_temp_float`` (allows real -1.0/-1.5 °C)."""
    if not _is_finite_number(value):
        return None
    num = float(value)  # type: ignore[arg-type]
    return num if -60.0 <= num <= 100.0 else None


def _hvac_target_temp(value: object) -> float | None:
    """Parse HVAC target temperature setpoint, rejecting ``-1`` and out-of-range."""
    if not _is_finite_number(value):
        return None
    num = float(value)  # type: ignore[arg-type]
    return num if 10.0 <= num <= 40.0 else None


def _valid_tire_pressure(value: object) -> float | int | None:
    """Validate tire pressure, rejecting ``701`` sentinel, negatives, bools, and NaN/Inf.

    Preserves ``0`` / ``0.0`` as reported readings distinct from absence.
    """
    if not _is_finite_number(value):
        return None
    num = float(value)  # type: ignore[arg-type]
    if num < 0 or num == _TPMS_PRESSURE_INVALID:
        return None
    return value  # type: ignore[return-value]


def _strict_bool_01(value: object) -> bool | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        if value == 1:
            return True
        if value == 0:
            return False
    return None


def _any_door_open(door: Mapping[str, object]) -> bool | None:
    states = [s for key in _DOOR_AJAR_KEYS if (s := _strict_bool_01(door.get(key))) is not None]
    if not states:
        return None
    return any(states)


def _any_window_open(window: Mapping[str, object]) -> bool | None:
    """Return True if any reported window is below 100% closed.

    Live XPeng telemetry encodes window position as percent closed:
    ``100`` = fully closed, ``0..99`` = open/ajar, and out-of-range
    sentinels (``< 0`` or ``> 100``, e.g. ``255``) are ignored.
    """
    vals = [
        v
        for key in _WINDOW_POSITION_KEYS
        if (v := _nonneg_float(window.get(key))) is not None and v <= 100.0
    ]
    if not vals:
        return None
    return any(v < 100.0 for v in vals)


def _trunk_open_state(door: Mapping[str, object]) -> bool | None:
    """Resolve trunk open state from ``trunk_ajar_st`` or ``trunk_ajar_st_new``.

    Legacy ``trunk_ajar_st`` uses ``0`` = closed, ``1`` = open.
    Newer ``trunk_ajar_st_new`` (observed on live F30) uses ``1`` = closed,
    ``2`` = open, ``0`` = unknown.
    """
    legacy = _strict_bool_01(door.get("trunk_ajar_st"))
    if legacy is not None:
        return legacy
    new_val = door.get("trunk_ajar_st_new")
    if isinstance(new_val, bool) or not isinstance(new_val, int):
        return None
    if new_val == 1:
        return False
    if new_val == 2:
        return True
    return None


def _sentry_mode_enabled(value: object) -> bool | None:
    if not _is_finite_number(value):
        return None
    num = float(value)  # type: ignore[arg-type]
    if num < 0:
        return None
    return num > 0


def extract_raw_telemetry(raw: Mapping[str, object]) -> dict[str, object]:
    """Extract optional fail-closed telemetry fields from a raw ``st=19`` payload."""
    out: dict[str, object] = {}
    inst = raw.get("instant") if isinstance(raw.get("instant"), Mapping) else raw
    inter = raw.get("interval") if isinstance(raw.get("interval"), Mapping) else {}

    odo = inst.get("odometer") if isinstance(inst.get("odometer"), Mapping) else {}
    chg = inst.get("charge") if isinstance(inst.get("charge"), Mapping) else {}
    hvac = inst.get("hvac") if isinstance(inst.get("hvac"), Mapping) else {}
    door = inst.get("door") if isinstance(inst.get("door"), Mapping) else {}
    win = inst.get("window") if isinstance(inst.get("window"), Mapping) else {}
    ext = inst.get("ext") if isinstance(inst.get("ext"), Mapping) else {}
    inter_chg = inter.get("charge") if isinstance(inter.get("charge"), Mapping) else {}

    mileage = _nonneg_float(odo.get("total_mileage"))
    if mileage is not None:
        out["total_mileage"] = mileage

    cabin = _cabin_temp_float(hvac.get("hvac_inner_temp_float"))
    if cabin is None:
        cabin = _cabin_temp(hvac.get("hvac_inner_temp"))
    if cabin is not None:
        out["cabin_temp"] = cabin

    power_kw = _nonneg_float(inter_chg.get("power"))
    if power_kw is None:
        power_kw = _nonneg_float(inter_chg.get("charge_rate"))
    if power_kw is not None:
        out["charge_power_kw"] = power_kw

    voltage = _nonneg_float(inter_chg.get("voltage"))
    if voltage is not None:
        out["charge_voltage"] = voltage

    current = _nonneg_float(inter_chg.get("electricity"))
    if current is not None:
        out["charge_current"] = current

    minutes_rem = _nonneg_int(chg.get("time_to_complete_charge_min"))
    if minutes_rem is not None:
        out["charge_minutes_remaining"] = minutes_rem

    trunk_open = _trunk_open_state(door)
    if trunk_open is not None:
        out["trunk_open"] = trunk_open

    doors_open = _any_door_open(door)
    if doors_open is not None:
        out["doors_open"] = doors_open

    windows_open = _any_window_open(win)
    if windows_open is not None:
        out["windows_open"] = windows_open

    sentry = _sentry_mode_enabled(ext.get("sentinel_mode_sensitivity"))
    if sentry is not None:
        out["sentry_mode"] = sentry

    return out


def _signed_float(value: object) -> float | None:
    if not _is_finite_number(value):
        return None
    return float(value)  # type: ignore[arg-type]


def _signed_int(value: object) -> int | None:
    if not _is_finite_number(value):
        return None
    return int(round(float(value)))  # type: ignore[arg-type]


def _bool_any(value: object) -> bool | None:
    if isinstance(value, bool):
        return value
    return _strict_bool_01(value)


def _merge_raw_json_into(out: dict[str, object], raw_json_str: object) -> bool:
    """Merge cloud ``st=19`` fields from ``raw_json`` into ``out`` without overwriting.

    Returns True if ``raw_json`` looked like a full cloud ``st=19`` payload.
    """
    if not raw_json_str or not isinstance(raw_json_str, str):
        return False
    try:
        raw = json.loads(raw_json_str)
    except (TypeError, ValueError):
        return False
    if not isinstance(raw, dict):
        return False
    has_cloud = isinstance(raw.get("instant"), dict)
    inst = raw.get("instant") if has_cloud else raw
    chg = inst.get("charge") if isinstance(inst.get("charge"), dict) else {}
    hvac = inst.get("hvac") if isinstance(inst.get("hvac"), dict) else {}
    gun = chg.get("charge_gun_status")
    if "plugStatus" not in out and isinstance(gun, (int, float)) and not isinstance(gun, bool):
        out["plugStatus"] = 1 if gun > 0 else 0
    hvac_temp = _hvac_target_temp(hvac.get("hvac_temp"))
    if "acTemperature" not in out and hvac_temp is not None:
        out["acTemperature"] = hvac_temp
    inter = raw.get("interval") if isinstance(raw.get("interval"), dict) else {}
    drv = inter.get("drive") if isinstance(inter.get("drive"), dict) else {}
    glat = drv.get("latitude")
    glon = drv.get("longitude")
    if (
        "gcj02_latitude" not in out
        and drv.get("coordType") == 2
        and drv.get("coordValid") != 0
        and isinstance(glat, (int, float))
        and isinstance(glon, (int, float))
        and not isinstance(glat, bool)
        and not isinstance(glon, bool)
        and (glat != 0 or glon != 0)
    ):
        out["gcj02_latitude"] = round(float(glat), 6)
        out["gcj02_longitude"] = round(float(glon), 6)
    for key, value in extract_raw_telemetry(raw).items():
        if key not in out:
            out[key] = value
    return has_cloud


def _merge_local_bms(
    conn: sqlite3.Connection,
    out: dict[str, object],
    vin: str | None,
    *,
    stale_timeout_s: float = 120.0,
) -> None:
    """Overlay latest ``local_bms_samples`` (T4G / GB32960) with 2-min stale zeroing."""
    has_tbl = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='local_bms_samples'"
    ).fetchone()
    if not has_tbl:
        return
    if vin:
        bms = conn.execute(
            "SELECT * FROM local_bms_samples WHERE vin = ? ORDER BY observed_at DESC LIMIT 1",
            (vin,),
        ).fetchone()
    else:
        bms = conn.execute(
            "SELECT * FROM local_bms_samples ORDER BY observed_at DESC LIMIT 1"
        ).fetchone()
    if bms is None:
        return

    keys = set(bms.keys())
    raw: dict[str, object] = {}
    if "raw_json" in keys and bms["raw_json"]:
        try:
            parsed = json.loads(bms["raw_json"])
            if isinstance(parsed, dict):
                raw = parsed
        except (TypeError, ValueError):
            raw = {}

    obs_ts = _nonneg_float(bms["observed_at"]) if "observed_at" in keys else None
    if obs_ts is not None:
        out["bms_observed_at"] = obs_ts

    gb_ts = raw.get("gb_ts")
    if isinstance(gb_ts, str) and gb_ts:
        out["gb_ts"] = gb_ts

    raw_stale = _bool_any(raw.get("gb_stale"))
    age_stale = (
        obs_ts is not None
        and stale_timeout_s > 0
        and (time.time() - obs_ts) >= stale_timeout_s
    )
    is_stale = bool(raw_stale) or age_stale
    out["gb_stale"] = is_stale

    pack_v = _nonneg_float(bms["pack_volt"]) if "pack_volt" in keys else None
    if pack_v is None:
        pack_v = _nonneg_float(raw.get("pack_volt"))
    if pack_v is not None:
        out["pack_voltage"] = round(pack_v, 1)

    pack_i = _signed_float(bms["pack_current"]) if "pack_current" in keys else None
    if pack_i is None:
        pack_i = _signed_float(raw.get("pack_current"))

    pack_kw = _signed_float(raw.get("pack_power_kw"))
    if pack_kw is None and pack_v is not None and pack_i is not None:
        pack_kw = round((pack_v * pack_i) / 1000.0, 2)

    speed_kmh = _nonneg_float(raw.get("speed_kmh"))
    dcdc_on = _bool_any(raw.get("dcdc_on"))
    t4g_charging = _bool_any(raw.get("charging"))

    # 12V EBS (ICAN 0x24a) & DC-DC output (ECAN 0x1cd)
    volt_12v = _nonneg_float(bms["volt_12v"]) if "volt_12v" in keys else None
    if volt_12v is None:
        volt_12v = _nonneg_float(raw.get("volt_12v"))
    if volt_12v is not None and 5.0 <= volt_12v <= 18.0:
        out["battery_12v_voltage"] = round(volt_12v, 2)

    soc_12v = _nonneg_int(bms["soc_12v"]) if "soc_12v" in keys else None
    if soc_12v is None:
        soc_12v = _nonneg_int(raw.get("soc_12v"))
    if soc_12v is not None and 0 <= soc_12v <= 100:
        out["battery_12v_soc"] = soc_12v

    curr_12v = _signed_float(raw.get("curr_12v"))
    if curr_12v is not None and not (-250.0 <= curr_12v <= 250.0):
        curr_12v = None
    dcdc_out_v = _nonneg_float(raw.get("dcdc_out_v"))
    if dcdc_out_v is not None and dcdc_out_v > 20.0:
        dcdc_out_v = None
    dcdc_out_a = _nonneg_int(raw.get("dcdc_out_a"))
    if dcdc_out_a is not None and dcdc_out_a > 254:
        dcdc_out_a = None
    ebs_error = _bool_any(raw.get("ebs_error"))
    if ebs_error is not None:
        out["ebs_error"] = ebs_error
    dcdc_error = _bool_any(raw.get("dcdc_error"))
    if dcdc_error is not None:
        out["dcdc_error"] = dcdc_error

    if is_stale:
        if pack_i is not None or pack_v is not None:
            out["pack_current"] = 0.0
            out["pack_power_kw"] = 0.0
        if speed_kmh is not None or pack_v is not None:
            out["vehicle_speed_kmh"] = 0.0
        if dcdc_on is not None or pack_v is not None:
            out["dcdc_active"] = False
        if curr_12v is not None:
            out["battery_12v_current"] = 0.0
        if dcdc_out_v is not None:
            out["dcdc_out_v"] = 0.0
        if dcdc_out_a is not None:
            out["dcdc_out_a"] = 0
        state_obs = _nonneg_float(out.get("observed_at"))
        state_fresh_charging = (
            out.get("chargeStatus") == 1
            and state_obs is not None
            and stale_timeout_s > 0
            and (time.time() - state_obs) < stale_timeout_s
        )
        if not state_fresh_charging and (
            t4g_charging is True
            or "charge_power_kw" in out
            or "charge_current" in out
        ):
            out["charge_power_kw"] = 0.0
            if "charge_current" in out or pack_i is not None:
                out["charge_current"] = 0.0
            if "charge_voltage" in out:
                out["charge_voltage"] = 0.0
            if "charge_minutes_remaining" in out:
                out["charge_minutes_remaining"] = 0
    else:
        if pack_i is not None:
            out["pack_current"] = round(pack_i, 1)
        if pack_kw is not None:
            out["pack_power_kw"] = round(pack_kw, 2)
        if speed_kmh is not None:
            out["vehicle_speed_kmh"] = round(speed_kmh, 1)
        if dcdc_on is not None:
            out["dcdc_active"] = dcdc_on
        if curr_12v is not None:
            out["battery_12v_current"] = round(curr_12v, 1)
        if dcdc_out_v is not None:
            out["dcdc_out_v"] = round(dcdc_out_v, 1)
        if dcdc_out_a is not None:
            out["dcdc_out_a"] = dcdc_out_a
        if t4g_charging is True and pack_kw is not None:
            out["charge_power_kw"] = round(abs(pack_kw), 2)
            if pack_v is not None:
                out["charge_voltage"] = round(pack_v, 1)
            if pack_i is not None:
                out["charge_current"] = round(abs(pack_i), 1)
        elif t4g_charging is False and out.get("chargeStatus") != 1:
            if "charge_power_kw" in out:
                out["charge_power_kw"] = 0.0
            if "charge_current" in out:
                out["charge_current"] = 0.0
            if "charge_voltage" in out:
                out["charge_voltage"] = 0.0
            if "charge_minutes_remaining" in out:
                out["charge_minutes_remaining"] = 0

    for src_col, dst_key, fn in (
        ("cell_max_mv", "cell_max_mv", _nonneg_int),
        ("cell_min_mv", "cell_min_mv", _nonneg_int),
        ("cell_diff_mv", "cell_diff_mv", _nonneg_int),
        ("temp_max_c", "battery_temp_max_c", _signed_float),
        ("temp_min_c", "battery_temp_min_c", _signed_float),
        ("insulation_kohm", "insulation_kohm", _nonneg_int),
    ):
        if src_col in keys and bms[src_col] is not None:
            val = fn(bms[src_col])
            if val is not None:
                out[dst_key] = val

    for raw_key, dst_key, fn in (
        ("motor_temp_c", "motor_temp_c", _signed_float),
        ("motor_ctrl_temp_c", "motor_ctrl_temp_c", _signed_float),
        ("t4g_rsrp", "t4g_rsrp", _signed_int),
        ("t4g_rssi", "t4g_rssi", _signed_int),
        ("t4g_net_type", "t4g_net_type", _nonneg_int),
        ("t4g_temp_c", "t4g_temp_c", _signed_float),
        ("t4g_pa_temp_c", "t4g_pa_temp_c", _signed_float),
        ("t4g_mem_avail_kb", "t4g_mem_avail_kb", _nonneg_int),
        ("t4g_rmnet5_kb", "t4g_rmnet5_kb", _nonneg_int),
    ):
        if raw_key in raw and raw[raw_key] is not None:
            val = fn(raw[raw_key])
            if val is not None:
                out[dst_key] = val

    cdcu_awake = _bool_any(raw.get("cdcu_awake"))
    if cdcu_awake is not None:
        out["cdcu_awake"] = cdcu_awake

    alarm_level = _nonneg_int(raw.get("alarm_level"))
    alarm_flags = _nonneg_int(raw.get("alarm_flags"))
    if alarm_level is not None or alarm_flags is not None:
        out["gb_alarm_level"] = alarm_level or 0
        out["gb_alarm_flags"] = alarm_flags or 0
        out["gb_alarm"] = bool((alarm_level or 0) > 0 or (alarm_flags or 0) > 0)


class NoVerifiedTransportError(RuntimeError):
    """No verified transport is injected; network access is disabled.

    Subclasses ``RuntimeError`` for backward compatibility.  Code that must
    not swallow unrelated runtime failures catches this type specifically.
    """


@runtime_checkable
class RequestTransport(Protocol):
    """Async transport interface for XPeng API requests.

    Implementations MUST be safe to call without side-effects on the
    network unless explicitly documented otherwise.
    """

    async def request(
        self,
        method: str,
        path: str,
        *,
        json_data: Mapping[str, object] | None = None,
        params: Mapping[str, object] | None = None,
    ) -> Mapping[str, object]:
        """Execute an API request and return the unwrapped data payload."""
        ...  # pragma: no cover


class OfflineTransport:
    """Returns sanitised offline preview data — never opens a socket.

    Every response carries ``dry_run=True``, ``network="disabled"``,
    and ``sendable=False`` so callers know the data is not from a real
    server.
    """

    async def request(
        self,
        method: str,
        path: str,
        *,
        json_data: Mapping[str, object] | None = None,
        params: Mapping[str, object] | None = None,
    ) -> Mapping[str, object]:
        """Return a dry-run preview envelope."""
        _LOGGER.debug("OfflineTransport: %s %s (dry-run)", method, path)
        return {
            "dry_run": True,
            "network": "disabled",
            "sendable": False,
            "method": method,
            "path": path,
        }


class SqliteBridgeTransport:
    """Read-only bridge reading latest telemetry from ``xpengmate.db``.

    Connects the Home Assistant integration to the local SQLite database
    maintained by ``xpengmate collect`` / ``xpengmate daemon`` without opening
    any network socket.  Mutating routes remain fail-closed (``sendable=False``).
    """

    def __init__(self, db_path: str | Path, *, vin: str | None = None) -> None:
        self._db_path = Path(db_path)
        self._vin = (vin or "").strip() or None

    @property
    def db_path(self) -> Path:
        return self._db_path

    def _read_latest_status(self) -> dict[str, object]:
        if not self._db_path.is_file():
            return {"source": "sqlite", "sendable": False}
        uri = f"{self._db_path.resolve().as_uri()}?mode=ro"
        conn = sqlite3.connect(uri, uri=True)
        try:
            conn.row_factory = sqlite3.Row
            cols = {
                row[1]
                for row in conn.execute("PRAGMA table_info(vehicle_states)").fetchall()
            }
            if not cols:
                return {"source": "sqlite", "sendable": False}

            wanted = [
                c
                for c in (
                    "vin",
                    "observed_at",
                    "total_mileage",
                    "available_distance",
                    "battery_soc",
                    "charging",
                    "driver_door_lock_st",
                    "hvac_on",
                    "tire_fl",
                    "tire_fr",
                    "tire_rl",
                    "tire_rr",
                    "latitude",
                    "longitude",
                    "raw_json",
                )
                if c in cols
            ]
            select_list = ", ".join(wanted)
            if self._vin and "vin" in cols:
                row = conn.execute(
                    f"SELECT {select_list} FROM vehicle_states "
                    "WHERE vin = ? ORDER BY observed_at DESC LIMIT 1",
                    (self._vin,),
                ).fetchone()
            else:
                row = conn.execute(
                    f"SELECT {select_list} FROM vehicle_states "
                    "ORDER BY observed_at DESC LIMIT 1"
                ).fetchone()
            if row is None:
                return {"source": "sqlite", "sendable": False}

            out: dict[str, object] = {"source": "sqlite", "sendable": False}
            keys = set(row.keys())
            if "observed_at" in keys and row["observed_at"] is not None:
                obs_at = _nonneg_float(row["observed_at"])
                if obs_at is not None and obs_at > 0:
                    out["observed_at"] = obs_at
            if "battery_soc" in keys and row["battery_soc"] is not None:
                out["batteryLevel"] = row["battery_soc"]
            if "available_distance" in keys and row["available_distance"] is not None:
                out["remainRange"] = row["available_distance"]
            if "charging" in keys and row["charging"] is not None:
                out["chargeStatus"] = 1 if row["charging"] else 0
            if (
                "driver_door_lock_st" in keys
                and row["driver_door_lock_st"] is not None
            ):
                out["lockStatus"] = row["driver_door_lock_st"]
            if "hvac_on" in keys and row["hvac_on"] is not None:
                out["acStatus"] = row["hvac_on"]
            for tire_key in ("tire_fl", "tire_fr", "tire_rl", "tire_rr"):
                if tire_key in keys and row[tire_key] is not None:
                    valid_tp = _valid_tire_pressure(row[tire_key])
                    if valid_tp is not None:
                        out[tire_key] = valid_tp
            if "latitude" in keys and row["latitude"] is not None:
                out["latitude"] = row["latitude"]
            if "longitude" in keys and row["longitude"] is not None:
                out["longitude"] = row["longitude"]
            if "total_mileage" in keys and row["total_mileage"] is not None:
                col_mileage = _nonneg_float(row["total_mileage"])
                if col_mileage is not None:
                    out["total_mileage"] = col_mileage
            if "raw_json" in keys and row["raw_json"]:
                has_cloud = _merge_raw_json_into(out, row["raw_json"])
                if not has_cloud:
                    # Latest row came from local/T4G ingest; backfill cloud-only
                    # st=19 fields (cabin temp, doors/windows/sentry/plug) from
                    # the newest cloud row so HA restarts never lose them.
                    row_vin = row["vin"] if "vin" in keys else self._vin
                    if row_vin and "vin" in cols:
                        cloud_row = conn.execute(
                            "SELECT raw_json FROM vehicle_states "
                            "WHERE vin = ? AND raw_json LIKE '%\"instant\"%' "
                            "ORDER BY observed_at DESC LIMIT 1",
                            (row_vin,),
                        ).fetchone()
                    else:
                        cloud_row = conn.execute(
                            "SELECT raw_json FROM vehicle_states "
                            "WHERE raw_json LIKE '%\"instant\"%' "
                            "ORDER BY observed_at DESC LIMIT 1"
                        ).fetchone()
                    if cloud_row is not None and cloud_row["raw_json"]:
                        _merge_raw_json_into(out, cloud_row["raw_json"])

            eff_vin = (row["vin"] if "vin" in keys and row["vin"] else self._vin)
            _merge_local_bms(conn, out, eff_vin)
            return out
        except sqlite3.Error as exc:
            _LOGGER.warning("SqliteBridgeTransport read failed: %s", exc)
            return {"source": "sqlite", "sendable": False}
        finally:
            conn.close()

    async def request(
        self,
        method: str,
        path: str,
        *,
        json_data: Mapping[str, object] | None = None,
        params: Mapping[str, object] | None = None,
    ) -> Mapping[str, object]:
        """Return latest SQLite status snapshot; refuse mutating routes."""
        if path == _STATUS_PATH:
            return await asyncio.to_thread(self._read_latest_status)
        _LOGGER.debug(
            "SqliteBridgeTransport: refusing non-status route %s %s", method, path
        )
        return {
            "dry_run": True,
            "network": "disabled",
            "sendable": False,
            "method": method,
            "path": path,
        }
