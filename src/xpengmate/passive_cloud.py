"""Zero-wakeup passive cloud-cache policy, MQTT push decoder, and cadence guard.

12V battery protection boundary (empirically verified on live vehicles):

* MQTT ``service_type=19, cmd_type=2`` (``READ_STATUS_MQTT``) is **NOT**
  wake-free: publishing it triggers a vehicle T-Box ``bootup`` approximately
  12 seconds later (observed 5-25 s window). Frequent parked polling drives
  repeated 12V discharge and HV DC-DC top-up cycles.
* Cloud-database / analytics endpoints (``my_vehicles``, ``trips_*``,
  ``energy_*``, ``latest_charging_record``, maintenance records, auth/TEE
  endpoints) read server-side storage without contacting the vehicle T-Box.
* Passive-only channels (subscribing to ``Xmart/Msg/User/<uid>`` or
  ``Xp/Msg/Push/<deviceId>`` without ever publishing ``service_type=19``,
  local vehicle-pushed ``/api/ingest/local``, and local iOS widget cache)
  impose zero T-Box wakeup overhead.

This module is pure Python stdlib (>=3.9), performs no network I/O, never
publishes MQTT commands, and persists decoded events exclusively through the
public :class:`~xpengmate.storage.Database` API.
"""

from __future__ import annotations

import json
import math
import re
import time
import urllib.parse
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Dict, FrozenSet, Mapping, Optional, Tuple, Union

from .car_commands import (
    COMMANDS as _CAR_COMMANDS,
    EXTENDED_MQTT_COMMANDS as _EXTENDED_MQTT_COMMANDS,
    READ_SHADE_MQTT as _READ_SHADE_MQTT,
    READ_STATUS_MQTT as _READ_STATUS_MQTT,
)
from .endpoints import Endpoint, REGISTRY as _ENDPOINT_REGISTRY
from .geofence import gcj02_to_wgs84
from .models import (
    ChargingSnapshot,
    TimestampUnit,
    VehicleState,
    _b,
    _f,
    _i,
    _ms,
    _s,
)
from .storage import Database

__all__ = [
    "WakeupRisk",
    "ZERO_WAKE_ALLOWED_RISKS",
    "MAX_PASSIVE_FRAME_BYTES",
    "MIN_SAFE_ACTIVE_IDLE_INTERVAL_S",
    "RECOMMENDED_ACTIVE_IDLE_INTERVAL_S",
    "RECOMMENDED_MAX_IDLE_INTERVAL_S",
    "TBOX_WAKE_LAG_MEDIAN_S",
    "VALID_POLL_MODES",
    "classify_endpoint_wakeup",
    "assert_zero_wakeup_allowed",
    "is_zero_wakeup_allowed",
    "endpoint_wakeup_policy",
    "zero_wakeup_endpoints",
    "passive_subscribe_topics",
    "PassivePushEvent",
    "parse_passive_mqtt_push",
    "ingest_passive_push",
    "PollCadenceDecision",
    "validate_poll_cadence",
]


class WakeupRisk(str, Enum):
    """T-Box / 12V wakeup classification for an endpoint or telemetry action."""

    #: Reads cloud-side database or cached report tables; never contacts T-Box.
    ZERO_WAKE_CLOUD_DB = "zero_wake_cloud_db"
    #: Receives unsolicited pushes or local ingest without polling the vehicle.
    PASSIVE_LISTEN_ONLY = "passive_listen_only"
    #: Actively queries or commands the vehicle; wakes T-Box (~12s bootup lag).
    WAKES_VEHICLE = "wakes_vehicle"
    #: Unclassified or unverified route; blocked fail-closed in passive mode.
    UNKNOWN = "unknown"


#: Only these two risk classes are permitted under zero-wakeup passive mode.
ZERO_WAKE_ALLOWED_RISKS: FrozenSet[WakeupRisk] = frozenset({
    WakeupRisk.ZERO_WAKE_CLOUD_DB,
    WakeupRisk.PASSIVE_LISTEN_ONLY,
})

#: Maximum allowed inbound passive MQTT frame size (1 MiB).
MAX_PASSIVE_FRAME_BYTES: int = 1024 * 1024

#: Minimum idle interval (seconds) allowed in ``active`` mode without override.
MIN_SAFE_ACTIVE_IDLE_INTERVAL_S: float = 1800.0

#: Recommended parked idle interval (seconds) for ``active`` polling.
RECOMMENDED_ACTIVE_IDLE_INTERVAL_S: float = 3600.0

#: Recommended parked backoff ceiling (seconds, 6 hours) for 12V safety.
RECOMMENDED_MAX_IDLE_INTERVAL_S: float = 21600.0

#: Empirically observed median delay (seconds) from MQTT st=19 to T-Box bootup.
TBOX_WAKE_LAG_MEDIAN_S: float = 12.0

#: Valid polling mode names for :func:`validate_poll_cadence`.
VALID_POLL_MODES: FrozenSet[str] = frozenset({
    "active",
    "passive-mqtt",
    "cloud-cache",
    "hybrid",
})

#: TPMS invalid-reading sentinel (``TpmsInfo.PRESSURE_INVALID``).
_TPMS_INVALID_SENTINEL: float = 701.0

#: MQTT service types known to wake / command the vehicle T-Box.
_WAKING_MQTT_SERVICE_TYPES: FrozenSet[int] = frozenset({3, 5, 6, 8, 9, 12, 19})

#: Regex for MQTT service-type shorthand tokens such as ``mqtt:st19``,
#: ``mqtt:st=19``, ``mqtt:service_type=19``.
_MQTT_ST_RE = re.compile(
    r"^mqtt:(?:st=?|service_type=)(\d+)$",
    re.IGNORECASE,
)

#: Strict inbound passive subscribe topic matchers (no wildcards, NUL, or control/whitespace).
_USER_MSG_TOPIC_RE = re.compile(r"^Xmart/Msg/User/([^/#+\s\x00-\x1f\x7f]+)$")
_DEVICE_PUSH_TOPIC_RE = re.compile(r"^Xp/Msg/Push/([^/#+\s\x00-\x1f\x7f]+)$")
_OUTBOUND_MQTT_PREFIXES: Tuple[str, ...] = (
    "xmart/send/user/",
    "xmart/msg/tbox/",
)

