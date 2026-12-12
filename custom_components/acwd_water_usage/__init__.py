"""The ACWD Water Usage integration."""
from __future__ import annotations

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME, Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers.event import async_track_time_interval

from .api import AcwdClient
from .const import CONF_SESSION, DOMAIN, KEEPALIVE_INTERVAL
from .coordinator import AcwdCoordinator

PLATFORMS: list[Platform] = [Platform.SENSOR]


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up ACWD Water Usage from a config entry."""
    client = AcwdClient(entry.data[CONF_USERNAME], entry.data[CONF_PASSWORD])
    client.import_session(entry.data.get(CONF_SESSION))

    coordinator = AcwdCoordinator(hass, entry, client)
    # Raises ConfigEntryAuthFailed when a new verification code is needed,
    # which makes Home Assistant ask the user to re-authenticate.
    await coordinator.async_config_entry_first_refresh()

    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = coordinator
    entry.async_on_unload(
        async_track_time_interval(hass, coordinator.async_keep_alive, KEEPALIVE_INTERVAL)
    )
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry."""
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unload_ok:
        hass.data[DOMAIN].pop(entry.entry_id, None)
    return unload_ok
