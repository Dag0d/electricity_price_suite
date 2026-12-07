"""Verify that staged provider data survives a restart and activates at midnight."""

import asyncio
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, Mock

import pytest

from custom_components import electricity_price_suite as eps
from custom_components.electricity_price_suite import consumption_stats, runtime as runtime_module, store as store_module, timeline_stats
from custom_components.electricity_price_suite.models import SlotRecord, SourceAttempt

from test_setup import home_assistant, source
from test_silver_reliability import call, setup_entry, unload_entry


def test_midnight_sample_closes_old_tariff_before_activating_new_resolution(tmp_path, monkeypatch):
    async def scenario():
        class Clock(datetime):
            now_utc = datetime(2026, 6, 1, 23, 59, 30, tzinfo=timezone.utc)

            @classmethod
            def now(cls, tz=None):
                return cls.now_utc.astimezone(tz)

        for module in (runtime_module, store_module, timeline_stats, consumption_stats):
            monkeypatch.setattr(module, "datetime", Clock)
        tracker = Mock(return_value=Mock())
        monkeypatch.setattr(runtime_module, "async_track_point_in_time", tracker)
        hass = await home_assistant(tmp_path)
        provider = source()
        meter = "sensor.energy"
        attributes = {"unit_of_measurement": "kWh", "state_class": "total_increasing"}
        hass.states.async_set(meter, "10.0", attributes)
        midnight = datetime(2026, 6, 2, tzinfo=timezone.utc)

        def slot(start, price):
            return SlotRecord(start.isoformat(), price, price, None, provider["id"], 0, True, start.isoformat())

        async def fetch(_, conf):
            rows = (
                [slot(midnight - timedelta(minutes=15), 0.1)]
                if conf["duration_minutes"] == 15
                else [slot(midnight + timedelta(hours=hour), 0.2) for hour in range(24)]
            )
            return rows, SourceAttempt(provider["id"], "entsoe", True, len(rows), None)

        monkeypatch.setattr(runtime_module, "fetch_from_source", fetch)
        entry, runtime, _ = await setup_entry(
            hass, monkeypatch, {"source_chain": [provider], "consumption_energy_entity": meter},
        )
        await eps.async_setup(hass, {})
        target = runtime.timeline_entity_id
        await runtime._handle_consumption_sample(Clock.now_utc)
        await call(hass, "schedule_tariff_change", target=target, mode="manual",
                   effective_from=midnight.date().isoformat(), billing_slot_minutes=60)
        response = await call(hass, "refresh_timeline", target=target, force_fetch=True)
        assert response["staged_merge_debug"]["replaced"] == 24
        Clock.now_utc = midnight
        hass.states.async_set(meter, "10.1", attributes)
        await runtime._handle_scheduled_time_update(midnight)
        assert runtime.billing_slot_minutes == 15
        await runtime._handle_consumption_sample(midnight)
        assert runtime.billing_slot_minutes == 60
        assert runtime.latest_stats.current_price == pytest.approx(0.2)
        assert runtime.latest_consumption_metrics["cost_yesterday"] == pytest.approx(0.01)
        assert runtime.latest_consumption_metrics["cost_today"] == 0
        assert tracker.call_args.args[2] == midnight + timedelta(seconds=30)
        Clock.now_utc += timedelta(seconds=30)
        hass.states.async_set(meter, "10.2", attributes)
        await runtime._handle_consumption_sample(Clock.now_utc)
        assert runtime.latest_consumption_metrics["cost_today"] == pytest.approx(0.02)
        assert tracker.call_args.args[2] == midnight + timedelta(minutes=1)
        await unload_entry(hass, entry, monkeypatch)

    asyncio.run(scenario())


def test_restart_fetches_new_resolution_if_no_preview_was_available(tmp_path, monkeypatch):
    async def scenario():
        class Clock(datetime):
            now_utc = datetime(2026, 6, 1, 23, 45, tzinfo=timezone.utc)

            @classmethod
            def now(cls, tz=None):
                return cls.now_utc.astimezone(tz)

        for module in (runtime_module, store_module, timeline_stats):
            monkeypatch.setattr(module, "datetime", Clock)
        monkeypatch.setattr(runtime_module, "async_track_point_in_time", Mock(return_value=Mock()))
        hass = await home_assistant(tmp_path)
        provider = source()
        original_time = Clock.now_utc
        calls = []

        async def fetch(_, conf):
            width = conf["duration_minutes"]
            calls.append(width)
            attempt = SourceAttempt(conf["id"], "entsoe", True, 1, None)
            if width == 60 and Clock.now_utc == original_time:
                return [], SourceAttempt(conf["id"], "entsoe", False, 0, "no_slots")
            start = Clock.now_utc.replace(minute=0) if width == 60 else Clock.now_utc
            price = 0.3 if width == 60 else 0.1
            return [SlotRecord(start.isoformat(), price, price, None, conf["id"], 0, True, start.isoformat())], attempt

        monkeypatch.setattr(runtime_module, "fetch_from_source", fetch)
        entry, runtime, _ = await setup_entry(hass, monkeypatch, {"source_chain": [provider]})
        await eps.async_setup(hass, {})
        await call(hass, "schedule_tariff_change", target=runtime.timeline_entity_id, mode="manual",
                   effective_from="2026-06-02", billing_slot_minutes=60)
        assert calls == [15, 60]
        assert not runtime.store.get_staged_slots()
        await unload_entry(hass, entry, monkeypatch)
        Clock.now_utc = datetime(2026, 6, 2, 0, 1, tzinfo=timezone.utc)
        assert await eps.async_setup_entry(hass, entry)
        assert calls[-1] == 60
        assert entry.runtime_data.latest_stats.current_price == pytest.approx(0.3)
        assert not entry.runtime_data.store.get_scheduled_tariff_changes()
        await unload_entry(hass, entry, monkeypatch)

    asyncio.run(scenario())


