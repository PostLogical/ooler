"""Diagnostics support for the Ooler integration."""

from __future__ import annotations

from typing import Any

from homeassistant.core import HomeAssistant

from . import OolerConfigEntry


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: OolerConfigEntry
) -> dict[str, Any]:
    """Return diagnostics for a config entry."""
    coordinator = entry.runtime_data
    client = coordinator.client
    state = client.state

    schedule = client.sleep_schedule
    schedule_data: dict[str, Any] = {"active": False}
    if schedule is not None and schedule.nights:
        schedule_data = {
            "active": True,
            "seq": schedule.seq,
            "night_count": len(schedule.nights),
            "days": [n.day for n in schedule.nights],
        }

    return {
        "config_entry": {
            "unique_id": entry.unique_id,
            "data": dict(entry.data),
        },
        "connection": {
            "is_connected": client.is_connected,
            "connection_enabled": coordinator.connection_enabled,
        },
        "device_state": {
            "power": state.power,
            "mode": state.mode,
            "set_temperature": state.set_temperature,
            "actual_temperature": state.actual_temperature,
            "temperature_unit": state.temperature_unit,
            "water_level": state.water_level,
            "deep_clean": state.deep_clean,
            "deep_clean_uncertain": state.deep_clean_uncertain,
            "uv_clean": state.uv_clean,
        },
        "sleep_schedule": schedule_data,
        "connection_events": {
            "last_subscription_mismatch": coordinator.last_subscription_mismatch,
            "forced_reconnect_counts": dict(coordinator.forced_reconnect_counts),
            "setpoint_override": coordinator.setpoint_override_diagnostics,
            "clean_asserted_while_off": (
                coordinator.clean_asserted_while_off_diagnostics
            ),
        },
    }