#: Classification of every registered :mod:`xpengmate.endpoints` route name.
#: ``mona_vehicle_status`` sits under the RVC gateway and is treated as waking;
#: ``mona_repair_mode`` is an unverified Mona route and stays ``UNKNOWN``
#: (fail-closed) until corroborated against live T-Box bootup logs.
_REGISTERED_ENDPOINT_RISK: Dict[str, WakeupRisk] = {
    "my_vehicles": WakeupRisk.ZERO_WAKE_CLOUD_DB,
    "vehicle_capabilities": WakeupRisk.ZERO_WAKE_CLOUD_DB,
    "widget_vehicle_state": WakeupRisk.ZERO_WAKE_CLOUD_DB,
    "trips_list": WakeupRisk.ZERO_WAKE_CLOUD_DB,
    "trip_detail": WakeupRisk.ZERO_WAKE_CLOUD_DB,
    "trip_summary": WakeupRisk.ZERO_WAKE_CLOUD_DB,
    "drive_overview": WakeupRisk.ZERO_WAKE_CLOUD_DB,
    "trips_hist_entrance": WakeupRisk.ZERO_WAKE_CLOUD_DB,
    "energy_day_detail": WakeupRisk.ZERO_WAKE_CLOUD_DB,
    "energy_drive_section": WakeupRisk.ZERO_WAKE_CLOUD_DB,
    "energy_preview_list": WakeupRisk.ZERO_WAKE_CLOUD_DB,
    "energy_week_summary": WakeupRisk.ZERO_WAKE_CLOUD_DB,
    "energy_vehicle_list": WakeupRisk.ZERO_WAKE_CLOUD_DB,
    "energy_vehicle_info": WakeupRisk.ZERO_WAKE_CLOUD_DB,
    "latest_charging_record": WakeupRisk.ZERO_WAKE_CLOUD_DB,
    "maintain_status": WakeupRisk.ZERO_WAKE_CLOUD_DB,
    "maintenance_plan": WakeupRisk.ZERO_WAKE_CLOUD_DB,
    "maintenance_records": WakeupRisk.ZERO_WAKE_CLOUD_DB,
    "tire_data": WakeupRisk.ZERO_WAKE_CLOUD_DB,
    "repair_mode_info": WakeupRisk.ZERO_WAKE_CLOUD_DB,
    "repair_start_auth": WakeupRisk.ZERO_WAKE_CLOUD_DB,
    "mona_vehicle_status": WakeupRisk.WAKES_VEHICLE,
    "mona_repair_mode": WakeupRisk.UNKNOWN,
}


def _normalize_target(name_or_path: str) -> str:
    """Normalise an endpoint name, HTTP path, full URL, or action identifier."""
    text = name_or_path.strip()
    if not text:
        return ""
    if "://" in text:
        parsed = urllib.parse.urlsplit(text)
        text = parsed.path or ""
    else:
        for sep in ("?", "#"):
            if sep in text:
                text = text.split(sep, 1)[0]
    if text.startswith("/") and len(text) > 1:
        text = text.rstrip("/")
    return text


def _build_policy_lookup() -> Dict[str, WakeupRisk]:
    table: Dict[str, WakeupRisk] = {}

    def _put(key: str, risk: WakeupRisk) -> None:
        table[key.lower()] = risk

    # All registered endpoints.py routes (both logical name and HTTP path).
    for ep_name, ep in _ENDPOINT_REGISTRY.items():
        risk = _REGISTERED_ENDPOINT_RISK.get(ep_name, WakeupRisk.UNKNOWN)
        _put(ep_name, risk)
        _put(_normalize_target(ep.path), risk)

    # Shorthand aliases & cloud-only auth/account/charging-history endpoints.
    for key in (
        "charging_latest",
        "tee_indiv",
        "teeindiv4app",
        "/biz/v5/secure/teeindiv4app",
        "create_mqtt_account",
        "createmqttaccount",
        "/biz/v5/mqtt/createmqttaccount/app",
        "token_refresh",
        "/sso/app/v3/token/refresh",
        "/chargeorder/orderchargelist",
        "/chargeorder/orderchargelistv2",
        "/chargeorder/orderdetailv2",
        "/chargeorder/orderchargesummary",
        "/charge/record/user/getuserchargerecord",
        "/charge/privateorder/orderlist",
        "/charge/privateorder/orderdetail",
    ):
        _put(key, WakeupRisk.ZERO_WAKE_CLOUD_DB)

    # Zero-wakeup passive listen / local ingest channels.
    for key in (
        "mqtt:subscribe_only",
        "mqtt:passive_listen",
        "mqtt:subscribe",
        "passive_mqtt",
        "passive-mqtt",
        "local_ingest",
        "/api/ingest/local",
        "ios_widget_cache",
        "widget_cache",
    ):
        _put(key, WakeupRisk.PASSIVE_LISTEN_ONLY)

    # Confirmed / high-probability vehicle-waking actions and routes.
    for key in (
        "awakenvehicle",
        "awaken_vehicle",
        "/sp-vowner-mapp/p/api/rvc/v1/awakenvehicle",
        "getvehiclestatus",
        "get_vehicle_status",
        "/sp-vowner-mapp/p/api/rvc/v3/getvehiclestatus",
        "heartbeat",
        "/sp-vowner-mapp/p/api/vehicle/v1/heartbeat",
        "startconditioncheck",
        "/sp-vowner-mapp/p/api/ota/v1/startconditioncheck",
        "/flow/cv2/remote/keyless/maintain/authorize",
        "read_status_mqtt",
        "read_shade_mqtt",
        _READ_STATUS_MQTT.id,
        f"mqtt:{_READ_STATUS_MQTT.id}",
        _READ_SHADE_MQTT.id,
        f"mqtt:{_READ_SHADE_MQTT.id}",
        "hvac.temperature",
        "mqtt:hvac.temperature",
        "sentinel.sensitivity",
        "mqtt:sentinel.sensitivity",
    ):
        _put(key, WakeupRisk.WAKES_VEHICLE)

    # Every declared HTTP and MQTT control command in car_commands.py wakes.
    for cmd_id in _CAR_COMMANDS:
        _put(cmd_id, WakeupRisk.WAKES_VEHICLE)
        _put(f"rvc:{cmd_id}", WakeupRisk.WAKES_VEHICLE)
    for alias in (
        "car_lock",
        "car_unlock",
        "car_find_vehicle",
        "car_find_horn",
        "car_find_direction_lamp",
        "car_open_trunk",
        "car_close_trunk",
        "car_start",
    ):
        _put(alias, WakeupRisk.WAKES_VEHICLE)
    for mqtt_cmd_id in _EXTENDED_MQTT_COMMANDS:
        _put(mqtt_cmd_id, WakeupRisk.WAKES_VEHICLE)
        _put(f"mqtt:{mqtt_cmd_id}", WakeupRisk.WAKES_VEHICLE)

    return table


