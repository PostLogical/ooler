# Ooler Integration — Context for Claude Code

## Architecture

This is a Home Assistant custom component (`custom_components/ooler/`) that controls Ooler sleep system devices over Bluetooth Low Energy (BLE). It depends on the `ooler_ble_client` Python library (separate repo) for all BLE communication.

### Files

- `__init__.py` — Entry setup/unload. Creates `OolerCoordinator`, forwards platforms, registers/unregisters services. ~20 lines.
- `coordinator.py` — `OolerCoordinator` class. Manages BLE connection lifecycle, reconnection, polling, temperature unit sync, sleep schedule state, clock sync, and saved schedule persistence.
- `entity.py` — `OolerEntity` base class. Provides `device_info`, `available`, and listener registration shared by all entity platforms, plus `_device_command()`, which every entity write to the device goes through: it turns a `BleakError`/`TimeoutError` into the translated `command_failed` error (`command_errors` in `coordinator.py`, also used by the schedule writes) and re-broadcasts the entity's state.
- `climate.py` — Climate entity (thermostat control: power, temperature, fan mode).
- `sensor.py` — Two sensors: Water level (%) and Schedule Tonight (tonight's sleep schedule summary with detailed attributes; it also refreshes at local midnight, when "tonight" changes and the device reports nothing).
- `select.py` — Saved Schedule select entity. Lets users pick from named saved schedules to load onto the device.
- `switch.py` — Three switches: Deep Clean (start/cancel a deep clean), Sleep Schedule (toggle active schedule on/off with caching), and Bluetooth Connection (enable/disable auto-connect).
- `services.py` — Service handlers: `get_schedule`, `set_schedule`, `save_schedule`, `load_schedule`, `delete_schedule`. Targets (device, entity, area, floor, label) are resolved with HA's `async_extract_config_entry_ids`; write services apply to every targeted Ooler, `get_schedule` requires exactly one. `clean_service` is an entity service registered in `climate.py`.
- `services.yaml` — Service definitions for the UI.
- `config_flow.py` — Bluetooth discovery and GATT connection verification. There is no reconfigure flow: the entry holds no settings (HA's quality-scale rule exempts that case), and auto-reconnect already re-establishes the connection.
- `diagnostics.py` — Diagnostics platform including connection health metrics (subscription mismatches, forced reconnects).
- `const.py` — Constants and logger.

### Library boundary

The integration never touches BLE/GATT directly. All BLE operations go through `ooler_ble_client`:

- `client.connect()` / `client.stop()` — connection lifecycle
- `client.set_power()`, `client.set_temperature()`, `client.set_mode()`, `client.set_deep_clean()` — device commands
- `client.set_temperature_unit()` — toggle device display unit
- `client.async_poll()` — read all characteristics (also runs poll/state consistency detection)
- `client.register_callback()` — state change notifications
- `client.register_connection_event_callback()` — connection event notifications (mismatch, recovery, forced reconnect, setpoint override, clean-asserted-while-off)
- `client.set_ble_device()` — update the BLEDevice for proxy routing
- `client.read_sleep_schedule()` — read schedule from device (called once on connect)
- `client.set_sleep_schedule()` / `client.clear_sleep_schedule()` — write/clear schedule
- `client.sync_clock()` — sync device clock to HA timezone
- `client.state` — `OolerBLEState` with current device state. Mutated in place by both notifications and polls (>=1.1.0b15), so never keep a reference to compare against a later value; always read the live fields.
- `client.sleep_schedule` — `OolerSleepSchedule` with current schedule (read on connect only)
- `client.is_connected` — connection status

The library handles GATT retries, `establish_connection()` via `bleak_retry_connector`, notification subscriptions, poll/state consistency detection, and `_connect_lock` serialization internally.

## Connection management

### Reconnection paths

Three mechanisms ensure reconnection when `connection_enabled` is `True`:

1. **BLE advertisement callback** (`_async_update_ble`) — fires when HA's scanner sees the device. Updates the BLEDevice and schedules a connect if disconnected.
2. **Library disconnect callback** (`_async_on_state_change`) — fires immediately when the connection drops. Schedules a staggered reconnect.
3. **Periodic timer** (`_async_reconnect_check`) — fires every 60 seconds. Refreshes BLEDevice from HA cache and attempts reconnect if disconnected.

### Connect-failure logging

Auto-reconnect retries every 60 seconds while the device is unreachable, so `_async_connect` logs the first failure once at info (`_unavailable_logged`), logs later failures at debug, and logs once more when `_async_post_connect` runs after a successful connect. `async_ensure_connected` logs only at debug, because the `HomeAssistantError` it raises already reports the failure.

### No BLEDevice yet

The library cannot connect until it has been given a `BLEDevice`, and HA has none until a Bluetooth adapter has seen the Ooler (`_has_ble_device`). Until then `_schedule_connect()` does nothing beyond the log-once "unavailable" line, and `async_ensure_connected()` raises `device_not_seen`. An advertisement or the periodic check supplies the device.

### Connection deduplication

- `_schedule_connect()` checks `_connect_task.done()` to prevent duplicate tasks.
- `async_ensure_connected()` awaits any in-flight `_connect_task` before attempting its own connect.

### connection_enabled flag

- Set to `False` only by: the connection switch's `async_turn_off()` and `async_stop()` (teardown).
- Set to `True` only by: the connection switch's `async_turn_on()` and coordinator `__init__`.
- All reconnection paths check this flag before attempting to connect.
- `_async_connect` reads it again after the stagger delay and after `client.connect()` returns, and drops the connection if it is now `False`. It reads the current value, not a snapshot, so off-then-on leaves the connection up. In-flight connects are never cancelled.
- `async_ensure_connected()` raises `connection_disabled` while it is `False`: the switch is authoritative, and no service or entity action reconnects behind it.
- Accidental disconnects leave the flag `True`, so auto-reconnect handles them.

### Stagger delay

Reconnect delay is deterministic per device (derived from MAC address hash, 0.5-2s). Only applies to auto-reconnects (`stagger=True`), not initial connects or manual switch toggles.

### Unload ordering

`async_stop()` sets `connection_enabled = False` before calling `client.stop()`. This prevents the disconnect callback from scheduling a reconnect on the old coordinator during integration reload. The `EVENT_HOMEASSISTANT_STOP` handler (`_async_stop`) goes through `async_stop()` for the same reason: HA's Bluetooth manager is already shut down by then, so a reconnect could only fail, and the library's "already shutdown" backoff would hold up HA's shutdown for about 40 seconds.

`async_unload_entry()` calls `async_stop()` before `async_unload_platforms()` to give the BLE proxy time to tear down old GATT subscriptions before the new coordinator subscribes.

### BLE proxy resilience

The library's poll/state consistency detector (in `async_poll()`) compares fresh GATT reads against cached state on four notify-backed fields. It was built for ESPHome proxies dropping notification subscriptions without disconnecting, but before library 1.1.0b15 most mismatches were a false positive: a notification landing during the poll's reads was flagged and then overwritten by the poll's older value. b15 compares and applies each field right after its own read, so a mismatch now means the device changed a value without notifying it (a dropped subscription being one cause), or a rare millisecond race where a notification and a read response arrive together. Mismatches should be rare, and a forced reconnect (two polls in a row) is real evidence worth investigating. On mismatch:

1. **Tier 1**: Re-subscribe notifications on existing connection (`SUBSCRIPTION_MISMATCH` → `SUBSCRIPTION_RECOVERED`)
2. **Tier 2**: Full forced reconnect if next poll still shows mismatch (`FORCED_RECONNECT`)

The coordinator handles these via `_async_on_connection_event()` and tracks them in diagnostics (`_last_subscription_mismatch`, `_forced_reconnect_counts`).

## Temperature unit sync

The Ooler's display temperature unit is synced to match HA's unit system on first connect only (`_unit_synced` flag). The GATT characteristic for set_temperature is always stored in Fahrenheit internally; the library converts based on the display unit setting.

## Sleep schedules

### Device model

The device stores one active schedule as a flat list of `(minute_of_week, temp_f)` events. The library parses these into `OolerSleepSchedule` with `list[SleepScheduleNight]`, each night having optional `WarmWake`.

### Integration behavior

- Schedule is read once on connect (`_async_post_connect`) — not polled, since only one BLE client connects at a time.
- Sleep Schedule switch: toggle caches the schedule on disable (`clear_sleep_schedule`), restores on enable (`set_sleep_schedule`). The cached schedule is also written to the store (`cached_schedule`), before the device is cleared, so a disabled schedule survives a restart. It never expires and is replaced by the next non-empty schedule to reach the device (a write from HA, or one found on connect). Schedules are compared by `nights` only — the Ooler app bumps `seq` every session without changing the schedule.
- `set_schedule` rejects any temperature outside 54-116/45/120 before it reaches the library, which does no range check of its own: 0 is the wire format's OFF, 254 the warm-wake marker, 255 "unused". `load_schedule` and saved schedules are not re-validated.
- Saved schedules are stored per-device in `homeassistant.helpers.storage.Store` and persist across restarts.
- Clock is synced to HA timezone on connect and every 4 hours (`CLOCK_SYNC_INTERVAL`).

### App compatibility

The Ooler app does not read schedule state from the device; it assumes it is the sole arbiter. Schedules with per-night variation (different temps on different days) work with the device but the app may not display them correctly.

## Deep clean vs. UV clean

The device's `CLEAN` characteristic carries **two** states, which the library splits (rules below are as of 1.1.0b16):

- `state.deep_clean` — the ~45 minute cycle a person starts (`set_deep_clean(True)`, or the vendor app). It forces `SET_TEMP` to 75F, ends by powering the unit off, and is the one that arms the setpoint-override bug. Only a client can start one and the device takes one connection, so a bit that comes on while we are connected is the UV cycle unless we started a clean.
- `state.deep_clean_uncertain` — `deep_clean` is true but it may be the UV cycle: the bit was already on at 75F at a connection's first poll, or a start or cancel failed. It settles when the bit clears, the unit powers off, or the bit has been on for 10 minutes on one connection (then a certain deep clean). The label is deliberately not carried across reconnects.
- `state.uv_clean` — a cycle the device runs by itself: ~3-5 minutes once per hour of runtime, only while powered, with no client involvement and no way to start or stop it. **There is no setter and there will not be one.** The *name* is an inference: the Ooler manual describes an automatic "integrated water treatment system, which includes a UV light", which fits. What the unit physically does during the window is **not established** — do not write user-facing copy that claims it (e.g. that cooling pauses). The timing, the power gate and the absence of a forced setpoint are measured; the identification is not.

Both read false when `CLEAN` is asserted on a **powered-off** unit. That is a UV cycle frozen by the power-off; it resumes at power-on. It emits `CLEAN_ASSERTED_WHILE_OFF` on every poll while it holds, which the coordinator **counts** (never accumulates) under the `clean_asserted_while_off` diagnostics key — the only durable trace, since neither state field records it.

Integration notes:

- The Deep Clean switch binds to `deep_clean` / `set_deep_clean`, and reads unknown while `deep_clean_uncertain` is true. HA's default toggle treats unknown as off and would start a clean, so `async_toggle` is overridden to cancel instead.
- Its `unique_id` is still `{address}_cleaning_binary_sensor`. Do not change it — that would orphan every existing entity.
- `uv_clean` is deliberately **not** exposed as an entity. It is not actionable, not controllable, and an hourly-toggling entity is noise; it lives in the state object and diagnostics only. The README explains the cycle to users instead.
- `set_deep_clean(False)` on a powered-off unit raises `DeviceOffError` → `ServiceValidationError` (`set_deep_clean_while_off`), same pattern as `set_temperature` / `set_mode`.
- The `ooler.clean_service` service id is unchanged even though it now says "deep clean" — renaming it would silently break users' automations at runtime.
- Do not infer clean state in the integration, e.g. by remembering that HA started a clean across a reconnect. Unknown is the correct answer there.

Full evidence for the split: `notes/ooler_clean_flag_20260905/`. Integration-side design decisions: `notes/clean_split_integration_reply.md`.

## Setpoint-override firmware bug

Some Ooler units have a firmware fault: after a **deep clean cycle runs to completion**, the device discards the user's setpoint and reverts to an older stored value shortly after it next powers off. The library detects and corrects this, surfacing it through connection events.

### Library behavior

- When the device changes the setpoint within 2 minutes of an ordinary power-off, the library runs a **0-second clean auto-fix** (power on → clean → re-write setpoint → power off) and emits `SETPOINT_OVERRIDE_FIXED`; if it keeps happening after three attempts it emits `SETPOINT_OVERRIDE_UNFIXABLE`.
- It restores the setpoint the unit was running at when it powered off, so `restored` always equals `overrode`.
- A power-off that ends a deep clean, or closely follows a cancel, is not watched: the setpoint moving off the forced 75F is expected there. The device overrides on every power-off, so a later one catches it. `fix_attempts` therefore counts observed overrides, not completed deep cleans.

### Integration behavior

- `_async_on_connection_event` (coordinator) handles both events: logs an info line on `SETPOINT_OVERRIDE_FIXED`, tracks counts/last-seen under the `setpoint_override` diagnostics key, and on `SETPOINT_OVERRIDE_UNFIXABLE` raises a device-named repair issue.
- The repair issue is deleted before it is (re)created (`async_delete_issue` → `async_create_issue`) so an *Ignored* card re-notifies on the next recurrence; its link rides on `learn_more_url`, not in the translated description (hassfest forbids URLs in translation strings).
- The integration makes no device-state judgment of its own here — it only reacts to the library's events.

## Testing

- 329 tests, 100% coverage required (`pyproject.toml` fail-under=100)
- Tests use `MagicMock`/`AsyncMock` for the library client
- `make_mock_hass()` closes coroutines passed to `async_create_task` to prevent unawaited coroutine warnings
- `make_coordinator()` in `test_coordinator.py` mocks the store and defaults to a device that a Bluetooth adapter has already seen (`has_ble_device=True`)
- Run: `pytest tests/ --cov=custom_components/ooler --cov-report=term-missing`
- CI runs the tests twice: `Tests` on HA 2026.2.3 / Python 3.13 (`requirements.txt`, the oldest version supported in `hacs.json`), and `Tests (latest HA)` on Python 3.14 (`requirements_latest_ha.txt`, using `pytest-homeassistant`). Tests must pass on both. Never install both test packages in one environment.

## Known gotchas

- **ESP32 proxy slots**: Each Ooler uses 4 BLE notification slots. ESPHome provides 12; raw ESP-IDF provides 9. Multiple BLE devices on one proxy can exhaust slots.
- **Single BLE connection**: The Ooler only supports one active BLE connection. The Ooler app and HA cannot connect simultaneously.
- **Water level sensor**: Reports only 1%, 50%, or 100% — a very rough estimate. The library (>=1.1.0b10) filters a placeholder `0` the firmware reports on ~1% of connects before it has a real value; `WATER_LEVEL_RANGE`/`ACTUAL_TEMP_RANGE_*` in the library's const gate these.
- **Temperature range**: Valid temps are 54-116F, plus special values 45 (LO) and 120 (HI).
