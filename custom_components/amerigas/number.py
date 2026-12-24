"""Number platform for AmeriGas integration."""
from __future__ import annotations

from homeassistant.components.number import NumberEntity, NumberMode
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN
from .delivery_cost import MAX_PRICE, DeliveryCostTracker
from .delivery_tracker import PreDeliveryLevelNumber


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up AmeriGas number entities."""
    data = hass.data[DOMAIN][entry.entry_id]
    coordinator = data["coordinator"]
    
    async_add_entities([
        PreDeliveryLevelNumber(coordinator, entry),
        PricePerGallonNumber(data["cost_tracker"], entry),
    ])


class PricePerGallonNumber(NumberEntity):
    """Optional price per gallon that replaces the calculated one. 0 means automatic."""

    _attr_has_entity_name = True
    _attr_name = "Price Per Gallon Override"
    _attr_icon = "mdi:currency-usd"
    _attr_native_unit_of_measurement = "USD/gal"
    _attr_mode = NumberMode.BOX
    _attr_native_min_value = 0.0
    _attr_native_max_value = MAX_PRICE
    _attr_native_step = 0.001
    _attr_entity_category = EntityCategory.CONFIG
    _attr_should_poll = False

    def __init__(self, cost_tracker: DeliveryCostTracker, entry: ConfigEntry) -> None:
        """Initialize the number entity."""
        self._cost_tracker = cost_tracker
        self._attr_unique_id = f"{entry.entry_id}_price_per_gallon_override"
        self._attr_device_info = {
            "identifiers": {(DOMAIN, entry.entry_id)},
            "name": "AmeriGas Propane",
            "manufacturer": "AmeriGas",
            "model": "AmeriGas Account",
        }

    @property
    def native_value(self) -> float:
        """Return the price in use, or 0 when the price is calculated."""
        return self._cost_tracker.manual_price

    async def async_set_native_value(self, value: float) -> None:
        """Set or clear the price."""
        await self._cost_tracker.async_set_manual_price(value)
        self.async_write_ha_state()