_POLICY_LOOKUP: Dict[str, WakeupRisk] = _build_policy_lookup()


def classify_endpoint_wakeup(name_or_path: str) -> WakeupRisk:
    """Classify an endpoint name, HTTP path/URL, or MQTT action by wakeup risk.

    Unknown or malformed inputs always return :attr:`WakeupRisk.UNKNOWN` so
    callers using :func:`assert_zero_wakeup_allowed` fail closed.
    """
    if not isinstance(name_or_path, str):
        return WakeupRisk.UNKNOWN
    raw = name_or_path.strip()
    if not raw:
        return WakeupRisk.UNKNOWN

    # Concrete passive subscribe topics (case-sensitive prefix per broker spec).
    if _USER_MSG_TOPIC_RE.match(raw) or _DEVICE_PUSH_TOPIC_RE.match(raw):
        return WakeupRisk.PASSIVE_LISTEN_ONLY

    norm = _normalize_target(raw)
    if not norm:
        return WakeupRisk.UNKNOWN
    low = norm.lower()

    direct = _POLICY_LOOKUP.get(low)
    if direct is not None:
        return direct

    # Outbound MQTT publish topics / actions always wake or target T-Box.
    if low.startswith(_OUTBOUND_MQTT_PREFIXES) or low.startswith("mqtt:publish"):
        return WakeupRisk.WAKES_VEHICLE

    # Explicit MQTT service_type tokens (e.g. mqtt:st19, mqtt:service_type=19).
    st_match = _MQTT_ST_RE.match(low)
    if st_match is not None:
        service_type = int(st_match.group(1))
        if service_type in _WAKING_MQTT_SERVICE_TYPES:
            return WakeupRisk.WAKES_VEHICLE
        return WakeupRisk.UNKNOWN

    # Any RVC gateway path or rvc: command namespace wakes the vehicle.
    if (
        "/sp-vowner-mapp/p/api/rvc/" in low
        or low == "/sp-vowner-mapp/p/api/rvc"
        or low.startswith(("rvc:", "rvc/"))
    ):
        return WakeupRisk.WAKES_VEHICLE

    return WakeupRisk.UNKNOWN


def is_zero_wakeup_allowed(name_or_path: str) -> bool:
    """Return ``True`` iff ``name_or_path`` is explicitly safe in passive mode."""
    return classify_endpoint_wakeup(name_or_path) in ZERO_WAKE_ALLOWED_RISKS


def assert_zero_wakeup_allowed(name_or_path: str) -> WakeupRisk:
    """Fail-closed guard for zero-wakeup passive mode.

    Returns the :class:`WakeupRisk` when explicitly permitted
    (``ZERO_WAKE_CLOUD_DB`` or ``PASSIVE_LISTEN_ONLY``). Raises
    :class:`PermissionError` for any ``WAKES_VEHICLE`` or ``UNKNOWN`` target.
    """
    risk = classify_endpoint_wakeup(name_or_path)
    if risk in ZERO_WAKE_ALLOWED_RISKS:
        return risk
    if risk is WakeupRisk.WAKES_VEHICLE:
        raise PermissionError(
            f"Zero-wakeup policy blocked {name_or_path!r} "
            f"(risk={risk.value}): wakes vehicle T-Box (~+{int(TBOX_WAKE_LAG_MEDIAN_S)}s "
            f"bootup lag) and drains 12V battery; forbidden in passive mode."
        )
    raise PermissionError(
        f"Zero-wakeup policy blocked unclassified action {name_or_path!r} "
        f"(risk={risk.value}): fail-closed guard only allows verified "
        f"cloud-DB or passive-listen operations."
    )


def endpoint_wakeup_policy() -> Dict[str, WakeupRisk]:
    """Return a name -> :class:`WakeupRisk` map for every registered endpoint."""
    return {
        name: classify_endpoint_wakeup(name)
        for name in sorted(_ENDPOINT_REGISTRY)
    }


def zero_wakeup_endpoints() -> Tuple[Endpoint, ...]:
    """Return all registered :mod:`xpengmate.endpoints` routes safe for passive sync."""
    return tuple(
        ep
        for name, ep in sorted(_ENDPOINT_REGISTRY.items())
        if classify_endpoint_wakeup(name) is WakeupRisk.ZERO_WAKE_CLOUD_DB
    )


def passive_subscribe_topics(uid: str, device_id: str) -> Tuple[str, ...]:
    """Build validated zero-wakeup downlink MQTT subscribe topics.

    Only downlink topics (``Xmart/Msg/User/<uid>`` and ``Xp/Msg/Push/<deviceId>``)
    are ever produced; outbound ``Xmart/Send/User/<uid>`` is never returned.
    """
    topics = []
    uid_s = uid.strip() if isinstance(uid, str) else ""
    dev_s = device_id.strip() if isinstance(device_id, str) else ""
    if uid_s:
        topic = f"Xmart/Msg/User/{uid_s}"
        if not _USER_MSG_TOPIC_RE.match(topic):
            raise ValueError(f"invalid uid for passive MQTT topic: {uid!r}")
        topics.append(topic)
    if dev_s:
        topic = f"Xp/Msg/Push/{dev_s}"
        if not _DEVICE_PUSH_TOPIC_RE.match(topic):
            raise ValueError(f"invalid device_id for passive MQTT topic: {device_id!r}")
        topics.append(topic)
    if not topics:
        raise ValueError("at least one of uid or device_id is required")
    for topic in topics:
        assert_zero_wakeup_allowed(topic)
    return tuple(topics)


# ---------------------------------------------------------------------------
# Zero-wakeup passive MQTT downlink frame decoder & persistence
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class PassivePushEvent:
    """One decoded unsolicited downlink MQTT push frame."""

    topic: str
    channel: str  # "user_msg" | "device_push"
    kind: str  # "vehicle_snapshot" | "charging" | "alarm" | "notification" | "envelope"
    vin: Optional[str] = None
    msg_id: Optional[str] = None
    service_type: Optional[int] = None
    msg_type: Optional[int] = None
    server_ts_ms: Optional[int] = None
    server_ts_unit: Optional[TimestampUnit] = None
    state: Optional[VehicleState] = None
    tires: Dict[str, Optional[float]] = field(default_factory=dict)
    charging: Optional[ChargingSnapshot] = None
    alarm: Optional[Dict[str, Any]] = None
    notification: Optional[Dict[str, Any]] = None
    received_bytes: int = 0
    raw: Mapping[str, Any] = field(default_factory=dict, repr=False)


