"""Tests for the Ooler service handlers."""

from __future__ import annotations

import inspect
from datetime import time
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import voluptuous as vol
from bleak.exc import BleakError
from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from ooler_ble_client import OolerSleepSchedule, SleepScheduleNight, WarmWake

from custom_components.ooler.const import CONF_MODEL, DOMAIN
from custom_components.ooler.services import (
    _format_schedule_response,
    _parse_nights,
    _parse_time,
    async_register_services,
    async_unregister_services,
)

from .conftest import OOLER_ADDRESS


def make_mock_call(data: dict, device_id: str = "device_123") -> ServiceCall:
    """Create a mock service call."""
    call = MagicMock(spec=ServiceCall)
    call.data = {**data, "device_id": device_id}
    return call


class TestParseTime:
    """Tests for _parse_time helper."""

    def test_valid_time(self) -> None:
        assert _parse_time("22:00") == time(22, 0)

    def test_valid_time_midnight(self) -> None:
        assert _parse_time("00:00") == time(0, 0)

    def test_valid_time_with_minutes(self) -> None:
        assert _parse_time("06:30") == time(6, 30)

    def test_invalid_format(self) -> None:
        with pytest.raises(HomeAssistantError, match="invalid_time_format"):
            _parse_time("22")

    def test_invalid_values(self) -> None:
        with pytest.raises(HomeAssistantError, match="invalid_time"):
            _parse_time("25:00")


class TestParseNights:
    """Tests for _parse_nights helper."""

    def test_simple_single_temp(self) -> None:
        """Test parsing a simple single-temperature night."""
        nights = _parse_nights(
            [
                {
                    "days": [0, 1, 2],
                    "bedtime": "22:00",
                    "off_time": "06:00",
                    "temperature": 68,
                }
            ]
        )
        assert len(nights) == 3
        for i, night in enumerate(nights):
            assert night.day == i
            assert night.temps == [(time(22, 0), 68)]
            assert night.off_time == time(6, 0)
            assert night.warm_wake is None

    def test_multi_temp_zones(self) -> None:
        """Test parsing with multiple temperature zones."""
        nights = _parse_nights(
            [
                {
                    "days": [0],
                    "bedtime": "22:00",
                    "off_time": "06:00",
                    "temps": [
                        {"time": "22:00", "temperature": 68},
                        {"time": "02:00", "temperature": 62},
                        {"time": "04:00", "temperature": 70},
                    ],
                }
            ]
        )
        assert len(nights) == 1
        assert len(nights[0].temps) == 3
        assert nights[0].temps[0] == (time(22, 0), 68)
        assert nights[0].temps[1] == (time(2, 0), 62)
        assert nights[0].temps[2] == (time(4, 0), 70)

    def test_with_warm_wake(self) -> None:
        """Test parsing with warm wake."""
        nights = _parse_nights(
            [
                {
                    "days": [0],
                    "bedtime": "22:00",
                    "off_time": "06:00",
                    "temperature": 68,
                    "warm_wake": {"temperature": 116, "duration": 30},
                }
            ]
        )
        assert nights[0].warm_wake == WarmWake(target_temp_f=116, duration_min=30)

    def test_multiple_entries(self) -> None:
        """Test parsing weekday/weekend split."""
        nights = _parse_nights(
            [
                {
                    "days": [0, 1, 2, 3, 4],
                    "bedtime": "22:00",
                    "off_time": "06:00",
                    "temperature": 68,
                },
                {
                    "days": [5, 6],
                    "bedtime": "23:00",
                    "off_time": "08:00",
                    "temperature": 70,
                },
            ]
        )
        assert len(nights) == 7
        assert nights[4].day == 4
        assert nights[4].temps == [(time(22, 0), 68)]
        assert nights[5].day == 5
        assert nights[5].temps == [(time(23, 0), 70)]

    def test_missing_days(self) -> None:
        """Test error when days is missing."""
        with pytest.raises(HomeAssistantError, match="missing_days"):
            _parse_nights(
                [{"bedtime": "22:00", "off_time": "06:00", "temperature": 68}]
            )

    def test_missing_bedtime(self) -> None:
        """Test error when bedtime is missing."""
        with pytest.raises(HomeAssistantError, match="missing_times"):
            _parse_nights([{"days": [0], "off_time": "06:00", "temperature": 68}])

    def test_missing_off_time(self) -> None:
        """Test error when off_time is missing."""
        with pytest.raises(HomeAssistantError, match="missing_times"):
            _parse_nights([{"days": [0], "bedtime": "22:00", "temperature": 68}])

    def test_missing_temperature(self) -> None:
        """Test error when neither temperature nor temps provided."""
        with pytest.raises(HomeAssistantError, match="missing_temperature"):
            _parse_nights([{"days": [0], "bedtime": "22:00", "off_time": "06:00"}])

    def test_invalid_day(self) -> None:
        """Test error for invalid day number."""
        with pytest.raises(HomeAssistantError, match="invalid_day"):
            _parse_nights(
                [
                    {
                        "days": [7],
                        "bedtime": "22:00",
                        "off_time": "06:00",
                        "temperature": 68,
                    }
                ]
            )

    def test_empty_days_list(self) -> None:
        """Test error for empty days list."""
        with pytest.raises(HomeAssistantError, match="missing_days"):
            _parse_nights(
                [
                    {
                        "days": [],
                        "bedtime": "22:00",
                        "off_time": "06:00",
                        "temperature": 68,
                    }
                ]
            )


