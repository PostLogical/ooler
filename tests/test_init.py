"""Tests for the Ooler integration setup."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir

from custom_components.ooler import (
    PLATFORMS,
    OolerConfigEntry,
    async_remove_entry,
    async_setup_entry,
    async_unload_entry,
)
from custom_components.ooler.const import DOMAIN

from .conftest import OOLER_ADDRESS, OOLER_NAME


def test_platforms() -> None:
    """Test platform list is correct."""
    assert Platform.CLIMATE in PLATFORMS
    assert Platform.SELECT in PLATFORMS
    assert Platform.SENSOR in PLATFORMS
    assert Platform.SWITCH in PLATFORMS


async def test_setup_entry() -> None:
    """Test async_setup_entry creates coordinator and forwards platforms."""
    hass = MagicMock(spec=HomeAssistant)
    hass.config_entries = MagicMock()
    hass.config_entries.async_forward_entry_setups = AsyncMock()

    mock_coordinator = MagicMock()
    mock_coordinator.async_start = AsyncMock(return_value=[lambda: None])

    entry = MagicMock(spec=OolerConfigEntry)
    entry.unique_id = OOLER_ADDRESS
    entry.data = {"model": OOLER_NAME}
    entry.async_on_unload = MagicMock()

    with (
        patch(
            "custom_components.ooler.OolerCoordinator",
            return_value=mock_coordinator,
        ),
        patch(
            "custom_components.ooler.async_register_services",
        ) as mock_register,
    ):
        result = await async_setup_entry(hass, entry)

    assert result is True
    assert entry.runtime_data == mock_coordinator
    hass.config_entries.async_forward_entry_setups.assert_called_once()
    entry.async_on_unload.assert_called()
    mock_register.assert_called_once_with(hass)


async def test_unload_entry() -> None:
    """Test async_unload_entry stops coordinator and unregisters services."""
    hass = MagicMock(spec=HomeAssistant)
    hass.config_entries = MagicMock()
    hass.config_entries.async_unload_platforms = AsyncMock(return_value=True)
    hass.config_entries.async_entries = MagicMock(return_value=[])

    mock_coordinator = MagicMock()
    mock_coordinator.async_stop = AsyncMock()

    entry = MagicMock(spec=OolerConfigEntry)
    entry.entry_id = "test_entry_id"
    entry.runtime_data = mock_coordinator

    with patch(
        "custom_components.ooler.async_unregister_services",
    ) as mock_unregister:
        result = await async_unload_entry(hass, entry)

    assert result is True
    mock_coordinator.async_stop.assert_called_once()
    mock_unregister.assert_called_once_with(hass)


async def test_unload_entry_keeps_services_with_remaining() -> None:
    """Test unload doesn't unregister services when other entries remain."""
    hass = MagicMock(spec=HomeAssistant)
    hass.config_entries = MagicMock()
    hass.config_entries.async_unload_platforms = AsyncMock(return_value=True)

    other_entry = MagicMock()
    other_entry.entry_id = "other_entry_id"
    hass.config_entries.async_entries = MagicMock(return_value=[other_entry])

    mock_coordinator = MagicMock()
    mock_coordinator.async_stop = AsyncMock()

    entry = MagicMock(spec=OolerConfigEntry)
    entry.entry_id = "test_entry_id"
    entry.runtime_data = mock_coordinator

    with patch(
        "custom_components.ooler.async_unregister_services",
    ) as mock_unregister:
        result = await async_unload_entry(hass, entry)

    assert result is True
    mock_unregister.assert_not_called()


async def test_unload_entry_failure() -> None:
    """Test async_unload_entry still stops coordinator on platform unload failure."""
    hass = MagicMock(spec=HomeAssistant)
    hass.config_entries = MagicMock()
    hass.config_entries.async_unload_platforms = AsyncMock(return_value=False)

    mock_coordinator = MagicMock()
    mock_coordinator.async_stop = AsyncMock()

    entry = MagicMock(spec=OolerConfigEntry)
    entry.entry_id = "test_entry_id"
    entry.runtime_data = mock_coordinator

    with patch(
        "custom_components.ooler.async_unregister_services",
    ) as mock_unregister:
        result = await async_unload_entry(hass, entry)

    assert result is False
    mock_coordinator.async_stop.assert_called_once()
    mock_unregister.assert_not_called()


async def test_remove_entry_clears_repair_issue(hass: HomeAssistant) -> None:
    """Test removing an entry deletes its setpoint-override repair issue."""
    issue_id = f"setpoint_override_{OOLER_ADDRESS}"
    ir.async_create_issue(
        hass,
        DOMAIN,
        issue_id,
        is_fixable=False,
        severity=ir.IssueSeverity.WARNING,
        translation_key="setpoint_override_unfixable",
    )
    entry = MagicMock(spec=OolerConfigEntry)
    entry.unique_id = OOLER_ADDRESS

    await async_remove_entry(hass, entry)

    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is None


async def test_remove_entry_without_unique_id(hass: HomeAssistant) -> None:
    """Test removing an entry with no address does nothing."""
    entry = MagicMock(spec=OolerConfigEntry)
    entry.unique_id = None

    await async_remove_entry(hass, entry)