@pytest.mark.parametrize("billing", [15, 60])
def test_derive_tariff_reprices_only_the_effective_day_and_can_be_removed(tmp_path, monkeypatch, billing):
    async def scenario():
        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return datetime(2026, 6, 1, 8, tzinfo=timezone.utc).astimezone(tz)

        for module in (runtime_module, store_module, timeline_stats):
            monkeypatch.setattr(module, "datetime", Clock)
        monkeypatch.setattr(runtime_module, "async_track_point_in_time", Mock(return_value=Mock()))
        hass = await home_assistant(tmp_path)
        provider = source()
        start = Clock.now(timezone.utc).replace(hour=0)
        rows = [
            SlotRecord(when.isoformat(), price, price, None, provider["id"], 0, True, start.isoformat())
            for when, price in [
                (start + timedelta(hours=8), 0.1),
                *((start + timedelta(days=1, minutes=billing * index), p)
                  for index, p in enumerate((-0.1, 0.1, 0.2))),
            ]
        ]
        monkeypatch.setattr(runtime_module, "fetch_from_source", AsyncMock(
            return_value=(rows, SourceAttempt(provider["id"], "entsoe", True, len(rows), None)),
        ))
        entry, runtime, _ = await setup_entry(
            hass, monkeypatch, {"source_chain": [provider]}, {"billing_slot_minutes": billing},
        )
        await eps.async_setup(hass, {})
        target = runtime.timeline_entity_id
        res = await call(hass, "schedule_tariff_change", target=target, mode="derive_absolute_from_final_prices",
                         effective_from="2026-06-02", energy_tax_percent=19, final_price_lines="0.0595\n0.2975\n0.4165")
        assert res["energy_surcharge_absolute"] == pytest.approx(0.15)
        assert res["derived"]["samples_used"] == 3
        assert [row["price_per_kwh"] for row in runtime.store.get_slots()] == pytest.approx(
            [0.1, 0.0595, 0.2975, 0.4165],
        )
        await call(hass, "schedule_tariff_change", target=target, mode="delete", effective_from="2026-06-02")
        assert [row["price_per_kwh"] for row in runtime.store.get_slots()] == pytest.approx([0.1, -0.1, 0.1, 0.2])
        res = await call(hass, "schedule_tariff_change", target=target, mode="manual",
                         effective_from="2026-06-01", energy_surcharge_absolute=0.1)
        assert res["applied"]["applied_changes"] == 1
        assert runtime.latest_stats.current_price == pytest.approx(0.2)
        assert entry.options["energy_surcharge_absolute"] == pytest.approx(0.1)
        await unload_entry(hass, entry, monkeypatch)

    asyncio.run(scenario())