class TestServiceRegistration:
    """Tests for service registration/unregistration."""

    def test_register_services(self) -> None:
        """Test all services are registered."""
        hass = MagicMock()
        async_register_services(hass)

        registered = {
            call.args[1] for call in hass.services.async_register.call_args_list
        }
        assert registered == {
            "get_schedule",
            "save_schedule",
            "delete_schedule",
            "load_schedule",
            "set_schedule",
        }

    def test_unregister_services(self) -> None:
        """Test all services are unregistered."""
        hass = MagicMock()
        async_unregister_services(hass)

        removed = {call.args[1] for call in hass.services.async_remove.call_args_list}
        assert removed == {
            "get_schedule",
            "save_schedule",
            "delete_schedule",
            "load_schedule",
            "set_schedule",
        }


class TestServiceHandlers:
    """Tests for the service handler functions."""

    def _register_and_get_handler(self, hass: MagicMock, service_name: str):
        """Register services and return the handler for the named service."""
        async_register_services(hass)
        for call in hass.services.async_register.call_args_list:
            if call.args[1] == service_name:
                return call.args[2]
        msg = f"Service {service_name} not found"
        raise ValueError(msg)

    async def test_handle_save_schedule(self) -> None:
        """Test save_schedule handler calls coordinator."""
        hass = MagicMock()
        handler = self._register_and_get_handler(hass, "save_schedule")

        mock_coordinator = MagicMock()
        mock_coordinator.async_save_schedule = AsyncMock()

        call = make_mock_call({"name": "weekday"})

        with patch(
            "custom_components.ooler.services._async_get_coordinators",
            return_value=[mock_coordinator],
        ):
            await handler(call)

        mock_coordinator.async_save_schedule.assert_called_once_with("weekday")

    async def test_handle_delete_schedule(self) -> None:
        """Test delete_schedule handler calls coordinator."""
        hass = MagicMock()
        handler = self._register_and_get_handler(hass, "delete_schedule")

        mock_coordinator = MagicMock()
        mock_coordinator.async_delete_saved_schedule = AsyncMock()

        call = make_mock_call({"name": "weekday"})

        with patch(
            "custom_components.ooler.services._async_get_coordinators",
            return_value=[mock_coordinator],
        ):
            await handler(call)

        mock_coordinator.async_delete_saved_schedule.assert_called_once_with("weekday")

    async def test_handle_load_schedule(self) -> None:
        """Test load_schedule handler calls coordinator."""
        hass = MagicMock()
        handler = self._register_and_get_handler(hass, "load_schedule")

        mock_coordinator = MagicMock()
        mock_coordinator.async_load_saved_schedule = AsyncMock()

        call = make_mock_call({"name": "weekday"})

        with patch(
            "custom_components.ooler.services._async_get_coordinators",
            return_value=[mock_coordinator],
        ):
            await handler(call)

        mock_coordinator.async_load_saved_schedule.assert_called_once_with("weekday")

    async def test_handle_set_schedule(self) -> None:
        """Test set_schedule handler parses and writes schedule."""
        hass = MagicMock()
        handler = self._register_and_get_handler(hass, "set_schedule")

        mock_coordinator = MagicMock()
        mock_coordinator.async_write_sleep_schedule = AsyncMock()

        call = make_mock_call(
            {
                "nights": [
                    {
                        "days": [0, 1],
                        "bedtime": "22:00",
                        "off_time": "06:00",
                        "temperature": 68,
                    }
                ]
            }
        )

        with patch(
            "custom_components.ooler.services._async_get_coordinators",
            return_value=[mock_coordinator],
        ):
            await handler(call)

        mock_coordinator.async_write_sleep_schedule.assert_called_once()
        nights = mock_coordinator.async_write_sleep_schedule.call_args[0][0]
        assert len(nights) == 2
        assert nights[0].day == 0
        assert nights[1].day == 1

    async def test_handle_set_schedule_value_error(self) -> None:
        """Test set_schedule wraps ValueError as HomeAssistantError."""
        hass = MagicMock()
        handler = self._register_and_get_handler(hass, "set_schedule")

        mock_coordinator = MagicMock()
        mock_coordinator.async_write_sleep_schedule = AsyncMock(
            side_effect=ValueError("Too many events: 71 (max 70)")
        )

        call = make_mock_call(
            {
                "nights": [
                    {
                        "days": [0],
                        "bedtime": "22:00",
                        "off_time": "06:00",
                        "temperature": 68,
                    }
                ]
            }
        )

        with (
            patch(
                "custom_components.ooler.services._async_get_coordinators",
                return_value=[mock_coordinator],
            ),
            pytest.raises(HomeAssistantError, match="schedule_write_failed"),
        ):
            await handler(call)

    async def test_handle_get_schedule(self) -> None:
        """Test get_schedule handler returns formatted schedule."""
        hass = MagicMock()
        handler = self._register_and_get_handler(hass, "get_schedule")

        mock_coordinator = MagicMock()
        mock_coordinator.client.sleep_schedule = OolerSleepSchedule(
            nights=[
                SleepScheduleNight(
                    day=0,
                    temps=[(time(22, 0), 68)],
                    off_time=time(6, 0),
                    warm_wake=None,
                ),
            ],
            seq=1,
        )

        call = make_mock_call({})

        with patch(
            "custom_components.ooler.services._async_get_coordinators",
            return_value=[mock_coordinator],
        ):
            result = await handler(call)

        assert result == {
            "nights": [
                {
                    "days": [0],
                    "bedtime": "22:00",
                    "off_time": "06:00",
                    "temperature": 68,
                }
            ]
        }


