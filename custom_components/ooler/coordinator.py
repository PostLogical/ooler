"""Coordinator for the Ooler Sleep System integration."""

from __future__ import annotations

import asyncio
from contextlib import contextmanager
from datetime import time, timedelta
from typing import TYPE_CHECKING, Any

from bleak.exc import BleakError
from homeassistant.components.bluetooth import (
    BluetoothChange,
    BluetoothScanningMode,
    BluetoothServiceInfoBleak,
    async_ble_device_from_address,
    async_register_callback,
)
from homeassistant.components.bluetooth.match import ADDRESS
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EVENT_HOMEASSISTANT_STOP
from homeassistant.core import CALLBACK_TYPE, Event, HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util
from homeassistant.util.unit_system import METRIC_SYSTEM
from ooler_ble_client import (
    ConnectionEvent,
    ConnectionEventType,
    DeviceOffError,
    OolerBLEDevice,
    OolerSleepSchedule,
    SleepScheduleNight,
    TemperatureUnit,
    WarmWake,
)

from .const import _LOGGER, CONF_MODEL, DOMAIN

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from bleak.backends.device import BLEDevice

RECONNECT_INTERVAL = timedelta(seconds=60)
POLL_INTERVAL = timedelta(minutes=5)
CLOCK_SYNC_INTERVAL = timedelta(hours=4)

STORAGE_VERSION = 1


def setpoint_override_issue_id(address: str) -> str:
    """Return the repair issue id for a device's setpoint-override fault."""
    return f"setpoint_override_{address}"


def _serialize_schedule(schedule: OolerSleepSchedule) -> dict[str, Any]:
    """Serialize an OolerSleepSchedule to a JSON-compatible dict."""
    nights = []
    for night in schedule.nights:
        night_dict: dict[str, Any] = {
            "day": night.day,
            "temps": [[t.strftime("%H:%M"), temp] for t, temp in night.temps],
            "off_time": night.off_time.strftime("%H:%M"),
        }
        if night.warm_wake is not None:
            night_dict["warm_wake"] = {
                "target_temp_f": night.warm_wake.target_temp_f,
                "duration_min": night.warm_wake.duration_min,
            }
        else:
            night_dict["warm_wake"] = None
        nights.append(night_dict)
    return {"nights": nights, "seq": schedule.seq}


def _deserialize_schedule(data: dict[str, Any]) -> OolerSleepSchedule:
    """Deserialize a JSON dict back to an OolerSleepSchedule."""
    nights = []
    for night_data in data["nights"]:
        warm_wake = None
        if night_data.get("warm_wake") is not None:
            ww = night_data["warm_wake"]
            warm_wake = WarmWake(
                target_temp_f=ww["target_temp_f"],
                duration_min=ww["duration_min"],
            )
        temps = []
        for time_str, temp_f in night_data["temps"]:
            h, m = time_str.split(":")
            temps.append((time(int(h), int(m)), temp_f))
        nights.append(
            SleepScheduleNight(
                day=night_data["day"],
                temps=temps,
                off_time=time(
                    int(night_data["off_time"].split(":")[0]),
                    int(night_data["off_time"].split(":")[1]),
                ),
                warm_wake=warm_wake,
            )
        )
    return OolerSleepSchedule(nights=nights, seq=data.get("seq", 0))


@contextmanager
def command_errors(coordinator: OolerCoordinator) -> Iterator[None]:
    """
    Report a Bluetooth failure of a device command as a HomeAssistantError.

    The library raises a BleakError once its own retries are used up. Left
    alone, Home Assistant shows that as an unknown error and logs a traceback.
    """
    try:
        yield
    except (BleakError, TimeoutError) as err:
        # The raised error already reports this to the user.
        _LOGGER.debug("Command to Ooler %s failed", coordinator.address, exc_info=True)
        raise HomeAssistantError(
            translation_domain=DOMAIN,
            translation_key="command_failed",
            translation_placeholders={"name": coordinator.device_name},
        ) from err


