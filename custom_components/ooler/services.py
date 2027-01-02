"""Service handlers for the Ooler Sleep System integration."""

from __future__ import annotations

from datetime import time
from typing import TYPE_CHECKING, Any

import voluptuous as vol
from bleak.exc import BleakError
from homeassistant.core import HomeAssistant, ServiceCall, SupportsResponse
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.service import async_extract_config_entry_ids
from ooler_ble_client import SleepScheduleNight, WarmWake

from .const import (
    DEFAULT_MAX_TEMP_F,
    DEFAULT_MIN_TEMP_F,
    DOMAIN,
    TEMP_HI_F,
    TEMP_LO_F,
)

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from . import OolerConfigEntry
    from .coordinator import OolerCoordinator

SERVICE_GET_SCHEDULE = "get_schedule"
SERVICE_SAVE_SCHEDULE = "save_schedule"
SERVICE_DELETE_SCHEDULE = "delete_schedule"
SERVICE_LOAD_SCHEDULE = "load_schedule"
SERVICE_SET_SCHEDULE = "set_schedule"

_TIME_PARTS = 2
_MAX_DAY = 6

# Target fields only: a service registered outside an entity platform is handed
# the target as it was given, and resolves it itself.
_TARGET_SCHEMA = vol.Schema(cv.TARGET_SERVICE_FIELDS)
_NAME_SCHEMA = _TARGET_SCHEMA.extend({vol.Required("name"): cv.string})
# Each night is checked by _parse_nights, which can say what is wrong with it.
_SET_SCHEDULE_SCHEMA = _TARGET_SCHEMA.extend(
    {vol.Required("nights"): vol.All(cv.ensure_list, [dict])}
)


async def _async_get_coordinators(call: ServiceCall) -> list[OolerCoordinator]:
    """
    Resolve every Ooler a service call targets.

    Devices, entities, areas, floors and labels are all resolved by Home
    Assistant's own target helper. Anything targeted that is not a loaded
    Ooler is ignored.
    """
    entry_ids = await async_extract_config_entry_ids(call)
    entries: list[OolerConfigEntry] = call.hass.config_entries.async_loaded_entries(
        DOMAIN
    )
    coordinators = [
        entry.runtime_data for entry in entries if entry.entry_id in entry_ids
    ]
    if not coordinators:
        raise HomeAssistantError(
            translation_domain=DOMAIN,
            translation_key="device_not_found",
        )
    return coordinators


async def _async_for_each(
    coordinators: list[OolerCoordinator],
    action: Callable[[OolerCoordinator], Awaitable[None]],
) -> None:
    """
    Run an action on every targeted Ooler.

    With one target its error is raised as it is. With several, every Ooler is
    attempted, so that one being out of reach does not stop the others, and the
    failures are then reported together.
    """
    if len(coordinators) == 1:
        await action(coordinators[0])
        return
    failures: list[str] = []
    for coordinator in coordinators:
        try:
            await action(coordinator)
        except (HomeAssistantError, BleakError, TimeoutError) as err:
            failures.append(
                f"{coordinator.device_name}: {str(err) or type(err).__name__}"
            )
    if failures:
        raise HomeAssistantError(
            translation_domain=DOMAIN,
            translation_key="some_targets_failed",
            translation_placeholders={"errors": "; ".join(failures)},
        )


def _parse_time(value: object) -> time:
    """Parse a HH:MM string into a time object."""
    # Unquoted 22:00 in YAML is the integer 1320, not a string.
    parts = value.split(":") if isinstance(value, str) else []
    if len(parts) != _TIME_PARTS:
        raise HomeAssistantError(
            translation_domain=DOMAIN,
            translation_key="invalid_time_format",
            translation_placeholders={"value": str(value)},
        )
    try:
        return time(int(parts[0]), int(parts[1]))
    except (ValueError, TypeError) as err:
        raise HomeAssistantError(
            translation_domain=DOMAIN,
            translation_key="invalid_time",
            translation_placeholders={"value": str(value)},
        ) from err