class TestFormatScheduleResponse:
    """Tests for _format_schedule_response helper."""

    def test_no_schedule(self) -> None:
        """Test returns empty nights when no schedule."""
        coordinator = MagicMock()
        coordinator.client.sleep_schedule = None
        assert _format_schedule_response(coordinator) == {"nights": []}

    def test_empty_nights(self) -> None:
        """Test returns empty nights when schedule has no nights."""
        coordinator = MagicMock()
        coordinator.client.sleep_schedule = OolerSleepSchedule(nights=[], seq=0)
        assert _format_schedule_response(coordinator) == {"nights": []}

    def test_single_temp(self) -> None:
        """Test single-temperature night uses 'temperature' key."""
        coordinator = MagicMock()
        coordinator.client.sleep_schedule = OolerSleepSchedule(
            nights=[
                SleepScheduleNight(
                    day=0,
                    temps=[(time(22, 0), 68)],
                    off_time=time(6, 0),
                    warm_wake=None,
                ),
            ],
            seq=1,
        )
        result = _format_schedule_response(coordinator)
        assert result == {
            "nights": [
                {
                    "days": [0],
                    "bedtime": "22:00",
                    "off_time": "06:00",
                    "temperature": 68,
                }
            ]
        }

    def test_multi_temp(self) -> None:
        """Test multi-temperature night uses 'temps' key."""
        coordinator = MagicMock()
        coordinator.client.sleep_schedule = OolerSleepSchedule(
            nights=[
                SleepScheduleNight(
                    day=0,
                    temps=[(time(22, 0), 68), (time(2, 0), 62)],
                    off_time=time(6, 0),
                    warm_wake=None,
                ),
            ],
            seq=1,
        )
        result = _format_schedule_response(coordinator)
        assert result == {
            "nights": [
                {
                    "days": [0],
                    "bedtime": "22:00",
                    "off_time": "06:00",
                    "temps": [
                        {"time": "22:00", "temperature": 68},
                        {"time": "02:00", "temperature": 62},
                    ],
                }
            ]
        }

    def test_with_warm_wake(self) -> None:
        """Test warm wake is included in output."""
        coordinator = MagicMock()
        coordinator.client.sleep_schedule = OolerSleepSchedule(
            nights=[
                SleepScheduleNight(
                    day=0,
                    temps=[(time(22, 0), 68)],
                    off_time=time(6, 0),
                    warm_wake=WarmWake(target_temp_f=116, duration_min=30),
                ),
            ],
            seq=1,
        )
        result = _format_schedule_response(coordinator)
        night = result["nights"][0]
        assert night["warm_wake"] == {"temperature": 116, "duration": 30}

    def test_groups_identical_nights(self) -> None:
        """Test identical nights are grouped into one entry with multiple days."""
        coordinator = MagicMock()
        coordinator.client.sleep_schedule = OolerSleepSchedule(
            nights=[
                SleepScheduleNight(
                    day=d,
                    temps=[(time(22, 0), 68)],
                    off_time=time(6, 0),
                    warm_wake=None,
                )
                for d in range(5)
            ],
            seq=1,
        )
        result = _format_schedule_response(coordinator)
        assert len(result["nights"]) == 1
        assert result["nights"][0]["days"] == [0, 1, 2, 3, 4]

    def test_different_nights_not_grouped(self) -> None:
        """Test different nights are kept separate."""
        coordinator = MagicMock()
        coordinator.client.sleep_schedule = OolerSleepSchedule(
            nights=[
                SleepScheduleNight(
                    day=0,
                    temps=[(time(22, 0), 68)],
                    off_time=time(6, 0),
                    warm_wake=None,
                ),
                SleepScheduleNight(
                    day=5,
                    temps=[(time(23, 0), 70)],
                    off_time=time(8, 0),
                    warm_wake=None,
                ),
            ],
            seq=1,
        )
        result = _format_schedule_response(coordinator)
        assert len(result["nights"]) == 2
        assert result["nights"][0]["days"] == [0]
        assert result["nights"][1]["days"] == [5]


