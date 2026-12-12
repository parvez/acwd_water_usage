"""Sensor platform for ACWD Water Usage."""
from __future__ import annotations

from typing import Any

from homeassistant.components.sensor import SensorDeviceClass, SensorEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_USERNAME, UnitOfVolume
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN
from .coordinator import AcwdCoordinator


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    """Set up the ACWD Water Usage sensor from a config entry."""
    coordinator: AcwdCoordinator = hass.data[DOMAIN][entry.entry_id]
    async_add_entities([AcwdWaterUsageSensor(coordinator, entry.data[CONF_USERNAME])])


class AcwdWaterUsageSensor(CoordinatorEntity[AcwdCoordinator], SensorEntity):
    """Water used over the last few days, with the hourly readings as attributes.

    The Energy dashboard uses the hourly statistics the coordinator imports
    (``acwd_water_usage:<meter>_usage``), not this sensor's state.
    """

    _attr_name = "ACWD Water Usage"
    _attr_icon = "mdi:water"
    _attr_device_class = SensorDeviceClass.WATER
    _attr_native_unit_of_measurement = UnitOfVolume.GALLONS

    def __init__(self, coordinator: AcwdCoordinator, username: str) -> None:
        """Initialize the sensor."""
        super().__init__(coordinator)
        self._username = username
        self._attr_unique_id = f"acwd_{username}"

    @property
    def native_value(self) -> float | None:
        """Return the gallons used over the fetched days."""
        if not self.coordinator.data:
            return None
        return round(sum(value for _, value in self.coordinator.data.records), 2)

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Return the hourly readings and bill summary."""
        data = self.coordinator.data
        if not data:
            return None
        return {
            "time_series": data.records,
            "username": self._username,
            "meter_number": data.meter_number,
            "start_date": data.dates[0] if data.dates else None,
            "end_date": data.dates[-1] if data.dates else None,
            "bill_due_date": data.billing.get("BillDue"),
            "bill_due_amount": data.billing.get("TotalBill"),
        }
