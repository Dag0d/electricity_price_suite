"""Verify timeline polling, source precedence, and persisted plan cleanup."""

import asyncio
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, Mock

import pytest
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError

from custom_components import electricity_price_suite as eps
from custom_components.electricity_price_suite import runtime as runtime_module, store as store_module, timeline_stats
from custom_components.electricity_price_suite.models import SlotRecord, SourceAttempt

from test_setup import current_slot, home_assistant, source
from test_silver_reliability import call, setup_entry, unload_entry


def test_cleanup_migrates_or_removes_legacy_plans_only_when_requested(tmp_path, monkeypatch):
    async def scenario():
        hass = await home_assistant(tmp_path)
        provider = source()
        price = current_slot(provider)
        monkeypatch.setattr(runtime_module, "fetch_from_source", AsyncMock(
            return_value=([price], SourceAttempt(provider["id"], "entsoe", True, 1, None)),
        ))
        entry, runtime, _ = await setup_entry(
            hass, monkeypatch, {"source_chain": [provider]}, {"planner_devices": [" ", "Laundry", "laundry"]},
        )
        assert runtime.planner_devices == ["Laundry"]
        await eps.async_setup(hass, {})
        target = runtime.timeline_entity_id
        runtime.store.set_plan("washer", {"status": "reset"})
        settings = {"target": target, "clear_slots": False, "clear_sources": False, "clear_consumption": False}
        result = await call(hass, "cleanup_timeline_storage", **settings, dry_run=True)
        assert result["migrated_plans"] == 1
        assert "planner_slug" not in runtime.store.get_plans()["washer"]
        result = await call(hass, "cleanup_timeline_storage", **settings)
        plan = runtime.store.get_plans()["washer"]
        assert result["preserved_plans"] == 1
        assert plan["planner_slug"] == "laundry"
        assert plan["device_name"] == plan["device_slug"] == "washer"
        result = await call(hass, "cleanup_timeline_storage", **settings, preserve_plans=False)
        assert result["deleted_plans"] == 1
        assert not runtime.store.get_plans()
        assert runtime.store.get_slots()[0]["start_time"] == price.start_time
        await unload_entry(hass, entry, monkeypatch)

    asyncio.run(scenario())


def test_preview_retries_a_missing_rescheduled_day_and_delete_restores_original_grid(tmp_path, monkeypatch):
    async def scenario():
        class Clock(datetime):
            now_utc = datetime(2026, 6, 1, 13, 55, tzinfo=timezone.utc)

            @classmethod
            def now(cls, tz=None):
                return cls.now_utc.astimezone(tz)

        for module in (runtime_module, store_module, timeline_stats):
            monkeypatch.setattr(module, "datetime", Clock)
        tracker = Mock(return_value=Mock())
        monkeypatch.setattr(runtime_module, "async_track_point_in_time", tracker)
        hass = await home_assistant(tmp_path)
        priority_chain = [source(), source("smard", 1)]
        today = Clock.now_utc.replace(hour=0, minute=0)
        tomorrow = today + timedelta(days=1)
        tomorrow_published = False

        async def fetch(_, conf):
            width = conf["duration_minutes"]
            days = [today, tomorrow] if tomorrow_published else [today]
            rows = [
                SlotRecord(start.isoformat(), 0.1, 0.1, None, conf["id"], conf["priority"], conf["priority"] == 0,
                           Clock.now_utc.isoformat())
                for day in days
                for minute in range(0, 1440, width)
                for start in [day + timedelta(minutes=minute)]
            ]
            return rows, SourceAttempt(conf["id"], conf["type"], True, len(rows), None)

        fetch_mock = AsyncMock(side_effect=fetch)
        monkeypatch.setattr(runtime_module, "fetch_from_source", fetch_mock)
        entry, runtime, _ = await setup_entry(hass, monkeypatch, {"source_chain": priority_chain})
        await eps.async_setup(hass, {})
        target = runtime.timeline_entity_id
        assert runtime._next_poll_dt("today_only") == today.replace(hour=14, minute=1)
        await call(hass, "schedule_tariff_change", target=target, mode="manual",
                   effective_from=tomorrow.date().isoformat(), billing_slot_minutes=60)
        assert not runtime.store.get_staged_slots()
        tomorrow_published = True
        Clock.now_utc = today.replace(hour=14, minute=1)
        await runtime._handle_scheduled_poll(Clock.now_utc)
        assert len(runtime.store.get_staged_slots()) == 24
        assert len(runtime.store.get_slots()) == 96
        assert runtime.latest_stats.status == "today_and_tomorrow_preview"
        await call(hass, "schedule_tariff_change", target=target, mode="delete",
                   effective_from=tomorrow.date().isoformat())
        assert not runtime.store.get_staged_slots()
        assert runtime.latest_stats.status == "today_and_tomorrow"
        assert len(runtime.store.get_slots()) == 192
        assert fetch_mock.call_args.args[1]["duration_minutes"] == 15
        fetch_mock.reset_mock()
        await call(hass, "refresh_timeline", target=target)
        fetch_mock.assert_not_called()
        event_callback = tracker.call_args_list[0].args[1]
        event_callback(Clock.now_utc)
        await hass.async_block_till_done()
        assert runtime._next_poll_dt("today_and_tomorrow") is None
        Clock.now_utc = today.replace(hour=23, minute=57)
        assert runtime._next_poll_dt("today_and_tomorrow_preview") == tomorrow.replace(hour=12, minute=1)
        await unload_entry(hass, entry, monkeypatch)
        event_callback(Clock.now_utc)
        fetch_mock.assert_not_called()

    asyncio.run(scenario())


