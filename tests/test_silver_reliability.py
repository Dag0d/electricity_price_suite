"""Verify outage handling and public actions against HA's service registry."""

import asyncio
from datetime import datetime, timedelta, timezone
import logging
from unittest.mock import AsyncMock, Mock

import pytest
from homeassistant.const import EVENT_HOMEASSISTANT_STARTED
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError

from custom_components import electricity_price_suite as eps
from custom_components.electricity_price_suite import runtime as runtime_module, sensor
from custom_components.electricity_price_suite.const import DOMAIN
from custom_components.electricity_price_suite.models import SourceAttempt

from test_setup import current_slot, home_assistant, make_entry, source

METER = "sensor.energy"
METER_ATTRS = {"unit_of_measurement": "kWh", "state_class": "total_increasing"}


async def setup_entry(hass, monkeypatch, data, options=None):
    entry = make_entry(data, options)
    hass.config_entries._entries[entry.entry_id] = entry
    entities = []

    async def forward(config_entry, _platforms):
        await sensor.async_setup_entry(hass, config_entry, entities.extend)

    monkeypatch.setattr(hass.config_entries, "async_forward_entry_setups", forward)
    assert await eps.async_setup_entry(hass, entry)
    return entry, entry.runtime_data, entities


async def unload_entry(hass, entry, monkeypatch):
    monkeypatch.setattr(hass.config_entries, "async_unload_platforms", AsyncMock(return_value=True))
    assert await eps.async_unload_entry(hass, entry)
    await entry._async_process_on_unload(hass)


async def call(hass, service, *, target=None, **data):
    if target is not None:
        data["entity_id"] = target
    return await hass.services.async_call(DOMAIN, service, data, blocking=True, return_response=True)


def test_price_outage_respects_cache_and_recovers(tmp_path, monkeypatch, caplog):
    async def scenario():
        hass = await home_assistant(tmp_path)
        provider = source()
        slot = current_slot(provider)
        good = ([slot], SourceAttempt(provider["id"], "entsoe", True, 1, None))
        bad = ([], SourceAttempt(provider["id"], "entsoe", False, 0, "cannot_connect"))
        empty = ([], SourceAttempt(provider["id"], "entsoe", False, 0, "no_slots"))
        fetch = AsyncMock(return_value=good)
        monkeypatch.setattr(runtime_module, "fetch_from_source", fetch)
        entry, runtime, _ = await setup_entry(hass, monkeypatch, {"source_chain": [provider]})
        await eps.async_setup(hass, {})
        target = runtime.timeline_entity_id
        fetch.return_value = bad
        assert (await call(hass, "refresh_timeline", target=target, force_fetch=True))["status"] == "ok"
        assert runtime.current_price_sensor.available
        for overwrite in (True, False):
            with pytest.raises(HomeAssistantError, match="No price data"):
                await call(hass, "refresh_timeline", target=target, force_fetch=True, overwrite=overwrite)
            assert not runtime.current_price_sensor.available
            assert not runtime.current_market_price_sensor.available
            assert not runtime.timeline_sensor.available
            assert runtime.status_sensor.available
            assert runtime.status_sensor.native_value == "no_data"

        fetch.return_value = empty
        with pytest.raises(HomeAssistantError, match="No price data"):
            await call(hass, "refresh_timeline", target=target, force_fetch=True)
        assert runtime.current_price_sensor.available
        assert runtime.current_price_sensor.native_value is None

        fetch.return_value = good
        await call(hass, "refresh_timeline", target=target, force_fetch=True)
        assert runtime.current_price_sensor.native_value == slot.price_per_kwh
        await unload_entry(hass, entry, monkeypatch)

    with caplog.at_level(logging.INFO):
        asyncio.run(scenario())
    messages = [row.message for row in caplog.records if row.message.startswith("Price provider ")]
    assert len(messages) == 2
    assert messages[0].endswith("unavailable")
    assert messages[1].endswith("available again")