def _to_int(value: object) -> int | None:
    """Return a service value as an integer, or None if it is not one."""
    try:
        result: int = int(value)  # type: ignore[call-overload]
    except (ValueError, TypeError):
        return None
    return result


def _parse_temperature(value: object) -> int:
    """
    Parse a schedule temperature in Fahrenheit.

    The device stores schedule temperatures as raw bytes and several values
    outside the valid range mean something else entirely (0 is "off", 254
    marks a warm wake), so nothing out of range may reach it.
    """
    temp = _to_int(value)
    if temp is None or not (
        temp in (TEMP_LO_F, TEMP_HI_F)
        or DEFAULT_MIN_TEMP_F <= temp <= DEFAULT_MAX_TEMP_F
    ):
        raise HomeAssistantError(
            translation_domain=DOMAIN,
            translation_key="invalid_temperature",
            translation_placeholders={"value": str(value)},
        )
    return temp


def _parse_warm_wake(ww_data: object) -> WarmWake:
    """Parse a warm wake definition."""
    if isinstance(ww_data, dict) and "temperature" in ww_data:
        duration = _to_int(ww_data.get("duration"))
        if duration is not None and duration >= 1:
            return WarmWake(
                target_temp_f=_parse_temperature(ww_data["temperature"]),
                duration_min=duration,
            )
    raise HomeAssistantError(
        translation_domain=DOMAIN,
        translation_key="invalid_warm_wake",
    )


def _parse_day(day: object) -> int:
    """Parse a day number, 0 (Monday) to 6 (Sunday)."""
    day_int = _to_int(day)
    if day_int is None or not 0 <= day_int <= _MAX_DAY:
        raise HomeAssistantError(
            translation_domain=DOMAIN,
            translation_key="invalid_day",
            translation_placeholders={"day": str(day)},
        )
    return day_int


def _parse_nights(nights_data: list[dict[str, Any]]) -> list[SleepScheduleNight]:
    """Parse service call night data into SleepScheduleNight objects."""
    result: list[SleepScheduleNight] = []

    for night_def in nights_data:
        days = night_def.get("days")
        if not days or not isinstance(days, list):
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="missing_days",
            )

        bedtime_str = night_def.get("bedtime")
        off_time_str = night_def.get("off_time")
        if not bedtime_str or not off_time_str:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="missing_times",
            )

        bedtime = _parse_time(bedtime_str)
        off_time = _parse_time(off_time_str)

        # Build temps list
        temps_data = night_def.get("temps")
        single_temp = night_def.get("temperature")

        if temps_data is not None:
            temps: list[tuple[time, int]] = []
            for entry in temps_data if isinstance(temps_data, list) else [None]:
                if (
                    not isinstance(entry, dict)
                    or "time" not in entry
                    or "temperature" not in entry
                ):
                    raise HomeAssistantError(
                        translation_domain=DOMAIN,
                        translation_key="invalid_temps_entry",
                    )
                temps.append(
                    (
                        _parse_time(entry["time"]),
                        _parse_temperature(entry["temperature"]),
                    )
                )
            if not temps:
                raise HomeAssistantError(
                    translation_domain=DOMAIN,
                    translation_key="invalid_temps_entry",
                )
        elif single_temp is not None:
            temps = [(bedtime, _parse_temperature(single_temp))]
        else:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="missing_temperature",
            )

        # Parse warm wake
        warm_wake = None
        ww_data = night_def.get("warm_wake")
        if ww_data is not None:
            warm_wake = _parse_warm_wake(ww_data)

        # Replicate across all specified days
        result.extend(
            SleepScheduleNight(
                day=_parse_day(day),
                temps=temps,
                off_time=off_time,
                warm_wake=warm_wake,
            )
            for day in days
        )

    return result