def _tri_state(val: Any) -> Optional[int]:
    if val is True or val == 1:
        return 1
    if val is False or val == 0:
        return 0
    return None


def _valid_tpms(val: Any) -> Optional[float]:
    num = _f(val)
    if num is None or num <= 0 or num == _TPMS_INVALID_SENTINEL:
        return None
    return num


def _decode_nested_json_mapping(value: Any) -> Optional[Dict[str, Any]]:
    if isinstance(value, Mapping):
        return dict(value)
    if isinstance(value, str):
        text = value.strip()
        if (
            text.startswith("{")
            and len(text.encode("utf-8")) <= MAX_PASSIVE_FRAME_BYTES
        ):
            try:
                parsed = json.loads(text)
            except (ValueError, RecursionError):
                return None
            if isinstance(parsed, Mapping):
                return dict(parsed)
    return None


def _first_non_empty_str(*values: Any) -> Optional[str]:
    for val in values:
        text = _s(val)
        if text is not None:
            stripped = text.strip()
            if stripped:
                return stripped
    return None


def _extract_tires(sources: Tuple[Mapping[str, Any], ...]) -> Dict[str, Optional[float]]:
    key_groups = {
        "tire_fl": ("tpms_pressure_fl", "tire_fl", "pressure_fl"),
        "tire_fr": ("tpms_pressure_fr", "tire_fr", "pressure_fr"),
        "tire_rl": ("tpms_pressure_rl", "tire_rl", "pressure_rl"),
        "tire_rr": ("tpms_pressure_rr", "tire_rr", "pressure_rr"),
    }
    found: Dict[str, Optional[float]] = {}
    saw_any_key = False
    for src in sources:
        if not isinstance(src, Mapping):
            continue
        for out_key, candidates in key_groups.items():
            if out_key in found and found[out_key] is not None:
                continue
            for cand in candidates:
                if cand in src:
                    saw_any_key = True
                    found[out_key] = _valid_tpms(src.get(cand))
                    break
    if not saw_any_key:
        return {}
    return {
        "tire_fl": found.get("tire_fl"),
        "tire_fr": found.get("tire_fr"),
        "tire_rl": found.get("tire_rl"),
        "tire_rr": found.get("tire_rr"),
    }


def _parse_instant_snapshot(
    content: Mapping[str, Any],
    *,
    timer_ms: Optional[int],
    timer_unit: Optional[TimestampUnit],
) -> Tuple[VehicleState, Dict[str, Optional[float]]]:
    inst = content.get("instant") if isinstance(content.get("instant"), Mapping) else {}
    inter = content.get("interval") if isinstance(content.get("interval"), Mapping) else {}
    chg = inst.get("charge") if isinstance(inst.get("charge"), Mapping) else {}
    odo = inst.get("odometer") if isinstance(inst.get("odometer"), Mapping) else {}
    door = inst.get("door") if isinstance(inst.get("door"), Mapping) else {}
    win = inst.get("window") if isinstance(inst.get("window"), Mapping) else {}
    hvac = inst.get("hvac") if isinstance(inst.get("hvac"), Mapping) else {}
    ext = inst.get("ext") if isinstance(inst.get("ext"), Mapping) else {}
    tpms = inst.get("tpms") if isinstance(inst.get("tpms"), Mapping) else {}
    drv = inter.get("drive") if isinstance(inter.get("drive"), Mapping) else {}

    ttcc_min = _f(chg.get("time_to_complete_charge_min"))
    chg_state = _i(chg.get("charging_state"))
    is_charging = (
        (ttcc_min is not None and ttcc_min > 0)
        or chg_state == 1
        or bool(chg.get("fast_charge_port_status"))
        or bool(chg.get("slow_charge_port_status"))
    )

    lat_raw = _f(drv.get("latitude"))
    lon_raw = _f(drv.get("longitude"))
    coord_valid = _i(drv.get("coordValid"))
    coord_type = _i(drv.get("coordType"))
    lat: Optional[float] = None
    lon: Optional[float] = None
    if (
        lat_raw is not None
        and lon_raw is not None
        and (lat_raw != 0.0 or lon_raw != 0.0)
        and coord_valid != 0
    ):
        if coord_type == 2:
            lat, lon = gcj02_to_wgs84(lat_raw, lon_raw)
            lat = round(lat, 6)
            lon = round(lon, 6)
        else:
            lat = round(lat_raw, 6)
            lon = round(lon_raw, 6)

    avail = _f(odo.get("avalible_driving_distance"))
    if avail is None:
        avail = _f(odo.get("available_driving_distance"))
    avail_clean = round(avail, 1) if avail is not None else None

    state = VehicleState(
        total_mileage=_f(odo.get("total_mileage")),
        available_distance=avail_clean,
        range_type=_i(odo.get("range_type")),
        battery_soc=_f(chg.get("battery_soc")),
        battery_keep_warm_status=_i(chg.get("battery_keep_warm_status")),
        fast_charge_port_status=1 if is_charging else 0,
        slow_charge_port_status=_i(chg.get("slow_charge_port_status")) or 0,
        driver_door_lock_st=_tri_state(door.get("driver_door_lock_st")),
        trunk_ajar_st=_tri_state(door.get("trunk_ajar_st")),
        trunk_ajar_st_new=_tri_state(door.get("trunk_ajar_st_new")),
        temp_lock_st=_tri_state(door.get("temp_lock_st")),
        leave_car_keep_power=_tri_state(door.get("leave_car_keep_power")),
        front_left_window=_i(win.get("front_left_window_position")),
        front_right_window=_i(win.get("front_right_window_position")),
        rear_left_window=_i(win.get("rear_left_window_position")),
        rear_right_window=_i(win.get("rear_right_window_position")),
        hvac_on=_tri_state(hvac.get("hvac_on")),
        sentinel_mode_sensitivity=_i(ext.get("sentinel_mode_sensitivity")),
        sentinel_mode_video_enable=_i(ext.get("sentinel_mode_video_enable")),
        latitude=lat,
        longitude=lon,
        timer_ms=timer_ms,
        timer_unit=timer_unit,
        raw=dict(content),
    )
    tires = _extract_tires((tpms, inst, content))
    return state, tires


