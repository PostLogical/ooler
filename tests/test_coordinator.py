"""Tests for the Ooler coordinator."""

from __future__ import annotations

import asyncio
import logging
from datetime import time
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from bleak.exc import BleakError
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import issue_registry as ir
from homeassistant.util.unit_system import METRIC_SYSTEM
from ooler_ble_client import (
    ConnectionEvent,
    ConnectionEventType,
    DeviceOffError,
    OolerSleepSchedule,
    SleepScheduleNight,
)

from custom_components.ooler.const import DOMAIN
from custom_components.ooler.coordinator import (
    CLOCK_SYNC_INTERVAL,
    OolerCoordinator,
    _deserialize_schedule,
    _serialize_schedule,
)

from .conftest import (
    OOLER_ADDRESS,
    OOLER_NAME,
    make_empty_schedule,
    make_mock_client,
    make_mock_schedule,
)


def make_mock_entry() -> MagicMock:
    """Create a minimal mock config entry for coordinator."""
    entry = MagicMock()
    entry.unique_id = OOLER_ADDRESS
    entry.data = {"model": OOLER_NAME}
    return entry


def make_mock_hass() -> MagicMock:
    """Create a mock HomeAssistant for coordinator tests."""
    hass = MagicMock()
    hass.config = MagicMock()
    hass.config.units = METRIC_SYSTEM
    hass.config.time_zone = "UTC"
    hass.async_create_task = MagicMock(side_effect=lambda coro, **_kw: coro.close())
    hass.bus = MagicMock()
    return hass


def make_coordinator(
    *,
    connected: bool = True,
    hass: MagicMock | None = None,
    has_ble_device: bool = True,
) -> tuple[OolerCoordinator, MagicMock]:
    """
    Create a coordinator with a mocked client.

    By default a Bluetooth adapter has already seen the device, as it has on
    any install where the Ooler is in range.
    """
    if hass is None:
        hass = make_mock_hass()
    client = make_mock_client(connected=connected)
    entry = make_mock_entry()
    with patch(
        "custom_components.ooler.coordinator.OolerBLEDevice",
        return_value=client,
    ):
        coordinator = OolerCoordinator(hass, entry)
    coordinator._has_ble_device = has_ble_device
    coordinator._store = MagicMock()
    coordinator._store.async_load = AsyncMock(return_value=None)
    coordinator._store.async_save = AsyncMock()
    return coordinator, client


async def test_coordinator_init() -> None:
    """Test coordinator initializes with correct state."""
    coordinator, _ = make_coordinator()
    assert coordinator.address == OOLER_ADDRESS
    assert coordinator.model == OOLER_NAME
    assert coordinator.connection_enabled is True
    assert coordinator._unit_synced is False


async def test_coordinator_connect() -> None:
    """Test coordinator connects and syncs temperature unit."""
    coordinator, client = make_coordinator(connected=False)
    client.state.temperature_unit = "F"
    coordinator._ha_unit = "C"

    await coordinator._async_connect()

    client.connect.assert_called_once()
    client.set_temperature_unit.assert_called_once_with("C")
    assert coordinator._unit_synced is True


async def test_coordinator_connect_unit_already_synced() -> None:
    """Test coordinator skips unit sync when already matching."""
    coordinator, client = make_coordinator()
    client.state.temperature_unit = "C"
    coordinator._ha_unit = "C"

    await coordinator._async_connect()

    client.connect.assert_called_once()
    client.set_temperature_unit.assert_not_called()
    assert coordinator._unit_synced is True


async def test_coordinator_connect_failure() -> None:
    """Test coordinator handles connection failure gracefully."""
    coordinator, client = make_coordinator(connected=False)
    client.connect = AsyncMock(side_effect=TimeoutError)

    await coordinator._async_connect()

    assert coordinator._unit_synced is False


