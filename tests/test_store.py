"""Verify storage retention, migration and the scope of one-time resets."""

import asyncio
from datetime import datetime, timedelta, timezone

import pytest

from custom_components.electricity_price_suite import store as store_module
from custom_components.electricity_price_suite.models import SlotRecord
from custom_components.electricity_price_suite.store import TimelineStore

from test_setup import home_assistant


class Clock(datetime):
    now_utc = datetime(2026, 6, 3, 10, tzinfo=timezone.utc)

    @classmethod
    def now(cls, tz=None):
        return cls.now_utc.astimezone(tz)


def slot(when, price=-0.1, provider_price=None):
    return SlotRecord(when, price, price, provider_price, "primary", 0, True, when)


def book(store, start, energy=1, price=-0.1):
    parsed = datetime.fromisoformat(start)
    store.add_consumption_slot(
        start_time=start, end_time=(parsed + timedelta(minutes=15)).isoformat(),
        consumption_kwh=energy, price_per_kwh=price, energy_cost=None if price is None else energy * price,
    )


def test_price_cache_compaction_keeps_prices_and_only_removes_expired_rows(tmp_path, monkeypatch):
    async def scenario():
        hass = await home_assistant(tmp_path)
        store = TimelineStore(hass, "test", 7)
        today = slot("2026-06-02T22:00:00+00:00", provider_price=0.2)
        recent = slot("2026-06-02T12:00:00+00:00")
        expired = slot("2026-05-25T00:00:00+02:00")
        invalid = slot("invalid")
        store.replace_slots([today, recent.to_dict(), expired, invalid])
        assert store.normalize_slot_timezones("Europe/Berlin") == 3
        assert store.compact_historical_slot_metadata("Europe/Berlin") == 2
        assert store.compact_historical_slot_metadata("Europe/Berlin") == 0
        assert store.purge_old_slots("Europe/Berlin") == 1
        history, active = store.get_slots()
        assert history == {
            "start_time": "2026-06-02T14:00:00+02:00", "market_price_per_kwh": -0.1, "price_per_kwh": -0.1,
        }
        assert active["provider_final_price_per_kwh"] == 0.2
        assert active["start_time"] == "2026-06-03T00:00:00+02:00"
        store.upsert_slots([invalid])
        assert store.purge_old_slots("Europe/Berlin") == 1
        await store.async_save()
        restored = TimelineStore(hass, "test", 7)
        await restored.async_load()
        assert restored.get_slots() == [history, active]

    monkeypatch.setattr(store_module, "datetime", Clock)
    asyncio.run(scenario())


def test_staged_slots_can_be_replaced_promoted_and_expired_independently(tmp_path, monkeypatch):
    async def scenario():
        store = TimelineStore(await home_assistant(tmp_path), "test", 7)
        today = Clock.now_utc.date()
        current = slot("2026-06-03T00:00:00+00:00", price=0.3)
        next_day = slot("2026-06-04T00:00:00+00:00", provider_price=0.5)
        old = slot("2026-06-02T00:00:00+00:00")
        bad = slot("invalid")
        store.replace_staged_slots([current, next_day.to_dict(), old, bad])
        assert store.normalize_staged_slot_timezones("Europe/Berlin") == 4
        store.upsert_staged_slots([bad])
        assert store.purge_old_staged_slots("Europe/Berlin") == 2
        assert store.clear_staged_slots_for_dates("Europe/Berlin", set()) == 0
        assert store.clear_staged_slots_for_dates("Europe/Berlin", {today + timedelta(days=1)}) == 1
        store.upsert_staged_slots([next_day, bad])
        assert store.clear_staged_slots_from_date("Europe/Berlin", today + timedelta(days=1)) == 1
        assert store.promote_staged_slots_for_date("Europe/Berlin", today + timedelta(days=1)) == 0
        store.upsert_staged_slots([next_day])
        assert store.promote_staged_slots_for_date("Europe/Berlin", today) == 1
        assert [row["price_per_kwh"] for row in store.get_slots()] == [0.3]
        assert [row["provider_final_price_per_kwh"] for row in store.get_staged_slots()] == [0.5]

    monkeypatch.setattr(store_module, "datetime", Clock)
    asyncio.run(scenario())


