from __future__ import annotations

from datetime import datetime, timedelta
from types import SimpleNamespace
from zoneinfo import ZoneInfo

from custom_components.electricity_price_suite import timeline_stats as timeline_stats_module
from custom_components.electricity_price_suite.timeline_stats import (
    expected_slots_for_day,
    has_primary_tomorrow_rows,
    missing_today_tomorrow_primary,
)


def _build_primary_rows_for_day(target_day, tz: ZoneInfo, slot_minutes: int, count: int) -> list[dict]:
    start = datetime.combine(target_day, datetime.min.time(), tzinfo=tz)
    rows: list[dict] = []
    for idx in range(count):
        slot_start = start + timedelta(minutes=slot_minutes * idx)
        rows.append(
            {
                "start_time": slot_start.isoformat(),
                "market_price_per_kwh": 0.1,
                "price_per_kwh": 0.1,
                "provider_final_price_per_kwh": None,
                "source_id": "provider_1_entsoe",
                "source_priority": 0,
                "is_primary_source": True,
                "observed_at": "2026-01-01T00:00:00Z",
            }
        )
    return rows


def test_expected_slots_for_day_handles_dst_boundaries():
    tz = ZoneInfo("Europe/Berlin")

    assert expected_slots_for_day(datetime(2026, 3, 29).date(), tz, 15) == 92
    assert expected_slots_for_day(datetime(2026, 10, 25).date(), tz, 15) == 100
    assert expected_slots_for_day(datetime(2026, 4, 30).date(), tz, 15) == 96


def test_timeline_status_distinguishes_tomorrow_only_and_fallback_coverage():
    compute = timeline_stats_module.compute_timeline_status
    assert compute(today_complete=False, tomorrow_complete=True, has_primary_tomorrow=False,
                   has_preview_tomorrow=False) == "tomorrow_only"
    assert compute(today_complete=True, tomorrow_complete=True, has_primary_tomorrow=False,
                   has_preview_tomorrow=False) == "tomorrow_not_from_provider_1"


def test_weighted_statistics_ignore_unusable_weights_and_prices():
    tz = ZoneInfo("UTC")
    invalid = {"start_time": "invalid", "price_per_kwh": "invalid"}
    other = {"start_time": "2026-06-02T10:00:00+00:00", "price_per_kwh": 0.1}
    assert timeline_stats_module.detect_billing_slot_minutes([invalid, other], "UTC", 15) == 15
    assert timeline_stats_module.weighted_avg([(0.1, 0), (0.2, -1)]) is None
    assert timeline_stats_module.weighted_q([(0.1, 0), (0.2, -1)], 0.2) is None
    now = datetime.fromisoformat(other["start_time"])
    assert timeline_stats_module.current_price_for_now(
        [{**other, "price_per_kwh": None}], now, tz, 15,
    ) == (None, None)


def test_primary_tomorrow_requires_complete_slot_set():
    tz = ZoneInfo("Europe/Berlin")
    today = datetime.now(tz).date()
    tomorrow = today + timedelta(days=1)
    today_expected = expected_slots_for_day(today, tz, 15)
    tomorrow_expected = expected_slots_for_day(tomorrow, tz, 15)

    rows = [
        *_build_primary_rows_for_day(today, tz, 15, today_expected),
        *_build_primary_rows_for_day(tomorrow, tz, 15, max(0, tomorrow_expected - 8)),
    ]

    assert missing_today_tomorrow_primary(rows, "Europe/Berlin", 15) == (False, True)
    assert has_primary_tomorrow_rows(rows, "Europe/Berlin", 15) is False


def test_current_price_does_not_extend_over_missing_slot():
    tz = ZoneInfo("Europe/Berlin")
    start = datetime(2026, 6, 1, 12, 0, tzinfo=tz)
    rows = [
        {"start_time": start.isoformat(), "price_per_kwh": -0.02},
        {"start_time": (start + timedelta(hours=2)).isoformat(), "price_per_kwh": 0.1},
    ]
    assert timeline_stats_module.current_price_for_now(rows, start, tz, 15) == (-0.02, start.isoformat())
    assert timeline_stats_module.current_price_for_now(rows, start + timedelta(minutes=15), tz, 15) == (None, None)


def test_current_price_distinguishes_both_hours_when_clocks_go_back():
    tz = ZoneInfo("Europe/Berlin")
    first = datetime(2026, 10, 25, 2, tzinfo=tz, fold=0)
    second = first.replace(fold=1)
    rows = [
        {"start_time": first.isoformat(), "price_per_kwh": 0.1},
        {"start_time": second.isoformat(), "price_per_kwh": 0.2},
    ]
    assert timeline_stats_module.current_price_for_now(rows, first, tz, 60) == (0.1, first.isoformat())
    assert timeline_stats_module.current_price_for_now(rows, second, tz, 60) == (0.2, second.isoformat())


def test_timeline_updated_at_tracks_prices_and_coverage(monkeypatch):
    tz = ZoneInfo("Europe/Berlin")
    now = datetime(2026, 12, 7, 12, tzinfo=tz)

    class FrozenDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return now.astimezone(tz)

    monkeypatch.setattr(timeline_stats_module, "datetime", FrozenDateTime)
    rows = _build_primary_rows_for_day(now.date(), tz, 60, 24)
    staged = _build_primary_rows_for_day(now.date() + timedelta(days=1), tz, 60, 24)
    store = SimpleNamespace(
        get_slots=lambda: rows,
        get_staged_slots=lambda: staged,
        last_primary_refresh_at=None,
        last_source_chain_fetch_at=None,
        last_successful_source_id=None,
        source_health={},
    )

    def build(previous=None):
        return timeline_stats_module.build_timeline_stats(
            store=store,
            timezone_name="Europe/Berlin",
            currency="EUR",
            round_decimals=4,
            fallback_slot_minutes=60,
            energy_surcharge_percent=0,
            energy_surcharge_absolute=0,
            energy_tax_percent=0,
            previous_attributes=previous,
        ).attributes

    first = build()
    assert first["updated_at"] == now.isoformat()
    assert first["tomorrow_status"] == "preview"

    now += timedelta(hours=1)
    assert build(first) == first
    store.last_source_chain_fetch_at = now.isoformat()
    refreshed = build(first)
    assert refreshed["last_source_chain_fetch_at"] == now.isoformat()
    assert refreshed["updated_at"] == first["updated_at"]

    now += timedelta(minutes=15)
    rows.extend(staged)
    staged.clear()
    promoted = build(refreshed)
    assert promoted["data"] == refreshed["data"]
    assert promoted["tomorrow_status"] == "ok"
    assert promoted["updated_at"] == now.isoformat()

    now += timedelta(minutes=15)
    rows[0]["price_per_kwh"] = 0.2
    repriced = build(promoted)
    assert repriced["updated_at"] == now.isoformat()