def _format_schedule_response(coordinator: OolerCoordinator) -> dict[str, Any]:
    """Format the device schedule as a set_schedule-compatible response."""
    schedule = coordinator.client.sleep_schedule
    if schedule is None or not schedule.nights:
        return {"nights": []}

    # Group identical nights (same temps, off_time, warm_wake) to produce compact output
    groups: list[tuple[dict[str, Any], list[int]]] = []
    for night in schedule.nights:
        night_key: dict[str, Any] = {
            "bedtime": night.temps[0][0].strftime("%H:%M") if night.temps else "00:00",
            "off_time": night.off_time.strftime("%H:%M"),
        }
        if len(night.temps) == 1:
            night_key["temperature"] = night.temps[0][1]
        else:
            night_key["temps"] = [
                {"time": t.strftime("%H:%M"), "temperature": temp}
                for t, temp in night.temps
            ]
        if night.warm_wake is not None:
            night_key["warm_wake"] = {
                "temperature": night.warm_wake.target_temp_f,
                "duration": night.warm_wake.duration_min,
            }

        # Try to merge with an existing group
        merged = False
        for group_key, days in groups:
            if group_key == night_key:
                days.append(night.day)
                merged = True
                break
        if not merged:
            groups.append((night_key, [night.day]))

    nights_out: list[dict[str, Any]] = []
    for group_key, days in groups:
        entry = {"days": sorted(days), **group_key}
        nights_out.append(entry)

    return {"nights": nights_out}


def async_register_services(hass: HomeAssistant) -> None:
    """Register Ooler services."""

    async def handle_get_schedule(call: ServiceCall) -> dict[str, Any]:
        coordinators = await _async_get_coordinators(call)
        if len(coordinators) != 1:
            # The response describes one device's schedule.
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="single_target_required",
            )
        return _format_schedule_response(coordinators[0])

    async def handle_save_schedule(call: ServiceCall) -> None:
        name = call.data["name"]
        await _async_for_each(
            await _async_get_coordinators(call),
            lambda coordinator: coordinator.async_save_schedule(name),
        )

    async def handle_delete_schedule(call: ServiceCall) -> None:
        name = call.data["name"]
        await _async_for_each(
            await _async_get_coordinators(call),
            lambda coordinator: coordinator.async_delete_saved_schedule(name),
        )

    async def handle_load_schedule(call: ServiceCall) -> None:
        name = call.data["name"]
        await _async_for_each(
            await _async_get_coordinators(call),
            lambda coordinator: coordinator.async_load_saved_schedule(name),
        )

    async def handle_set_schedule(call: ServiceCall) -> None:
        coordinators = await _async_get_coordinators(call)
        nights = _parse_nights(call.data["nights"])

        async def write(coordinator: OolerCoordinator) -> None:
            try:
                await coordinator.async_write_sleep_schedule(nights)
            except ValueError as err:
                raise HomeAssistantError(
                    translation_domain=DOMAIN,
                    translation_key="schedule_write_failed",
                    translation_placeholders={"error": str(err)},
                ) from err

        await _async_for_each(coordinators, write)

    hass.services.async_register(
        DOMAIN,
        SERVICE_GET_SCHEDULE,
        handle_get_schedule,
        schema=_TARGET_SCHEMA,
        supports_response=SupportsResponse.ONLY,
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_SAVE_SCHEDULE,
        handle_save_schedule,
        schema=_NAME_SCHEMA,
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_DELETE_SCHEDULE,
        handle_delete_schedule,
        schema=_NAME_SCHEMA,
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_LOAD_SCHEDULE,
        handle_load_schedule,
        schema=_NAME_SCHEMA,
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_SET_SCHEDULE,
        handle_set_schedule,
        schema=_SET_SCHEDULE_SCHEMA,
    )


def async_unregister_services(hass: HomeAssistant) -> None:
    """Unregister Ooler services."""
    hass.services.async_remove(DOMAIN, SERVICE_GET_SCHEDULE)
    hass.services.async_remove(DOMAIN, SERVICE_SAVE_SCHEDULE)
    hass.services.async_remove(DOMAIN, SERVICE_DELETE_SCHEDULE)
    hass.services.async_remove(DOMAIN, SERVICE_LOAD_SCHEDULE)
    hass.services.async_remove(DOMAIN, SERVICE_SET_SCHEDULE)
