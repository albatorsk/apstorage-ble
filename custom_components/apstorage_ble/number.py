"""Number platform for writable APstorage settings."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from homeassistant.components.number import (
    NumberDeviceClass,
    NumberEntity,
    NumberEntityDescription,
    NumberMode,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_ADDRESS, UnitOfPower
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import CONF_BLE_NAME, DOMAIN, MANUFACTURER, get_model
from .coordinator import PEAK_SHAVING_MAX_W, PEAK_SHAVING_MIN_W, APstorageCoordinator
from .protocol import mode_name, resolve_mode_code, supports_peak_power


@dataclass(frozen=True, kw_only=True)
class APstorageNumberDescription(NumberEntityDescription):
    """Description for APstorage number entities."""


PEAK_POWER_NUMBER = APstorageNumberDescription(
    key="peak_power",
    name="Peak Power",
    native_min_value=100,
    native_max_value=50000,
    native_step=1,
    native_unit_of_measurement=UnitOfPower.WATT,
    icon="mdi:flash-outline",
)

PEAK_SHAVING_LIMIT_NUMBER = APstorageNumberDescription(
    key="peak_shaving_limit",
    name="Peak Shaving Limit",
    native_min_value=PEAK_SHAVING_MIN_W,
    native_max_value=PEAK_SHAVING_MAX_W,
    native_step=10,
    native_unit_of_measurement=UnitOfPower.WATT,
    device_class=NumberDeviceClass.POWER,
    mode=NumberMode.BOX,
    icon="mdi:transmission-tower-import",
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up APstorage number entities."""
    coordinator: APstorageCoordinator = hass.data[DOMAIN][entry.entry_id]
    entities: list[NumberEntity] = [
        APstoragePeakShavingLimitNumber(coordinator, entry, PEAK_SHAVING_LIMIT_NUMBER),
    ]
    if not coordinator.energy_strategy_supported:
        # Older firmware: peak shaving is mode 5, and its limit is getsysmode peakPower.
        entities.insert(0, APstoragePeakPowerNumber(coordinator, entry, PEAK_POWER_NUMBER))
    async_add_entities(entities)


class APstoragePeakPowerNumber(
    CoordinatorEntity[APstorageCoordinator],
    NumberEntity,
):
    """Writable peak-power setpoint number (setsysmode.peakPower)."""

    entity_description: APstorageNumberDescription
    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: APstorageCoordinator,
        entry: ConfigEntry,
        description: APstorageNumberDescription,
    ) -> None:
        super().__init__(coordinator)
        self.entity_description = description
        address: str = entry.data[CONF_ADDRESS]
        self._attr_unique_id = f"{address}-{description.key}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, address)},
            connections={(dr.CONNECTION_BLUETOOTH, address)},
            name=entry.title,
            manufacturer=MANUFACTURER,
            model=get_model(entry.data.get(CONF_BLE_NAME)),
        )

    def _current_mode_code(self) -> str | None:
        """Return current mode code from decoded fields."""
        data = self.coordinator.data
        if data is None:
            return None
        return resolve_mode_code(data.system_mode, data.system_state)

    @property
    def available(self) -> bool:
        """Only available when connected and mode supports peak power."""
        if not self.coordinator.runtime_available:
            return False
        return supports_peak_power(self._current_mode_code())

    @property
    def native_value(self) -> float | None:
        """Return current peak-power setpoint in watts."""
        data = self.coordinator.data
        if data is not None and data.peak_power is not None:
            return float(data.peak_power)

        write = self.coordinator.last_peak_power_write
        if write is not None:
            requested = write.get("requested_peak_power")
            if requested is not None:
                return float(requested)

        return None

    async def async_set_native_value(self, value: float) -> None:
        """Set peak-power setpoint."""
        await self.coordinator.async_set_peak_power(int(round(value)))

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Expose write diagnostics and mode context."""
        attrs: dict[str, Any] = {}

        mode_code = self._current_mode_code()
        if mode_code is not None:
            attrs["mode_code"] = mode_code
            attrs["mode_name"] = mode_name(mode_code)

        write = self.coordinator.last_peak_power_write
        if write is not None:
            attrs["last_write_ok"] = write.get("ok")
            attrs["last_write_code"] = write.get("code")
            attrs["last_write_message"] = write.get("message")
            attrs["last_write_requested_peak_power"] = write.get("requested_peak_power")
            attrs["last_write_at"] = write.get("at")

        return attrs or None


class APstoragePeakShavingLimitNumber(APstoragePeakPowerNumber):
    """Peak shaving limit, the maximum grid import in W (energyStrategy PSI.P)."""

    @property
    def available(self) -> bool:
        """Only on firmware that reports peak shaving in energyStrategy."""
        data = self.coordinator.data
        return (
            self.coordinator.runtime_available
            and data is not None
            and data.peak_shaving_limit is not None
        )

    @property
    def native_value(self) -> float | None:
        data = self.coordinator.data
        if data is None or data.peak_shaving_limit is None:
            return None
        return float(data.peak_shaving_limit)

    async def async_set_native_value(self, value: float) -> None:
        await self.coordinator.async_set_peak_shaving_limit(int(round(value)))

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        write = self.coordinator.last_peak_shaving_write
        if write is None:
            return None
        return {
            "last_write_ok": write.get("ok"),
            "last_write_code": write.get("code"),
            "last_write_message": write.get("message"),
            "last_write_at": write.get("at"),
        }
