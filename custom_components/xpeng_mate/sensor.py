"""Sensor platform for XPengMate."""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import PERCENTAGE, UnitOfLength, UnitOfTemperature

try:
    from homeassistant.const import (
        SIGNAL_STRENGTH_DECIBELS_MILLIWATT,
        UnitOfElectricCurrent,
        UnitOfElectricPotential,
        UnitOfPower,
        UnitOfSpeed,
        UnitOfTime,
    )
except ImportError:  # pragma: no cover - compatibility with minimal stubs
    SIGNAL_STRENGTH_DECIBELS_MILLIWATT = None  # type: ignore[assignment]
    UnitOfElectricCurrent = None  # type: ignore[assignment]
    UnitOfElectricPotential = None  # type: ignore[assignment]
    UnitOfPower = None  # type: ignore[assignment]
    UnitOfSpeed = None  # type: ignore[assignment]
    UnitOfTime = None  # type: ignore[assignment]
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN
from .entity import vehicle_device_info
from .models import VehicleStatus

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up XPengMate sensors from a config entry."""
    entry_data = hass.data[DOMAIN][entry.entry_id]
    coordinator = entry_data["coordinator"]

    async_add_entities(
        [
            XPengBatterySensor(coordinator, entry),
            XPengRangeSensor(coordinator, entry),
            XPengChargeStatusSensor(coordinator, entry),
            XPengLocationSensor(coordinator, entry),
            XPengOdometerSensor(coordinator, entry),
            XPengCabinTemperatureSensor(coordinator, entry),
            XPengChargePowerSensor(coordinator, entry),
            XPengChargeTimeRemainingSensor(coordinator, entry),
            XPengTirePressureFLSensor(coordinator, entry),
            XPengTirePressureFRSensor(coordinator, entry),
            XPengTirePressureRLSensor(coordinator, entry),
            XPengTirePressureRRSensor(coordinator, entry),
            XPengPackVoltageSensor(coordinator, entry),
            XPengPackCurrentSensor(coordinator, entry),
            XPengPackPowerSensor(coordinator, entry),
            XPengVehicleSpeedSensor(coordinator, entry),
            XPengCellVoltageDiffSensor(coordinator, entry),
            XPengBatteryTempMaxSensor(coordinator, entry),
            XPengInsulationResistanceSensor(coordinator, entry),
            XPengMotorTemperatureSensor(coordinator, entry),
            XPengT4gRsrpSensor(coordinator, entry),
            XPengT4gTemperatureSensor(coordinator, entry),
            XPengBattery12vVoltageSensor(coordinator, entry),
            XPengBattery12vSocSensor(coordinator, entry),
            XPengBattery12vCurrentSensor(coordinator, entry),
        ]
    )


class XPengBaseSensor(CoordinatorEntity, SensorEntity):
    """Base class for XPengMate sensors.

    ``key`` is both the stable unique-id suffix and the translation key
    (``entity.sensor.<key>.name`` in strings.json).
    """

    _attr_has_entity_name = True

    def __init__(self, coordinator: Any, entry: ConfigEntry, key: str) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{entry.entry_id}_{key}"
        self._attr_translation_key = key
        self._attr_device_info = vehicle_device_info(entry)

    @property
    def data(self) -> VehicleStatus:
        return self.coordinator.data


class XPengBatterySensor(XPengBaseSensor):
    """Battery level sensor."""

    _attr_device_class = SensorDeviceClass.BATTERY
    _attr_native_unit_of_measurement = PERCENTAGE
    _attr_state_class = SensorStateClass.MEASUREMENT

    def __init__(self, coordinator: Any, entry: ConfigEntry) -> None:
        super().__init__(coordinator, entry, "battery")

    @property
    def native_value(self) -> int | None:
        return self.data.battery_level

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return {"unit_status": "unconfirmed"}


class XPengRangeSensor(XPengBaseSensor):
    """Remaining range sensor."""

    _attr_device_class = SensorDeviceClass.DISTANCE
    _attr_native_unit_of_measurement = UnitOfLength.KILOMETERS
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_icon = "mdi:road-variant"

    def __init__(self, coordinator: Any, entry: ConfigEntry) -> None:
        super().__init__(coordinator, entry, "range")

    @property
    def native_value(self) -> int | None:
        return self.data.range_km

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return {"unit_status": "unconfirmed"}


class XPengChargeStatusSensor(XPengBaseSensor):
    """Charge status sensor."""

    _attr_icon = "mdi:battery-charging"

    def __init__(self, coordinator: Any, entry: ConfigEntry) -> None:
        super().__init__(coordinator, entry, "charge_status")

    @property
    def native_value(self) -> str | None:
        return self.data.charge_status

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return {
            "is_charging": self.data.is_charging,
            "is_plugged_in": self.data.is_plugged_in,
        }


class XPengLocationSensor(XPengBaseSensor):
    """Vehicle location sensor."""

    _attr_icon = "mdi:car"

    def __init__(self, coordinator: Any, entry: ConfigEntry) -> None:
        super().__init__(coordinator, entry, "location")

    @property
    def native_value(self) -> str | None:
        if self.data.latitude is not None and self.data.longitude is not None:
            return f"{self.data.latitude}, {self.data.longitude}"
        return None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        attrs: dict[str, Any] = {}
        if self.data.latitude is not None:
            attrs["latitude"] = self.data.latitude
        if self.data.longitude is not None:
            attrs["longitude"] = self.data.longitude
        if self.data.gcj02_latitude is not None:
            attrs["gcj02_latitude"] = self.data.gcj02_latitude
        if self.data.gcj02_longitude is not None:
            attrs["gcj02_longitude"] = self.data.gcj02_longitude
        if self.data.last_update is not None:
            attrs["last_update"] = datetime.fromtimestamp(
                self.data.last_update, tz=timezone.utc
            ).isoformat()
        return attrs


class XPengOdometerSensor(XPengBaseSensor):
    """Total vehicle odometer sensor."""

    _attr_device_class = SensorDeviceClass.DISTANCE
    _attr_native_unit_of_measurement = UnitOfLength.KILOMETERS
    _attr_state_class = getattr(SensorStateClass, "TOTAL_INCREASING", None)
    _attr_icon = "mdi:counter"

    def __init__(self, coordinator: Any, entry: ConfigEntry) -> None:
        super().__init__(coordinator, entry, "odometer")

    @property
    def native_value(self) -> float | None:
        return self.data.total_mileage


class XPengCabinTemperatureSensor(XPengBaseSensor):
    """Cabin temperature sensor."""

    _attr_device_class = getattr(SensorDeviceClass, "TEMPERATURE", None)
    _attr_native_unit_of_measurement = UnitOfTemperature.CELSIUS
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_icon = "mdi:thermometer"

    def __init__(self, coordinator: Any, entry: ConfigEntry) -> None:
        super().__init__(coordinator, entry, "cabin_temperature")

    @property
    def native_value(self) -> float | None:
        return self.data.cabin_temp


class XPengChargePowerSensor(XPengBaseSensor):
    """Instantaneous charging power sensor."""

    _attr_device_class = getattr(SensorDeviceClass, "POWER", None)
    _attr_native_unit_of_measurement = (
        UnitOfPower.KILO_WATT if UnitOfPower is not None else "kW"
    )
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_icon = "mdi:flash"

    def __init__(self, coordinator: Any, entry: ConfigEntry) -> None:
        super().__init__(coordinator, entry, "charge_power")

    @property
    def native_value(self) -> float | None:
        return self.data.charge_power_kw

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        attrs: dict[str, Any] = {}
        if self.data.charge_voltage is not None:
            attrs["voltage"] = self.data.charge_voltage
        if self.data.charge_current is not None:
            attrs["current"] = self.data.charge_current
        return attrs


class XPengChargeTimeRemainingSensor(XPengBaseSensor):
    """Estimated minutes remaining until charge completes."""

    _attr_device_class = getattr(SensorDeviceClass, "DURATION", None)
    _attr_native_unit_of_measurement = (
        UnitOfTime.MINUTES if UnitOfTime is not None else "min"
    )
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_icon = "mdi:timer-outline"

    def __init__(self, coordinator: Any, entry: ConfigEntry) -> None:
        super().__init__(coordinator, entry, "charge_time_remaining")

    @property
    def native_value(self) -> int | None:
        return self.data.charge_minutes_remaining


class XPengTirePressureSensor(XPengBaseSensor):
    """Tire-pressure sensor for one corner — unverified.

    Unit and verb semantics are not verified, so no unit of measurement
    and no device class are claimed, values are shown raw, and every
    entity carries ``unverified`` in its extra state attributes.  A
    ``None`` reading stays ``None`` (HA shows unknown); it never falls
    back to 0.
    """

    _attr_icon = "mdi:gauge"

    _corner: str = ""

    def __init__(self, coordinator: Any, entry: ConfigEntry, corner: str, key: str) -> None:
        super().__init__(coordinator, entry, key)
        # No strings.json entry for tire_pressure_*: a translation_key would
        # trip HA's unit-translation validation (ValueError before add).
        # Use a literal name carrying the unverified marker instead.
        self._attr_translation_key = None
        self._attr_name = f"Tire pressure {corner[-2:].upper()} (unverified)"
        self._corner = corner

    @property
    def native_value(self) -> float | None:
        return getattr(self.data, self._corner, None)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return {"unverified": True, "verification_status": "unverified"}


class XPengTirePressureFLSensor(XPengTirePressureSensor):
    """Front-left tire pressure sensor (unverified)."""

    def __init__(self, coordinator: Any, entry: ConfigEntry) -> None:
        super().__init__(coordinator, entry, "tire_fl", "tire_pressure_fl")


class XPengTirePressureFRSensor(XPengTirePressureSensor):
    """Front-right tire pressure sensor (unverified)."""

    def __init__(self, coordinator: Any, entry: ConfigEntry) -> None:
        super().__init__(coordinator, entry, "tire_fr", "tire_pressure_fr")


class XPengTirePressureRLSensor(XPengTirePressureSensor):
    """Rear-left tire pressure sensor (unverified)."""

    def __init__(self, coordinator: Any, entry: ConfigEntry) -> None:
        super().__init__(coordinator, entry, "tire_rl", "tire_pressure_rl")


class XPengTirePressureRRSensor(XPengTirePressureSensor):
    """Rear-right tire pressure sensor (unverified)."""

    def __init__(self, coordinator: Any, entry: ConfigEntry) -> None:
        super().__init__(coordinator, entry, "tire_rr", "tire_pressure_rr")


class XPengPackVoltageSensor(XPengBaseSensor):
    """High-voltage battery pack voltage (from local T4G / GB32960)."""

    _attr_device_class = getattr(SensorDeviceClass, "VOLTAGE", None)
    _attr_native_unit_of_measurement = (
        UnitOfElectricPotential.VOLT if UnitOfElectricPotential is not None else "V"
    )
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_icon = "mdi:lightning-bolt"

    def __init__(self, coordinator: Any, entry: ConfigEntry) -> None:
        super().__init__(coordinator, entry, "pack_voltage")

    @property
    def native_value(self) -> float | None:
        return self.data.pack_voltage

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        attrs: dict[str, Any] = {}
        if self.data.gb_ts:
            attrs["gb_ts"] = self.data.gb_ts
        if self.data.gb_stale is not None:
            attrs["stale_zeroed"] = self.data.gb_stale
        return attrs


class XPengPackCurrentSensor(XPengBaseSensor):
    """High-voltage battery pack current (auto-zeroed after 2 min stale)."""

    _attr_device_class = getattr(SensorDeviceClass, "CURRENT", None)
    _attr_native_unit_of_measurement = (
        UnitOfElectricCurrent.AMPERE if UnitOfElectricCurrent is not None else "A"
    )
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_icon = "mdi:current-dc"

    def __init__(self, coordinator: Any, entry: ConfigEntry) -> None:
        super().__init__(coordinator, entry, "pack_current")

    @property
    def native_value(self) -> float | None:
        return self.data.pack_current

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        attrs: dict[str, Any] = {}
        if self.data.gb_ts:
            attrs["gb_ts"] = self.data.gb_ts
        if self.data.gb_stale is not None:
            attrs["stale_zeroed"] = self.data.gb_stale
        return attrs


class XPengPackPowerSensor(XPengBaseSensor):
    """Instantaneous HV pack power in kW (auto-zeroed after 2 min stale)."""

    _attr_device_class = getattr(SensorDeviceClass, "POWER", None)
    _attr_native_unit_of_measurement = (
        UnitOfPower.KILO_WATT if UnitOfPower is not None else "kW"
    )
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_icon = "mdi:flash-outline"

    def __init__(self, coordinator: Any, entry: ConfigEntry) -> None:
        super().__init__(coordinator, entry, "pack_power")

    @property
    def native_value(self) -> float | None:
        return self.data.pack_power_kw

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        attrs: dict[str, Any] = {}
        if self.data.gb_ts:
            attrs["gb_ts"] = self.data.gb_ts
        if self.data.gb_stale is not None:
            attrs["stale_zeroed"] = self.data.gb_stale
        return attrs


class XPengVehicleSpeedSensor(XPengBaseSensor):
    """Vehicle speed in km/h (auto-zeroed after 2 min stale)."""

    _attr_device_class = getattr(SensorDeviceClass, "SPEED", None)
    _attr_native_unit_of_measurement = (
        UnitOfSpeed.KILOMETERS_PER_HOUR if UnitOfSpeed is not None else "km/h"
    )
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_icon = "mdi:speedometer"

    def __init__(self, coordinator: Any, entry: ConfigEntry) -> None:
        super().__init__(coordinator, entry, "vehicle_speed")

    @property
    def native_value(self) -> float | None:
        return self.data.vehicle_speed_kmh


class XPengCellVoltageDiffSensor(XPengBaseSensor):
    """Battery pack max-min cell voltage spread in mV."""

    _attr_device_class = getattr(SensorDeviceClass, "VOLTAGE", None)
    _attr_native_unit_of_measurement = (
        getattr(UnitOfElectricPotential, "MILLIVOLT", "mV")
        if UnitOfElectricPotential is not None
        else "mV"
    )
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_icon = "mdi:battery-heart-variant"

    def __init__(self, coordinator: Any, entry: ConfigEntry) -> None:
        super().__init__(coordinator, entry, "cell_voltage_diff")

    @property
    def native_value(self) -> int | None:
        return self.data.cell_diff_mv

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        attrs: dict[str, Any] = {}
        if self.data.cell_max_mv is not None:
            attrs["cell_max_mv"] = self.data.cell_max_mv
        if self.data.cell_min_mv is not None:
            attrs["cell_min_mv"] = self.data.cell_min_mv
        if self.data.gb_ts:
            attrs["gb_ts"] = self.data.gb_ts
        return attrs


class XPengBatteryTempMaxSensor(XPengBaseSensor):
    """Battery pack maximum cell probe temperature."""

    _attr_device_class = getattr(SensorDeviceClass, "TEMPERATURE", None)
    _attr_native_unit_of_measurement = UnitOfTemperature.CELSIUS
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_icon = "mdi:thermometer-high"

    def __init__(self, coordinator: Any, entry: ConfigEntry) -> None:
        super().__init__(coordinator, entry, "battery_temp_max")

    @property
    def native_value(self) -> float | None:
        return self.data.battery_temp_max_c

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        attrs: dict[str, Any] = {}
        if self.data.battery_temp_min_c is not None:
            attrs["temp_min_c"] = self.data.battery_temp_min_c
        return attrs


class XPengInsulationResistanceSensor(XPengBaseSensor):
    """HV pack insulation resistance in kOhm."""

    _attr_native_unit_of_measurement = "kΩ"
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_icon = "mdi:omega"

    def __init__(self, coordinator: Any, entry: ConfigEntry) -> None:
        super().__init__(coordinator, entry, "insulation_resistance")

    @property
    def native_value(self) -> int | None:
        return self.data.insulation_kohm


class XPengMotorTemperatureSensor(XPengBaseSensor):
    """Drive motor temperature (controller temp in attributes)."""

    _attr_device_class = getattr(SensorDeviceClass, "TEMPERATURE", None)
    _attr_native_unit_of_measurement = UnitOfTemperature.CELSIUS
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_icon = "mdi:engine"

    def __init__(self, coordinator: Any, entry: ConfigEntry) -> None:
        super().__init__(coordinator, entry, "motor_temperature")

    @property
    def native_value(self) -> float | None:
        return self.data.motor_temp_c

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        attrs: dict[str, Any] = {}
        if self.data.motor_ctrl_temp_c is not None:
            attrs["motor_ctrl_temp_c"] = self.data.motor_ctrl_temp_c
        return attrs


class XPengT4gRsrpSensor(XPengBaseSensor):
    """T4G cellular RSRP signal strength in dBm."""

    _attr_device_class = getattr(SensorDeviceClass, "SIGNAL_STRENGTH", None)
    _attr_native_unit_of_measurement = (
        SIGNAL_STRENGTH_DECIBELS_MILLIWATT
        if SIGNAL_STRENGTH_DECIBELS_MILLIWATT is not None
        else "dBm"
    )
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_icon = "mdi:signal-cellular-3"

    def __init__(self, coordinator: Any, entry: ConfigEntry) -> None:
        super().__init__(coordinator, entry, "t4g_rsrp")

    @property
    def native_value(self) -> int | None:
        return self.data.t4g_rsrp

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        attrs: dict[str, Any] = {}
        if self.data.t4g_rssi is not None:
            attrs["rssi"] = self.data.t4g_rssi
        if self.data.t4g_net_type is not None:
            attrs["net_type"] = self.data.t4g_net_type
        return attrs


class XPengT4gTemperatureSensor(XPengBaseSensor):
    """T4G modem SoC temperature (PA temp / free RAM in attributes)."""

    _attr_device_class = getattr(SensorDeviceClass, "TEMPERATURE", None)
    _attr_native_unit_of_measurement = UnitOfTemperature.CELSIUS
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_icon = "mdi:chip"

    def __init__(self, coordinator: Any, entry: ConfigEntry) -> None:
        super().__init__(coordinator, entry, "t4g_temperature")

    @property
    def native_value(self) -> float | None:
        return self.data.t4g_temp_c

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        attrs: dict[str, Any] = {}
        if self.data.t4g_pa_temp_c is not None:
            attrs["pa_temp_c"] = self.data.t4g_pa_temp_c
        if self.data.t4g_mem_avail_kb is not None:
            attrs["mem_avail_kb"] = self.data.t4g_mem_avail_kb
        if self.data.t4g_rmnet5_kb is not None:
            attrs["rmnet5_kb"] = self.data.t4g_rmnet5_kb
        return attrs


class XPengBattery12vVoltageSensor(XPengBaseSensor):
    """12V auxiliary battery voltage (from passive ICAN 0x24a / DoIP EBS)."""

    _attr_device_class = getattr(SensorDeviceClass, "VOLTAGE", None)
    _attr_native_unit_of_measurement = (
        UnitOfElectricPotential.VOLT if UnitOfElectricPotential is not None else "V"
    )
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_icon = "mdi:car-battery"

    def __init__(self, coordinator: Any, entry: ConfigEntry) -> None:
        super().__init__(coordinator, entry, "battery_12v_voltage")

    @property
    def native_value(self) -> float | None:
        return self.data.battery_12v_voltage

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        attrs: dict[str, Any] = {}
        if self.data.dcdc_out_v is not None:
            attrs["dcdc_out_v"] = self.data.dcdc_out_v
        if self.data.dcdc_out_a is not None:
            attrs["dcdc_out_a"] = self.data.dcdc_out_a
        if self.data.ebs_error is not None:
            attrs["ebs_error"] = self.data.ebs_error
        if self.data.dcdc_error is not None:
            attrs["dcdc_error"] = self.data.dcdc_error
        if self.data.gb_ts:
            attrs["gb_ts"] = self.data.gb_ts
        return attrs


class XPengBattery12vSocSensor(XPengBaseSensor):
    """12V auxiliary battery state of charge (EBS SOC, 0-100%)."""

    _attr_device_class = SensorDeviceClass.BATTERY
    _attr_native_unit_of_measurement = PERCENTAGE
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_icon = "mdi:car-battery"

    def __init__(self, coordinator: Any, entry: ConfigEntry) -> None:
        super().__init__(coordinator, entry, "battery_12v_soc")

    @property
    def native_value(self) -> int | None:
        return self.data.battery_12v_soc

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        attrs: dict[str, Any] = {}
        if self.data.ebs_error is not None:
            attrs["ebs_error"] = self.data.ebs_error
        if self.data.gb_ts:
            attrs["gb_ts"] = self.data.gb_ts
        return attrs


class XPengBattery12vCurrentSensor(XPengBaseSensor):
    """12V auxiliary battery current (auto-zeroed after 2 min stale)."""

    _attr_device_class = getattr(SensorDeviceClass, "CURRENT", None)
    _attr_native_unit_of_measurement = (
        UnitOfElectricCurrent.AMPERE if UnitOfElectricCurrent is not None else "A"
    )
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_icon = "mdi:current-dc"

    def __init__(self, coordinator: Any, entry: ConfigEntry) -> None:
        super().__init__(coordinator, entry, "battery_12v_current")

    @property
    def native_value(self) -> float | None:
        return self.data.battery_12v_current

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        attrs: dict[str, Any] = {}
        if self.data.dcdc_out_v is not None:
            attrs["dcdc_out_v"] = self.data.dcdc_out_v
        if self.data.dcdc_out_a is not None:
            attrs["dcdc_out_a"] = self.data.dcdc_out_a
        if self.data.gb_stale is not None:
            attrs["stale_zeroed"] = self.data.gb_stale
        if self.data.gb_ts:
            attrs["gb_ts"] = self.data.gb_ts
        return attrs