def test_logger_meter_events_actions_and_unload(tmp_path, monkeypatch, caplog):
    async def scenario():
        hass = await home_assistant(tmp_path)
        hass.states.async_set(METER, "10", METER_ATTRS)
        entry, runtime, entities = await setup_entry(
            hass, monkeypatch, {"entry_type": "profile_logger", "name": "Washer", "energy_entity": METER},
        )
        await eps.async_setup(hass, {})
        meta = entities[0]
        target = runtime.meta_entity_id
        meta.async_write_ha_state = Mock()
        await meta.async_added_to_hass()
        for state in ("unavailable", "unknown"):
            hass.states.async_set(METER, state, METER_ATTRS)
            await hass.async_block_till_done()
            assert not meta.available
        meta.async_write_ha_state.assert_called_once()
        with pytest.raises(HomeAssistantError, match="energy_unavailable"):
            await call(hass, "manage_profile_run", target=target, mode="start", program_key="eco")
        hass.states.async_set(METER, "10", METER_ATTRS)
        await hass.async_block_till_done()
        assert meta.available

        with pytest.raises(ServiceValidationError, match="not_running"):
            await call(hass, "manage_profile_run", target=target, mode="finish", program_key="eco")
        assert (await call(hass, "manage_profile_run", target=target, mode="start", program_key="eco"))["ok"]
        hass.states.async_set(METER, "10.1", METER_ATTRS)
        finished = await call(hass, "manage_profile_run", target=target, mode="finish", program_key="eco")
        assert finished["avg_total_kwh"] == pytest.approx(0.1)
        assert len(entities) == 2
        assert entities[1].native_value == pytest.approx(0.1)
        assert (await call(hass, "manage_profile", target=entities[1].entity_id, mode="get", debug=True))["ok"]
        with pytest.raises(ServiceValidationError, match="profile_not_found"):
            await call(hass, "manage_profile", target=target, mode="get", program_key="missing")
        with pytest.raises(ServiceValidationError, match="invalid_duration_minutes"):
            await call(hass, "manage_profile", target=target, mode="add_estimated_runtimes", items={"eco": 60, "fast": -1})
        assert runtime.get_estimated_runtime_minutes("eco") is None
        await call(hass, "manage_profile", target=target, mode="add_estimated_runtimes", items={"eco": 60})
        assert runtime.get_estimated_runtime_minutes("eco") == 60
        assert (await call(hass, "manage_profile", target=target, mode="list_estimated_runtimes"))["count"] == 1
        assert (await call(hass, "manage_profile", target=target, mode="delete_estimated_runtime", program_key="eco"))["ok"]
        assert (await call(hass, "manage_profile", target=target, mode="clear_estimated_runtimes"))["ok"]
        assert (await call(hass, "manage_profile", target=target, mode="reset", program_key="eco"))["ok"]
        assert (await call(hass, "manage_profile_run", target=target, mode="start", program_key="eco"))["ok"]
        assert (await call(hass, "manage_profile_run", target=target, mode="abort", program_key="eco"))["ok"]
        assert (await call(hass, "manage_profile_run", target=target, mode="start", program_key="eco"))["ok"]
        await meta.async_internal_will_remove_from_hass()
        meta.async_write_ha_state.reset_mock()
        await unload_entry(hass, entry, monkeypatch)
        assert runtime._unsub_sample is None
        hass.states.async_set(METER, "unavailable", METER_ATTRS)
        await hass.async_block_till_done()
        assert meta.available
        meta.async_write_ha_state.assert_not_called()
        hass.states.async_set(METER, "10.1", METER_ATTRS)
        assert await eps.async_setup_entry(hass, entry)
        reloaded = entry.runtime_data
        assert reloaded is not runtime
        assert reloaded.program_keys == ["eco"]
        assert reloaded.state == "running"
        assert reloaded._unsub_sample is not None
        await unload_entry(hass, entry, monkeypatch)

    with caplog.at_level(logging.INFO):
        asyncio.run(scenario())
    messages = [row.message for row in caplog.records if row.message.startswith("Profile logger meter ")]
    assert len(messages) == 2
    assert messages[0].endswith("unavailable")
    assert messages[1].endswith("available again")