NIGHT = {"days": [1], "bedtime": "22:00", "off_time": "06:00", "temperature": 65}


class TestScheduleTemperatures:
    """Only temperatures the device can hold reach a schedule."""

    @pytest.mark.parametrize("temp", [45, 54, 65, 116, 120, "65"])
    def test_valid(self, temp: object) -> None:
        nights = _parse_nights([{**NIGHT, "temperature": temp}])
        assert nights[0].temps == [(time(22, 0), int(temp))]  # type: ignore[call-overload]

    # 0 is the device's "off", 254 its warm-wake marker and 255 "unused".
    @pytest.mark.parametrize(
        "temp", [0, 18, 44, 46, 53, 117, 119, 121, 254, 255, 300, -5, "warm", [65]]
    )
    def test_invalid(self, temp: object) -> None:
        with pytest.raises(HomeAssistantError, match="invalid_temperature"):
            _parse_nights([{**NIGHT, "temperature": temp}])

    def test_invalid_in_temps_list(self) -> None:
        night = {
            "days": [1],
            "bedtime": "22:00",
            "off_time": "06:00",
            "temps": [
                {"time": "22:00", "temperature": 65},
                {"time": "02:00", "temperature": 0},
            ],
        }
        with pytest.raises(HomeAssistantError, match="invalid_temperature"):
            _parse_nights([night])

    def test_invalid_warm_wake_temperature(self) -> None:
        night = {**NIGHT, "warm_wake": {"temperature": 254, "duration": 30}}
        with pytest.raises(HomeAssistantError, match="invalid_temperature"):
            _parse_nights([night])


