"""Direct local vehicle telemetry ingest (G6 Hub / T4G node -> XPengMate).

Bypasses cloud API authentication by accepting structured JSON snapshots pushed
directly over LAN from the head unit (``g6-hub``) or a T4G low-power telemetry
node. Performs ECU sleep-sentinel sanitization and delta deduplication, then
writes both standard ``vehicles``/``vehicle_states`` rows (unlocking every
existing Web/Grafana/HA view) and high-resolution ``local_bms_samples`` rows
(real NVM SOH, cell voltage spread, insulation resistance, 12V battery, eMMC).
"""

from __future__ import annotations

import math
import re
import time
from pathlib import Path
from typing import Any, Dict, Mapping, Optional

from .geofence import gcj02_to_wgs84
from .models import Vehicle, VehicleState
from .storage import Database

__all__ = [
    "MAX_INGEST_BODY_BYTES",
    "ECU_SENTINEL_INTS",
    "sanitize_float",
    "sanitize_int",
    "ingest_local_payload",
]

MAX_INGEST_BODY_BYTES = 65536

# Common ECU/CAN sleep-state invalid full-scale sentinels observed on F30/M03.
ECU_SENTINEL_INTS = frozenset({255, 1023, 2047, 4095, 32767, 65535})


def sanitize_float(
    value: Any,
    *,
    lo: Optional[float] = None,
    hi: Optional[float] = None,
    reject_sentinels: bool = True,
) -> Optional[float]:
    """Parse finite float and strip ECU sleep sentinels / out-of-range junk."""
    if value is None or isinstance(value, bool):
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    if math.isnan(num) or math.isinf(num):
        return None
    if reject_sentinels:
        rounded = round(num)
        if abs(num - rounded) < 1e-6 and int(rounded) in ECU_SENTINEL_INTS:
            return None
        if abs(num - 6553.5) < 1e-3 or abs(num - 655.35) < 1e-3 or abs(num - 25.5) < 1e-3:
            return None
    if lo is not None and num < lo:
        return None
    if hi is not None and num > hi:
        return None
    return num


def sanitize_int(
    value: Any,
    *,
    lo: Optional[int] = None,
    hi: Optional[int] = None,
    reject_sentinels: bool = True,
) -> Optional[int]:
    """Parse integer and strip ECU sleep sentinels / out-of-range junk."""
    if value is None or isinstance(value, bool):
        return None
    try:
        if isinstance(value, int):
            num = value
        else:
            fval = float(value)
            if math.isnan(fval) or math.isinf(fval):
                return None
            num = int(round(fval))
    except (TypeError, ValueError):
        return None
    if reject_sentinels and num in ECU_SENTINEL_INTS:
        return None
    if lo is not None and num < lo:
        return None
    if hi is not None and num > hi:
        return None
    return num


def _first_present(payload: Mapping[str, Any], *keys: str) -> Any:
    for key in keys:
        if key in payload and payload[key] is not None:
            return payload[key]
    return None


_MIN_EPOCH_S = 946_684_800.0     # 2000-01-01T00:00:00Z
_MAX_EPOCH_S = 4_102_444_800.0   # 2100-01-01T00:00:00Z


def _parse_observed_at(payload: Mapping[str, Any]) -> float:
    raw = _first_present(payload, "observed_at", "timestamp", "ts_ms", "timestamp_ms")
    if raw is None or isinstance(raw, bool):
        return time.time()
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return time.time()
    if math.isnan(val) or math.isinf(val) or val <= 0:
        return time.time()
    # Epoch milliseconds -> seconds
    if val > 100_000_000_000.0:
        val /= 1000.0
    if not (_MIN_EPOCH_S <= val <= _MAX_EPOCH_S):
        return time.time()
    return val


_VIN_RE = re.compile(r"^[A-Za-z0-9_.:-]{4,32}$")
_UNSAFE_HTML_CHARS = str.maketrans("", "", "<>\"'&")


def _valid_vin(value: str) -> bool:
    return bool(_VIN_RE.match(value))


def _sanitize_text(value: Any, *, max_len: int) -> Optional[str]:
    if value is None:
        return None
    cleaned = "".join(
        ch for ch in str(value) if ord(ch) >= 32 and ord(ch) != 127
    ).translate(_UNSAFE_HTML_CHARS).strip()
    if not cleaned:
        return None
    return cleaned[:max_len]