def test_rollups_preserve_yesterday_and_merge_late_data_after_offline_day(tmp_path, monkeypatch):
    async def scenario():
        hass = await home_assistant(tmp_path)
        store = TimelineStore(hass, "test", 7)
        monkeypatch.setattr(Clock, "now_utc", datetime(2026, 6, 1, 10, tzinfo=timezone.utc))
        book(store, "2026-05-31T12:00:00+00:00")
        book(store, "2026-06-01T10:00:00+00:00")
        assert store.compact_old_consumption_slots_to_daily_rollups("UTC") == 1
        assert store.promote_completed_months_from_daily_rollups("UTC") == 0
        assert list(store.get_consumption_daily_rollups()) == ["2026-05-31"]
        await store.async_save()

        monkeypatch.setattr(Clock, "now_utc", datetime(2026, 6, 3, 10, tzinfo=timezone.utc))
        store = TimelineStore(hass, "test", 7)
        await store.async_load()
        book(store, "2026-06-02T12:00:00+00:00", 2, 0.2)
        assert store.compact_old_consumption_slots_to_daily_rollups("UTC") == 2
        assert store.promote_completed_months_from_daily_rollups("UTC") == 1
        assert list(store.get_consumption_daily_rollups()) == ["2026-06-01", "2026-06-02"]
        assert store.get_consumption_monthly_rollups()["2026-05"]["energy_cost"] == -0.1
        book(store, "2026-05-31T13:00:00+00:00", 2, 0.5)
        assert store.compact_old_consumption_slots_to_daily_rollups("UTC") == 1
        assert store.promote_completed_months_from_daily_rollups("UTC") == 1
        total = store.get_consumption_monthly_rollups()["2026-05"]
        assert total["consumption_kwh"] == 3
        assert total["energy_cost"] == pytest.approx(0.9)
        assert store.promote_completed_months_from_daily_rollups("UTC") == 0

    monkeypatch.setattr(store_module, "datetime", Clock)
    asyncio.run(scenario())


def test_storage_reset_dry_run_and_meter_snapshot(tmp_path, monkeypatch):
    async def scenario():
        store = TimelineStore(await home_assistant(tmp_path), "test", 7)
        start = "2026-06-03T10:00:00+00:00"
        store.upsert_slots([slot(start)])
        store.upsert_staged_slots([slot("2026-06-04T00:00:00+00:00")])
        store.upsert_source({"id": "primary", "priority": 0})
        store.set_source_health("primary", False, "cannot_connect")
        book(store, start, 1, None)
        assert store.purge_unpriced_consumption_slots() == 1
        book(store, start, 1, -0.1)
        book(store, start, 2, 0.2)
        book(store, start, 0, 0.2)
        assert store.get_consumption_slots()[0]["energy_cost"] == pytest.approx(0.3)
        store.set_consumption_last_snapshot(taken_at=start, energy_kwh=100)
        store.add_consumption_power_bucket(start_time=start, end_time="2026-06-03T10:15:00+00:00",
                                           avg_power_w=200, max_power_w=500, min_5m_power_w=160)
        store.upsert_scheduled_tariff_change({"effective_from": "2026-06-10"})
        store.set_plan("washer", {"status": "ok"})
        scope = {"clear_slots": False, "clear_sources": False, "clear_consumption": True}
        preview = store.clear_runtime_state(**scope, preserve_last_snapshot=True, dry_run=True)
        assert store.get_consumption_slots()
        assert store.get_consumption_power_buckets()
        assert preview["preserved_last_snapshot"] == 1
        assert store.clear_runtime_state(**scope, preserve_last_snapshot=True) == preview
        assert store.get_consumption_last_snapshot() == {"taken_at": start, "energy_kwh": 100}
        assert not store.get_consumption_slots()
        assert not store.get_consumption_power_buckets()
        assert store.get_sources() == [{"id": "primary", "priority": 0}]
        assert len(store.get_slots()) == len(store.get_staged_slots()) == 1
        assert store.get_plans()["washer"]["status"] == "ok"
        assert store.get_scheduled_tariff_changes()[0]["effective_from"] == "2026-06-10"
        store.clear_runtime_state(clear_slots=True, clear_sources=True, clear_consumption=True,
                                  preserve_last_snapshot=False)
        assert not store.get_sources()
        assert not store.get_slots()
        assert not store.get_staged_slots()
        assert store.get_consumption_last_snapshot() is None

    monkeypatch.setattr(store_module, "datetime", Clock)
    asyncio.run(scenario())


