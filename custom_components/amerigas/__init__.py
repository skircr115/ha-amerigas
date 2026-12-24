"""The AmeriGas Propane integration."""
from __future__ import annotations

import logging
from datetime import timedelta

import voluptuous as vol

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME, Platform
from homeassistant.core import HomeAssistant, ServiceCall, callback
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.aiohttp_client import async_create_clientsession
from homeassistant.helpers.event import async_track_time_change
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .api import AmeriGasAPI
from .const import DOMAIN
from .delivery_cost import STORAGE_VERSION, DeliveryCostTracker, storage_key
from .delivery_tracker import DeliveryTracker

_LOGGER = logging.getLogger(__name__)

SERVICE_SET_PRE_DELIVERY_LEVEL = "set_pre_delivery_level"
SERVICE_REFRESH_DATA = "refresh_data"
ATTR_GALLONS = "gallons"

# Cron schedule: refresh at 00:00, 06:00, 12:00, 18:00
REFRESH_HOURS = [0, 6, 12, 18]

SERVICE_SET_PRE_DELIVERY_LEVEL_SCHEMA = vol.Schema(
    {
        vol.Required(ATTR_GALLONS): vol.All(
            vol.Coerce(float), vol.Range(min=0, max=1000)
        ),
    }
)

PLATFORMS: list[Platform] = [Platform.SENSOR, Platform.NUMBER]


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up AmeriGas from a config entry."""
    username = entry.data[CONF_USERNAME]
    password = entry.data[CONF_PASSWORD]
    
    # A dedicated session (own cookie jar). Created during setup, so Home
    # Assistant closes it automatically when the entry unloads.
    api = AmeriGasAPI(username, password, async_create_clientsession(hass))
    
    cost_tracker = DeliveryCostTracker(hass, entry.entry_id)
    await cost_tracker.async_load()

    async def async_update_data():
        """Fetch data from AmeriGas."""
        _LOGGER.debug("Starting scheduled data update from AmeriGas API")
        try:
            data = await api.async_get_data()
            await cost_tracker.async_update(data)
            _LOGGER.info("Successfully updated data from AmeriGas API")
            return data
        except Exception as err:
            _LOGGER.error(f"Error communicating with AmeriGas: {err}")
            raise UpdateFailed(f"Error communicating with AmeriGas: {err}") from err
    
    # Create coordinator without automatic update_interval (we use cron instead)
    coordinator = DataUpdateCoordinator(
        hass,
        _LOGGER,
        name=DOMAIN,
        update_method=async_update_data,
        update_interval=None,  # Disabled - using cron schedule instead
    )
    
    # Fetch initial data
    await coordinator.async_config_entry_first_refresh()
    
    # Set up cron-based refresh at 00:00, 06:00, 12:00, 18:00
    @callback
    def async_scheduled_refresh(now):
        """Handle scheduled refresh at cron times."""
        _LOGGER.debug(f"Cron trigger at {now.strftime('%H:%M')} - requesting data refresh")
        hass.async_create_task(coordinator.async_request_refresh())
    
    # Register time-based triggers for each hour in the schedule
    unsub_cron = async_track_time_change(
        hass,
        async_scheduled_refresh,
        hour=REFRESH_HOURS,
        minute=0,
        second=0,
    )
    
    # Set up delivery tracker for automatic pre-delivery level capture
    tracker = DeliveryTracker(hass, coordinator, entry.entry_id)
    
    hass.data.setdefault(DOMAIN, {})
    hass.data[DOMAIN][entry.entry_id] = {
        "coordinator": coordinator,
        "tracker": tracker,
        "cost_tracker": cost_tracker,
        "api": api,
        "unsub_cron": unsub_cron,  # Store for cleanup on unload
    }
    
    # Register service for manual pre-delivery level setting
    async def async_handle_set_pre_delivery_level(call: ServiceCall) -> None:
        """Handle the set_pre_delivery_level service call."""
        gallons = call.data[ATTR_GALLONS]
        
        # Find the number entity using entity registry (handles dynamic naming)
        try:
            from homeassistant.helpers import entity_registry as er
            
            entity_reg = er.async_get(hass)
            
            # Find the pre-delivery level number entity by unique_id
            target_entity_id = entity_reg.async_get_entity_id(
                "number", DOMAIN, f"{entry.entry_id}_pre_delivery_level"
            )
            
            if not target_entity_id:
                _LOGGER.error("Could not find pre-delivery level number entity")
                return
            
            # Update the number entity
            await hass.services.async_call(
                "number",
                "set_value",
                {
                    "entity_id": target_entity_id,
                    "value": gallons,
                },
                blocking=True,
            )
            
            _LOGGER.info(
                "Manual pre-delivery level set to %.1f gallons via service call (entity: %s)",
                gallons,
                target_entity_id,
            )
        except Exception as e:
            _LOGGER.error(f"Error setting pre-delivery level: {e}")
    
    # Register service for manual data refresh
    async def async_handle_refresh_data(call: ServiceCall) -> None:
        """Handle the refresh_data service call to manually update from AmeriGas API."""
        try:
            _LOGGER.info("Manual refresh requested via service call")
            await coordinator.async_request_refresh()
            _LOGGER.info("Manual refresh completed successfully")
        except Exception as e:
            _LOGGER.error(f"Error during manual refresh: {e}")
    
    # Register the services (only once for the domain)
    if not hass.services.has_service(DOMAIN, SERVICE_SET_PRE_DELIVERY_LEVEL):
        hass.services.async_register(
            DOMAIN,
            SERVICE_SET_PRE_DELIVERY_LEVEL,
            async_handle_set_pre_delivery_level,
            schema=SERVICE_SET_PRE_DELIVERY_LEVEL_SCHEMA,
        )
    
    if not hass.services.has_service(DOMAIN, SERVICE_REFRESH_DATA):
        hass.services.async_register(
            DOMAIN,
            SERVICE_REFRESH_DATA,
            async_handle_refresh_data,
        )
    
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    
    return True


async def async_remove_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Delete saved delivery prices when the integration is removed."""
    await Store(hass, STORAGE_VERSION, storage_key(entry.entry_id)).async_remove()


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry."""
    if unload_ok := await hass.config_entries.async_unload_platforms(entry, PLATFORMS):
        # Clean up the cron subscription (HA closes the API session itself)
        data = hass.data[DOMAIN].pop(entry.entry_id)
        
        # Unsubscribe from cron schedule
        if unsub_cron := data.get("unsub_cron"):
            unsub_cron()
            _LOGGER.debug("Cron schedule unsubscribed on integration unload")
        
        # Unregister services if no other instances are running
        if not hass.data[DOMAIN]:
            hass.services.async_remove(DOMAIN, SERVICE_SET_PRE_DELIVERY_LEVEL)
            hass.services.async_remove(DOMAIN, SERVICE_REFRESH_DATA)
    
    return unload_ok
