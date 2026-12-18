"""Binary sensor platform for FranklinWH integration."""
from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from homeassistant.components.binary_sensor import BinarySensorEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from homeassistant.util import dt as dt_util

from .const import CONF_GATEWAY_ID, DOMAIN, MANUFACTURER, MODEL
from .coordinator import FranklinWHCoordinator
from .franklinwh.client import StormEvent


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up FranklinWH binary sensors."""
    coordinator: FranklinWHCoordinator = hass.data[DOMAIN][entry.entry_id]
    async_add_entities([StormHedgeActiveBinarySensor(coordinator, entry)])


def _storm_start(storm: StormEvent) -> datetime | None:
    """Parse a storm onset, which the cloud gives in the gateway's local time."""
    if not storm.onset:
        return None
    parsed = dt_util.parse_datetime(storm.onset)
    if parsed is None:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt_util.get_default_time_zone())
    return parsed


def _storm_attributes(storm: StormEvent) -> dict[str, Any]:
    start = _storm_start(storm)
    end = (
        start + timedelta(minutes=storm.duration_minutes)
        if start is not None and storm.duration_minutes is not None
        else None
    )
    return {
        "severity": storm.severity,
        "start": start.isoformat() if start else None,
        "end": end.isoformat() if end else None,
        "duration_minutes": storm.duration_minutes,
    }


class StormHedgeActiveBinarySensor(
    CoordinatorEntity[FranklinWHCoordinator], BinarySensorEntity
):
    """On while Storm Hedge has overridden the configured mode."""

    _attr_has_entity_name = True
    _attr_name = "Storm Hedge Active"
    _attr_icon = "mdi:weather-lightning"

    def __init__(self, coordinator: FranklinWHCoordinator, entry: ConfigEntry) -> None:
        """Initialize the sensor."""
        super().__init__(coordinator)
        gateway_id = entry.data[CONF_GATEWAY_ID]
        self._attr_unique_id = f"{gateway_id}_storm_hedge_active"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, gateway_id)},
            name=f"FranklinWH {gateway_id[-6:]}",
            manufacturer=MANUFACTURER,
            model=MODEL,
            sw_version=entry.data.get("sw_version"),
        )

    @property
    def is_on(self) -> bool | None:
        """Return whether Storm Hedge is holding the battery in backup."""
        data = self.coordinator.data
        return data.storm_hedge_active if data else None

    @property
    def available(self) -> bool:
        """Return if entity is available."""
        return super().available and self.is_on is not None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Describe the storms Storm Hedge is tracking, soonest first."""
        data = self.coordinator.data
        storms = data.storms if data else []
        details = sorted(
            (_storm_attributes(storm) for storm in storms),
            key=lambda item: item["start"] or "",
        )
        attributes: dict[str, Any] = {"storms": details}
        if details:
            attributes.update(details[0])
        return attributes