def test_timeline_actions_validate_errors_and_keep_expected_results(tmp_path, monkeypatch):
    async def scenario():
        hass = await home_assistant(tmp_path)
        provider = source()
        slot = current_slot(provider)
        fetch = AsyncMock(return_value=([slot], SourceAttempt(provider["id"], "entsoe", True, 1, None)))
        monkeypatch.setattr(runtime_module, "fetch_from_source", fetch)
        entry, runtime, _ = await setup_entry(
            hass, monkeypatch, {"source_chain": [provider]}, {"planner_devices": ["Laundry"]},
        )
        await eps.async_setup(hass, {})
        target = runtime.timeline_entity_id
        for data, message in (
            ({"target": None}, "one timeline"),
            ({"target": "sensor.missing"}, "unknown timeline"),
            ({"target": target, "sources": [provider], "source_ids": ["one"]}, "cannot be used together"),
            ({"target": target, "source_ids": ["absent"]}, "unknown_source_ids"),
        ):
            with pytest.raises(ServiceValidationError, match=message):
                await call(hass, "refresh_timeline", **data)

        with pytest.raises(ServiceValidationError, match="No valid price slots"):
            await call(hass, "inject_slots", target=target, slots=[{}])
        first = datetime.fromisoformat(slot.start_time)
        slots = [
            {"start_time": (first + timedelta(minutes=15 * idx)).isoformat(), "price_per_kwh": idx / 100}
            for idx in range(1, 13)
        ]
        assert (await call(hass, "inject_slots", target=target, slots=slots, is_primary=True))["rows_received"] == 12
        result = await call(hass, "cleanup_timeline_storage", target=target, dry_run=True)
        assert result["dry_run"]
        assert result["cleared_slots"] >= 12

        tomorrow = (datetime.now(timezone.utc).date() + timedelta(days=1)).isoformat()
        planned = await call(hass, "schedule_tariff_change", target=target, mode="manual",
                             effective_from=tomorrow, energy_surcharge_absolute=0.1)
        assert planned["status"] == "ok"
        assert (await call(hass, "schedule_tariff_change", target=target, mode="delete", effective_from=tomorrow))["status"] == "deleted"
        with pytest.raises(ServiceValidationError, match="scheduled_change_not_found"):
            await call(hass, "schedule_tariff_change", target=target, mode="delete", effective_from=tomorrow)

        optimize = {"target": target, "planner_name": "Laundry", "device_name": "Dryer"}
        with pytest.raises(ServiceValidationError, match="either duration"):
            await call(hass, "optimize_device", **optimize)
        with pytest.raises(ServiceValidationError, match="invalid_duration"):
            await call(hass, "optimize_device", **optimize, duration_minutes=-1)
        no_candidate = await call(hass, "optimize_device", **optimize, duration_minutes=1440)
        assert no_candidate["status"] == "no-candidate"
        plan = await call(hass, "optimize_device", **optimize, duration_minutes=60)
        assert plan["status"] == "ok"
        plan_entity = plan["plan_entity_id"]
        with pytest.raises(ServiceValidationError, match="unknown plan"):
            await hass.services.async_call(
                DOMAIN, "manage_plan", {"entity_id": [plan_entity, "sensor.missing"], "mode": "delete"},
                blocking=True, return_response=True,
            )
        assert (await call(hass, "manage_plan", target=plan_entity, mode="reoptimize"))["results"][0]["status"] == "ok"
        assert (await call(hass, "manage_plan", target=plan_entity, mode="reset"))["results"][0]["status"] == "reset"
        assert (await call(hass, "manage_plan", target=plan_entity, mode="delete"))["results"][0]["status"] == "deleted"
        await unload_entry(hass, entry, monkeypatch)

    asyncio.run(scenario())


def test_timeline_unload_cancels_in_flight_startup_fetch(tmp_path, monkeypatch):
    async def scenario():
        hass = await home_assistant(tmp_path)
        provider = source()
        old_entry = make_entry({"source_chain": [provider]})
        old_runtime = eps.TimelineRuntime(hass, old_entry)
        old_runtime.store.upsert_slots([current_slot(provider)])
        await old_runtime.store.async_save()
        started = asyncio.Event()
        stopped = asyncio.Event()

        async def fetch(*_):
            started.set()
            try:
                await asyncio.Future()
            finally:
                stopped.set()

        monkeypatch.setattr(runtime_module, "fetch_from_source", fetch)
        monkeypatch.setattr(hass.config_entries, "async_forward_entry_setups", AsyncMock())
        assert await eps.async_setup_entry(hass, old_entry)
        hass.bus.async_fire(EVENT_HOMEASSISTANT_STARTED)
        await asyncio.wait_for(started.wait(), timeout=1)
        await unload_entry(hass, old_entry, monkeypatch)
        assert stopped.is_set()
        assert old_entry.runtime_data._unsub_scheduled_poll is None

    asyncio.run(scenario())


def test_consumption_availability_changes_publish_without_waiting_ten_minutes(tmp_path, monkeypatch, caplog):
    async def scenario():
        hass = await home_assistant(tmp_path)
        hass.states.async_set(METER, "10", METER_ATTRS)
        provider = source()
        slot = current_slot(provider)
        fetch = AsyncMock(return_value=([slot], SourceAttempt(provider["id"], "entsoe", True, 1, None)))
        monkeypatch.setattr(runtime_module, "fetch_from_source", fetch)
        entry, runtime, _ = await setup_entry(hass, monkeypatch, {
            "source_chain": [provider], "consumption_energy_entity": METER,
        })
        today = runtime.consumption_sensors["consumption_today_kwh"]
        yesterday = runtime.consumption_sensors["cost_yesterday"]
        today.hass = hass
        today.async_write_ha_state = Mock()
        await today.async_added_to_hass()
        time = datetime.now(timezone.utc).replace(second=0, microsecond=0)
        runtime._last_ten_minute_bucket = time.replace(minute=time.minute // 10 * 10).isoformat()
        hass.states.async_set(METER, "unavailable", METER_ATTRS)
        for _ in range(2):
            await runtime._handle_consumption_sample(time)
            assert not today.available
            assert yesterday.available
        today.async_write_ha_state.assert_called_once()
        hass.states.async_set(METER, "10", METER_ATTRS)
        await runtime._handle_consumption_sample(time)
        assert today.available
        assert today.async_write_ha_state.call_count == 2
        await unload_entry(hass, entry, monkeypatch)

    with caplog.at_level(logging.INFO):
        asyncio.run(scenario())
    messages = [row.message for row in caplog.records if row.message.startswith("Consumption meter ")]
    assert len(messages) == 2
    assert messages[0].endswith("unavailable")
    assert messages[1].endswith("available again")
