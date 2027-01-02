"""The Ooler Sleep System integration."""

from __future__ import annotations

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir

from .const import DOMAIN
from .coordinator import OolerCoordinator, setpoint_override_issue_id
from .services import async_register_services, async_unregister_services

PLATFORMS: list[Platform] = [
    Platform.CLIMATE,
    Platform.SELECT,
    Platform.SENSOR,
    Platform.SWITCH,
]

type OolerConfigEntry = ConfigEntry[OolerCoordinator]


async def async_setup_entry(hass: HomeAssistant, entry: OolerConfigEntry) -> bool:
    """Set up Ooler from a config entry."""
    coordinator = OolerCoordinator(hass, entry)
    cleanups = await coordinator.async_start()
    for cleanup in cleanups:
        entry.async_on_unload(cleanup)

    entry.runtime_data = coordinator

    async_register_services(hass)

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: OolerConfigEntry) -> bool:
    """Unload a config entry."""
    await entry.runtime_data.async_stop()
    unloaded = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)

    # Only unregister services if this is the last Ooler config entry
    if unloaded:
        remaining = [
            e
            for e in hass.config_entries.async_entries(DOMAIN)
            if e.entry_id != entry.entry_id
        ]
        if not remaining:
            async_unregister_services(hass)

    return unloaded


async def async_remove_entry(hass: HomeAssistant, entry: OolerConfigEntry) -> None:
    """Clear a repair issue that would otherwise outlive its device."""
    # Saved schedules are left in storage on purpose: removing and re-adding
    # the integration is a common troubleshooting step, and they are the
    # user's own work.
    if entry.unique_id is not None:
        ir.async_delete_issue(hass, DOMAIN, setpoint_override_issue_id(entry.unique_id))
