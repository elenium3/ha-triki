"""Home Assistant's test helpers, from whichever package this core has.

Home Assistant 2026.11 and newer ship `pytest-homeassistant`. The oldest supported
core predates it and only has its predecessor, `pytest-homeassistant-custom-component`,
which got no release after 2026.10. Tests import the helpers from here.
"""

try:
    from pytest_homeassistant.common import (
        MockConfigEntry,
        async_capture_events,
        async_fire_time_changed,
        async_get_device_automations,
        async_mock_service,
        mock_restore_cache,
        mock_restore_cache_with_extra_data,
    )
    from pytest_homeassistant.components.diagnostics import get_diagnostics_for_config_entry
    from pytest_homeassistant.typing import ClientSessionGenerator
except ModuleNotFoundError as err:
    if err.name != "pytest_homeassistant":
        raise
    from pytest_homeassistant_custom_component.common import (
        MockConfigEntry,
        async_capture_events,
        async_fire_time_changed,
        async_get_device_automations,
        async_mock_service,
        mock_restore_cache,
        mock_restore_cache_with_extra_data,
    )
    from pytest_homeassistant_custom_component.components.diagnostics import (
        get_diagnostics_for_config_entry,
    )
    from pytest_homeassistant_custom_component.typing import ClientSessionGenerator

__all__ = [
    "ClientSessionGenerator",
    "MockConfigEntry",
    "async_capture_events",
    "async_fire_time_changed",
    "async_get_device_automations",
    "async_mock_service",
    "get_diagnostics_for_config_entry",
    "mock_restore_cache",
    "mock_restore_cache_with_extra_data",
]
