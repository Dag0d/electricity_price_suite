"""Exercise EPS setup with real config entries and offline provider responses."""

import asyncio
from datetime import datetime, timezone
from types import MappingProxyType
from unittest.mock import AsyncMock, Mock

import pytest
from homeassistant.config_entries import ConfigEntries, ConfigEntry, ConfigEntryState
from homeassistant.const import EVENT_HOMEASSISTANT_STARTED
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed, ConfigEntryError, ConfigEntryNotReady
from homeassistant.helpers import device_registry, entity_registry

from custom_components import electricity_price_suite as eps
from custom_components.electricity_price_suite import runtime as runtime_module, sensor
from custom_components.electricity_price_suite.const import DOMAIN
from custom_components.electricity_price_suite.models import SlotRecord, SourceAttempt
from custom_components.electricity_price_suite.resolvers import loaded_runtimes


async def home_assistant(path):
    hass = HomeAssistant(str(path))
    hass.config_entries = ConfigEntries(hass, {})
    await hass.config_entries.async_initialize()
    device_registry.async_setup(hass)
    await device_registry.async_load(hass, load_empty=True)
    await entity_registry.async_load(hass, load_empty=True)
    return hass


def make_entry(data, options=None):
    return ConfigEntry(
        domain=DOMAIN, title="Home", source="user", unique_id="eps-test",
        data=data, options=options, version=1, minor_version=1,
        state=ConfigEntryState.LOADED, discovery_keys=MappingProxyType({}), subentries_data=None,
    )


def source(provider="entsoe", priority=0, token="test-token"):
    return {"id": f"source_{priority + 1}_{provider}", "type": provider,
            "priority": priority, "enabled": True, "duration_minutes": 15,
            "market_area": "DE-LU", "token": token}