def test_meter_delta_bridges_restart_and_splits_cost_across_tariff_slots(tmp_path, monkeypatch):
    async def scenario():
        class Clock(datetime):
            now_utc = datetime(2026, 6, 1, 15, 12, 30, tzinfo=timezone.utc)

            @classmethod
            def now(cls, tz=None):
                return cls.now_utc.astimezone(tz)

        for module in (runtime_module, store_module, timeline_stats, consumption_stats):
            monkeypatch.setattr(module, "datetime", Clock)
        monkeypatch.setattr(runtime_module, "async_track_point_in_time", Mock(return_value=Mock()))
        hass = await home_assistant(tmp_path)
        provider = source()
        meter = "sensor.energy"
        attributes = {"unit_of_measurement": "Wh", "state_class": "total_increasing"}
        hass.states.async_set(meter, "10000", attributes)
        starts = [Clock.now_utc.replace(minute=minute, second=0) for minute in (0, 15)]
        rows = [
            SlotRecord(start.isoformat(), price, price, None, provider["id"], 0, True, start.isoformat())
            for start, price in zip(starts, (-0.2, 0.6), strict=True)
        ]
        monkeypatch.setattr(runtime_module, "fetch_from_source", AsyncMock(
            return_value=(rows, SourceAttempt(provider["id"], "entsoe", True, len(rows), None)),
        ))
        entry, initial, _ = await setup_entry(
            hass, monkeypatch, {"source_chain": [provider], "consumption_energy_entity": meter},
        )
        await initial._handle_consumption_sample(Clock.now_utc)
        await unload_entry(hass, entry, monkeypatch)

        Clock.now_utc += timedelta(minutes=5)
        hass.states.async_set(meter, "11000", attributes)
        assert await eps.async_setup_entry(hass, entry)
        runtime = entry.runtime_data
        await runtime._handle_consumption_sample(Clock.now_utc)
        booked = runtime.store.get_consumption_slots()
        assert [row["consumption_kwh"] for row in booked] == pytest.approx([0.5, 0.5])
        assert [row["energy_cost"] for row in booked] == pytest.approx([-0.1, 0.3])
        assert runtime.latest_consumption_metrics["consumption_current_hour_kwh"] == 1
        assert runtime.latest_consumption_metrics["cost_today"] == pytest.approx(0.2)
        assert runtime.store.get_consumption_power_buckets()[0]["max_power_w"] == pytest.approx(12000)
        await unload_entry(hass, entry, monkeypatch)

    asyncio.run(scenario())


@pytest.mark.parametrize(("old_resolution", "new_resolution"), [(15, 60), (60, 15)])
def test_resolution_change_stages_next_day_and_restores_after_reload(
    tmp_path, monkeypatch, old_resolution, new_resolution
):
    async def scenario():
        class Clock(datetime):
            now_utc = datetime(2026, 6, 1, 23, 55, tzinfo=timezone.utc)

            @classmethod
            def now(cls, tz=None):
                return cls.now_utc.astimezone(tz)

        for module in (runtime_module, store_module, timeline_stats):
            monkeypatch.setattr(module, "datetime", Clock)
        monkeypatch.setattr(runtime_module, "async_track_point_in_time", Mock(return_value=Mock()))
        hass = await home_assistant(tmp_path)
        provider = {**source(), "duration_minutes": old_resolution}
        today = Clock.now_utc.replace(hour=0, minute=0)
        tomorrow = today + timedelta(days=1)

        def slot(start, price):
            return SlotRecord(start.isoformat(), price, price, None, provider["id"], 0, True, today.isoformat())

        async def fetch(_, conf):
            width = conf["duration_minutes"]
            rows = [
                slot(day + timedelta(minutes=minute), price)
                for day, price in ((today, 0.1), (tomorrow, 0.2))
                for minute in range(0, 1440, width)
            ]
            return rows, SourceAttempt(provider["id"], "entsoe", True, len(rows), None)

        fetch_mock = AsyncMock(side_effect=fetch)
        monkeypatch.setattr(runtime_module, "fetch_from_source", fetch_mock)
        entry, runtime, _ = await setup_entry(
            hass, monkeypatch, {"source_chain": [provider]}, {"billing_slot_minutes": old_resolution},
        )
        await eps.async_setup(hass, {})
        target = runtime.timeline_entity_id
        assert runtime.latest_stats.current_price == 0.1
        change = await call(hass, "schedule_tariff_change", target=target, mode="manual",
                            effective_from=tomorrow.date().isoformat(),
                            billing_slot_minutes=new_resolution, energy_surcharge_absolute=0.15)
        assert change["billing_slot_minutes"] == new_resolution
        assert fetch_mock.call_args.args[1]["duration_minutes"] == new_resolution
        assert len(runtime.store.get_slots()) == 1440 // old_resolution
        assert len(runtime.store.get_staged_slots()) == 1440 // new_resolution
        assert len(runtime.latest_stats.attributes["data"]) == 1440 // old_resolution + 1440 // new_resolution
        assert runtime.latest_stats.current_price == 0.1
        assert runtime.latest_stats.status == "today_and_tomorrow_preview"

        await unload_entry(hass, entry, monkeypatch)
        fetch_mock.reset_mock()
        Clock.now_utc = tomorrow + timedelta(minutes=1)
        assert await eps.async_setup_entry(hass, entry)
        reloaded = entry.runtime_data
        assert reloaded.billing_slot_minutes == new_resolution
        assert entry.options["billing_slot_minutes"] == new_resolution
        assert reloaded.latest_stats.current_price == 0.35
        assert reloaded.store.get_staged_slots() == []
        assert reloaded.store.get_scheduled_tariff_changes() == []
        fetch_mock.assert_not_called()
        await unload_entry(hass, entry, monkeypatch)

    asyncio.run(scenario())
