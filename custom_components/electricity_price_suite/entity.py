"""Shared sensor lifecycle and update helpers."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from homeassistant.components.sensor import SensorEntity
from homeassistant.core import callback
from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo

from .const import DOMAIN

if TYPE_CHECKING:
    from .logger_runtime import ProfileLoggerRuntime
    from .runtime import TimelineRuntime


class BaseSuiteEntity(SensorEntity):
    _attr_has_entity_name = True
    _diagnostic_timestamps: frozenset[str] = frozenset()

    def __init__(self, runtime: TimelineRuntime) -> None:
        self.runtime = runtime
        self._last_published_state: tuple[bool, Any, dict[str, Any]] | None = None
        self._last_available: bool | None = None

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self._last_available = self.available

    @property
    def availability_changed(self) -> bool:
        return self._last_available is not None and self.available != self._last_available

    @callback
    def async_write_if_changed(self) -> None:
        if self.hass is None:
            return
        attributes = {
            key: value
            for key, value in (self.extra_state_attributes or {}).items()
            if key not in self._diagnostic_timestamps
        }
        if "source_health" in attributes:
            # The store updates check times in place, even when provider health is stable.
            attributes["source_health"] = {
                source: {key: value for key, value in health.items() if key != "updated_at"}
                for source, health in attributes["source_health"].items()
            }
        if (last_reset := self.last_reset) is not None:
            attributes["last_reset"] = last_reset
        state = (self.available, self.native_value, attributes)
        if state != self._last_published_state:
            self.async_write_ha_state()
            self._last_published_state = state
            self._last_available = state[0]

    @property
    def device_info(self) -> dict[str, Any]:
        return self.runtime.build_device_info()


class LoggerBaseSensor(SensorEntity):
    _attr_has_entity_name = True

    def __init__(self, runtime: ProfileLoggerRuntime) -> None:
        self.runtime = runtime

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.async_on_remove(self.runtime.add_state_listener(self._handle_runtime_update))

    @callback
    def _handle_runtime_update(self) -> None:
        self.async_write_ha_state()

    @property
    def device_info(self) -> DeviceInfo:
        return DeviceInfo(
            identifiers={(DOMAIN, self.runtime.entry.entry_id)},
            name=self.runtime.name,
            manufacturer="Electricity Price Suite",
            model="Consumption Profile Logger",
            entry_type=DeviceEntryType.SERVICE,
        )