class OolerCoordinator:
    """Manages the BLE connection lifecycle for an Ooler device."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
    ) -> None:
        """Initialize the coordinator."""
        address = entry.unique_id
        assert address is not None

        self.hass = hass
        self.address = address
        self.model = entry.data[CONF_MODEL]
        self.client = OolerBLEDevice(model=self.model)
        self.connection_enabled: bool = True

        self._listeners: list[Callable[[], None]] = []
        self._connect_task: asyncio.Task[None] | None = None
        # Auto-reconnect retries every minute while the device is unreachable,
        # so a failure is logged once and then at debug until it reconnects.
        self._unavailable_logged: bool = False
        # The library cannot connect until it has been handed a BLEDevice, and
        # Home Assistant has none to give until a Bluetooth adapter has seen
        # the Ooler.
        self._has_ble_device: bool = False
        self._unit_synced: bool = False
        # The schedule the Sleep Schedule switch turns back on. Kept in the
        # store as well, so that a schedule switched off survives a restart. It
        # is replaced by the next schedule to reach the device and never expires.
        self._cached_sleep_schedule: OolerSleepSchedule | None = None
        self._ha_unit: TemperatureUnit = (
            "C" if hass.config.units is METRIC_SYSTEM else "F"
        )
        self._reconnect_delay: float = (
            int(address.replace(":", ""), 16) % 1500 + 500
        ) / 1000

        self._last_subscription_mismatch: dict[str, Any] | None = None
        self._forced_reconnect_counts: dict[str, int] = {}

        # Setpoint-override firmware bug tracking (see _async_on_connection_event).
        # The library emits no recovery event, so the stored timestamps are the
        # only way to tell a current problem from one that has already settled.
        self._setpoint_override_fix_attempts: int = 0
        self._setpoint_override_unfixables: int = 0
        self._last_setpoint_override_fixed: dict[str, Any] | None = None
        self._last_setpoint_override_unfixable: dict[str, Any] | None = None
        self._clean_asserted_while_off_count: int = 0
        self._last_clean_asserted_while_off: dict[str, Any] | None = None

        self._store: Store[dict[str, Any]] = Store(
            hass,
            STORAGE_VERSION,
            f"{DOMAIN}.{address}.schedules",
        )
        self._saved_schedules: dict[str, OolerSleepSchedule] = {}
        self._active_saved_name: str | None = None

    @property
    def is_connected(self) -> bool:
        """Return whether the device is connected."""
        return self.client.is_connected

    @property
    def device_name(self) -> str:
        """Return the name the user sees on the device page, else the address."""
        device = dr.async_get(self.hass).async_get_device(
            connections={(dr.CONNECTION_BLUETOOTH, self.address)}
        )
        if device is None:
            return self.address
        return device.name_by_user or device.name or self.address

    @callback
    def async_add_listener(self, update_callback: Callable[[], None]) -> CALLBACK_TYPE:
        """Add a listener for state updates."""
        self._listeners.append(update_callback)

        @callback
        def remove_listener() -> None:
            self._listeners.remove(update_callback)

        return remove_listener

    @callback
    def _async_notify_listeners(self) -> None:
        """Notify all listeners of a state change."""
        for listener in self._listeners:
            listener()

    async def async_start(self) -> list[CALLBACK_TYPE]:
        """Start the coordinator and return cleanup callbacks."""
        cleanups: list[CALLBACK_TYPE] = []

        # Load saved schedules from persistent storage
        await self.async_load_store()

        # Seed BLEDevice from HA cache
        ble_device = async_ble_device_from_address(
            self.hass, self.address, connectable=True
        )
        if ble_device:
            self._set_ble_device(ble_device)

        # Register for BLE advertisement callbacks
        cleanups.append(
            async_register_callback(
                self.hass,
                self._async_update_ble,
                {ADDRESS: self.address},
                BluetoothScanningMode.ACTIVE,
            )
        )

        # Register for library state change callbacks
        cleanups.append(self.client.register_callback(self._async_on_state_change))

        # Periodic reconnect timer
        cleanups.append(
            async_track_time_interval(
                self.hass, self._async_reconnect_check, RECONNECT_INTERVAL
            )
        )

        # Periodic poll timer
        cleanups.append(
            async_track_time_interval(self.hass, self._async_poll_check, POLL_INTERVAL)
        )

        # Register for library connection event callbacks
        cleanups.append(
            self.client.register_connection_event_callback(
                self._async_on_connection_event
            )
        )

        # Periodic clock sync timer
        cleanups.append(
            async_track_time_interval(
                self.hass, self._async_clock_sync_check, CLOCK_SYNC_INTERVAL
            )
        )

        # Stop on HA shutdown
        cleanups.append(
            self.hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, self._async_stop)
        )

        return cleanups

    async def async_stop(self) -> None:
        """Disconnect from the device."""
        self.connection_enabled = False
        await self.client.stop()

    async def async_ensure_connected(self) -> None:
        """Ensure the client is connected, raising HomeAssistantError on failure."""
        self._raise_if_connection_disabled()
        if self.client.is_connected:
            return
        # If a connect is already in-flight, await it instead of starting another
        if self._connect_task and not self._connect_task.done():
            await self._connect_task
        # The in-flight task may have connected us; only connect if it did not.
        if not self.client.is_connected:
            if not self._has_ble_device and not self._async_refresh_ble_device():
                raise HomeAssistantError(
                    translation_domain=DOMAIN,
                    translation_key="device_not_seen",
                    translation_placeholders={"address": self.address},
                )
            try:
                await self.client.connect()
            except (BleakError, TimeoutError) as err:
                # The raised error already reports this to the user.
                _LOGGER.debug(
                    "Failed to connect to Ooler %s", self.address, exc_info=True
                )
                raise HomeAssistantError(
                    translation_domain=DOMAIN,
                    translation_key="connect_failed",
                    translation_placeholders={"address": self.address},
                ) from err
            if not self.connection_enabled:
                # The Bluetooth Connection switch was turned off while this
                # connect was in flight. The switch wins.
                await self.client.stop()
                self._raise_if_connection_disabled()
            await self._async_post_connect()

    def _raise_if_connection_disabled(self) -> None:
        """Refuse to use the device while the connection switch is off."""
        if not self.connection_enabled:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="connection_disabled",
            )

    def _set_ble_device(self, ble_device: BLEDevice) -> None:
        """Hand the library the BLEDevice to connect through."""
        self.client.set_ble_device(ble_device)
        self._has_ble_device = True

    def _async_refresh_ble_device(self) -> bool:
        """Refresh the BLEDevice from the cache; false if there has never been one."""
        fresh_device = async_ble_device_from_address(
            self.hass, self.address, connectable=True
        )
        if fresh_device:
            self._set_ble_device(fresh_device)
        return self._has_ble_device

    async def _async_connect(self, *, stagger: bool = False) -> None:
        """Connect to the device, syncing settings on first connect."""
        try:
            if stagger:
                await asyncio.sleep(self._reconnect_delay)
                if not self.connection_enabled:
                    # Switched off, or unloaded, during the delay.
                    return
            await self.client.connect()
            if not self.connection_enabled:
                # Switched off, or unloaded, while connecting. Read the flag as
                # it is now, so that off-then-on leaves the connection up.
                await self.client.stop()
                return
            if (
                not self._unit_synced
                and self.client.state.temperature_unit != self._ha_unit
            ):
                _LOGGER.debug(
                    "Syncing Ooler temperature unit from %s to %s",
                    self.client.state.temperature_unit,
                    self._ha_unit,
                )
                try:
                    await self.client.set_temperature_unit(self._ha_unit)
                except DeviceOffError:
                    # Background sync with no user action to surface an error
                    # to; the device refuses writes while off, so retry the
                    # unit sync on a later connect while it is on.
                    _LOGGER.debug(
                        "Ooler %s is off; deferring temperature-unit sync",
                        self.address,
                    )
                else:
                    self._unit_synced = True
            else:
                self._unit_synced = True
            await self._async_post_connect()
        except (BleakError, TimeoutError) as err:
            if self._unavailable_logged:
                _LOGGER.debug(
                    "Failed to connect to Ooler %s", self.address, exc_info=True
                )
            else:
                _LOGGER.info(
                    "Ooler %s is unavailable: %s",
                    self.address,
                    str(err) or type(err).__name__,
                )
                self._unavailable_logged = True

    async def _async_post_connect(self) -> None:
        """Read sleep schedule and sync clock after connecting."""
        if self._unavailable_logged:
            _LOGGER.info("Ooler %s is available again", self.address)
            self._unavailable_logged = False
        try:
            schedule = await self.client.read_sleep_schedule()
            await self._async_set_cached_schedule(schedule)
            # Validate against device schedule if active, else cached schedule
            validate_against = (
                schedule if schedule.nights else self._cached_sleep_schedule or schedule
            )
            self._validate_active_saved_name(validate_against)
        except (BleakError, TimeoutError):
            _LOGGER.debug(
                "Failed to read sleep schedule from Ooler %s",
                self.address,
                exc_info=True,
            )
        except ValueError as err:
            # The library could not parse what the device holds. Nothing read
            # is kept, and the rest of the connect still runs.
            _LOGGER.warning(
                "Ooler %s returned a sleep schedule that could not be read: %s",
                self.address,
                err,
            )
        await self._async_sync_clock()
        self._async_notify_listeners()

    def _schedule_connect(self, *, stagger: bool = False) -> None:
        """Schedule a connection attempt if one isn't already running."""
        if self._connect_task and not self._connect_task.done():
            return
        if not self._has_ble_device:
            # Nothing to connect through yet. An advertisement or the periodic
            # check supplies the BLEDevice once an adapter sees the Ooler.
            if not self._unavailable_logged:
                _LOGGER.info(
                    "Ooler %s is unavailable: not yet seen by a Bluetooth adapter",
                    self.address,
                )
                self._unavailable_logged = True
            return
        self._connect_task = self.hass.async_create_task(
            self._async_connect(stagger=stagger)
        )

    @callback
    def _async_update_ble(
        self,
        service_info: BluetoothServiceInfoBleak,
        change: BluetoothChange,
    ) -> None:
        """Update from a BLE callback."""
        self._set_ble_device(service_info.device)
        if self.connection_enabled and not self.client.is_connected:
            self._schedule_connect()

    @callback
    def _async_on_state_change(self, *_args: object) -> None:
        """Handle library state change callback."""
        if self.connection_enabled and not self.client.is_connected:
            _LOGGER.debug("Ooler %s disconnected, scheduling reconnect", self.address)
            self._schedule_connect(stagger=True)
        self._async_notify_listeners()

    @callback
    def _async_on_connection_event(self, event: ConnectionEvent) -> None:
        """Handle library connection event callback."""
        _LOGGER.debug("Ooler %s: connection event %s", self.address, event.type.value)
        if event.type is ConnectionEventType.SUBSCRIPTION_MISMATCH:
            assert event.detail is not None
            fields = ", ".join(event.detail["fields"])
            _LOGGER.warning(
                "Ooler %s: poll detected missed notifications on %s",
                self.address,
                fields,
            )
            self._last_subscription_mismatch = {
                "timestamp": dt_util.now().isoformat(),
                "fields": event.detail["fields"],
            }
        elif event.type is ConnectionEventType.SUBSCRIPTION_RECOVERED:
            _LOGGER.info(
                "Ooler %s: re-subscribed after poll/state mismatch",
                self.address,
            )
        elif event.type is ConnectionEventType.FORCED_RECONNECT:
            assert event.detail is not None
            trigger = event.detail["trigger"]
            _LOGGER.info(
                "Ooler %s: forced reconnect triggered by %s",
                self.address,
                trigger,
            )
            self._forced_reconnect_counts[trigger] = (
                self._forced_reconnect_counts.get(trigger, 0) + 1
            )
        elif event.type is ConnectionEventType.SETPOINT_OVERRIDE_FIXED:
            # Sent only after the device was seen replacing the setpoint while
            # off. See CLAUDE.md "Setpoint-override firmware bug".
            assert event.detail is not None
            detail = event.detail
            attempt = detail["attempt"]
            self._setpoint_override_fix_attempts += 1
            restored = detail["restored"]
            escalation = (
                "" if attempt == 1 else f" (attempt {attempt} of the same incident)"
            )
            _LOGGER.info(
                "Ooler %s: device overrode the setpoint (%s° -> %s°) after "
                "powering off; restored your setpoint of %s°%s. A brief "
                "pump run and a temporary setpoint change in the device's "
                "history are from this, not from you.",
                self.address,
                detail["overrode"],
                detail["overrode_with"],
                restored,
                escalation,
            )
            self._last_setpoint_override_fixed = {
                "timestamp": dt_util.now().isoformat(),
                "overrode": detail["overrode"],
                "overrode_with": detail["overrode_with"],
                "restored": restored,
                "attempt": attempt,
            }
        elif event.type is ConnectionEventType.SETPOINT_OVERRIDE_UNFIXABLE:
            assert event.detail is not None
            attempts = event.detail["attempts"]
            self._setpoint_override_unfixables += 1
            now = dt_util.now()
            _LOGGER.warning(
                "Ooler %s: could not stop the device overriding the setpoint "
                "after %s attempts; the temperature you set is being discarded "
                "and automatic correction has given up until it settles",
                self.address,
                attempts,
            )
            self._last_setpoint_override_unfixable = {
                "timestamp": now.isoformat(),
                "attempts": attempts,
            }
            # Show the name the user sees on the device page (a rename writes
            # name_by_user; entry.title would go stale). Fall back to the MAC
            # if the registry entry isn't there yet — e.g. very early in setup.
            name = self.device_name
            # No recovery event exists, so this issue is cleared by hand via
            # Ignore; "since" lets a stale card read as past-tense, not "broken
            # now". Delete any prior entry first: HA keeps an Ignored issue's
            # dismissed_version across a re-raise, which would silently mute a
            # genuine recurrence — deleting drops that so a new episode always
            # notifies (and makes the card re-showable).
            issue_id = setpoint_override_issue_id(self.address)
            ir.async_delete_issue(self.hass, DOMAIN, issue_id)
            ir.async_create_issue(
                self.hass,
                DOMAIN,
                issue_id,
                is_fixable=False,
                severity=ir.IssueSeverity.WARNING,
                learn_more_url="https://github.com/PostLogical/ooler/issues",
                translation_key="setpoint_override_unfixable",
                translation_placeholders={
                    "name": name,
                    "address": self.address,
                    "since": now.strftime("%Y-%m-%d %H:%M %Z").strip(),
                },
            )
        elif event.type is ConnectionEventType.CLEAN_ASSERTED_WHILE_OFF:
            # A UV cycle that the power-off froze; it resumes at power-on.
            # Neither deep_clean nor uv_clean is set from it, so this counter is
            # the only trace, and it rides along in a diagnostics download.
            #
            # Counted, not accumulated: the library fires this on every poll for
            # as long as the condition holds, which can be hours. It logs its own
            # warning once per occurrence, then debug while it lasts.
            assert event.detail is not None
            self._clean_asserted_while_off_count += 1
            self._last_clean_asserted_while_off = {
                "timestamp": dt_util.now().isoformat(),
                "set_temperature": event.detail["set_temperature"],
            }

    @callback
    def _async_reconnect_check(self, _now: object = None) -> None:
        """Periodically attempt reconnection if disconnected."""
        if self.connection_enabled and not self.client.is_connected:
            self._async_refresh_ble_device()
            _LOGGER.debug("Periodic reconnect attempt for Ooler %s", self.address)
            self._schedule_connect(stagger=True)

    @callback
    def _async_poll_check(self, _now: object = None) -> None:
        """Periodically poll for water level and clean status."""
        if self.connection_enabled and self.client.is_connected:
            self.hass.async_create_task(self._async_poll())

    async def _async_poll(self) -> None:
        """Poll the device for current state."""
        try:
            await self.client.async_poll()
        except (BleakError, TimeoutError):
            _LOGGER.debug(
                "Periodic poll failed for Ooler %s", self.address, exc_info=True
            )

    async def _async_sync_clock(self) -> None:
        """Sync the device clock to HA's timezone."""
        try:
            await self.client.sync_clock(dt_util.now())
        except (BleakError, TimeoutError):
            _LOGGER.debug(
                "Failed to sync clock on Ooler %s", self.address, exc_info=True
            )

    @callback
    def _async_clock_sync_check(self, _now: object = None) -> None:
        """Periodically sync the device clock."""
        if self.connection_enabled and self.client.is_connected:
            self.hass.async_create_task(self._async_sync_clock())

    @property
    def last_subscription_mismatch(self) -> dict[str, Any] | None:
        """Return the most recent subscription mismatch info, if any."""
        return self._last_subscription_mismatch

    @property
    def forced_reconnect_counts(self) -> dict[str, int]:
        """Return forced reconnect counts by trigger."""
        return self._forced_reconnect_counts

    @property
    def setpoint_override_diagnostics(self) -> dict[str, Any]:
        """Return setpoint-override bug fix/unfixable metrics."""
        return {
            "fix_attempts": self._setpoint_override_fix_attempts,
            "unfixables": self._setpoint_override_unfixables,
            "last_fixed": self._last_setpoint_override_fixed,
            "last_unfixable": self._last_setpoint_override_unfixable,
        }

    @property
    def clean_asserted_while_off_diagnostics(self) -> dict[str, Any]:
        """Return metrics for CLEAN seen asserted on a powered-off device."""
        return {
            "count": self._clean_asserted_while_off_count,
            "last_seen": self._last_clean_asserted_while_off,
        }

    @property
    def sleep_schedule_active(self) -> bool:
        """Return whether a sleep schedule is active on the device."""
        schedule = self.client.sleep_schedule
        return schedule is not None and bool(schedule.nights)

    @property
    def cached_sleep_schedule(self) -> OolerSleepSchedule | None:
        """Return the cached sleep schedule for re-enabling."""
        return self._cached_sleep_schedule

    async def _async_set_cached_schedule(
        self, schedule: OolerSleepSchedule | None
    ) -> None:
        """Remember a schedule that is on the device, for the switch to restore."""
        if schedule is None or not schedule.nights:
            # An empty device is a schedule switched off, not a new schedule.
            return
        previous = self._cached_sleep_schedule
        self._cached_sleep_schedule = schedule
        # Compared by nights alone: the Ooler app bumps the device's sequence
        # counter on every session without changing the schedule.
        if previous is None or previous.nights != schedule.nights:
            await self._async_save_store()

    async def async_enable_sleep_schedule(self) -> None:
        """Re-enable the cached sleep schedule on the device."""
        if self._cached_sleep_schedule is None:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="no_cached_schedule",
            )
        await self.async_ensure_connected()
        with command_errors(self):
            await self.client.set_sleep_schedule(self._cached_sleep_schedule.nights)
        self._validate_active_saved_name(self._cached_sleep_schedule)
        self._async_notify_listeners()

    async def async_disable_sleep_schedule(self) -> None:
        """Disable the sleep schedule on the device, caching it first."""
        # Stored before the device is cleared, so the only copy is never the
        # one in memory.
        await self._async_set_cached_schedule(self.client.sleep_schedule)
        await self.async_ensure_connected()
        with command_errors(self):
            await self.client.clear_sleep_schedule()
        # Identify saved name from cache so dropdown shows what will re-enable
        self._active_saved_name = None
        if self._cached_sleep_schedule is not None:
            self._validate_active_saved_name(self._cached_sleep_schedule)
        self._async_notify_listeners()

    async def async_write_sleep_schedule(
        self, nights: list[SleepScheduleNight]
    ) -> None:
        """Write a sleep schedule to the device."""
        await self.async_ensure_connected()
        with command_errors(self):
            await self.client.set_sleep_schedule(nights)
        await self._async_set_cached_schedule(self.client.sleep_schedule)
        self._active_saved_name = None
        if self._cached_sleep_schedule is not None:
            self._validate_active_saved_name(self._cached_sleep_schedule)
        self._async_notify_listeners()

    # --- Schedule storage ---

    @property
    def saved_schedules(self) -> dict[str, OolerSleepSchedule]:
        """Return the saved schedules dictionary."""
        return self._saved_schedules

    @property
    def active_saved_name(self) -> str | None:
        """Return the name of the currently active saved schedule, if any."""
        return self._active_saved_name

    def _validate_active_saved_name(self, schedule: OolerSleepSchedule) -> None:
        """Clear active_saved_name if stale, or identify it from saved schedules."""
        if self._active_saved_name is not None:
            saved = self._saved_schedules.get(self._active_saved_name)
            if saved is None or saved.nights != schedule.nights:
                self._active_saved_name = None
            else:
                return
        # Try to identify which saved schedule matches the device schedule
        if not schedule.nights:
            return
        for name, saved in self._saved_schedules.items():
            if saved.nights == schedule.nights:
                self._active_saved_name = name
                return

    @property
    def tonight_schedule(self) -> SleepScheduleNight | None:
        """Return the schedule for tonight based on current day of week."""
        schedule = self.client.sleep_schedule
        if schedule is None or not schedule.nights:
            return None
        today = dt_util.now().weekday()  # 0=Monday, 6=Sunday
        for night in schedule.nights:
            if night.day == today:
                return night
        return None

    async def async_load_store(self) -> None:
        """Load saved schedules from persistent storage."""
        data = await self._store.async_load()
        if data is None:
            return
        for name, schedule_data in data.get("schedules", {}).items():
            self._saved_schedules[name] = _deserialize_schedule(schedule_data)
        # Absent from stores written before 2026.9.0b6.
        if (cached := data.get("cached_schedule")) is not None:
            self._cached_sleep_schedule = _deserialize_schedule(cached)

    async def _async_save_store(self) -> None:
        """Persist saved schedules to storage."""
        data: dict[str, Any] = {
            "schedules": {
                name: _serialize_schedule(schedule)
                for name, schedule in self._saved_schedules.items()
            },
            "cached_schedule": (
                _serialize_schedule(self._cached_sleep_schedule)
                if self._cached_sleep_schedule is not None
                else None
            ),
        }
        await self._store.async_save(data)

    async def async_save_schedule(self, name: str) -> None:
        """Save the current device schedule with a name."""
        schedule = self.client.sleep_schedule
        if schedule is None or not schedule.nights:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="no_active_schedule",
            )
        self._saved_schedules[name] = schedule
        self._active_saved_name = name
        await self._async_save_store()
        self._async_notify_listeners()

    async def async_delete_saved_schedule(self, name: str) -> None:
        """Delete a saved schedule by name."""
        if name not in self._saved_schedules:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="schedule_not_found",
                translation_placeholders={"name": name},
            )
        del self._saved_schedules[name]
        if self._active_saved_name == name:
            self._active_saved_name = None
        await self._async_save_store()
        self._async_notify_listeners()

    async def async_load_saved_schedule(self, name: str) -> None:
        """Load a saved schedule onto the device."""
        if name not in self._saved_schedules:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="schedule_not_found",
                translation_placeholders={"name": name},
            )
        schedule = self._saved_schedules[name]
        await self.async_ensure_connected()
        with command_errors(self):
            await self.client.set_sleep_schedule(schedule.nights)
        await self._async_set_cached_schedule(self.client.sleep_schedule)
        self._active_saved_name = name
        self._async_notify_listeners()

    async def _async_stop(self, _event: Event) -> None:
        """Close the connection on HA shutdown."""
        # Through async_stop, so that the disconnect does not schedule a
        # reconnect that Home Assistant would then wait for.
        await self.async_stop()