def _extract_widget_like_snapshot(
    content: Mapping[str, Any],
    envelope: Mapping[str, Any],
    *,
    timer_ms: Optional[int],
    timer_unit: Optional[TimestampUnit],
) -> Tuple[Optional[VehicleState], Dict[str, Optional[float]]]:
    nested_keys = ("odometer", "charge", "door", "window", "hvac")
    for candidate in (content, envelope):
        if any(isinstance(candidate.get(k), Mapping) for k in nested_keys):
            state = VehicleState.from_payload(candidate)
            if state.timer_ms is None and timer_ms is not None:
                state.timer_ms = timer_ms
                state.timer_unit = timer_unit
            tpms = candidate.get("tpms") if isinstance(candidate.get("tpms"), Mapping) else {}
            tire_blk = candidate.get("tire") if isinstance(candidate.get("tire"), Mapping) else {}
            tires = _extract_tires((tpms, tire_blk, candidate))
            return state, tires

    # Flat vehicle-snapshot keys (e.g. direct push carrying battery_soc/odometer).
    flat_state_keys = (
        "total_mileage",
        "totalMileage",
        "avalible_driving_distance",
        "available_distance",
        "driver_door_lock_st",
        "hvac_on",
    )
    src = content if any(k in content for k in flat_state_keys) else (
        envelope if any(k in envelope for k in flat_state_keys) else None
    )
    if src is None:
        return None, _extract_tires((content, envelope))

    mileage = _f(src.get("total_mileage") if "total_mileage" in src else src.get("totalMileage"))
    avail = _f(
        src.get("avalible_driving_distance")
        if "avalible_driving_distance" in src
        else src.get("available_distance")
    )
    soc = _f(src.get("battery_soc") if "battery_soc" in src else src.get("soc"))
    lock_st = _tri_state(src.get("driver_door_lock_st"))
    hvac_st = _tri_state(src.get("hvac_on"))
    is_chg = _b(src.get("is_charging") if "is_charging" in src else src.get("isCharging"))

    if all(v is None for v in (mileage, avail, soc, lock_st, hvac_st, is_chg)):
        return None, _extract_tires((content, envelope))

    state = VehicleState(
        total_mileage=mileage,
        available_distance=avail,
        battery_soc=soc,
        fast_charge_port_status=1 if is_chg else 0,
        slow_charge_port_status=0,
        driver_door_lock_st=lock_st,
        hvac_on=hvac_st,
        timer_ms=timer_ms,
        timer_unit=timer_unit,
        raw=dict(src),
    )
    return state, _extract_tires((content, envelope))


def _extract_charging(
    content: Mapping[str, Any],
    envelope: Mapping[str, Any],
    *,
    timer_ms: Optional[int],
    timer_unit: Optional[TimestampUnit],
) -> Optional[ChargingSnapshot]:
    # Full chargingRecord/latest shape.
    for candidate in (content, envelope):
        if isinstance(candidate.get("currentStatus"), Mapping) or isinstance(
            candidate.get("chargeProcess"), Mapping
        ):
            snap = ChargingSnapshot.from_payload(candidate)
            if snap.ts_ms is None and timer_ms is not None:
                snap.ts_ms = timer_ms
                snap.ts_unit = timer_unit
            return snap

    # Instant charge block or dedicated charging push.
    inst = content.get("instant") if isinstance(content.get("instant"), Mapping) else {}
    inst_chg = inst.get("charge") if isinstance(inst.get("charge"), Mapping) else {}
    nested_chg = content.get("charging") if isinstance(content.get("charging"), Mapping) else (
        content.get("chargeData") if isinstance(content.get("chargeData"), Mapping) else {}
    )
    merged: Dict[str, Any] = {}
    for layer in (envelope, content, nested_chg, inst_chg):
        if isinstance(layer, Mapping):
            merged.update(layer)

    charging_indicator_keys = (
        "isCharging",
        "is_charging",
        "charging_state",
        "chargingStatus",
        "chargeStatus",
        "chargeState",
        "chargePower",
        "charge_power",
        "chargingPower",
        "chargeCurrent",
        "chargeVoltage",
        "timeToCompleteCharge",
        "time_to_complete_charge_min",
        "chargeEvent",
        "charge_event",
    )
    if not any(k in merged for k in charging_indicator_keys):
        return None

    power = _f(
        merged.get("chargePower")
        if "chargePower" in merged
        else (
            merged.get("charge_power")
            if "charge_power" in merged
            else (
                merged.get("chargingPower")
                if "chargingPower" in merged
                else merged.get("power")
            )
        )
    )
    current = _f(
        merged.get("chargeCurrent") if "chargeCurrent" in merged else merged.get("current")
    )
    voltage = _f(
        merged.get("chargeVoltage") if "chargeVoltage" in merged else merged.get("voltage")
    )
    soc = _f(
        merged.get("battery_soc") if "battery_soc" in merged else merged.get("soc")
    )
    ttcc = _i(
        merged.get("time_to_complete_charge_min")
        if "time_to_complete_charge_min" in merged
        else merged.get("timeToCompleteCharge")
    )
    avail = _f(
        merged.get("availableRemainingDistance")
        if "availableRemainingDistance" in merged
        else merged.get("avalible_driving_distance")
    )

    is_charging: Optional[bool] = _b(
        merged.get("isCharging") if "isCharging" in merged else merged.get("is_charging")
    )
    if is_charging is None:
        raw_status = (
            merged.get("charging_state")
            if "charging_state" in merged
            else (
                merged.get("chargingStatus")
                if "chargingStatus" in merged
                else (
                    merged.get("chargeStatus")
                    if "chargeStatus" in merged
                    else merged.get("chargeState")
                )
            )
        )
        status_int = _i(raw_status)
        if status_int == 1:
            is_charging = True
        elif status_int in (0, 2, 15):
            # charging_state == 15 is observed idle/not-charging on live cars.
            is_charging = False
        elif isinstance(raw_status, str):
            low = raw_status.strip().lower()
            if low in ("charging", "start", "started", "active"):
                is_charging = True
            elif low in ("idle", "stopped", "stop", "complete", "completed", "finished"):
                is_charging = False
    if is_charging is None:
        evt_text = _first_non_empty_str(merged.get("chargeEvent"), merged.get("charge_event"))
        if evt_text:
            low = evt_text.lower()
            if any(tok in low for tok in ("start", "charging", "begin")):
                is_charging = True
            elif any(tok in low for tok in ("stop", "end", "complete", "finish", "abort")):
                is_charging = False
    if is_charging is False and ttcc is not None and ttcc > 0:
        is_charging = True
    elif is_charging is None and (
        (ttcc is not None and ttcc > 0) or (power is not None and power > 0)
    ):
        is_charging = True

    if (
        is_charging is None
        and soc is None
        and power is None
        and current is None
        and voltage is None
        and ttcc is None
    ):
        return None

    return ChargingSnapshot(
        is_charging=is_charging,
        soc=soc,
        current=current,
        voltage=voltage,
        power=power,
        available_remaining_distance=avail,
        ts_ms=timer_ms,
        ts_unit=timer_unit,
        time_to_complete_minutes=ttcc,
        raw=dict(envelope),
    )