class TestMalformedNights:
    """Malformed night definitions raise a translated error, not a raw one."""

    @pytest.mark.parametrize(
        "warm_wake",
        [
            {"temperature": 116},
            {"duration": 30},
            {"temperature": 116, "duration": 0},
            {"temperature": 116, "duration": "long"},
            "116 for 30",
        ],
    )
    def test_invalid_warm_wake(self, warm_wake: object) -> None:
        with pytest.raises(HomeAssistantError, match="invalid_warm_wake"):
            _parse_nights([{**NIGHT, "warm_wake": warm_wake}])

    @pytest.mark.parametrize(
        "temps",
        [
            [{"time": "22:00"}],
            [{"temperature": 65}],
            ["22:00 65"],
            {"time": "22:00", "temperature": 65},
            [],
        ],
    )
    def test_invalid_temps(self, temps: object) -> None:
        night = {"days": [1], "bedtime": "22:00", "off_time": "06:00", "temps": temps}
        with pytest.raises(HomeAssistantError, match="invalid_temps_entry"):
            _parse_nights([night])

    @pytest.mark.parametrize("day", ["tuesday", None, 7, -1])
    def test_invalid_day(self, day: object) -> None:
        with pytest.raises(HomeAssistantError, match="invalid_day"):
            _parse_nights([{**NIGHT, "days": [day]}])

    def test_day_given_as_text_number(self) -> None:
        assert _parse_nights([{**NIGHT, "days": ["1"]}])[0].day == 1

    def test_unquoted_yaml_time(self) -> None:
        """Unquoted 22:00 in YAML arrives as the integer 1320."""
        with pytest.raises(HomeAssistantError, match="invalid_time_format"):
            _parse_time(1320)


OTHER_ADDRESS = "AA:BB:CC:DD:EE:02"


def _make_coordinator(name: str) -> MagicMock:
    coordinator = MagicMock()
    coordinator.device_name = name
    coordinator.async_save_schedule = AsyncMock()
    coordinator.async_delete_saved_schedule = AsyncMock()
    coordinator.async_load_saved_schedule = AsyncMock()
    coordinator.async_write_sleep_schedule = AsyncMock()
    coordinator.client.sleep_schedule = None
    return coordinator


def _add_ooler(
    hass: HomeAssistant,
    address: str,
    name: str,
    *,
    area_id: str | None = None,
    state: ConfigEntryState = ConfigEntryState.LOADED,
) -> tuple[MagicMock, str, str]:
    """Add an Ooler entry; return its coordinator, device id and entity id."""
    # Home Assistant adds and drops ConfigEntry arguments between versions, and
    # these tests run on two of them.
    arguments = {
        "version": 1,
        "minor_version": 1,
        "domain": DOMAIN,
        "title": name,
        "data": {CONF_MODEL: name},
        "source": "bluetooth",
        "unique_id": address,
        "discovery_keys": {},
        "options": {},
        "subentries_data": (),
    }
    accepted = inspect.signature(ConfigEntry.__init__).parameters
    entry = ConfigEntry(**{k: v for k, v in arguments.items() if k in accepted})
    hass.config_entries._entries[entry.entry_id] = entry
    coordinator = _make_coordinator(name)
    entry.runtime_data = coordinator
    entry._async_set_state(hass, state, None)
    device = dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id,
        connections={(dr.CONNECTION_BLUETOOTH, address)},
    )
    if area_id is not None:
        dr.async_get(hass).async_update_device(device.id, area_id=area_id)
    entity = er.async_get(hass).async_get_or_create(
        "climate",
        DOMAIN,
        f"ooler_{address}_thermostat",
        config_entry=entry,
        device_id=device.id,
    )
    return coordinator, device.id, entity.entity_id