def current_slot(provider):
    now = datetime.now(timezone.utc)
    start = now.replace(minute=now.minute // 15 * 15, second=0, microsecond=0)
    return SlotRecord(start.isoformat(), 0.1, 0.1, None, provider["id"],
                      provider["priority"], provider["priority"] == 0, now.isoformat())


@pytest.mark.parametrize("reason, error", [
    ("invalid_auth", ConfigEntryAuthFailed),
    ("unsupported_market_area", ConfigEntryError),
    ("cannot_connect", ConfigEntryNotReady),
    ("no_slots", ConfigEntryNotReady),
])
def test_failed_timeline_setup_does_not_start_platforms(tmp_path, monkeypatch, reason, error):
    async def scenario():
        hass = await home_assistant(tmp_path)
        entry = make_entry({"source_chain": [source()]})
        monkeypatch.setattr(runtime_module, "fetch_from_source", AsyncMock(return_value=(
            [], SourceAttempt("source_1_entsoe", "entsoe", False, 0, reason),
        )))
        forward = AsyncMock()
        monkeypatch.setattr(hass.config_entries, "async_forward_entry_setups", forward)
        with pytest.raises(error):
            await eps.async_setup_entry(hass, entry)
        forward.assert_not_awaited()
        assert not hasattr(entry, "runtime_data")
    asyncio.run(scenario())


def test_setup_uses_configured_sources_and_fallback_then_unloads(tmp_path, monkeypatch):
    async def scenario():
        hass = await home_assistant(tmp_path)
        primary, fallback = source(), source("smard", 1)
        entry = make_entry({"source_chain": [primary, fallback]})
        hass.config_entries._entries[entry.entry_id] = entry
        old_runtime = eps.TimelineRuntime(hass, entry)
        old_runtime.store.replace_sources([source(token="old-token")])
        await old_runtime.store.async_save()

        async def fetch(hass, provider):
            if provider["type"] == "entsoe":
                assert provider["token"] == "test-token"
                return [], SourceAttempt(provider["id"], "entsoe", False, 0, "invalid_auth")
            return [current_slot(provider)], SourceAttempt(provider["id"], "smard", True, 1, None)

        monkeypatch.setattr(runtime_module, "fetch_from_source", fetch)
        reauth = Mock()
        monkeypatch.setattr(ConfigEntry, "async_start_reauth", reauth)
        add_entities = Mock()
        reoptimize = AsyncMock()
        monkeypatch.setattr(eps.TimelineRuntime, "_maybe_reoptimize_plans_after_data_update", reoptimize)

        async def forward_sensor_platform(config_entry, _platforms):
            reoptimize.assert_not_awaited()
            await sensor.async_setup_entry(hass, config_entry, add_entities)

        forward = AsyncMock(side_effect=forward_sensor_platform)
        monkeypatch.setattr(hass.config_entries, "async_forward_entry_setups", forward)
        unload = AsyncMock(return_value=True)
        monkeypatch.setattr(hass.config_entries, "async_unload_platforms", unload)
        assert await eps.async_setup_entry(hass, entry)
        runtime = entry.runtime_data
        assert runtime.store.get_sources() == [primary, fallback]
        assert loaded_runtimes(hass)[entry.entry_id] is runtime
        assert runtime.latest_stats.current_price == 0.1
        assert runtime.timeline_sensor.unique_id == f"{entry.entry_id}_pricing_meta"
        assert runtime._updates_started
        forward.assert_awaited_once()
        add_entities.assert_called_once()
        hass.bus.async_fire(EVENT_HOMEASSISTANT_STARTED)
        await hass.async_block_till_done(wait_background_tasks=True)
        reoptimize.assert_awaited_once()
        reauth.assert_called_once_with(hass, context={"provider_id": primary["id"]})
        assert await eps.async_unload_entry(hass, entry)
        assert not runtime._updates_started
        assert runtime._unsub_scheduled_poll is None
    asyncio.run(scenario())


def test_setup_can_use_current_cached_price_during_provider_outage(tmp_path, monkeypatch):
    async def scenario():
        hass = await home_assistant(tmp_path)
        provider = source()
        entry = make_entry({"source_chain": [provider]})
        old_runtime = eps.TimelineRuntime(hass, entry)
        old_runtime.store.upsert_slots([current_slot(provider)])
        await old_runtime.store.async_save()
        fetch = AsyncMock(return_value=(
            [], SourceAttempt(provider["id"], provider["type"], False, 0, "cannot_connect"),
        ))
        monkeypatch.setattr(runtime_module, "fetch_from_source", fetch)
        monkeypatch.setattr(hass.config_entries, "async_forward_entry_setups", AsyncMock())
        assert await eps.async_setup_entry(hass, entry)
        assert entry.runtime_data.latest_stats.current_price == 0.1
        fetch.assert_not_awaited()
        hass.bus.async_fire(EVENT_HOMEASSISTANT_STARTED)
        await hass.async_block_till_done(wait_background_tasks=True)
        fetch.assert_awaited_once()
        assert entry.runtime_data.latest_stats.current_price == 0.1
        await entry.runtime_data.async_shutdown()
    asyncio.run(scenario())


def test_legacy_storage_provider_is_used_if_config_has_no_chain(tmp_path, monkeypatch):
    async def scenario():
        hass = await home_assistant(tmp_path)
        provider = source()
        entry = make_entry({})
        old_runtime = eps.TimelineRuntime(hass, entry)
        old_runtime.store.replace_sources([provider])
        await old_runtime.store.async_save()
        fetch = AsyncMock(return_value=(
            [current_slot(provider)], SourceAttempt(provider["id"], "entsoe", True, 1, None),
        ))
        monkeypatch.setattr(runtime_module, "fetch_from_source", fetch)
        monkeypatch.setattr(hass.config_entries, "async_forward_entry_setups", AsyncMock())
        assert await eps.async_setup_entry(hass, entry)
        fetch.assert_awaited_once_with(hass, provider)
        assert entry.runtime_data.latest_stats.current_price == 0.1
        await entry.runtime_data.async_shutdown()

    asyncio.run(scenario())


def test_logger_setup_retries_until_energy_entity_is_ready(tmp_path, monkeypatch):
    async def scenario():
        hass = await home_assistant(tmp_path)
        entry = make_entry({"entry_type": "profile_logger", "name": "Washer", "energy_entity": "sensor.energy"})
        forward = AsyncMock()
        monkeypatch.setattr(hass.config_entries, "async_forward_entry_setups", forward)
        with pytest.raises(ConfigEntryNotReady):
            await eps.async_setup_entry(hass, entry)
        hass.states.async_set("sensor.energy", "unknown", {"unit_of_measurement": "kWh", "state_class": "total_increasing"})
        with pytest.raises(ConfigEntryNotReady):
            await eps.async_setup_entry(hass, entry)
        hass.states.async_set("sensor.energy", "nan", {"unit_of_measurement": "kWh", "state_class": "total_increasing"})
        with pytest.raises(ConfigEntryNotReady):
            await eps.async_setup_entry(hass, entry)
        hass.states.async_set("sensor.energy", "1", {"unit_of_measurement": "W", "state_class": "measurement"})
        with pytest.raises(ConfigEntryError):
            await eps.async_setup_entry(hass, entry)
        forward.assert_not_awaited()
        hass.states.async_set("sensor.energy", "1", {"unit_of_measurement": "kWh", "state_class": "measurement"})
        with pytest.raises(ConfigEntryError):
            await eps.async_setup_entry(hass, entry)
        hass.states.async_set("sensor.energy", "1", {"unit_of_measurement": "kWh", "state_class": "total_increasing"})
        assert await eps.async_setup_entry(hass, entry)
        assert entry.runtime_data.energy_entity == "sensor.energy"
        forward.assert_awaited_once()
    asyncio.run(scenario())
