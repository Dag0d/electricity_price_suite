"""Verify entity metadata, persistence and change-only publishing."""

import asyncio
from unittest.mock import AsyncMock, Mock

from homeassistant.helpers import device_registry as dr, entity_registry as er

from custom_components import electricity_price_suite as eps
from custom_components.electricity_price_suite import runtime as runtime_module, sensor
from custom_components.electricity_price_suite.const import DOMAIN
from custom_components.electricity_price_suite.models import SourceAttempt

from test_setup import current_slot, home_assistant, make_entry, source
from test_silver_reliability import METER, METER_ATTRS, setup_entry, unload_entry


def test_timeline_sensors_expose_values_and_publish_only_meaningful_changes(tmp_path, monkeypatch):
    async def scenario():
        hass = await home_assistant(tmp_path)
        provider = source()
        slot = current_slot(provider)
        monkeypatch.setattr(runtime_module, "fetch_from_source", AsyncMock(
            return_value=([slot], SourceAttempt(provider["id"], "entsoe", True, 1, None)),
        ))
        hass.states.async_set(METER, "1", METER_ATTRS)
        entry, runtime, _ = await setup_entry(
            hass, monkeypatch, {"source_chain": [provider], "consumption_energy_entity": METER},
            {"fixed_fee_monthly_amount": 31, "avg_price_include_basic_fee": True},
        )
        meta = runtime.timeline_sensor
        meta.hass = hass
        meta.async_write_ha_state = Mock()
        await meta.async_added_to_hass()
        assert meta.device_info["name"] == "Home"
        assert meta.native_value == slot.price_per_kwh
        assert meta.extra_state_attributes["data"][0]["price_per_kwh"] == slot.price_per_kwh
        assert runtime.current_price_sensor.icon == "mdi:currency-eur"
        assert runtime.current_price_sensor.extra_state_attributes["currency"] == "EUR"
        assert runtime.current_market_price_sensor.icon == "mdi:chart-line"
        assert runtime.current_market_price_sensor.extra_state_attributes["start_time"]
        assert runtime.status_sensor.extra_state_attributes["today_rows"] == 1
        assert runtime.consumption_sensors["avg_paid_price_today"].extra_state_attributes["avg_price_include_basic_fee"]
        assert runtime.consumption_sensors["cost_today_incl_basic_fee"].extra_state_attributes["fixed_fee_monthly_amount"] == 31

        meta.async_write_if_changed()
        meta.extra_state_attributes["updated_at"] = "new diagnostic timestamp"
        meta.extra_state_attributes["source_health"][provider["id"]]["updated_at"] = "new fetch time"
        meta.async_write_if_changed()
        meta.async_write_ha_state.assert_called_once()
        meta.extra_state_attributes["source_health"][provider["id"]]["reason"] = "cannot_connect"
        meta.async_write_if_changed()
        assert meta.async_write_ha_state.call_count == 2
        assert {"data", "source_health", "updated_at"} <= meta._unrecorded_attributes
        await unload_entry(hass, entry, monkeypatch)

    asyncio.run(scenario())


def test_platform_recovers_stored_plans_and_cleans_disabled_consumption_sensors(tmp_path, monkeypatch):
    async def scenario():
        hass = await home_assistant(tmp_path)
        entry = make_entry({}, {"planner_devices": ["Laundry"]})
        hass.config_entries._entries[entry.entry_id] = entry
        runtime = eps.TimelineRuntime(hass, entry)
        entry.runtime_data = runtime
        registry = er.async_get(hass)
        removed = [
            registry.async_get_or_create("sensor", DOMAIN, f"{entry.entry_id}_{metric}", config_entry=entry).entity_id
            for metric in ("avg_power_today_w", "consumption_today_kwh")
        ]
        runtime.store.set_plan("laundry__washer", {
            "planner_name": "Laundry", "planner_slug": "laundry", "device_name": "Washer", "device_slug": "washer",
            "best_start": "2026-06-01T04:00:00+00:00",
        })
        entities = []
        await sensor.async_setup_entry(hass, entry, entities.extend)
        assert all(registry.async_get(entity_id) is None for entity_id in removed)
        plan = runtime.plan_sensors["laundry__washer"]
        assert plan in entities
        assert plan.native_value.isoformat() == "2026-06-01T04:00:00+00:00"
        assert plan.extra_state_attributes["device_name"] == "Washer"
        await plan.async_added_to_hass()
        device_info = plan.device_info
        devices = dr.async_get(hass)
        assert devices.async_get(device_info["via_device_id"]).name == "Home"
        keep = devices.async_get_or_create(config_entry_id=entry.entry_id, **device_info)
        orphan = devices.async_get_or_create(
            config_entry_id=entry.entry_id, identifiers={runtime.plan_device_identifier("old")},
        )
        await runtime.async_cleanup_orphan_planner_devices()
        assert devices.async_get(orphan.id) is None
        assert devices.async_get(keep.id) is not None
        assert devices.async_get(device_info["via_device_id"]) is not None
        recovery = sensor.PlanSensor(runtime, "laundry__old", None)
        recovery.async_get_last_state = AsyncMock(return_value=Mock(attributes=plan.extra_state_attributes))
        await recovery.async_added_to_hass()
        assert recovery.native_value == plan.native_value
        plan.async_update_from_payload({})
        assert plan.native_value is None

    asyncio.run(scenario())
