"""Sensor entities for electricity_price_suite."""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal, ROUND_HALF_UP
from typing import Any

from homeassistant.components.sensor import SensorDeviceClass, SensorEntity, SensorStateClass
from homeassistant.const import UnitOfEnergy
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.restore_state import RestoreEntity

from . import EPSConfigEntry
from .const import DOMAIN, MONTHLY_TOTAL_METRICS
from .entity import BaseSuiteEntity, LoggerBaseSensor
from .logger_runtime import ProfileLoggerRuntime
from .runtime import TimelineRuntime
from .time_utils import parse_iso_aware

PARALLEL_UPDATES = 0

_CENTS_PER_UNIT = 100

_HISTORICAL_CONSUMPTION_METRICS = (
    "consumption_yesterday_kwh", "cost_yesterday", "cost_yesterday_incl_basic_fee",
    "avg_paid_price_yesterday", "cost_last_month", "cost_last_month_incl_basic_fee",
    "avg_paid_price_last_month",
)

_CURRENCY_ICON_CODES = {
    "aud", "brl", "cad", "chf", "cny", "czk", "dkk", "eur", "gbp", "hkd", "inr", "jpy", "nok", "nzd", "pln", "rub", "sek", "sgd", "try", "usd",
}

_CONSUMPTION_SENSOR_SPECS: tuple[dict[str, str], ...] = (
    {"key": "consumption_today_kwh", "translation_key": "consumption_today", "kind": "energy"},
    {"key": "consumption_current_hour_kwh", "translation_key": "consumption_current_hour", "kind": "energy"},
    {"key": "consumption_month_kwh", "translation_key": "consumption_month", "kind": "energy"},
    {"key": "consumption_yesterday_kwh", "translation_key": "consumption_yesterday", "kind": "energy"},
    {"key": "avg_power_24h_w", "translation_key": "avg_power_24h", "kind": "power"},
    {"key": "max_power_24h_w", "translation_key": "max_power_24h", "kind": "power"},
    {"key": "min_power_24h_w", "translation_key": "min_power_24h", "kind": "power"},
    {"key": "cost_today", "translation_key": "cost_today", "kind": "money"},
    {"key": "cost_month", "translation_key": "cost_month", "kind": "money"},
    {"key": "cost_yesterday", "translation_key": "cost_yesterday", "kind": "money"},
    {"key": "cost_today_incl_basic_fee", "translation_key": "cost_today_incl_basic_fee", "kind": "money"},
    {"key": "cost_month_incl_basic_fee", "translation_key": "cost_month_incl_basic_fee", "kind": "money"},
    {"key": "cost_yesterday_incl_basic_fee", "translation_key": "cost_yesterday_incl_basic_fee", "kind": "money"},
    {"key": "avg_paid_price_today", "translation_key": "avg_paid_price_today", "kind": "price"},
    {"key": "avg_paid_price_month", "translation_key": "avg_paid_price_month", "kind": "price"},
    {"key": "avg_paid_price_yesterday", "translation_key": "avg_paid_price_yesterday", "kind": "price"},
    {"key": "avg_paid_price_last_month", "translation_key": "avg_paid_price_last_month", "kind": "price"},
    {"key": "cost_last_month", "translation_key": "cost_last_month", "kind": "money"},
    {"key": "cost_last_month_incl_basic_fee", "translation_key": "cost_last_month_incl_basic_fee", "kind": "money"},
)


def _currency_mdi_icon(currency_code: str | None) -> str:
    code = str(currency_code or "").strip().lower()
    return f"mdi:currency-{code}" if code in _CURRENCY_ICON_CODES else "mdi:currency-usd"


def _round_published_cost(value: float | None) -> float | None:
    if value is None:
        return None
    amount = Decimal(str(value))
    if not amount.is_finite():
        return None
    cents = (amount * _CENTS_PER_UNIT).to_integral_value(rounding=ROUND_HALF_UP)
    return float(cents / _CENTS_PER_UNIT) or 0.0


async def async_setup_entry(hass: HomeAssistant, entry: EPSConfigEntry, async_add_entities: AddEntitiesCallback) -> None:
    runtime = entry.runtime_data
    if isinstance(runtime, ProfileLoggerRuntime):
        await _async_setup_logger_entry(runtime, async_add_entities)
        return
    await _async_setup_timeline_entry(runtime, async_add_entities)