def _extract_alarm(
    content: Mapping[str, Any],
    envelope: Mapping[str, Any],
) -> Optional[Dict[str, Any]]:
    nested_alarm = content.get("alarm") if isinstance(content.get("alarm"), Mapping) else (
        envelope.get("alarm") if isinstance(envelope.get("alarm"), Mapping) else {}
    )
    merged: Dict[str, Any] = {}
    for layer in (envelope, content, nested_alarm):
        if isinstance(layer, Mapping):
            merged.update(layer)

    alarm_keys = (
        "alarmType",
        "alarm_type",
        "alarmCode",
        "alarm_code",
        "alarmLevel",
        "alarm_level",
        "alarmMsg",
        "alarm_msg",
        "alertType",
        "alert_type",
        "warningType",
        "warning_type",
        "sentryEvent",
        "sentry_event",
        "faultCode",
        "fault_code",
    )
    if not nested_alarm and not any(k in merged for k in alarm_keys):
        return None

    out: Dict[str, Any] = {}
    code = _first_non_empty_str(
        merged.get("alarmCode"),
        merged.get("alarm_code"),
        merged.get("faultCode"),
        merged.get("fault_code"),
        nested_alarm.get("code"),
    )
    alarm_type = _first_non_empty_str(
        merged.get("alarmType"),
        merged.get("alarm_type"),
        merged.get("alertType"),
        merged.get("alert_type"),
        merged.get("warningType"),
        merged.get("warning_type"),
        merged.get("sentryEvent"),
        merged.get("sentry_event"),
        nested_alarm.get("type"),
    )
    level = _i(
        merged.get("alarmLevel")
        if "alarmLevel" in merged
        else (
            merged.get("alarm_level")
            if "alarm_level" in merged
            else nested_alarm.get("level")
        )
    )
    message = _first_non_empty_str(
        merged.get("alarmMsg"),
        merged.get("alarm_msg"),
        nested_alarm.get("message"),
        nested_alarm.get("msg"),
        merged.get("title"),
    )
    if code is not None:
        out["code"] = code
    if alarm_type is not None:
        out["type"] = alarm_type
    if level is not None:
        out["level"] = level
    if message is not None:
        out["message"] = message
    return out or None


def _extract_notification(
    content: Mapping[str, Any],
    envelope: Mapping[str, Any],
) -> Optional[Dict[str, Any]]:
    nested = content.get("notification") if isinstance(content.get("notification"), Mapping) else (
        envelope.get("notification") if isinstance(envelope.get("notification"), Mapping) else {}
    )
    aps = envelope.get("aps") if isinstance(envelope.get("aps"), Mapping) else {}
    aps_alert = aps.get("alert") if isinstance(aps.get("alert"), Mapping) else {}

    title = _first_non_empty_str(
        nested.get("title"),
        aps_alert.get("title"),
        content.get("title"),
        envelope.get("title"),
    )
    body = _first_non_empty_str(
        nested.get("body"),
        nested.get("content"),
        aps_alert.get("body"),
        aps.get("alert") if isinstance(aps.get("alert"), str) else None,
        content.get("body") if isinstance(content.get("body"), str) else None,
        content.get("content") if isinstance(content.get("content"), str) else None,
        content.get("message") if isinstance(content.get("message"), str) else None,
        envelope.get("body") if isinstance(envelope.get("body"), str) else None,
        envelope.get("content") if isinstance(envelope.get("content"), str) else None,
        envelope.get("message") if isinstance(envelope.get("message"), str) else None,
        envelope.get("desc") if isinstance(envelope.get("desc"), str) else None,
    )
    notif_type = _first_non_empty_str(
        nested.get("type"),
        content.get("pushType"),
        content.get("push_type"),
        content.get("noticeType"),
        content.get("notice_type"),
        content.get("bizType"),
        content.get("biz_type"),
        envelope.get("pushType"),
        envelope.get("push_type"),
        envelope.get("noticeType"),
        envelope.get("notice_type"),
        envelope.get("bizType"),
        envelope.get("biz_type"),
    )
    action = _first_non_empty_str(
        nested.get("action"),
        content.get("action"),
        content.get("jumpUrl"),
        envelope.get("action"),
        envelope.get("jumpUrl"),
    )
    if title is None and body is None and notif_type is None:
        return None
    out: Dict[str, Any] = {}
    if title is not None:
        out["title"] = title
    if body is not None:
        out["body"] = body
    if notif_type is not None:
        out["type"] = notif_type
    if action is not None:
        out["action"] = action
    return out