def _extract_tires(payload: Mapping[str, Any]) -> Dict[str, Optional[float]]:
    tires_obj = payload.get("tires") if isinstance(payload.get("tires"), Mapping) else {}
    out: Dict[str, Optional[float]] = {}
    for corner in ("fl", "fr", "rl", "rr"):
        raw = _first_present(
            tires_obj, corner, f"tire_{corner}", f"tpms_{corner}"
        )
        if raw is None:
            raw = _first_present(payload, f"tire_{corner}", f"tpms_{corner}_kpa")
        val = sanitize_float(raw, lo=50.0, hi=500.0)
        # Convert bar (e.g. 2.5) or kPa (e.g. 250) consistently; keep raw bar/kPa
        # if in plausible bar range [0.5, 6.0].
        if val is None:
            val = sanitize_float(raw, lo=0.5, hi=6.0)
        out[f"tire_{corner}"] = val
    return out


def ingest_local_payload(
    db_path: Path,
    payload: Mapping[str, Any],
    *,
    min_interval_s: float = 1800.0,
    default_vin: Optional[str] = None,
) -> Dict[str, Any]:
    """Validate, sanitize, and persist a local vehicle telemetry snapshot."""
    if not isinstance(payload, Mapping):
        raise ValueError("payload must be a JSON object")

    raw_vin = _first_present(payload, "vin", "device_id")
    vin = str(raw_vin).strip() if raw_vin is not None else ""
    if not _valid_vin(vin):
        # Privacy-preserving T4G mode (include_vin=false): bind to default_vin,
        # or auto-bind to the sole existing vehicle in the SQLite DB so cloud
        # and T4G streams merge onto one canonical vehicle without duplicating.
        fallback_vin = (default_vin or "").strip()
        if _valid_vin(fallback_vin):
            vin = fallback_vin
        elif Path(db_path).exists():
            probe_db = Database(db_path, read_only=True)
            try:
                existing = probe_db.vehicles()
                if len(existing) == 1:
                    vin = str(existing[0]["vin"])
            finally:
                probe_db.close()
        if not _valid_vin(vin):
            veh_alias = _first_present(payload, "vehicle")
            alias_s = str(veh_alias).strip() if veh_alias is not None else ""
            if _valid_vin(alias_s):
                vin = alias_s
    if not _valid_vin(vin):
        raise ValueError("vin (or device_id) must match ^[A-Za-z0-9_.:-]{4,32}$")

    source = _sanitize_text(_first_present(payload, "source"), max_len=64) or "local-vehicle"
    observed_at = _parse_observed_at(payload)
    force = bool(payload.get("force", False))

    model_code = _sanitize_text(_first_present(payload, "vehicle_type_code", "model_code"), max_len=32) or "F30"
    model_name = _sanitize_text(_first_present(payload, "vehicle_type_name", "model_name"), max_len=64)
    plate_no = _sanitize_text(_first_present(payload, "plate_no"), max_len=32)

    odometer_km = sanitize_float(
        _first_present(payload, "odometer_km", "total_mileage"),
        lo=0.0,
        hi=2_000_000.0,
        reject_sentinels=False,
    )
    soc_hv = sanitize_float(
        _first_present(payload, "soc_hv", "battery_soc", "soc"),
        lo=0.0,
        hi=100.0,
    )
    available_distance = sanitize_float(
        _first_present(payload, "available_distance", "range_km"),
        lo=0.0,
        hi=1500.0,
    )
    charging_raw = _first_present(payload, "charging")
    charging = None if charging_raw is None else (1 if bool(charging_raw) else 0)
    locked_raw = _first_present(payload, "driver_door_lock_st", "locked")
    locked = None if locked_raw is None else (1 if bool(locked_raw) else 0)
    hvac_raw = _first_present(payload, "hvac_on")
    hvac_on = None if hvac_raw is None else (1 if bool(hvac_raw) else 0)
    latitude = sanitize_float(_first_present(payload, "latitude", "lat"), lo=-90.0, hi=90.0, reject_sentinels=False)
    longitude = sanitize_float(_first_present(payload, "longitude", "lon", "lng"), lo=-180.0, hi=180.0, reject_sentinels=False)
    if latitude is not None and longitude is not None:
        coord_sys = str(_first_present(payload, "coord_system", "datum") or "").strip().lower()
        # xp-t4g-node reads CDU_TBOX/gps (GCJ-02) before the first GB/T 32960 (WGS-84) frame arrives.
        is_pre_gb_t4g_gps = (
            not coord_sys
            and source == "xp-t4g-node"
            and "gb_ts" not in payload
            and "gb_stale" not in payload
        )
        if coord_sys in {"gcj02", "gcj-02"} or is_pre_gb_t4g_gps:
            latitude, longitude = gcj02_to_wgs84(latitude, longitude)
    tires = _extract_tires(payload)

    cell_max_mv = sanitize_int(_first_present(payload, "cell_max_mv"), lo=1500, hi=5000)
    cell_min_mv = sanitize_int(_first_present(payload, "cell_min_mv"), lo=1500, hi=5000)
    if cell_max_mv is not None and cell_min_mv is not None and cell_max_mv < cell_min_mv:
        cell_max_mv = None
        cell_min_mv = None
    raw_cell_diff = _first_present(payload, "cell_diff_mv", "cell_delta_mv")
    cell_diff_mv = sanitize_int(raw_cell_diff, lo=0, hi=2000)
    if raw_cell_diff is None and cell_max_mv is not None and cell_min_mv is not None:
        cell_diff_mv = cell_max_mv - cell_min_mv

    temp_max_c = sanitize_float(_first_present(payload, "temp_max_c"), lo=-50.0, hi=120.0)
    temp_min_c = sanitize_float(_first_present(payload, "temp_min_c"), lo=-50.0, hi=120.0)
    if temp_max_c is not None and temp_min_c is not None and temp_max_c < temp_min_c:
        temp_max_c = None
        temp_min_c = None

    bms_sample: Dict[str, Any] = {
        "source": source,
        "odometer_km": odometer_km,
        "soc_hv": soc_hv,
        "soh_display": sanitize_float(_first_present(payload, "soh_display", "soh_pct"), lo=1.0, hi=120.0),
        "soh_calc": sanitize_float(_first_present(payload, "soh_calc", "soh_calc_pct"), lo=1.0, hi=120.0),
        "soh_nvm": sanitize_float(_first_present(payload, "soh_nvm", "soh_nvm_pct"), lo=1.0, hi=120.0),
        "cell_max_mv": cell_max_mv,
        "cell_min_mv": cell_min_mv,
        "cell_diff_mv": cell_diff_mv,
        "temp_max_c": temp_max_c,
        "temp_min_c": temp_min_c,
        "pack_volt": sanitize_float(_first_present(payload, "pack_volt", "pack_voltage_v"), lo=100.0, hi=1000.0),
        "pack_current": sanitize_float(_first_present(payload, "pack_current", "pack_current_a"), lo=-1500.0, hi=1500.0),
        "insulation_kohm": sanitize_int(_first_present(payload, "insulation_kohm"), lo=0, hi=200000, reject_sentinels=False),
        "volt_12v": sanitize_float(_first_present(payload, "volt_12v", "battery_12v_v"), lo=5.0, hi=18.0),
        "soc_12v": sanitize_int(_first_present(payload, "soc_12v", "ebs_12v_soc_pct"), lo=0, hi=100),
        "charge_ah_total": sanitize_int(_first_present(payload, "charge_ah_total"), lo=0, hi=5_000_000, reject_sentinels=False),
        "discharge_ah_total": sanitize_int(_first_present(payload, "discharge_ah_total"), lo=0, hi=5_000_000, reject_sentinels=False),
        "battery_life_s": sanitize_int(_first_present(payload, "battery_life_s"), lo=0, hi=2_000_000_000, reject_sentinels=False),
        "emmc_life": sanitize_int(_first_present(payload, "emmc_life", "cdcu_emmc_life"), lo=0, hi=100),
        "tmcu_storage_life": sanitize_int(_first_present(payload, "tmcu_storage_life"), lo=0, hi=100),
        "dtc_active_count": sanitize_int(_first_present(payload, "dtc_active_count"), lo=0, hi=500),
        "raw": dict(payload),
    }

    has_bms_fields = any(
        bms_sample[k] is not None
        for k in (
            "soh_display", "soh_calc", "soh_nvm", "cell_diff_mv",
            "pack_volt", "pack_current", "insulation_kohm", "volt_12v", "soc_12v",
            "emmc_life", "dtc_active_count",
        )
    ) or any(
        k in payload
        for k in ("cdcu_awake", "dcdc_on", "t4g_rsrp", "t4g_temp_c", "gb_stale", "gb_ts")
    )
    has_state_fields = any(
        v is not None
        for v in (soc_hv, odometer_km, available_distance, charging, locked, hvac_on, latitude, longitude)
    )
    has_tires = any(v is not None for v in tires.values())

    state_inserted = False
    bms_inserted = False
    bms_deduped = False

    db = Database(db_path)
    try:
        db.upsert_vehicle(
            Vehicle(
                vin=vin,
                vehicle_type_code=model_code,
                vehicle_type_name=str(model_name) if model_name else None,
                plate_no=str(plate_no) if plate_no else None,
                total_mileage=odometer_km,
                raw={"source": source},
            )
        )

        if has_state_fields:
            prev_state = db.latest_state(vin)
            skip_state = False
            if not force and prev_state is not None:
                age = observed_at - float(prev_state["observed_at"])
                if 0 <= age < min_interval_s:
                    same_soc = _near(prev_state["battery_soc"], soc_hv, 0.5)
                    same_odo = _near(prev_state["total_mileage"], odometer_km, 0.5)
                    same_chg = (charging is None or prev_state["charging"] == charging)
                    if same_soc and same_odo and same_chg:
                        skip_state = True
            if not skip_state:
                # Preserve cloud-only snapshot fields (range, lock, HVAC) when
                # T4G/local payload omits them, so latest vehicle_states stays
                # complete across HA restarts.
                eff_odo = odometer_km if odometer_km is not None else (prev_state["total_mileage"] if prev_state is not None else None)
                eff_range = available_distance if available_distance is not None else (prev_state["available_distance"] if prev_state is not None else None)
                eff_soc = soc_hv if soc_hv is not None else (prev_state["battery_soc"] if prev_state is not None else None)
                eff_chg = charging if charging is not None else (prev_state["charging"] if prev_state is not None else None)
                eff_lock = locked if locked is not None else (prev_state["driver_door_lock_st"] if prev_state is not None else None)
                eff_hvac = hvac_on if hvac_on is not None else (prev_state["hvac_on"] if prev_state is not None else None)
                eff_lat = latitude if latitude is not None else (prev_state["latitude"] if prev_state is not None else None)
                eff_lon = longitude if longitude is not None else (prev_state["longitude"] if prev_state is not None else None)
                db.add_state(
                    vin,
                    VehicleState(
                        total_mileage=eff_odo,
                        available_distance=eff_range,
                        battery_soc=eff_soc,
                        fast_charge_port_status=1 if eff_chg == 1 else (0 if eff_chg == 0 else None),
                        driver_door_lock_st=eff_lock,
                        hvac_on=eff_hvac,
                        latitude=eff_lat,
                        longitude=eff_lon,
                        raw={"source": source, **dict(payload)},
                    ),
                    observed_at=observed_at,
                )
                if prev_state is not None and not has_tires:
                    prev_tires = {
                        c: prev_state[c]
                        for c in ("tire_fl", "tire_fr", "tire_rl", "tire_rr")
                        if prev_state[c] is not None
                    }
                    if prev_tires:
                        db.add_tire_reading(vin, prev_tires, observed_at=prev_state["tire_updated_at"] or observed_at)
                state_inserted = True

        if has_tires:
            db.add_tire_reading(vin, tires, observed_at=observed_at)

        if has_bms_fields:
            # T4G daemon already performs edge deduplication and 60s throttling,
            # so use a 60s floor for xp-t4g-node rather than 1800s.
            eff_bms_interval = min(min_interval_s, 60.0) if source == "xp-t4g-node" else min_interval_s
            bms_inserted, bms_deduped = db.add_local_bms_sample(
                vin,
                bms_sample,
                observed_at=observed_at,
                min_interval_s=eff_bms_interval,
                force=force,
            )

        db.log_poll(
            endpoint=f"local_ingest:{source}",
            ok=True,
            vin=vin,
            code="200",
            msg="deduped" if (bms_deduped and not state_inserted) else "ok",
            rows=(1 if state_inserted else 0) + (1 if bms_inserted else 0),
        )
    finally:
        db.close()

    return {
        "ok": True,
        "vin": vin,
        "source": source,
        "observed_at": observed_at,
        "state_inserted": state_inserted,
        "bms_inserted": bms_inserted,
        "deduplicated": bms_deduped and not state_inserted,
        "tires_updated": has_tires,
    }


def _near(a: Any, b: Any, eps: float) -> bool:
    if a is None and b is None:
        return True
    if a is None or b is None:
        return False
    try:
        return abs(float(a) - float(b)) < eps
    except (TypeError, ValueError):
        return False