async def _async_setup_timeline_entry(runtime: TimelineRuntime, async_add_entities: AddEntitiesCallback) -> None:
    runtime.register_add_entities(async_add_entities)
    registry = er.async_get(runtime.hass)
    timeline = TimelineSensor(runtime)
    entities: list[SensorEntity] = [timeline]
    status_sensor = TimelineStatusSensor(runtime)
    entities.append(status_sensor)
    runtime.status_sensor = status_sensor
    current_price = CurrentPriceSensor(runtime)
    entities.append(current_price)
    runtime.current_price_sensor = current_price
    current_market_price = CurrentMarketPriceSensor(runtime)
    entities.append(current_market_price)
    runtime.current_market_price_sensor = current_market_price
    for legacy_metric in ("avg_power_today_w", "max_power_today_w", "min_power_today_w"):
        unique_id = f"{runtime.entry.entry_id}_{legacy_metric}"
        stale_entity_id = registry.async_get_entity_id("sensor", DOMAIN, unique_id)
        if stale_entity_id:
            registry.async_remove(stale_entity_id)
    if runtime.has_consumption_tracking:
        for spec in _CONSUMPTION_SENSOR_SPECS:
            sensor = TimelineConsumptionSensor(runtime, spec["key"], spec["translation_key"], spec["kind"])
            runtime.consumption_sensors[spec["key"]] = sensor
            entities.append(sensor)
    else:
        for spec in _CONSUMPTION_SENSOR_SPECS:
            unique_id = f"{runtime.entry.entry_id}_{spec['key']}"
            stale_entity_id = registry.async_get_entity_id("sensor", DOMAIN, unique_id)
            if stale_entity_id:
                registry.async_remove(stale_entity_id)
    plan_entities: list[SensorEntity] = []
    for plan_key, payload in runtime.store.get_plans().items():
        sensor = PlanSensor(runtime, plan_key, payload)
        runtime.plan_sensors[plan_key] = sensor
        plan_entities.append(sensor)
    async_add_entities([*entities, *plan_entities])
    runtime.timeline_sensor = timeline


async def _async_setup_logger_entry(runtime: ProfileLoggerRuntime, async_add_entities: AddEntitiesCallback) -> None:
    created_programs: set[str] = set()
    program_entities: dict[str, LoggerProfileSensor] = {}
    entities: list[SensorEntity] = [LoggerMetaSensor(runtime)]
    for program_key in runtime.program_keys:
        entity = LoggerProfileSensor(runtime, program_key)
        entities.append(entity)
        program_entities[program_key] = entity
        created_programs.add(program_key)
    async_add_entities(entities)

    @callback
    def async_handle_new_program(program_key: str) -> None:
        if program_key in created_programs:
            return
        created_programs.add(program_key)
        entity = LoggerProfileSensor(runtime, program_key)
        program_entities[program_key] = entity
        async_add_entities([entity])

    @callback
    def async_handle_removed_program(program_key: str) -> None:
        created_programs.discard(program_key)
        entity = program_entities.pop(program_key, None)
        if entity is not None:
            runtime.entry.async_create_task(runtime.hass, entity.async_remove(), "Remove EPS program sensor")

    runtime.entry.async_on_unload(runtime.add_program_listener(async_handle_new_program))
    runtime.entry.async_on_unload(runtime.add_program_removed_listener(async_handle_removed_program))


class TimelineSensor(BaseSuiteEntity):
    _attr_should_poll = False
    _attr_translation_key = "pricing_meta"
    _attr_icon = "mdi:cash"
    _diagnostic_timestamps = frozenset({"updated_at", "last_primary_refresh_at", "last_source_chain_fetch_at"})
    _unrecorded_attributes = _diagnostic_timestamps | {"data", "source_health"}

    def __init__(self, runtime: TimelineRuntime) -> None:
        super().__init__(runtime)
        self._attr_unique_id = f"{runtime.entry.entry_id}_pricing_meta"
        self._attr_native_unit_of_measurement = f"{runtime.currency}/kWh"
        self.entity_id = runtime.timeline_entity_id

    @property
    def native_value(self):
        return self.runtime.latest_stats.state

    @property
    def available(self) -> bool:
        return self.runtime.price_data_available

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return self.runtime.latest_stats.attributes