class TestTargets:
    """Service calls reach every Ooler they target."""

    async def test_two_devices(self, hass: HomeAssistant) -> None:
        left, left_device, _ = _add_ooler(hass, OOLER_ADDRESS, "Left")
        right, right_device, _ = _add_ooler(hass, OTHER_ADDRESS, "Right")
        async_register_services(hass)

        await hass.services.async_call(
            DOMAIN,
            "load_schedule",
            {"name": "weekday"},
            target={"device_id": [left_device, right_device]},
            blocking=True,
        )

        left.async_load_saved_schedule.assert_called_once_with("weekday")
        right.async_load_saved_schedule.assert_called_once_with("weekday")

    async def test_area(self, hass: HomeAssistant) -> None:
        area = ar.async_get(hass).async_create("Bedroom")
        left, _, _ = _add_ooler(hass, OOLER_ADDRESS, "Left", area_id=area.id)
        right, _, _ = _add_ooler(hass, OTHER_ADDRESS, "Right", area_id=area.id)
        async_register_services(hass)

        await hass.services.async_call(
            DOMAIN,
            "set_schedule",
            {"nights": [NIGHT]},
            target={"area_id": area.id},
            blocking=True,
        )

        left.async_write_sleep_schedule.assert_called_once()
        right.async_write_sleep_schedule.assert_called_once()

    async def test_entity(self, hass: HomeAssistant) -> None:
        left, _, _ = _add_ooler(hass, OOLER_ADDRESS, "Left")
        right, _, right_entity = _add_ooler(hass, OTHER_ADDRESS, "Right")
        async_register_services(hass)

        await hass.services.async_call(
            DOMAIN,
            "save_schedule",
            {"name": "weekday"},
            target={"entity_id": right_entity},
            blocking=True,
        )

        left.async_save_schedule.assert_not_called()
        right.async_save_schedule.assert_called_once_with("weekday")

    async def test_no_target(self, hass: HomeAssistant) -> None:
        _add_ooler(hass, OOLER_ADDRESS, "Left")
        async_register_services(hass)

        with pytest.raises(HomeAssistantError, match="device_not_found"):
            await hass.services.async_call(
                DOMAIN, "delete_schedule", {"name": "weekday"}, blocking=True
            )

    async def test_entry_not_loaded(self, hass: HomeAssistant) -> None:
        _, device_id, _ = _add_ooler(
            hass, OOLER_ADDRESS, "Left", state=ConfigEntryState.NOT_LOADED
        )
        async_register_services(hass)

        with pytest.raises(HomeAssistantError, match="device_not_found"):
            await hass.services.async_call(
                DOMAIN,
                "delete_schedule",
                {"name": "weekday"},
                target={"device_id": device_id},
                blocking=True,
            )

    @pytest.mark.parametrize(
        "error",
        [
            HomeAssistantError("no saved schedule"),
            BleakError("write failed"),
            TimeoutError(),
        ],
    )
    async def test_one_of_two_fails(
        self, hass: HomeAssistant, error: Exception
    ) -> None:
        """The other Ooler is still written, and the failure is named."""
        left, left_device, _ = _add_ooler(hass, OOLER_ADDRESS, "Left")
        right, right_device, _ = _add_ooler(hass, OTHER_ADDRESS, "Right")
        left.async_load_saved_schedule.side_effect = error
        async_register_services(hass)

        with pytest.raises(HomeAssistantError) as exc_info:
            await hass.services.async_call(
                DOMAIN,
                "load_schedule",
                {"name": "weekday"},
                target={"device_id": [left_device, right_device]},
                blocking=True,
            )

        assert exc_info.value.translation_key == "some_targets_failed"
        placeholders = exc_info.value.translation_placeholders
        assert placeholders is not None
        assert placeholders["errors"].startswith("Left: ")
        assert "Right" not in placeholders["errors"]
        right.async_load_saved_schedule.assert_called_once_with("weekday")

    async def test_single_target_error_is_unchanged(self, hass: HomeAssistant) -> None:
        left, left_device, _ = _add_ooler(hass, OOLER_ADDRESS, "Left")
        error = HomeAssistantError("no saved schedule")
        left.async_load_saved_schedule.side_effect = error
        async_register_services(hass)

        with pytest.raises(HomeAssistantError) as exc_info:
            await hass.services.async_call(
                DOMAIN,
                "load_schedule",
                {"name": "weekday"},
                target={"device_id": left_device},
                blocking=True,
            )

        assert exc_info.value is error

    async def test_get_schedule_needs_one_target(self, hass: HomeAssistant) -> None:
        _, left_device, _ = _add_ooler(hass, OOLER_ADDRESS, "Left")
        _, right_device, _ = _add_ooler(hass, OTHER_ADDRESS, "Right")
        async_register_services(hass)

        with pytest.raises(ServiceValidationError, match="single_target_required"):
            await hass.services.async_call(
                DOMAIN,
                "get_schedule",
                {},
                target={"device_id": [left_device, right_device]},
                blocking=True,
                return_response=True,
            )

        response = await hass.services.async_call(
            DOMAIN,
            "get_schedule",
            {},
            target={"device_id": left_device},
            blocking=True,
            return_response=True,
        )
        assert response == {"nights": []}

    async def test_name_is_required(self, hass: HomeAssistant) -> None:
        left, left_device, _ = _add_ooler(hass, OOLER_ADDRESS, "Left")
        async_register_services(hass)

        with pytest.raises(vol.Invalid):
            await hass.services.async_call(
                DOMAIN,
                "save_schedule",
                {},
                target={"device_id": left_device},
                blocking=True,
            )

        left.async_save_schedule.assert_not_called()