def test_legacy_rows_roll_into_existing_totals_and_corrupt_rows_are_removed(tmp_path, monkeypatch):
    async def scenario():
        store = TimelineStore(await home_assistant(tmp_path), "test", 7)
        old = "2026-03-31T12:00:00+00:00"
        yesterday = "2026-06-02T12:00:00+00:00"
        for expected in (1, 2):
            book(store, old, 1, None)
            book(store, old, 1, None)
            book(store, old, 1, 0.1)
            assert store.purge_old_consumption_slots("UTC", 31) == 1
            assert store.get_consumption_monthly_rollups()["2026-03"]["consumption_kwh"] == expected * 3
        book(store, yesterday, 2, 0.2)
        assert store.purge_old_consumption_slots("UTC", 31) == 0
        assert store.compact_old_consumption_slots_to_daily_rollups("UTC") == 1
        book(store, yesterday, 3, 0.2)
        assert store.compact_old_consumption_slots_to_daily_rollups("UTC") == 1
        assert store.get_consumption_daily_rollups()["2026-06-02"]["consumption_kwh"] == 5

        consumption = store._data["consumption"]
        consumption["slots"]["invalid"] = {}
        assert store.purge_old_consumption_slots("UTC", 31) == 1
        consumption["slots"]["invalid"] = {}
        assert store.compact_old_consumption_slots_to_daily_rollups("UTC") == 1
        consumption["daily_rollups"]["invalid"] = {}
        assert store.promote_completed_months_from_daily_rollups("UTC") == 1
        store.add_consumption_power_bucket(start_time=old, end_time=old, avg_power_w=0, max_power_w=0, min_5m_power_w=0)
        store.add_consumption_power_bucket(start_time="invalid", end_time="invalid", avg_power_w=0, max_power_w=0, min_5m_power_w=0)
        assert store.purge_old_power_buckets("UTC", 26) == 2
        assert store.get_consumption_power_buckets() == []

    monkeypatch.setattr(store_module, "datetime", Clock)
    asyncio.run(scenario())


def test_store_upserts_sources_plans_and_tariffs_by_identity(tmp_path):
    async def scenario():
        store = TimelineStore(await home_assistant(tmp_path), "test", 7)
        store.upsert_source({"id": "secondary", "priority": 1})
        store.upsert_source({"id": "primary", "priority": 0})
        store.upsert_source({"id": "secondary", "priority": 1, "enabled": False})
        assert [item["id"] for item in store.get_sources()] == ["primary", "secondary"]
        assert store.get_source("secondary")["enabled"] is False
        assert store.get_source("missing") is None
        assert store.delete_source("secondary")
        assert not store.delete_source("secondary")
        store.replace_plans({"washer": {"status": "ok"}})
        assert store.delete_plan("washer")
        assert not store.delete_plan("washer")
        store.upsert_scheduled_tariff_change({"effective_from": "2026-06-10", "billing_slot_minutes": 60})
        store.upsert_scheduled_tariff_change({"effective_from": "2026-06-10", "billing_slot_minutes": 15})
        assert [item["billing_slot_minutes"] for item in store.get_scheduled_tariff_changes()] == [15]

    asyncio.run(scenario())