class PlanSensor(BaseSuiteEntity, RestoreEntity):
    _attr_should_poll = False
    _attr_device_class = SensorDeviceClass.TIMESTAMP
    _attr_icon = "mdi:clock-time-three"
    _diagnostic_timestamps = frozenset({"computed_at"})
    _unrecorded_attributes = _diagnostic_timestamps

    def __init__(self, runtime: TimelineRuntime, plan_key: str, payload: dict[str, Any] | None) -> None:
        super().__init__(runtime)
        self._plan_key = plan_key
        self._payload = payload or {}
        device_name = str(self._payload.get("device_name", ""))
        planner_slug = str(self._payload.get("planner_slug", "planner"))
        device_slug = str(self._payload.get("device_slug", "device"))
        self._attr_name = device_name
        self._attr_unique_id = f"{runtime.entry.entry_id}_plan_{plan_key}"
        self.entity_id = self.runtime.plan_entity_id(planner_slug, device_slug)

    @property
    def native_value(self):
        raw = self._payload.get("best_start")
        if not raw:
            return None
        return parse_iso_aware(raw)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        attributes = dict(self._payload)
        if "best_cost" in attributes:
            attributes["best_cost"] = _round_published_cost(attributes["best_cost"])
        return attributes

    @property
    def device_info(self) -> dict[str, Any]:
        planner_name = str(self._payload.get("planner_name", ""))
        planner_slug = str(self._payload.get("planner_slug", ""))
        return self.runtime.build_plan_device_info(planner_name, planner_slug)

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        if self._payload:
            return
        if old_state := await self.async_get_last_state():
            attrs = dict(old_state.attributes)
            if attrs:
                self._payload = attrs

    def async_update_from_payload(self, payload: dict[str, Any]) -> None:
        self._payload = payload
        self.async_write_if_changed()


class CurrentPriceSensor(BaseSuiteEntity):
    _attr_should_poll = False
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_translation_key = "current_price"

    def __init__(self, runtime: TimelineRuntime) -> None:
        super().__init__(runtime)
        self._attr_unique_id = f"{runtime.entry.entry_id}_current_price"
        self.entity_id = f"sensor.{runtime.timeline_slug}_current_price"
        self._attr_native_unit_of_measurement = f"{runtime.currency}/kWh"

    @property
    def icon(self) -> str:
        return _currency_mdi_icon(self.runtime.currency)

    @property
    def native_value(self):
        return self.runtime.latest_stats.current_price

    @property
    def available(self) -> bool:
        return self.runtime.price_data_available

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return {"start_time": self.runtime.latest_stats.current_price_start_time, "currency": self.runtime.currency}


class CurrentMarketPriceSensor(BaseSuiteEntity):
    _attr_should_poll = False
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_translation_key = "current_market_price"

    def __init__(self, runtime: TimelineRuntime) -> None:
        super().__init__(runtime)
        self._attr_unique_id = f"{runtime.entry.entry_id}_current_market_price"
        self.entity_id = f"sensor.{runtime.timeline_slug}_current_market_price"
        self._attr_native_unit_of_measurement = f"{runtime.currency}/kWh"

    @property
    def icon(self) -> str:
        return "mdi:chart-line"

    @property
    def native_value(self):
        return self.runtime.latest_stats.current_market_price

    @property
    def available(self) -> bool:
        return self.runtime.price_data_available

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return {
            "start_time": self.runtime.latest_stats.current_market_price_start_time,
            "currency": self.runtime.currency,
        }


class TimelineConsumptionSensor(BaseSuiteEntity):
    _attr_should_poll = False
    _attr_suggested_display_precision = 4

    def __init__(self, runtime: TimelineRuntime, metric_key: str, translation_key: str, kind: str) -> None:
        super().__init__(runtime)
        self.metric_key = metric_key
        self._round_cost = kind in {"money", "price"}
        if self._round_cost:
            self._attr_suggested_display_precision = 2
        self._attr_translation_key = translation_key
        self._attr_unique_id = f"{runtime.entry.entry_id}_{metric_key}"
        self.entity_id = runtime.consumption_entity_id(metric_key)
        if metric_key in MONTHLY_TOTAL_METRICS:
            self._attr_state_class = SensorStateClass.TOTAL
        elif metric_key == "avg_paid_price_today":
            self._attr_state_class = SensorStateClass.MEASUREMENT
        if kind == "energy":
            self._attr_device_class = SensorDeviceClass.ENERGY
            self._attr_native_unit_of_measurement = UnitOfEnergy.KILO_WATT_HOUR
            self._attr_icon = "mdi:lightning-bolt"
        elif kind == "power":
            self._attr_device_class = SensorDeviceClass.POWER
            self._attr_native_unit_of_measurement = "W"
            self._attr_icon = "mdi:flash"
        elif kind == "money":
            self._attr_device_class = SensorDeviceClass.MONETARY
            self._attr_native_unit_of_measurement = runtime.currency
            self._attr_icon = _currency_mdi_icon(runtime.currency)
        else:
            self._attr_native_unit_of_measurement = f"{runtime.currency}/kWh"
            self._attr_icon = _currency_mdi_icon(runtime.currency)

    @property
    def native_value(self):
        value = self.runtime.latest_consumption_metrics.get(self.metric_key)
        return _round_published_cost(value) if self._round_cost else value

    @property
    def last_reset(self) -> datetime | None:
        if self.metric_key in MONTHLY_TOTAL_METRICS:
            # Use the month of the published value, not the current wall-clock month.
            return self.runtime.latest_consumption_metrics.get("month_started_at")
        return None

    @property
    def available(self) -> bool:
        if self.metric_key in _HISTORICAL_CONSUMPTION_METRICS:
            return True
        if self.metric_key.startswith(("cost_", "avg_paid_price_")) and not self.runtime.price_data_available:
            return False
        return self.runtime.meter_available

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        attrs = {
            "consumption_energy_entity": self.runtime.latest_consumption_metrics.get("consumption_energy_entity"),
        }
        if self.metric_key in {
            "avg_paid_price_today",
            "avg_paid_price_yesterday",
            "avg_paid_price_month",
            "avg_paid_price_last_month",
        }:
            attrs["avg_price_include_basic_fee"] = self.runtime.latest_consumption_metrics.get(
                "avg_price_include_basic_fee"
            )
        if self.metric_key in {
            "cost_today_incl_basic_fee",
            "cost_month_incl_basic_fee",
            "cost_yesterday_incl_basic_fee",
            "cost_last_month_incl_basic_fee",
        }:
            attrs["fixed_fee_monthly_amount"] = self.runtime.latest_consumption_metrics.get(
                "fixed_fee_monthly_amount"
            )
            attrs["fixed_fee_daily_amount"] = self.runtime.latest_consumption_metrics.get(
                "fixed_fee_daily_amount"
            )
            attrs["fixed_fee_tax_percent"] = self.runtime.latest_consumption_metrics.get(
                "fixed_fee_tax_percent"
            )
            attrs["fixed_fee_values_include_tax"] = self.runtime.latest_consumption_metrics.get(
                "fixed_fee_values_include_tax"
            )
            attrs["current_month_fixed_fee_mode"] = self.runtime.latest_consumption_metrics.get(
                "current_month_fixed_fee_mode"
            )
        return attrs