def parse_passive_mqtt_push(
    topic: str,
    payload_bytes: Union[bytes, bytearray, memoryview, str],
) -> Optional[PassivePushEvent]:
    """Safely decode an inbound passive MQTT push frame without publishing ``st=19``.

    Accepts concrete downlink topics ``Xmart/Msg/User/<uid>`` and
    ``Xp/Msg/Push/<deviceId>``. Rejects disallowed topics, empty/oversized
    (>1 MiB) frames, invalid UTF-8, malformed JSON, and non-object roots by
    returning ``None`` instead of raising.
    """
    if not isinstance(topic, str) or any(ch in topic for ch in ("\r", "\n", "\x00")):
        return None
    topic_clean = topic.strip()
    if _USER_MSG_TOPIC_RE.match(topic_clean):
        channel = "user_msg"
    elif _DEVICE_PUSH_TOPIC_RE.match(topic_clean):
        channel = "device_push"
    else:
        return None

    if isinstance(payload_bytes, (bytes, bytearray, memoryview)):
        raw_bytes = bytes(payload_bytes)
    elif isinstance(payload_bytes, str):
        raw_bytes = payload_bytes.encode("utf-8")
    else:
        return None

    if not raw_bytes or len(raw_bytes) > MAX_PASSIVE_FRAME_BYTES:
        return None

    try:
        text = raw_bytes.decode("utf-8")
        decoded = json.loads(text)
    except (UnicodeDecodeError, ValueError, RecursionError):
        return None

    if not isinstance(decoded, Mapping):
        return None

    envelope: Dict[str, Any] = dict(decoded)

    content: Dict[str, Any] = {}
    for key in ("msg_content", "msgContent", "data", "body"):
        if key in envelope:
            parsed_sub = _decode_nested_json_mapping(envelope.get(key))
            if parsed_sub is not None:
                content = parsed_sub
                break

    ts_obj = None
    for src in (content, envelope):
        for ts_key in ("timer", "ts", "timestamp", "sendTime", "send_time", "time"):
            if ts_key in src:
                ts_obj = _ms(src.get(ts_key))
                if ts_obj is not None:
                    break
        if ts_obj is not None:
            break

    server_ts_ms = ts_obj.ms if ts_obj is not None else None
    server_ts_unit = ts_obj.unit if ts_obj is not None else None

    msg_id = _first_non_empty_str(
        envelope.get("msg_id"),
        envelope.get("msgId"),
        envelope.get("message_id"),
        content.get("msg_id"),
        content.get("msgId"),
    )
    service_type = _i(
        envelope.get("service_type")
        if "service_type" in envelope
        else envelope.get("serviceType")
    )
    msg_type = _i(
        envelope.get("msg_type")
        if "msg_type" in envelope
        else envelope.get("msgType")
    )
    vin = _first_non_empty_str(
        envelope.get("vin"),
        content.get("vin"),
        envelope.get("target_id"),
        envelope.get("targetId"),
        content.get("target_id"),
        content.get("targetId"),
    )

    state: Optional[VehicleState] = None
    tires: Dict[str, Optional[float]] = {}
    if isinstance(content.get("instant"), Mapping):
        state, tires = _parse_instant_snapshot(
            content,
            timer_ms=server_ts_ms,
            timer_unit=server_ts_unit,
        )
    elif isinstance(envelope.get("instant"), Mapping):
        state, tires = _parse_instant_snapshot(
            envelope,
            timer_ms=server_ts_ms,
            timer_unit=server_ts_unit,
        )
    else:
        state, tires = _extract_widget_like_snapshot(
            content,
            envelope,
            timer_ms=server_ts_ms,
            timer_unit=server_ts_unit,
        )

    charging = _extract_charging(
        content,
        envelope,
        timer_ms=server_ts_ms,
        timer_unit=server_ts_unit,
    )
    alarm = _extract_alarm(content, envelope)
    notification = _extract_notification(content, envelope)

    if state is not None:
        kind = "vehicle_snapshot"
    elif alarm is not None:
        kind = "alarm"
    elif charging is not None:
        kind = "charging"
    elif notification is not None:
        kind = "notification"
    else:
        kind = "envelope"

    return PassivePushEvent(
        topic=topic_clean,
        channel=channel,
        kind=kind,
        vin=vin,
        msg_id=msg_id,
        service_type=service_type,
        msg_type=msg_type,
        server_ts_ms=server_ts_ms,
        server_ts_unit=server_ts_unit,
        state=state,
        tires=tires,
        charging=charging,
        alarm=alarm,
        notification=notification,
        received_bytes=len(raw_bytes),
        raw=envelope,
    )


def ingest_passive_push(
    db: Database,
    vin: str,
    event: PassivePushEvent,
    *,
    observed_at: Optional[float] = None,
) -> Dict[str, Any]:
    """Persist a decoded :class:`PassivePushEvent` via the public ``Database`` API.

    Never touches ``db._conn``. Uses :meth:`Database.add_state`,
    :meth:`Database.add_tire_reading`, :meth:`Database.add_charging_sample`,
    :meth:`Database.open_charging_session`, :meth:`Database.open_session`,
    :meth:`Database.update_charging_session`, and :meth:`Database.log_poll`.
    """
    if not isinstance(event, PassivePushEvent):
        raise TypeError(f"expected PassivePushEvent, got {type(event).__name__}")

    # Enforce zero-wakeup policy on the event's topic before writing.
    assert_zero_wakeup_allowed(event.topic)

    effective_vin = (vin.strip() if isinstance(vin, str) else "") or (
        event.vin.strip() if isinstance(event.vin, str) else ""
    )
    if not effective_vin:
        raise ValueError("non-empty VIN is required to persist passive push event")

    if observed_at is None:
        ts = time.time()
    elif isinstance(observed_at, bool) or not isinstance(observed_at, (int, float)):
        raise ValueError(f"observed_at must be a finite epoch timestamp, got {observed_at!r}")
    else:
        ts = float(observed_at)
        if not math.isfinite(ts) or ts <= 0.0:
            raise ValueError(f"observed_at must be finite and > 0, got {observed_at!r}")
    state_written = False
    tires_written = False
    charging_written = False
    session_id: Optional[int] = None
    rows_written = 0

    if event.state is not None:
        db.add_state(effective_vin, event.state, observed_at=ts)
        state_written = True
        rows_written += 1

    if event.tires and any(v is not None for v in event.tires.values()):
        tires_written = db.add_tire_reading(effective_vin, event.tires, observed_at=ts)
        if tires_written and not state_written:
            rows_written += 1

    if event.charging is not None:
        has_active_charge = (
            event.charging.is_charging is True
            or (event.charging.power is not None and event.charging.power > 0.0)
            or (event.charging.current is not None and abs(event.charging.current) > 0.0)
        )
        if has_active_charge or event.kind == "charging":
            db.add_charging_sample(effective_vin, event.charging, ts)
            charging_written = True
            rows_written += 1
        if event.charging.is_charging is True:
            session_id = db.open_charging_session(
                effective_vin, ts, event.charging.soc
            )
            if session_id is not None:
                db.update_charging_session(
                    session_id,
                    soc=event.charging.soc,
                    power=event.charging.power,
                    minutes_to_complete=event.charging.time_to_complete_minutes,
                    raw=dict(event.raw),
                )
        elif event.charging.is_charging is False:
            existing = db.open_session(effective_vin)
            if existing is not None:
                session_id = int(existing["id"])
                db.update_charging_session(
                    session_id,
                    soc=event.charging.soc,
                    power=event.charging.power,
                    minutes_to_complete=event.charging.time_to_complete_minutes,
                    close=True,
                    ended_at=ts,
                    raw=dict(event.raw),
                )

    summary_msg = f"channel={event.channel} bytes={event.received_bytes}"
    if event.msg_id:
        summary_msg = f"{summary_msg} msg_id={event.msg_id}"
    db.log_poll(
        f"mqtt:passive:{event.kind}",
        True,
        vin=effective_vin,
        code=event.service_type,
        msg=summary_msg,
        rows=rows_written,
    )

    return {
        "vin": effective_vin,
        "kind": event.kind,
        "channel": event.channel,
        "observed_at": ts,
        "state_written": state_written,
        "tires_written": tires_written,
        "charging_written": charging_written,
        "session_id": session_id,
        "rows": rows_written,
    }