def test_scoped_actions_report_user_and_storage_errors(tmp_path, monkeypatch):
    async def scenario():
        hass = await home_assistant(tmp_path)
        provider = source()
        price = current_slot(provider)
        monkeypatch.setattr(runtime_module, "fetch_from_source", AsyncMock(
            return_value=([price], SourceAttempt(provider["id"], "entsoe", True, 1, None)),
        ))
        entry, runtime, _ = await setup_entry(hass, monkeypatch, {"source_chain": [provider]})
        await eps.async_setup(hass, {})
        target = runtime.timeline_entity_id
        for action, args, reason in [
            ("refresh_timeline", {"target": [target, "sensor.other"]}, "one timeline"),
            ("manage_plan", {"mode": "reset"}, "one or more"),
            ("manage_profile", {"target": target, "mode": "get"}, "unknown logger"),
            ("optimize_device", {"target": target, "planner_name": "Unknown", "device_name": "Washer",
                                 "duration_minutes": 15}, "unknown planner"),
            ("optimize_device", {"target": target, "planner_name": "Unknown", "device_name": "Washer",
                                 "profile_logger_entity": "sensor.logger"}, "program_key is required"),
            ("schedule_tariff_change", {"target": target, "mode": "manual", "effective_from": "2026-06-02",
                                        "billing_slot_minutes": 30}, "unsupported_billing_slot_minutes"),
            ("schedule_tariff_change", {"target": target, "mode": "delete", "effective_from": "2020-06-02"},
             "cannot_delete_active_or_past_schedule"),
        ]:
            with pytest.raises(ServiceValidationError, match=reason):
                await call(hass, action, **args)
        monkeypatch.setattr(runtime.store, "async_save", AsyncMock(side_effect=OSError("test failure")))
        with pytest.raises(HomeAssistantError, match="local storage"):
            await call(hass, "cleanup_timeline_storage", target=target)
        await unload_entry(hass, entry, monkeypatch)

    asyncio.run(scenario())


def test_tibber_price_override_yields_to_scheduled_tariff(tmp_path, monkeypatch):
    async def scenario():
        hass = await home_assistant(tmp_path)
        provider = source("tibber")
        initial = current_slot(provider)
        start = datetime.fromisoformat(initial.start_time)
        tomorrow = start.replace(hour=0, minute=0) + timedelta(days=1)

        def slot(at, market, gross):
            return SlotRecord(at.isoformat(), market, market, gross, provider["id"], 0, True,
                              initial.observed_at)

        rows = [slot(start, -0.02, 0.29), slot(tomorrow, 0.04, 0.34)]
        monkeypatch.setattr(runtime_module, "fetch_from_source", AsyncMock(
            return_value=(rows, SourceAttempt(provider["id"], "tibber", True, 2, None)),
        ))
        entry, runtime, _ = await setup_entry(hass, monkeypatch, {"source_chain": [provider]})
        await eps.async_setup(hass, {})
        assert runtime.latest_stats.current_price == 0.29
        assert runtime.latest_stats.current_market_price == -0.02
        await call(hass, "schedule_tariff_change", target=runtime.timeline_entity_id, mode="manual",
                   effective_from=tomorrow.date().isoformat(), energy_surcharge_absolute=0.15)
        assert [row["price_per_kwh"] for row in runtime.store.get_slots()] == [0.29, 0.19]
        await call(hass, "refresh_timeline", target=runtime.timeline_entity_id, force_fetch=True)
        assert [row["price_per_kwh"] for row in runtime.store.get_slots()] == [0.29, 0.19]
        runtime.store.set_force_formula_from("invalid-legacy-date")
        await call(hass, "refresh_timeline", target=runtime.timeline_entity_id, force_fetch=True)
        assert runtime.latest_stats.current_price == 0.29
        await unload_entry(hass, entry, monkeypatch)

    asyncio.run(scenario())