class TimelineStatusSensor(BaseSuiteEntity):
    _attr_should_poll = False
    _attr_translation_key = "status"
    _attr_icon = "mdi:information"
    _diagnostic_timestamps = frozenset({"last_source_chain_fetch_at"})
    _unrecorded_attributes = _diagnostic_timestamps

    def __init__(self, runtime: TimelineRuntime) -> None:
        super().__init__(runtime)
        self._attr_unique_id = f"{runtime.entry.entry_id}_status"
        self.entity_id = runtime.status_entity_id

    @property
    def native_value(self):
        return self.runtime.latest_stats.status

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return {
            "status_values": [
                "no_data",
                "today_only",
                "today_and_tomorrow_preview",
                "tomorrow_only",
                "tomorrow_not_from_provider_1",
                "today_and_tomorrow",
            ],
            "today_rows": self.runtime.latest_stats.attributes.get("today_rows", 0),
            "tomorrow_rows": self.runtime.latest_stats.attributes.get("tomorrow_rows", 0),
            "last_source_chain_fetch_at": self.runtime.latest_stats.attributes.get("last_source_chain_fetch_at"),
        }


class LoggerMetaSensor(LoggerBaseSensor):
    _attr_should_poll = False
    _attr_icon = "mdi:chart-timeline-variant-shimmer"

    def __init__(self, runtime: ProfileLoggerRuntime) -> None:
        super().__init__(runtime)
        self._attr_unique_id = f"{runtime.entry.entry_id}_profile_logger_meta"
        self._attr_name = None
        self.entity_id = runtime.meta_entity_id

    @property
    def native_value(self) -> str:
        return self.runtime.state

    @property
    def available(self) -> bool:
        return self.runtime.meter_available

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return self.runtime.state_attributes


class LoggerProfileSensor(LoggerBaseSensor):
    _attr_native_unit_of_measurement = UnitOfEnergy.KILO_WATT_HOUR
    _attr_suggested_display_precision = 5
    _attr_icon = "mdi:chart-bar-stacked"
    _attr_should_poll = False

    def __init__(self, runtime: ProfileLoggerRuntime, program_key: str) -> None:
        super().__init__(runtime)
        self.program_key = program_key
        self._attr_unique_id = f"{runtime.entry.entry_id}_{program_key}_profile"
        summary = runtime.get_profile_sensor_payload(program_key) or {"program_name": program_key}
        self._attr_name = summary["program_name"]
        self.entity_id = runtime.profile_entity_id(program_key)

    @property
    def native_value(self) -> float | None:
        summary = self.runtime.get_profile_sensor_payload(self.program_key)
        if summary is None:
            return None
        return summary["avg_total_kwh"]

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        summary = self.runtime.get_profile_sensor_payload(self.program_key)
        if summary is None:
            return {}
        return summary