# ---------------------------------------------------------------------------
# 12V-safe polling cadence guardrail
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class PollCadenceDecision:
    """Result of validating a polling cadence against 12V wakeup limits."""

    mode: str
    idle_interval_s: float
    max_idle_interval_s: float
    allowed: bool
    warnings: Tuple[str, ...] = ()
    overridden: bool = False


def _validate_positive_seconds(name: str, value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a positive number of seconds, got {value!r}")
    num = float(value)
    if not math.isfinite(num) or num <= 0.0:
        raise ValueError(f"{name} must be finite and > 0, got {value!r}")
    return num


def validate_poll_cadence(
    *,
    mode: str,
    idle_interval_s: float,
    max_idle_interval_s: float,
    allow_aggressive_wake: bool = False,
) -> PollCadenceDecision:
    """Validate polling intervals to protect the 12V auxiliary battery.

    In ``"active"`` mode (which publishes MQTT ``service_type=19``), any
    ``idle_interval_s < 1800`` seconds is rejected with :class:`ValueError`
    unless ``allow_aggressive_wake=True`` is explicitly passed, explaining the
    empirically observed ``+12s`` T-Box wakeup hazard.

    Zero-wakeup modes (``"passive-mqtt"`` and ``"cloud-cache"``) never wake the
    T-Box and are not constrained by the 1800 s active wakeup floor.
    """
    if not isinstance(allow_aggressive_wake, bool):
        raise ValueError(
            f"allow_aggressive_wake must be a bool, got {allow_aggressive_wake!r}"
        )
    if not isinstance(mode, str) or mode.strip().lower() not in VALID_POLL_MODES:
        raise ValueError(
            f"unsupported poll mode {mode!r}; expected one of "
            f"{sorted(VALID_POLL_MODES)}"
        )
    norm_mode = mode.strip().lower()
    idle_s = _validate_positive_seconds("idle_interval_s", idle_interval_s)
    max_idle_s = _validate_positive_seconds("max_idle_interval_s", max_idle_interval_s)
    if max_idle_s < idle_s:
        raise ValueError(
            f"max_idle_interval_s ({max_idle_s}s) must be >= idle_interval_s ({idle_s}s)"
        )

    warnings = []
    overridden = False

    if norm_mode == "active":
        if idle_s < MIN_SAFE_ACTIVE_IDLE_INTERVAL_S:
            hazard_msg = (
                f"idle_interval_s={idle_s:g}s in 'active' mode is below the "
                f"12V-safe floor ({int(MIN_SAFE_ACTIVE_IDLE_INTERVAL_S)}s): "
                f"each active MQTT service_type=19 poll triggers a +{int(TBOX_WAKE_LAG_MEDIAN_S)}s "
                f"(5-25s) T-Box wakeup/bootup cycle that drains the 12V battery and "
                f"causes repeated HV DC-DC top-ups while parked. Raise idle_interval_s "
                f">= {int(MIN_SAFE_ACTIVE_IDLE_INTERVAL_S)}s (recommended "
                f"{int(RECOMMENDED_ACTIVE_IDLE_INTERVAL_S)}s..{int(RECOMMENDED_MAX_IDLE_INTERVAL_S)}s), "
                f"switch to 'passive-mqtt' / 'cloud-cache' / 'hybrid', or pass "
                f"allow_aggressive_wake=True to override explicitly."
            )
            if not allow_aggressive_wake:
                raise ValueError(hazard_msg)
            overridden = True
            warnings.append(f"OVERRIDE ACTIVE: {hazard_msg}")
        else:
            if idle_s < RECOMMENDED_ACTIVE_IDLE_INTERVAL_S:
                warnings.append(
                    f"idle_interval_s={idle_s:g}s in 'active' mode is below the "
                    f"recommended {int(RECOMMENDED_ACTIVE_IDLE_INTERVAL_S)}s parked "
                    f"interval (each st=19 causes a +{int(TBOX_WAKE_LAG_MEDIAN_S)}s T-Box wakeup)."
                )
            if max_idle_s < RECOMMENDED_MAX_IDLE_INTERVAL_S:
                warnings.append(
                    f"max_idle_interval_s={max_idle_s:g}s in 'active' mode is below "
                    f"the recommended 6h ({int(RECOMMENDED_MAX_IDLE_INTERVAL_S)}s) backoff ceiling."
                )
    elif norm_mode == "hybrid":
        if max_idle_s < MIN_SAFE_ACTIVE_IDLE_INTERVAL_S:
            hazard_msg = (
                f"max_idle_interval_s={max_idle_s:g}s in 'hybrid' mode is below the "
                f"12V-safe floor ({int(MIN_SAFE_ACTIVE_IDLE_INTERVAL_S)}s): "
                f"fallback active st=19 polls would wake the T-Box repeatedly."
            )
            if not allow_aggressive_wake:
                raise ValueError(hazard_msg)
            overridden = True
            warnings.append(f"OVERRIDE ACTIVE: {hazard_msg}")
        elif max_idle_s < RECOMMENDED_MAX_IDLE_INTERVAL_S:
            warnings.append(
                f"max_idle_interval_s={max_idle_s:g}s in 'hybrid' mode is below "
                f"the recommended 6h ({int(RECOMMENDED_MAX_IDLE_INTERVAL_S)}s) "
                f"fallback floor to avoid unnecessary +{int(TBOX_WAKE_LAG_MEDIAN_S)}s T-Box wakeups."
            )

    return PollCadenceDecision(
        mode=norm_mode,
        idle_interval_s=idle_s,
        max_idle_interval_s=max_idle_s,
        allowed=True,
        warnings=tuple(warnings),
        overridden=overridden,
    )
