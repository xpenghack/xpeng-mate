"""Domain models for XPeng integration — pure stdlib, no network."""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass
class TokenStore:
    """Holds OAuth2 credentials parsed from plain-text SharedPreferences XML.

    Only plain-text XML values are populated.  EncryptedSharedPreferences,
    MMKV, and TEE/Keystore data are NOT loaded — those formats require
    device-specific decryption that is not available here.
    """

    access_token: str = field(default="", repr=False)
    refresh_token: str = field(default="", repr=False)
    uid: str = ""
    ptoken: str = field(default="", repr=False)
    device_id: str = ""
    expires_at: float = 0.0


@dataclass
class VehicleStatus:
    """Aggregated vehicle state returned by status polling.

    ``None`` means the value was not reported (unknown).  It is deliberately
    distinct from ``False``, which means the vehicle reported "off".
    """

    battery_level: int | None = None
    range_km: int | None = None
    charge_status: str | None = None  # idle / charging / complete / error
    is_charging: bool | None = None  # None = not reported (unknown)
    is_plugged_in: bool | None = None  # None = not reported (unknown)
    is_locked: bool | None = None
    is_climate_on: bool | None = None  # None = not reported (unknown)
    climate_temp: float | None = None
    latitude: float | None = None
    longitude: float | None = None
    gcj02_latitude: float | None = None
    gcj02_longitude: float | None = None
    # Tire pressure (FL/FR/RL/RR) — unverified: unit and verb semantics are
    # unknown, so values are carried raw with no conversion or unit claim.
    # None = not reported (unknown), distinct from a reported 0.
    tire_fl: float | None = None
    tire_fr: float | None = None
    tire_rl: float | None = None
    tire_rr: float | None = None
    # Extended telemetry — None means not reported (unknown), never fabricated.
    total_mileage: float | None = None
    cabin_temp: float | None = None
    charge_power_kw: float | None = None
    charge_voltage: float | None = None
    charge_current: float | None = None
    charge_minutes_remaining: int | None = None
    trunk_open: bool | None = None
    doors_open: bool | None = None
    windows_open: bool | None = None
    sentry_mode: bool | None = None
    # Local T4G / GB/T 32960 BMS & modem telemetry (merged from local_bms_samples)
    pack_voltage: float | None = None
    pack_current: float | None = None
    pack_power_kw: float | None = None
    vehicle_speed_kmh: float | None = None
    cell_max_mv: int | None = None
    cell_min_mv: int | None = None
    cell_diff_mv: int | None = None
    battery_temp_max_c: float | None = None
    battery_temp_min_c: float | None = None
    insulation_kohm: int | None = None
    motor_temp_c: float | None = None
    motor_ctrl_temp_c: float | None = None
    t4g_rsrp: int | None = None
    t4g_rssi: int | None = None
    t4g_net_type: int | None = None
    t4g_temp_c: float | None = None
    t4g_pa_temp_c: float | None = None
    t4g_mem_avail_kb: int | None = None
    t4g_rmnet5_kb: int | None = None
    cdcu_awake: bool | None = None
    dcdc_active: bool | None = None
    battery_12v_voltage: float | None = None
    battery_12v_soc: int | None = None
    battery_12v_current: float | None = None
    dcdc_out_v: float | None = None
    dcdc_out_a: int | None = None
    ebs_error: bool | None = None
    dcdc_error: bool | None = None
    gb_alarm: bool | None = None
    gb_alarm_level: int | None = None
    gb_alarm_flags: int | None = None
    gb_ts: str | None = None
    gb_stale: bool | None = None
    bms_observed_at: float | None = None
    last_update: float | None = None
    raw: dict = field(default_factory=dict)


class XPengAPIError(Exception):
    """Raised on non-200 API envelope."""

    def __init__(self, code: int, msg: str) -> None:
        self.code = code
        self.msg = msg
        super().__init__(f"XPeng API error {code}: {msg}")