async def test_coordinator_connect_failure_logs_once_then_recovery(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Test repeated connect failures log once, then once more on recovery."""
    coordinator, client = make_coordinator(connected=False)
    client.connect = AsyncMock(side_effect=BleakError("proxy offline"))

    with caplog.at_level(logging.DEBUG):
        await coordinator._async_connect()
        await coordinator._async_connect()
        await coordinator._async_connect()

    unavailable = [r for r in caplog.records if "is unavailable" in r.message]
    assert len(unavailable) == 1
    assert unavailable[0].levelno == logging.INFO
    assert "proxy offline" in unavailable[0].message
    # Nothing above debug carries a traceback while the device stays down.
    assert all(r.exc_info is None for r in caplog.records if r.levelno > logging.DEBUG)
    assert sum(r.exc_info is not None for r in caplog.records) == 2

    caplog.clear()
    client.connect = AsyncMock()
    with caplog.at_level(logging.INFO):
        await coordinator._async_connect()
        await coordinator._async_connect()

    assert caplog.text.count("is available again") == 1
    assert coordinator._unavailable_logged is False


async def test_coordinator_connect_failure_names_bare_timeout(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Test a message-less TimeoutError is still named in the unavailable log."""
    coordinator, client = make_coordinator(connected=False)
    client.connect = AsyncMock(side_effect=TimeoutError)

    with caplog.at_level(logging.INFO):
        await coordinator._async_connect()

    assert "is unavailable: TimeoutError" in caplog.text


async def test_coordinator_connect_unit_sync_deferred_when_off() -> None:
    """Test the unit sync defers (no crash, stays unsynced) if the device is off."""
    coordinator, client = make_coordinator(connected=False)
    client.state.temperature_unit = "F"
    coordinator._ha_unit = "C"
    client.set_temperature_unit = AsyncMock(side_effect=DeviceOffError("off"))

    await coordinator._async_connect()

    client.set_temperature_unit.assert_called_once_with("C")
    # Refusal is swallowed: connect completes and the flag stays False so a
    # later connect while on retries the sync.
    assert coordinator._unit_synced is False


async def test_coordinator_ensure_connected_raises() -> None:
    """Test async_ensure_connected raises HomeAssistantError on failure."""
    coordinator, client = make_coordinator(connected=False)
    client.connect = AsyncMock(side_effect=TimeoutError)

    with pytest.raises(HomeAssistantError):
        await coordinator.async_ensure_connected()


async def test_coordinator_ensure_connected_failure_logs_only_debug(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Test the raised error is the only report above debug."""
    coordinator, client = make_coordinator(connected=False)
    client.connect = AsyncMock(side_effect=TimeoutError)

    with caplog.at_level(logging.DEBUG), pytest.raises(HomeAssistantError):
        await coordinator.async_ensure_connected()

    assert all(r.levelno == logging.DEBUG for r in caplog.records)


async def test_coordinator_ensure_connected_already_connected() -> None:
    """Test async_ensure_connected is a no-op when already connected."""
    coordinator, client = make_coordinator(connected=True)

    await coordinator.async_ensure_connected()
    client.connect.assert_not_called()


async def test_coordinator_ensure_connected_awaits_inflight_task() -> None:
    """Test async_ensure_connected awaits in-flight connect task."""
    coordinator, client = make_coordinator(connected=False)

    # Simulate an in-flight connect task that will succeed
    async def fake_connect() -> None:
        client.is_connected = True

    task = asyncio.ensure_future(fake_connect())
    coordinator._connect_task = task

    await coordinator.async_ensure_connected()

    # Should not have called connect() directly — the in-flight task handled it
    client.connect.assert_not_called()


async def test_coordinator_ensure_connected_inflight_task_fails() -> None:
    """Test async_ensure_connected retries if in-flight task didn't connect."""
    coordinator, client = make_coordinator(connected=False)

    # Simulate an in-flight connect task that completes but doesn't connect
    async def fake_connect_fail() -> None:
        pass  # doesn't set is_connected

    task = asyncio.ensure_future(fake_connect_fail())
    coordinator._connect_task = task

    await coordinator.async_ensure_connected()

    # Should have called connect() since in-flight task didn't connect
    client.connect.assert_called_once()
    # Post-connect reads schedule and syncs clock
    client.read_sleep_schedule.assert_called_once()
    client.sync_clock.assert_called_once()


async def test_coordinator_ensure_connected_runs_post_connect() -> None:
    """Test async_ensure_connected reads schedule after establishing new connection."""
    coordinator, client = make_coordinator(connected=False)
    schedule = make_mock_schedule()
    client.read_sleep_schedule = AsyncMock(return_value=schedule)
    listener = MagicMock()
    coordinator.async_add_listener(listener)

    await coordinator.async_ensure_connected()

    # Should read schedule and sync clock on new connection
    client.read_sleep_schedule.assert_called_once()
    assert coordinator._cached_sleep_schedule is schedule
    client.sync_clock.assert_called_once()
    listener.assert_called_once()


async def test_coordinator_connection_disabled_skips_reconnect() -> None:
    """Test reconnect is suppressed when connection_enabled is False."""
    coordinator, _client = make_coordinator(connected=False)
    coordinator.connection_enabled = False

    coordinator._async_reconnect_check()

    coordinator.hass.async_create_task.assert_not_called()


async def test_coordinator_poll() -> None:
    """Test periodic polling calls async_poll."""
    coordinator, client = make_coordinator(connected=True)

    await coordinator._async_poll()
    client.async_poll.assert_called_once()


async def test_coordinator_poll_failure() -> None:
    """Test poll failure is handled gracefully."""
    coordinator, client = make_coordinator(connected=True)
    client.async_poll = AsyncMock(side_effect=TimeoutError)

    await coordinator._async_poll()


async def test_coordinator_listeners() -> None:
    """Test listener registration and notification."""
    coordinator, _ = make_coordinator()

    callback_called = False

    def listener() -> None:
        nonlocal callback_called
        callback_called = True

    remove = coordinator.async_add_listener(listener)
    coordinator._async_notify_listeners()
    assert callback_called

    callback_called = False
    remove()
    coordinator._async_notify_listeners()
    assert not callback_called


async def test_coordinator_stop() -> None:
    """Test coordinator stop disables reconnect and disconnects the client."""
    coordinator, client = make_coordinator()

    await coordinator.async_stop()
    assert coordinator.connection_enabled is False
    client.stop.assert_called_once()


async def test_coordinator_async_start(hass: HomeAssistant) -> None:
    """Test async_start registers callbacks and returns cleanup list."""
    entry = make_mock_entry()

    with patch(
        "custom_components.ooler.coordinator.OolerBLEDevice",
        return_value=make_mock_client(),
    ):
        coordinator = OolerCoordinator(hass, entry)

    with (
        patch(
            "custom_components.ooler.coordinator.async_ble_device_from_address",
            return_value=MagicMock(),
        ),
        patch(
            "custom_components.ooler.coordinator.async_register_callback",
            return_value=lambda: None,
        ),
        patch(
            "custom_components.ooler.coordinator.async_track_time_interval",
            return_value=lambda: None,
        ),
    ):
        cleanups = await coordinator.async_start()

    # BLE callback, state callback, connection event callback, reconnect timer, poll timer, clock sync timer, HA stop
    assert len(cleanups) == 7


async def test_coordinator_async_start_no_ble_device(
    hass: HomeAssistant,
) -> None:
    """Test async_start handles missing BLEDevice gracefully."""
    client = make_mock_client()
    entry = make_mock_entry()

    with patch(
        "custom_components.ooler.coordinator.OolerBLEDevice",
        return_value=client,
    ):
        coordinator = OolerCoordinator(hass, entry)

    with (
        patch(
            "custom_components.ooler.coordinator.async_ble_device_from_address",
            return_value=None,
        ),
        patch(
            "custom_components.ooler.coordinator.async_register_callback",
            return_value=lambda: None,
        ),
        patch(
            "custom_components.ooler.coordinator.async_track_time_interval",
            return_value=lambda: None,
        ),
    ):
        cleanups = await coordinator.async_start()

    client.set_ble_device.assert_not_called()
    assert len(cleanups) == 7


async def test_coordinator_update_ble_connected() -> None:
    """Test BLE callback updates device but doesn't reconnect when connected."""
    coordinator, client = make_coordinator(connected=True)

    service_info = MagicMock()
    service_info.device = MagicMock()

    coordinator._async_update_ble(service_info, MagicMock())

    client.set_ble_device.assert_called_once_with(service_info.device)
    coordinator.hass.async_create_task.assert_not_called()


async def test_coordinator_update_ble_disconnected() -> None:
    """Test BLE callback triggers reconnect when disconnected."""
    coordinator, client = make_coordinator(connected=False)

    service_info = MagicMock()
    service_info.device = MagicMock()

    coordinator._async_update_ble(service_info, MagicMock())

    client.set_ble_device.assert_called_once()
    coordinator.hass.async_create_task.assert_called_once()


async def test_coordinator_state_change_reconnect() -> None:
    """Test state change triggers reconnect when disconnected."""
    coordinator, _ = make_coordinator(connected=False)

    listener_called = False

    def listener() -> None:
        nonlocal listener_called
        listener_called = True

    coordinator.async_add_listener(listener)
    coordinator._async_on_state_change()

    assert listener_called
    coordinator.hass.async_create_task.assert_called_once()


async def test_coordinator_state_change_connected() -> None:
    """Test state change notifies listeners without reconnect when connected."""
    coordinator, _ = make_coordinator(connected=True)

    listener_called = False

    def listener() -> None:
        nonlocal listener_called
        listener_called = True

    coordinator.async_add_listener(listener)
    coordinator._async_on_state_change()

    assert listener_called
    coordinator.hass.async_create_task.assert_not_called()


async def test_coordinator_schedule_connect_dedup() -> None:
    """Test _schedule_connect deduplicates concurrent attempts."""
    coordinator, _ = make_coordinator()

    running_task = MagicMock()
    running_task.done.return_value = False
    coordinator.hass.async_create_task.side_effect = lambda coro, **_kw: (
        coro.close(),
        running_task,
    )[1]

    coordinator._schedule_connect()
    assert coordinator.hass.async_create_task.call_count == 1

    coordinator._schedule_connect()
    assert coordinator.hass.async_create_task.call_count == 1


async def test_coordinator_reconnect_check_connected() -> None:
    """Test reconnect check is no-op when connected."""
    coordinator, _ = make_coordinator(connected=True)

    coordinator._async_reconnect_check()
    coordinator.hass.async_create_task.assert_not_called()


async def test_coordinator_reconnect_check_with_fresh_device() -> None:
    """Test reconnect check refreshes BLEDevice before reconnecting."""
    coordinator, client = make_coordinator(connected=False)

    fresh_device = MagicMock()
    with patch(
        "custom_components.ooler.coordinator.async_ble_device_from_address",
        return_value=fresh_device,
    ):
        coordinator._async_reconnect_check()

    client.set_ble_device.assert_called_with(fresh_device)
    coordinator.hass.async_create_task.assert_called_once()


async def test_coordinator_reconnect_check_no_fresh_device() -> None:
    """Test reconnect check proceeds without fresh device."""
    coordinator, _ = make_coordinator(connected=False)

    with patch(
        "custom_components.ooler.coordinator.async_ble_device_from_address",
        return_value=None,
    ):
        coordinator._async_reconnect_check()

    coordinator.hass.async_create_task.assert_called_once()


async def test_coordinator_poll_check_connected() -> None:
    """Test poll check creates task when connected."""
    coordinator, _ = make_coordinator(connected=True)

    coordinator._async_poll_check()
    coordinator.hass.async_create_task.assert_called_once()


async def test_coordinator_poll_check_disconnected() -> None:
    """Test poll check is no-op when disconnected."""
    coordinator, _ = make_coordinator(connected=False)

    coordinator._async_poll_check()
    coordinator.hass.async_create_task.assert_not_called()


async def test_coordinator_poll_check_disabled() -> None:
    """Test poll check is no-op when connection disabled."""
    coordinator, _ = make_coordinator(connected=True)
    coordinator.connection_enabled = False

    coordinator._async_poll_check()
    coordinator.hass.async_create_task.assert_not_called()


async def test_coordinator_async_stop_event() -> None:
    """Test _async_stop event handler disconnects and stays disconnected."""
    coordinator, client = make_coordinator()

    await coordinator._async_stop(MagicMock())
    client.stop.assert_called_once()
    assert coordinator.connection_enabled is False


async def test_coordinator_stop_event_schedules_no_reconnect() -> None:
    """Test the shutdown disconnect does not schedule a reconnect."""
    hass = make_mock_hass()
    coordinator = OolerCoordinator(hass, make_mock_entry())
    coordinator._has_ble_device = True
    library = coordinator.client
    library.register_callback(coordinator._async_on_state_change)
    bleak_client = MagicMock()
    bleak_client.is_connected = True
    bleak_client.stop_notify = AsyncMock()

    async def disconnect() -> None:
        # What a Bluetooth backend does when the client itself disconnects.
        bleak_client.is_connected = False
        library._disconnected_callback(bleak_client)

    bleak_client.disconnect = disconnect
    library._client = bleak_client

    await coordinator._async_stop(MagicMock())

    assert not coordinator.is_connected
    hass.async_create_task.assert_not_called()


async def test_coordinator_stagger_connect() -> None:
    """Test staggered connect applies delay."""
    coordinator, _client = make_coordinator()

    with patch("custom_components.ooler.coordinator.asyncio.sleep") as mock_sleep:
        await coordinator._async_connect(stagger=True)
        mock_sleep.assert_called_once_with(coordinator._reconnect_delay)


async def test_coordinator_is_connected() -> None:
    """Test is_connected property delegates to client."""
    coordinator, _ = make_coordinator(connected=True)
    assert coordinator.is_connected is True

    coordinator, _ = make_coordinator(connected=False)
    assert coordinator.is_connected is False


async def test_coordinator_state_change_disabled() -> None:
    """Test state change does not reconnect when connection_enabled is False."""
    coordinator, _ = make_coordinator(connected=False)
    coordinator.connection_enabled = False

    listener_called = False

    def listener() -> None:
        nonlocal listener_called
        listener_called = True

    coordinator.async_add_listener(listener)
    coordinator._async_on_state_change()

    assert listener_called  # listeners still notified
    coordinator.hass.async_create_task.assert_not_called()  # no reconnect


async def test_coordinator_update_ble_disconnected_disabled() -> None:
    """Test BLE callback does not reconnect when connection_enabled is False."""
    coordinator, client = make_coordinator(connected=False)
    coordinator.connection_enabled = False

    service_info = MagicMock()
    service_info.device = MagicMock()

    coordinator._async_update_ble(service_info, MagicMock())

    client.set_ble_device.assert_called_once()  # device still updated
    coordinator.hass.async_create_task.assert_not_called()  # no reconnect


async def test_coordinator_post_connect_reads_schedule() -> None:
    """Test post-connect reads sleep schedule, caches it, and notifies listeners."""
    coordinator, client = make_coordinator(connected=False)
    schedule = make_mock_schedule()
    client.read_sleep_schedule = AsyncMock(return_value=schedule)
    listener = MagicMock()
    coordinator.async_add_listener(listener)

    await coordinator._async_post_connect()

    client.read_sleep_schedule.assert_called_once()
    assert coordinator._cached_sleep_schedule is schedule
    client.sync_clock.assert_called_once()
    listener.assert_called_once()


async def test_coordinator_post_connect_empty_schedule_not_cached() -> None:
    """Test post-connect does not cache an empty schedule."""
    coordinator, client = make_coordinator()
    client.read_sleep_schedule = AsyncMock(return_value=make_empty_schedule())

    await coordinator._async_post_connect()

    assert coordinator._cached_sleep_schedule is None


async def test_coordinator_post_connect_clears_stale_saved_name() -> None:
    """Test post-connect clears active_saved_name when device schedule changed."""
    coordinator, client = make_coordinator()
    saved_schedule = make_mock_schedule()
    coordinator._saved_schedules = {"weekday": saved_schedule}
    coordinator._active_saved_name = "weekday"

    # Device now has a different schedule (different night)
    different_schedule = OolerSleepSchedule(
        nights=[
            SleepScheduleNight(
                day=5,
                temps=[(time(23, 0), 70)],
                off_time=time(8, 0),
                warm_wake=None,
            )
        ],
        seq=10,
    )
    client.read_sleep_schedule = AsyncMock(return_value=different_schedule)

    await coordinator._async_post_connect()

    assert coordinator._active_saved_name is None


async def test_coordinator_post_connect_keeps_matching_saved_name() -> None:
    """Test post-connect keeps active_saved_name when device schedule matches."""
    coordinator, client = make_coordinator()
    saved_schedule = make_mock_schedule()
    coordinator._saved_schedules = {"weekday": saved_schedule}
    coordinator._active_saved_name = "weekday"

    # Device has same nights but different seq (seq changes on each write)
    matching_schedule = OolerSleepSchedule(
        nights=saved_schedule.nights,
        seq=99,
    )
    client.read_sleep_schedule = AsyncMock(return_value=matching_schedule)

    await coordinator._async_post_connect()

    assert coordinator._active_saved_name == "weekday"


async def test_coordinator_post_connect_clears_deleted_saved_name() -> None:
    """Test post-connect clears active_saved_name if the saved schedule was deleted."""
    coordinator, client = make_coordinator()
    coordinator._saved_schedules = {}  # schedule was deleted
    coordinator._active_saved_name = "weekday"

    client.read_sleep_schedule = AsyncMock(return_value=make_mock_schedule())

    await coordinator._async_post_connect()

    assert coordinator._active_saved_name is None


async def test_coordinator_post_connect_schedule_read_failure() -> None:
    """Test post-connect handles schedule read failure gracefully."""
    coordinator, client = make_coordinator()
    client.read_sleep_schedule = AsyncMock(side_effect=BleakError("read failed"))
    listener = MagicMock()
    coordinator.async_add_listener(listener)

    await coordinator._async_post_connect()

    assert coordinator._cached_sleep_schedule is None
    # Clock sync still attempted after schedule read failure
    client.sync_clock.assert_called_once()
    # Listeners still notified so entities refresh (e.g. connection state)
    listener.assert_called_once()


async def test_coordinator_sync_clock() -> None:
    """Test clock sync sends HA timezone to device."""
    coordinator, client = make_coordinator()
    coordinator.hass.config.time_zone = "America/New_York"

    await coordinator._async_sync_clock()

    client.sync_clock.assert_called_once()
    call_arg = client.sync_clock.call_args[0][0]
    assert call_arg.tzinfo is not None


async def test_coordinator_sync_clock_failure() -> None:
    """Test clock sync handles failure gracefully."""
    coordinator, client = make_coordinator()
    coordinator.hass.config.time_zone = "America/New_York"
    client.sync_clock = AsyncMock(side_effect=TimeoutError)

    await coordinator._async_sync_clock()  # should not raise


async def test_coordinator_clock_sync_check_connected() -> None:
    """Test clock sync check creates task when connected."""
    coordinator, _ = make_coordinator(connected=True)

    coordinator._async_clock_sync_check()
    coordinator.hass.async_create_task.assert_called_once()


async def test_coordinator_clock_sync_check_disconnected() -> None:
    """Test clock sync check is no-op when disconnected."""
    coordinator, _ = make_coordinator(connected=False)

    coordinator._async_clock_sync_check()
    coordinator.hass.async_create_task.assert_not_called()


async def test_coordinator_clock_sync_check_disabled() -> None:
    """Test clock sync check is no-op when connection disabled."""
    coordinator, _ = make_coordinator(connected=True)
    coordinator.connection_enabled = False

    coordinator._async_clock_sync_check()
    coordinator.hass.async_create_task.assert_not_called()


async def test_coordinator_cached_sleep_schedule_property() -> None:
    """Test cached_sleep_schedule property returns cached value."""
    coordinator, _ = make_coordinator()
    assert coordinator.cached_sleep_schedule is None

    schedule = make_mock_schedule()
    coordinator._cached_sleep_schedule = schedule
    assert coordinator.cached_sleep_schedule is schedule


async def test_coordinator_sleep_schedule_active() -> None:
    """Test sleep_schedule_active property."""
    coordinator, client = make_coordinator()
    schedule = make_mock_schedule()
    client.sleep_schedule = schedule

    assert coordinator.sleep_schedule_active is True


async def test_coordinator_sleep_schedule_not_active() -> None:
    """Test sleep_schedule_active is False when no schedule."""
    coordinator, client = make_coordinator()
    client.sleep_schedule = None

    assert coordinator.sleep_schedule_active is False


async def test_coordinator_sleep_schedule_empty_not_active() -> None:
    """Test sleep_schedule_active is False with empty nights."""
    coordinator, client = make_coordinator()
    client.sleep_schedule = make_empty_schedule()

    assert coordinator.sleep_schedule_active is False


async def test_coordinator_enable_sleep_schedule() -> None:
    """Test enabling the cached sleep schedule."""
    coordinator, client = make_coordinator()
    schedule = make_mock_schedule()
    coordinator._cached_sleep_schedule = schedule

    listener_called = False

    def listener() -> None:
        nonlocal listener_called
        listener_called = True

    coordinator.async_add_listener(listener)
    await coordinator.async_enable_sleep_schedule()

    client.set_sleep_schedule.assert_called_once_with(schedule.nights)
    assert listener_called


async def test_coordinator_enable_sleep_schedule_no_cache() -> None:
    """Test enabling sleep schedule raises when no cache."""
    coordinator, _ = make_coordinator()
    coordinator._cached_sleep_schedule = None

    with pytest.raises(HomeAssistantError, match="no_cached_schedule"):
        await coordinator.async_enable_sleep_schedule()


async def test_coordinator_disable_sleep_schedule() -> None:
    """Test disabling the sleep schedule caches and clears."""
    coordinator, client = make_coordinator()
    schedule = make_mock_schedule()
    client.sleep_schedule = schedule

    listener_called = False

    def listener() -> None:
        nonlocal listener_called
        listener_called = True

    coordinator.async_add_listener(listener)
    await coordinator.async_disable_sleep_schedule()

    assert coordinator._cached_sleep_schedule is schedule
    client.clear_sleep_schedule.assert_called_once()
    assert listener_called


async def test_coordinator_disable_sleep_schedule_already_empty() -> None:
    """Test disabling when no active schedule still clears device."""
    coordinator, client = make_coordinator()
    client.sleep_schedule = None

    await coordinator.async_disable_sleep_schedule()

    client.clear_sleep_schedule.assert_called_once()
    assert coordinator._cached_sleep_schedule is None


async def test_coordinator_async_start_has_clock_sync_timer(
    hass: HomeAssistant,
) -> None:
    """Test async_start registers clock sync timer."""
    entry = make_mock_entry()

    with patch(
        "custom_components.ooler.coordinator.OolerBLEDevice",
        return_value=make_mock_client(),
    ):
        coordinator = OolerCoordinator(hass, entry)

    with (
        patch(
            "custom_components.ooler.coordinator.async_ble_device_from_address",
            return_value=MagicMock(),
        ),
        patch(
            "custom_components.ooler.coordinator.async_register_callback",
            return_value=lambda: None,
        ),
        patch(
            "custom_components.ooler.coordinator.async_track_time_interval",
            return_value=lambda: None,
        ) as mock_track,
    ):
        cleanups = await coordinator.async_start()

    # BLE callback, state callback, connection event callback, reconnect timer, poll timer, clock sync timer, HA stop
    assert len(cleanups) == 7
    # Verify clock sync timer was registered with correct interval
    intervals = [call.args[2] for call in mock_track.call_args_list]
    assert CLOCK_SYNC_INTERVAL in intervals


async def test_coordinator_connect_calls_post_connect() -> None:
    """Test _async_connect calls _async_post_connect after unit sync."""
    coordinator, client = make_coordinator(connected=False)
    client.state.temperature_unit = "F"
    coordinator._ha_unit = "F"
    schedule = make_mock_schedule()
    client.read_sleep_schedule = AsyncMock(return_value=schedule)
    coordinator.hass.config.time_zone = "UTC"

    await coordinator._async_connect()

    client.read_sleep_schedule.assert_called_once()
    client.sync_clock.assert_called_once()
    assert coordinator._cached_sleep_schedule is schedule


# --- Serialization tests ---


class TestScheduleSerialization:
    """Tests for schedule serialization and deserialization."""

    def test_round_trip(self) -> None:
        """Test serialize -> deserialize produces equivalent schedule."""
        original = make_mock_schedule()
        data = _serialize_schedule(original)
        restored = _deserialize_schedule(data)

        assert len(restored.nights) == len(original.nights)
        for orig_night, rest_night in zip(
            original.nights, restored.nights, strict=True
        ):
            assert orig_night.day == rest_night.day
            assert orig_night.off_time == rest_night.off_time
            assert orig_night.temps == rest_night.temps
            if orig_night.warm_wake is not None:
                assert rest_night.warm_wake is not None
                assert (
                    orig_night.warm_wake.target_temp_f
                    == rest_night.warm_wake.target_temp_f
                )
                assert (
                    orig_night.warm_wake.duration_min
                    == rest_night.warm_wake.duration_min
                )
            else:
                assert rest_night.warm_wake is None
        assert restored.seq == original.seq

    def test_serialize_no_warm_wake(self) -> None:
        """Test serialization with no warm wake."""
        schedule = OolerSleepSchedule(
            nights=[
                SleepScheduleNight(
                    day=0,
                    temps=[(time(22, 0), 68)],
                    off_time=time(6, 0),
                    warm_wake=None,
                )
            ],
            seq=1,
        )
        data = _serialize_schedule(schedule)
        assert data["nights"][0]["warm_wake"] is None

        restored = _deserialize_schedule(data)
        assert restored.nights[0].warm_wake is None

    def test_serialize_multiple_temps(self) -> None:
        """Test serialization preserves multiple temp zones."""
        schedule = OolerSleepSchedule(
            nights=[
                SleepScheduleNight(
                    day=0,
                    temps=[
                        (time(22, 0), 68),
                        (time(2, 0), 62),
                        (time(4, 0), 70),
                    ],
                    off_time=time(6, 0),
                    warm_wake=None,
                )
            ],
            seq=1,
        )
        data = _serialize_schedule(schedule)
        restored = _deserialize_schedule(data)

        assert len(restored.nights[0].temps) == 3
        assert restored.nights[0].temps[1] == (time(2, 0), 62)

    def test_deserialize_missing_seq(self) -> None:
        """Test deserialization defaults seq to 0."""
        data = {
            "nights": [
                {
                    "day": 0,
                    "temps": [["22:00", 68]],
                    "off_time": "06:00",
                    "warm_wake": None,
                }
            ]
        }
        schedule = _deserialize_schedule(data)
        assert schedule.seq == 0


# --- Tonight schedule tests ---


async def test_coordinator_tonight_schedule_with_match() -> None:
    """Test tonight_schedule returns matching night."""
    coordinator, client = make_coordinator()
    schedule = make_mock_schedule()
    client.sleep_schedule = schedule
    with patch("custom_components.ooler.coordinator.dt_util") as mock_dt:
        mock_dt.now.return_value.weekday.return_value = 0  # Monday
        result = coordinator.tonight_schedule

    assert result is not None
    assert result.day == 0


async def test_coordinator_tonight_schedule_no_match() -> None:
    """Test tonight_schedule returns None when day not in schedule."""
    coordinator, client = make_coordinator()
    schedule = make_mock_schedule()  # Has day 0 and day 1
    client.sleep_schedule = schedule
    with patch("custom_components.ooler.coordinator.dt_util") as mock_dt:
        mock_dt.now.return_value.weekday.return_value = 5  # Saturday
        result = coordinator.tonight_schedule

    assert result is None


async def test_coordinator_tonight_schedule_no_schedule() -> None:
    """Test tonight_schedule returns None when no schedule."""
    coordinator, client = make_coordinator()
    client.sleep_schedule = None

    assert coordinator.tonight_schedule is None


async def test_coordinator_tonight_schedule_empty() -> None:
    """Test tonight_schedule returns None with empty schedule."""
    coordinator, client = make_coordinator()
    client.sleep_schedule = make_empty_schedule()

    assert coordinator.tonight_schedule is None


# --- Storage tests ---


async def test_coordinator_load_store_empty() -> None:
    """Test loading store when no data exists."""
    coordinator, _ = make_coordinator()
    coordinator._store = MagicMock()
    coordinator._store.async_load = AsyncMock(return_value=None)

    await coordinator.async_load_store()

    assert coordinator._saved_schedules == {}


async def test_coordinator_load_store_with_data() -> None:
    """Test loading store restores saved schedules."""
    coordinator, _ = make_coordinator()
    schedule = make_mock_schedule()
    serialized = _serialize_schedule(schedule)

    coordinator._store = MagicMock()
    coordinator._store.async_load = AsyncMock(
        return_value={"schedules": {"weekday": serialized}}
    )

    await coordinator.async_load_store()

    assert "weekday" in coordinator._saved_schedules
    assert len(coordinator._saved_schedules["weekday"].nights) == 2


async def test_coordinator_save_schedule() -> None:
    """Test saving the current device schedule."""
    coordinator, client = make_coordinator()
    schedule = make_mock_schedule()
    client.sleep_schedule = schedule
    coordinator._store = MagicMock()
    coordinator._store.async_save = AsyncMock()

    listener_called = False

    def listener() -> None:
        nonlocal listener_called
        listener_called = True

    coordinator.async_add_listener(listener)
    await coordinator.async_save_schedule("weekday")

    assert "weekday" in coordinator._saved_schedules
    assert coordinator._active_saved_name == "weekday"
    coordinator._store.async_save.assert_called_once()
    assert listener_called


async def test_coordinator_save_schedule_no_active() -> None:
    """Test saving raises when no active schedule."""
    coordinator, client = make_coordinator()
    client.sleep_schedule = None

    with pytest.raises(HomeAssistantError, match="no_active_schedule"):
        await coordinator.async_save_schedule("test")


async def test_coordinator_save_schedule_empty_active() -> None:
    """Test saving raises when schedule has no nights."""
    coordinator, client = make_coordinator()
    client.sleep_schedule = make_empty_schedule()

    with pytest.raises(HomeAssistantError, match="no_active_schedule"):
        await coordinator.async_save_schedule("test")


async def test_coordinator_delete_saved_schedule() -> None:
    """Test deleting a saved schedule."""
    coordinator, _ = make_coordinator()
    coordinator._saved_schedules = {"weekday": make_mock_schedule()}
    coordinator._active_saved_name = "weekday"
    coordinator._store = MagicMock()
    coordinator._store.async_save = AsyncMock()

    listener_called = False

    def listener() -> None:
        nonlocal listener_called
        listener_called = True

    coordinator.async_add_listener(listener)
    await coordinator.async_delete_saved_schedule("weekday")

    assert "weekday" not in coordinator._saved_schedules
    assert coordinator._active_saved_name is None
    coordinator._store.async_save.assert_called_once()
    assert listener_called


async def test_coordinator_delete_saved_schedule_not_active() -> None:
    """Test deleting a schedule that isn't the active one."""
    coordinator, _ = make_coordinator()
    coordinator._saved_schedules = {
        "weekday": make_mock_schedule(),
        "weekend": make_mock_schedule(),
    }
    coordinator._active_saved_name = "weekday"
    coordinator._store = MagicMock()
    coordinator._store.async_save = AsyncMock()

    await coordinator.async_delete_saved_schedule("weekend")

    assert coordinator._active_saved_name == "weekday"  # unchanged


async def test_coordinator_delete_saved_schedule_not_found() -> None:
    """Test deleting a nonexistent schedule raises."""
    coordinator, _ = make_coordinator()

    with pytest.raises(HomeAssistantError, match="schedule_not_found"):
        await coordinator.async_delete_saved_schedule("nonexistent")


async def test_coordinator_load_saved_schedule() -> None:
    """Test loading a saved schedule writes to device."""
    coordinator, client = make_coordinator()
    schedule = make_mock_schedule()
    coordinator._saved_schedules = {"weekday": schedule}
    coordinator._store = MagicMock()

    listener_called = False

    def listener() -> None:
        nonlocal listener_called
        listener_called = True

    coordinator.async_add_listener(listener)
    await coordinator.async_load_saved_schedule("weekday")

    client.set_sleep_schedule.assert_called_once_with(schedule.nights)
    assert coordinator._active_saved_name == "weekday"
    assert listener_called


async def test_coordinator_load_saved_schedule_not_found() -> None:
    """Test loading a nonexistent schedule raises."""
    coordinator, _ = make_coordinator()

    with pytest.raises(HomeAssistantError, match="schedule_not_found"):
        await coordinator.async_load_saved_schedule("nonexistent")


async def test_coordinator_write_sleep_schedule() -> None:
    """Test writing a schedule directly to device."""
    coordinator, client = make_coordinator()
    nights = make_mock_schedule().nights

    listener_called = False

    def listener() -> None:
        nonlocal listener_called
        listener_called = True

    coordinator.async_add_listener(listener)
    await coordinator.async_write_sleep_schedule(nights)

    client.set_sleep_schedule.assert_called_once_with(nights)
    assert coordinator._active_saved_name is None
    assert listener_called


async def test_coordinator_disable_clears_active_name() -> None:
    """Test disabling schedule clears the active saved name."""
    coordinator, client = make_coordinator()
    schedule = make_mock_schedule()
    client.sleep_schedule = schedule
    coordinator._active_saved_name = "weekday"

    await coordinator.async_disable_sleep_schedule()

    assert coordinator._active_saved_name is None


async def test_coordinator_saved_schedules_property() -> None:
    """Test saved_schedules property returns the dict."""
    coordinator, _ = make_coordinator()
    schedule = make_mock_schedule()
    coordinator._saved_schedules = {"test": schedule}

    assert coordinator.saved_schedules == {"test": schedule}


async def test_coordinator_active_saved_name_property() -> None:
    """Test active_saved_name property."""
    coordinator, _ = make_coordinator()
    assert coordinator.active_saved_name is None

    coordinator._active_saved_name = "test"
    assert coordinator.active_saved_name == "test"


async def test_coordinator_enable_identifies_saved_name() -> None:
    """Test enabling schedule identifies matching saved schedule name."""
    coordinator, _client = make_coordinator()
    schedule = make_mock_schedule()
    coordinator._cached_sleep_schedule = schedule
    coordinator._saved_schedules = {"weekday": schedule}

    await coordinator.async_enable_sleep_schedule()

    assert coordinator._active_saved_name == "weekday"


async def test_coordinator_disable_keeps_saved_name_from_cache() -> None:
    """Test disabling schedule identifies saved name from cached schedule."""
    coordinator, client = make_coordinator()
    schedule = make_mock_schedule()
    client.sleep_schedule = schedule
    coordinator._saved_schedules = {"weekday": schedule}
    coordinator._active_saved_name = "weekday"

    await coordinator.async_disable_sleep_schedule()

    assert coordinator._active_saved_name == "weekday"


async def test_coordinator_write_schedule_identifies_saved_name() -> None:
    """Test writing a schedule that matches a saved one sets active name."""
    coordinator, client = make_coordinator()
    schedule = make_mock_schedule()
    coordinator._saved_schedules = {"weekday": schedule}
    client.sleep_schedule = schedule

    await coordinator.async_write_sleep_schedule(schedule.nights)

    assert coordinator._active_saved_name == "weekday"


async def test_coordinator_post_connect_identifies_saved_name() -> None:
    """Test post-connect identifies saved schedule name when none is set."""
    coordinator, client = make_coordinator()
    schedule = make_mock_schedule()
    client.read_sleep_schedule = AsyncMock(return_value=schedule)
    coordinator._saved_schedules = {"weekday": schedule}

    await coordinator._async_post_connect()

    assert coordinator._active_saved_name == "weekday"


async def test_coordinator_post_connect_preserves_saved_name_from_cache() -> None:
    """Test post-connect keeps saved name when device is empty but cache matches."""
    coordinator, client = make_coordinator()
    schedule = make_mock_schedule()
    empty_schedule = MagicMock()
    empty_schedule.nights = []
    client.read_sleep_schedule = AsyncMock(return_value=empty_schedule)
    coordinator._cached_sleep_schedule = schedule
    coordinator._saved_schedules = {"weekday": schedule}
    coordinator._active_saved_name = "weekday"

    await coordinator._async_post_connect()

    assert coordinator._active_saved_name == "weekday"


async def test_coordinator_async_start_loads_store(
    hass: HomeAssistant,
) -> None:
    """Test async_start loads the schedule store."""
    entry = make_mock_entry()

    with patch(
        "custom_components.ooler.coordinator.OolerBLEDevice",
        return_value=make_mock_client(),
    ):
        coordinator = OolerCoordinator(hass, entry)

    with (
        patch(
            "custom_components.ooler.coordinator.async_ble_device_from_address",
            return_value=MagicMock(),
        ),
        patch(
            "custom_components.ooler.coordinator.async_register_callback",
            return_value=lambda: None,
        ),
        patch(
            "custom_components.ooler.coordinator.async_track_time_interval",
            return_value=lambda: None,
        ),
        patch.object(
            coordinator, "async_load_store", new_callable=AsyncMock
        ) as mock_load,
    ):
        await coordinator.async_start()

    mock_load.assert_called_once()


async def test_connection_event_connected(hass: HomeAssistant) -> None:
    """Test CONNECTED event is logged at debug."""
    client = make_mock_client()
    entry = make_mock_entry()

    with patch(
        "custom_components.ooler.coordinator.OolerBLEDevice", return_value=client
    ):
        coordinator = OolerCoordinator(hass, entry)

    event = ConnectionEvent(
        type=ConnectionEventType.CONNECTED, timestamp=0.0, detail=None
    )
    coordinator._async_on_connection_event(event)
    # No state change expected — just logging


async def test_connection_event_disconnected(hass: HomeAssistant) -> None:
    """Test DISCONNECTED event is logged at debug."""
    client = make_mock_client()
    entry = make_mock_entry()

    with patch(
        "custom_components.ooler.coordinator.OolerBLEDevice", return_value=client
    ):
        coordinator = OolerCoordinator(hass, entry)

    event = ConnectionEvent(
        type=ConnectionEventType.DISCONNECTED, timestamp=0.0, detail=None
    )
    coordinator._async_on_connection_event(event)
    # No state change expected — just logging


async def test_connection_event_subscription_mismatch(hass: HomeAssistant) -> None:
    """Test SUBSCRIPTION_MISMATCH event records mismatch info for diagnostics."""
    client = make_mock_client()
    entry = make_mock_entry()

    with patch(
        "custom_components.ooler.coordinator.OolerBLEDevice", return_value=client
    ):
        coordinator = OolerCoordinator(hass, entry)

    assert coordinator.last_subscription_mismatch is None

    event = ConnectionEvent(
        type=ConnectionEventType.SUBSCRIPTION_MISMATCH,
        timestamp=0.0,
        detail={"fields": ["actual_temperature", "set_temperature"]},
    )
    coordinator._async_on_connection_event(event)

    assert coordinator.last_subscription_mismatch is not None
    assert coordinator.last_subscription_mismatch["fields"] == [
        "actual_temperature",
        "set_temperature",
    ]
    assert "timestamp" in coordinator.last_subscription_mismatch


async def test_connection_event_subscription_recovered(hass: HomeAssistant) -> None:
    """Test SUBSCRIPTION_RECOVERED event is logged."""
    client = make_mock_client()
    entry = make_mock_entry()

    with patch(
        "custom_components.ooler.coordinator.OolerBLEDevice", return_value=client
    ):
        coordinator = OolerCoordinator(hass, entry)

    event = ConnectionEvent(
        type=ConnectionEventType.SUBSCRIPTION_RECOVERED,
        timestamp=0.0,
        detail=None,
    )
    coordinator._async_on_connection_event(event)
    # No state change expected — just logging


async def test_connection_event_forced_reconnect(hass: HomeAssistant) -> None:
    """Test FORCED_RECONNECT event increments counter by trigger."""
    client = make_mock_client()
    entry = make_mock_entry()

    with patch(
        "custom_components.ooler.coordinator.OolerBLEDevice", return_value=client
    ):
        coordinator = OolerCoordinator(hass, entry)

    assert coordinator.forced_reconnect_counts == {}

    for trigger in ("subscription_mismatch", "subscription_mismatch", "poll_failure"):
        event = ConnectionEvent(
            type=ConnectionEventType.FORCED_RECONNECT,
            timestamp=0.0,
            detail={"trigger": trigger},
        )
        coordinator._async_on_connection_event(event)

    assert coordinator.forced_reconnect_counts == {
        "subscription_mismatch": 2,
        "poll_failure": 1,
    }


async def test_connection_event_clean_asserted_while_off(hass: HomeAssistant) -> None:
    """Test CLEAN_ASSERTED_WHILE_OFF is counted, not accumulated."""
    client = make_mock_client()
    entry = make_mock_entry()

    with patch(
        "custom_components.ooler.coordinator.OolerBLEDevice", return_value=client
    ):
        coordinator = OolerCoordinator(hass, entry)

    assert coordinator.clean_asserted_while_off_diagnostics == {
        "count": 0,
        "last_seen": None,
    }

    # The library fires this on every poll for as long as the bit stays
    # asserted, so repeated events must bump one counter rather than pile up.
    for settemp in (68, 68, 75):
        coordinator._async_on_connection_event(
            ConnectionEvent(
                type=ConnectionEventType.CLEAN_ASSERTED_WHILE_OFF,
                timestamp=0.0,
                detail={"set_temperature": settemp},
            )
        )

    diagnostics = coordinator.clean_asserted_while_off_diagnostics
    assert diagnostics["count"] == 3
    assert diagnostics["last_seen"]["set_temperature"] == 75
    assert diagnostics["last_seen"]["timestamp"]


async def test_connection_event_setpoint_override_fixed(
    hass: HomeAssistant,
) -> None:
    """Test SETPOINT_OVERRIDE_FIXED counts a fix attempt and records last_fixed."""
    client = make_mock_client()
    entry = make_mock_entry()

    with patch(
        "custom_components.ooler.coordinator.OolerBLEDevice", return_value=client
    ):
        coordinator = OolerCoordinator(hass, entry)

    event = ConnectionEvent(
        type=ConnectionEventType.SETPOINT_OVERRIDE_FIXED,
        timestamp=0.0,
        detail={"overrode": 62, "overrode_with": 75, "restored": 62, "attempt": 1},
    )
    coordinator._async_on_connection_event(event)

    diag = coordinator.setpoint_override_diagnostics
    assert diag["fix_attempts"] == 1
    assert diag["last_fixed"]["overrode"] == 62
    assert diag["last_fixed"]["overrode_with"] == 75
    assert diag["last_fixed"]["restored"] == 62
    assert diag["last_fixed"]["attempt"] == 1
    assert "timestamp" in diag["last_fixed"]
    # A routine fix raises no repair issue.
    assert (
        ir.async_get(hass).async_get_issue(DOMAIN, f"setpoint_override_{OOLER_ADDRESS}")
        is None
    )


async def test_connection_event_setpoint_override_fixed_escalation(
    hass: HomeAssistant,
) -> None:
    """Test each escalating rung counts a fix attempt and logs the escalation."""
    client = make_mock_client()
    entry = make_mock_entry()

    with patch(
        "custom_components.ooler.coordinator.OolerBLEDevice", return_value=client
    ):
        coordinator = OolerCoordinator(hass, entry)

    # One episode escalating across power-off cycles: attempt 1, then 2.
    for attempt in (1, 2):
        coordinator._async_on_connection_event(
            ConnectionEvent(
                type=ConnectionEventType.SETPOINT_OVERRIDE_FIXED,
                timestamp=0.0,
                detail={
                    "overrode": 62,
                    "overrode_with": 75,
                    "restored": 62,
                    "attempt": attempt,
                },
            )
        )

    diag = coordinator.setpoint_override_diagnostics
    # Each rung is a fix attempt; last_fixed reflects how far it escalated.
    assert diag["fix_attempts"] == 2
    assert diag["last_fixed"]["attempt"] == 2


async def test_connection_event_setpoint_override_unfixable(
    hass: HomeAssistant,
) -> None:
    """Test SETPOINT_OVERRIDE_UNFIXABLE records info and raises a repair issue."""
    client = make_mock_client()
    entry = make_mock_entry()

    with patch(
        "custom_components.ooler.coordinator.OolerBLEDevice", return_value=client
    ):
        coordinator = OolerCoordinator(hass, entry)

    event = ConnectionEvent(
        type=ConnectionEventType.SETPOINT_OVERRIDE_UNFIXABLE,
        timestamp=0.0,
        detail={"attempts": 3},
    )
    coordinator._async_on_connection_event(event)

    diag = coordinator.setpoint_override_diagnostics
    assert diag["unfixables"] == 1
    assert diag["last_unfixable"]["attempts"] == 3
    assert "timestamp" in diag["last_unfixable"]

    issue = ir.async_get(hass).async_get_issue(
        DOMAIN, f"setpoint_override_{OOLER_ADDRESS}"
    )
    assert issue is not None
    assert issue.translation_key == "setpoint_override_unfixable"
    assert issue.translation_placeholders["address"] == OOLER_ADDRESS
    # No device registered here, so the name falls back to the MAC.
    assert issue.translation_placeholders["name"] == OOLER_ADDRESS
    # The card carries a "since" timestamp so a stale card reads as past-tense.
    assert "since" in issue.translation_placeholders


async def test_connection_event_setpoint_override_unfixable_uses_device_name(
    hass: HomeAssistant,
) -> None:
    """Test the repair card shows the user-facing device name, not the MAC."""
    client = make_mock_client()
    entry = make_mock_entry()

    with patch(
        "custom_components.ooler.coordinator.OolerBLEDevice", return_value=client
    ):
        coordinator = OolerCoordinator(hass, entry)

    device = MagicMock()
    device.name_by_user = "Tawaret"
    device.name = "OOLER-92106080603"
    with patch("custom_components.ooler.coordinator.dr.async_get") as mock_dr:
        mock_dr.return_value.async_get_device.return_value = device
        coordinator._async_on_connection_event(
            ConnectionEvent(
                type=ConnectionEventType.SETPOINT_OVERRIDE_UNFIXABLE,
                timestamp=0.0,
                detail={"attempts": 3},
            )
        )

    issue = ir.async_get(hass).async_get_issue(
        DOMAIN, f"setpoint_override_{OOLER_ADDRESS}"
    )
    assert issue.translation_placeholders["name"] == "Tawaret"
    assert issue.translation_placeholders["address"] == OOLER_ADDRESS


async def test_connection_event_setpoint_override_unfixable_reraises_after_ignore(
    hass: HomeAssistant,
) -> None:
    """Test an Ignored card re-appears (not muted) when the fault recurs."""
    client = make_mock_client()
    entry = make_mock_entry()

    with patch(
        "custom_components.ooler.coordinator.OolerBLEDevice", return_value=client
    ):
        coordinator = OolerCoordinator(hass, entry)

    issue_id = f"setpoint_override_{OOLER_ADDRESS}"
    event = ConnectionEvent(
        type=ConnectionEventType.SETPOINT_OVERRIDE_UNFIXABLE,
        timestamp=0.0,
        detail={"attempts": 3},
    )

    # First occurrence, then the user Ignores the card.
    coordinator._async_on_connection_event(event)
    ir.async_ignore_issue(hass, DOMAIN, issue_id, True)
    ignored = ir.async_get(hass).async_get_issue(DOMAIN, issue_id)
    assert ignored.dismissed_version is not None

    # A recurrence must re-show a fresh, un-Ignored card (delete before create).
    coordinator._async_on_connection_event(event)
    reissue = ir.async_get(hass).async_get_issue(DOMAIN, issue_id)
    assert reissue is not None
    assert reissue.dismissed_version is None


# --- No BLEDevice yet (no Bluetooth adapter has seen the Ooler) ---


async def test_coordinator_reconnect_check_without_ble_device(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Test no connect is attempted, and it is logged once, with no BLEDevice."""
    coordinator, client = make_coordinator(connected=False, has_ble_device=False)

    with (
        caplog.at_level(logging.DEBUG),
        patch(
            "custom_components.ooler.coordinator.async_ble_device_from_address",
            return_value=None,
        ),
    ):
        coordinator._async_reconnect_check()
        coordinator._async_reconnect_check()

    coordinator.hass.async_create_task.assert_not_called()
    client.set_ble_device.assert_not_called()
    infos = [r for r in caplog.records if r.levelno >= logging.INFO]
    assert len(infos) == 1
    assert "not yet seen by a Bluetooth adapter" in infos[0].getMessage()


async def test_coordinator_reconnect_check_ble_device_appears() -> None:
    """Test the periodic check connects once the BLEDevice turns up."""
    coordinator, client = make_coordinator(connected=False, has_ble_device=False)
    fresh_device = MagicMock()

    with patch(
        "custom_components.ooler.coordinator.async_ble_device_from_address",
        return_value=fresh_device,
    ):
        coordinator._async_reconnect_check()

    client.set_ble_device.assert_called_once_with(fresh_device)
    coordinator.hass.async_create_task.assert_called_once()


async def test_coordinator_advertisement_supplies_ble_device() -> None:
    """Test an advertisement supplies the BLEDevice and schedules a connect."""
    coordinator, client = make_coordinator(connected=False, has_ble_device=False)
    service_info = MagicMock()

    coordinator._async_update_ble(service_info, MagicMock())

    client.set_ble_device.assert_called_once_with(service_info.device)
    coordinator.hass.async_create_task.assert_called_once()


async def test_coordinator_ensure_connected_without_ble_device() -> None:
    """Test a command with no BLEDevice raises a translated error."""
    coordinator, client = make_coordinator(connected=False, has_ble_device=False)

    with (
        patch(
            "custom_components.ooler.coordinator.async_ble_device_from_address",
            return_value=None,
        ),
        pytest.raises(HomeAssistantError) as exc_info,
    ):
        await coordinator.async_ensure_connected()

    assert exc_info.value.translation_key == "device_not_seen"
    client.connect.assert_not_called()


async def test_coordinator_ensure_connected_finds_ble_device() -> None:
    """Test a command looks the BLEDevice up when there has never been one."""
    coordinator, client = make_coordinator(connected=False, has_ble_device=False)
    fresh_device = MagicMock()

    with patch(
        "custom_components.ooler.coordinator.async_ble_device_from_address",
        return_value=fresh_device,
    ):
        await coordinator.async_ensure_connected()

    client.set_ble_device.assert_called_once_with(fresh_device)
    client.connect.assert_called_once()


# --- Bluetooth Connection switch off ---


async def test_coordinator_ensure_connected_refuses_when_disabled() -> None:
    """Test commands are refused while the connection switch is off."""
    coordinator, client = make_coordinator(connected=False)
    coordinator.connection_enabled = False

    with pytest.raises(ServiceValidationError) as exc_info:
        await coordinator.async_ensure_connected()

    assert exc_info.value.translation_key == "connection_disabled"
    client.connect.assert_not_called()


async def test_coordinator_ensure_connected_disabled_while_connecting() -> None:
    """Test a command's own connect is dropped if the switch goes off meanwhile."""
    coordinator, client = make_coordinator(connected=False)

    async def connect() -> None:
        coordinator.connection_enabled = False

    client.connect = AsyncMock(side_effect=connect)

    with pytest.raises(ServiceValidationError) as exc_info:
        await coordinator.async_ensure_connected()

    assert exc_info.value.translation_key == "connection_disabled"
    client.stop.assert_called_once()
    client.read_sleep_schedule.assert_not_called()


async def test_coordinator_connect_disabled_during_stagger() -> None:
    """Test a staggered reconnect gives up if disabled during its delay."""
    coordinator, client = make_coordinator(connected=False)

    async def sleep(_delay: float) -> None:
        coordinator.connection_enabled = False

    with patch("custom_components.ooler.coordinator.asyncio.sleep", sleep):
        await coordinator._async_connect(stagger=True)

    client.connect.assert_not_called()


async def test_coordinator_connect_disabled_while_connecting() -> None:
    """Test a connect that finishes after the switch went off is dropped."""
    coordinator, client = make_coordinator(connected=False)

    async def connect() -> None:
        coordinator.connection_enabled = False

    client.connect = AsyncMock(side_effect=connect)

    await coordinator._async_connect()

    client.stop.assert_called_once()
    client.set_temperature_unit.assert_not_called()
    client.read_sleep_schedule.assert_not_called()


async def test_coordinator_connect_off_then_on_keeps_connection() -> None:
    """Test off-then-on during a connect leaves the connection up."""
    coordinator, client = make_coordinator(connected=False)

    async def connect() -> None:
        coordinator.connection_enabled = False
        coordinator.connection_enabled = True

    client.connect = AsyncMock(side_effect=connect)

    await coordinator._async_connect()

    client.stop.assert_not_called()
    client.read_sleep_schedule.assert_called_once()


async def test_coordinator_post_connect_unreadable_schedule(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Test a schedule the library cannot parse does not abort the connect."""
    coordinator, client = make_coordinator()
    client.read_sleep_schedule = AsyncMock(
        side_effect=ValueError("SCHEDULE_TIMES must be 140 bytes, got 3")
    )
    listener = MagicMock()
    coordinator.async_add_listener(listener)

    with caplog.at_level(logging.WARNING):
        await coordinator._async_post_connect()

    assert "could not be read" in caplog.text
    assert coordinator._cached_sleep_schedule is None
    client.sync_clock.assert_called_once()
    listener.assert_called_once()


# --- The switch's schedule survives a restart ---


async def test_coordinator_disabled_schedule_survives_restart() -> None:
    """Test a schedule switched off can be switched back on after a restart."""
    coordinator, client = make_coordinator()
    schedule = make_mock_schedule()
    client.sleep_schedule = schedule

    await coordinator.async_disable_sleep_schedule()

    # Stored before the device was cleared.
    coordinator._store.async_save.assert_called_once()
    stored = coordinator._store.async_save.call_args.args[0]
    client.clear_sleep_schedule.assert_called_once()

    # Restart: a new coordinator, and the device now reports no schedule.
    restarted, new_client = make_coordinator()
    restarted._store.async_load = AsyncMock(return_value=stored)
    await restarted.async_load_store()
    new_client.read_sleep_schedule = AsyncMock(return_value=make_empty_schedule())
    await restarted._async_post_connect()

    assert restarted.cached_sleep_schedule is not None
    assert restarted.cached_sleep_schedule.nights == schedule.nights

    await restarted.async_enable_sleep_schedule()
    new_client.set_sleep_schedule.assert_called_once_with(schedule.nights)


async def test_coordinator_cached_schedule_replaced_by_new_device_schedule() -> None:
    """Test a different schedule found on the device replaces the stored one."""
    coordinator, client = make_coordinator()
    coordinator._cached_sleep_schedule = make_mock_schedule()
    pushed = OolerSleepSchedule(
        nights=[
            SleepScheduleNight(
                day=3, temps=[(time(21, 0), 64)], off_time=time(5, 0), warm_wake=None
            )
        ],
        seq=9,
    )
    client.read_sleep_schedule = AsyncMock(return_value=pushed)

    await coordinator._async_post_connect()

    assert coordinator.cached_sleep_schedule is pushed
    stored = coordinator._store.async_save.call_args.args[0]
    assert _deserialize_schedule(stored["cached_schedule"]).nights == pushed.nights


async def test_coordinator_cached_schedule_ignores_sequence_counter() -> None:
    """Test the app bumping the sequence counter alone is not a new schedule."""
    coordinator, client = make_coordinator()
    coordinator._cached_sleep_schedule = make_mock_schedule()
    same_nights = make_mock_schedule()
    same_nights.seq = 99
    client.read_sleep_schedule = AsyncMock(return_value=same_nights)

    await coordinator._async_post_connect()

    coordinator._store.async_save.assert_not_called()


async def test_coordinator_cached_schedule_kept_when_device_empty() -> None:
    """Test an empty device leaves the stored schedule alone."""
    coordinator, client = make_coordinator()
    cached = make_mock_schedule()
    coordinator._cached_sleep_schedule = cached
    client.read_sleep_schedule = AsyncMock(return_value=make_empty_schedule())

    await coordinator._async_post_connect()

    assert coordinator.cached_sleep_schedule is cached
    coordinator._store.async_save.assert_not_called()


async def test_coordinator_load_store_without_cached_schedule() -> None:
    """Test a store written by an older version loads with nothing cached."""
    coordinator, _ = make_coordinator()
    coordinator._store.async_load = AsyncMock(
        return_value={
            "schedules": {"weekday": _serialize_schedule(make_mock_schedule())}
        }
    )

    await coordinator.async_load_store()

    assert "weekday" in coordinator.saved_schedules
    assert coordinator.cached_sleep_schedule is None


@pytest.mark.parametrize("error", [BleakError("write failed"), TimeoutError()])
async def test_schedule_write_bluetooth_failure_is_reported(
    error: Exception,
) -> None:
    """A Bluetooth failure of a schedule write is a clean, translated error."""
    coordinator, client = make_coordinator()
    client.set_sleep_schedule.side_effect = error
    listener = MagicMock()
    coordinator.async_add_listener(listener)

    with (
        patch.object(OolerCoordinator, "device_name", "Bedroom"),
        pytest.raises(HomeAssistantError) as excinfo,
    ):
        await coordinator.async_write_sleep_schedule(
            [SleepScheduleNight(day=0, temps=[(time(22, 0), 68)], off_time=time(7, 0))]
        )

    assert not isinstance(excinfo.value, ServiceValidationError)
    assert excinfo.value.translation_key == "command_failed"
    assert excinfo.value.translation_placeholders == {"name": "Bedroom"}
    assert excinfo.value.__cause__ is error
    # Nothing was recorded as written.
    coordinator._store.async_save.assert_not_called()
    listener.assert_not_called()


async def test_command_errors_leave_other_errors_alone() -> None:
    """Only Bluetooth failures are translated; a refusal passes through."""
    coordinator, client = make_coordinator()
    client.clear_sleep_schedule.side_effect = DeviceOffError("off")
    with pytest.raises(DeviceOffError):
        await coordinator.async_disable_sleep_schedule()