def test_refresh_override_does_not_change_configured_provider_or_open_reauth(tmp_path, monkeypatch):
    async def scenario():
        hass = await home_assistant(tmp_path)
        provider = source()
        price = current_slot(provider)
        good = ([price], SourceAttempt(provider["id"], "entsoe", True, 1, None))
        bad = ([], SourceAttempt(provider["id"], "entsoe", False, 0, "invalid_auth"))
        fetch = AsyncMock(side_effect=[good, bad])
        monkeypatch.setattr(runtime_module, "fetch_from_source", fetch)
        entry, runtime, _ = await setup_entry(hass, monkeypatch, {"source_chain": [provider]})
        await eps.async_setup(hass, {})
        target = runtime.timeline_entity_id
        res = await call(hass, "refresh_timeline", target=target, force_fetch=True,
                         sources=[{**provider, "token": "an-invalid-override-token"}])
        assert res["attempt_log"][0]["reason"] == "invalid_auth"
        assert runtime.current_price_sensor.available
        assert not runtime._rejected_provider_ids
        assert runtime.store.get_sources() == [provider]
        result = await call(hass, "inject_slots", target=target, overwrite=True, is_primary=True,
                            slots=[{**price.to_dict(), "market_price_per_kwh": -0.07}])
        assert result["cleared_rows"] == 1
        assert runtime.latest_stats.current_price == -0.07
        await unload_entry(hass, entry, monkeypatch)

    asyncio.run(scenario())


def test_fallback_is_polled_only_when_it_can_improve_price_coverage(tmp_path, monkeypatch):
    async def scenario():
        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return datetime(2026, 6, 1, 13, tzinfo=timezone.utc).astimezone(tz)

        for module in (runtime_module, store_module, timeline_stats):
            monkeypatch.setattr(module, "datetime", Clock)
        monkeypatch.setattr(runtime_module, "async_track_point_in_time", Mock(return_value=Mock()))
        hass = await home_assistant(tmp_path)
        chain = [source(), source("smard", 1), source("energy_charts", 2)]
        today = Clock.now(timezone.utc).replace(hour=0)
        primary_publishes = False

        async def fetch(_, conf):
            if conf["priority"] == 0 and not primary_publishes:
                return [], SourceAttempt(conf["id"], conf["type"], False, 0, "cannot_connect")
            rows = [
                SlotRecord(start.isoformat(), 0.1, 0.1, None, conf["id"], conf["priority"], conf["priority"] == 0,
                           today.isoformat())
                for minute in range(0, 2880, 15)
                for start in [today + timedelta(minutes=minute)]
            ]
            return rows, SourceAttempt(conf["id"], conf["type"], True, len(rows), None)

        fetch_mock = AsyncMock(side_effect=fetch)
        monkeypatch.setattr(runtime_module, "fetch_from_source", fetch_mock)
        entry, runtime, _ = await setup_entry(hass, monkeypatch, {"source_chain": chain})
        await eps.async_setup(hass, {})
        assert [args.args[1]["type"] for args in fetch_mock.call_args_list] == ["entsoe", "smard"]
        assert runtime.latest_stats.status == "tomorrow_not_from_provider_1"
        fetch_mock.reset_mock()
        primary_publishes = True
        data = await call(hass, "refresh_timeline", target=runtime.timeline_entity_id, force_fetch=True)
        assert [args.args[1]["type"] for args in fetch_mock.call_args_list] == ["entsoe", "smard", "energy_charts"]
        assert data["used_sources"] == [chain[0]["id"]]
        assert runtime.latest_stats.status == "today_and_tomorrow"
        assert all(row["is_primary_source"] for row in runtime.store.get_slots())
        await unload_entry(hass, entry, monkeypatch)

    asyncio.run(scenario())


def test_bad_meter_values_do_not_advance_the_snapshot(tmp_path, monkeypatch):
    async def scenario():
        hass = await home_assistant(tmp_path)
        provider = source()
        price = current_slot(provider)
        monkeypatch.setattr(runtime_module, "fetch_from_source", AsyncMock(
            return_value=([price], SourceAttempt(provider["id"], "entsoe", True, 1, None)),
        ))
        entry, runtime, _ = await setup_entry(
            hass, monkeypatch, {"source_chain": [provider], "consumption_energy_entity": "sensor.energy"},
            {"enable_consumption_tracking": "true"},
        )
        now = datetime.now(timezone.utc)
        assert not runtime.meter_available
        hass.states.async_set("sensor.energy", "10", {"unit_of_measurement": "kWh"})
        await runtime._handle_consumption_sample(now)
        saved = runtime.store.get_consumption_last_snapshot()
        for value, unit in (("nan", "kWh"), ("20", "W")):
            hass.states.async_set("sensor.energy", value, {"unit_of_measurement": unit})
            await runtime._handle_consumption_sample(now)
            assert not runtime.meter_available
            assert runtime.store.get_consumption_last_snapshot() == saved
        await unload_entry(hass, entry, monkeypatch)

    asyncio.run(scenario())
