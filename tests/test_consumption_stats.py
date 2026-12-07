from __future__ import annotations

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from custom_components.electricity_price_suite import consumption_stats
from custom_components.electricity_price_suite.consumption_stats import build_consumption_metrics


def test_monthly_basics_and_rolling_power_exclude_outside_window(monkeypatch):
    tz = ZoneInfo("UTC")
    now = datetime(2026, 1, 3, 12, tzinfo=tz)

    class FrozenDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return now.astimezone(tz)

    monkeypatch.setattr(consumption_stats, "datetime", FrozenDateTime)
    common = {"avg_power_w": 200, "max_power_w": 450, "min_5m_power_w": 100}
    metrics = build_consumption_metrics(
        slots=[
            {"start_time": "invalid"},
            {"start_time": "2025-12-31T12:00:00+00:00", "consumption_kwh": 1, "energy_cost": -0.5},
        ],
        daily_rollups={
            "invalid": {"date": "invalid"},
            "yesterday": {"date": "2026-01-02", "consumption_kwh": 2, "energy_cost": 0.5},
            "previous": {"date": "2025-12-30", "consumption_kwh": 1, "energy_cost": 0.5},
        },
        monthly_rollups={"2025-12": {"consumption_kwh": 8, "energy_cost": 1}},
        power_buckets=[
            {"start_time": "invalid"},
            {"start_time": "2026-01-02T11:00:00+00:00", "end_time": "2026-01-02T11:15:00+00:00", **common},
            {"start_time": "2026-01-02T11:55:00+00:00", "end_time": "2026-01-02T12:10:00+00:00", **common},
        ],
        power_active_block=None, timezone_name="UTC", round_decimals=4,
        fixed_fee_monthly_amount=31, fixed_fee_daily_amount=1, fixed_fee_tax_percent=20,
        fixed_fee_values_include_tax=False, current_month_fixed_fee_mode="full",
        avg_price_include_basic_fee=True, consumption_energy_entity="sensor.meter",
    )
    assert metrics["cost_month_incl_basic_fee"] == pytest.approx(41.3)
    assert metrics["cost_last_month"] == 1
    assert metrics["avg_paid_price_last_month"] == pytest.approx(7.54)
    assert metrics["avg_power_24h_w"] == 200
    assert metrics["min_power_24h_w"] == 100
    assert metrics["max_power_24h_w"] == 450


def _today_slot(*, consumption_kwh: float, energy_cost: float) -> dict:
    tz = ZoneInfo("Europe/Berlin")
    now = datetime.now(tz)
    start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    end = start + timedelta(minutes=15)
    return {
        "start_time": start.isoformat(),
        "end_time": end.isoformat(),
        "consumption_kwh": consumption_kwh,
        "price_per_kwh": energy_cost / consumption_kwh,
        "energy_cost": energy_cost,
        "observed_at": now.isoformat(timespec="seconds"),
    }


def test_consumption_metrics_preserve_negative_energy_costs():
    metrics = build_consumption_metrics(
        slots=[_today_slot(consumption_kwh=1.0, energy_cost=-0.25)],
        daily_rollups={},
        monthly_rollups={},
        power_buckets=[],
        power_active_block=None,
        timezone_name="Europe/Berlin",
        round_decimals=4,
        fixed_fee_monthly_amount=0.0,
        fixed_fee_daily_amount=0.0,
        fixed_fee_tax_percent=0.0,
        fixed_fee_values_include_tax=True,
        current_month_fixed_fee_mode="prorated",
        avg_price_include_basic_fee=False,
        consumption_energy_entity="sensor.energy_total",
    )

    assert metrics["cost_today"] == -0.25
    assert metrics["cost_month"] == -0.25
    assert metrics["avg_paid_price_today"] == -0.25
    assert metrics["avg_paid_price_month"] == -0.25


def test_consumption_metrics_mix_negative_energy_costs_with_positive_fixed_fees():
    metrics = build_consumption_metrics(
        slots=[_today_slot(consumption_kwh=1.0, energy_cost=-0.25)],
        daily_rollups={},
        monthly_rollups={},
        power_buckets=[],
        power_active_block=None,
        timezone_name="Europe/Berlin",
        round_decimals=4,
        fixed_fee_monthly_amount=0.0,
        fixed_fee_daily_amount=0.10,
        fixed_fee_tax_percent=0.0,
        fixed_fee_values_include_tax=True,
        current_month_fixed_fee_mode="prorated",
        avg_price_include_basic_fee=True,
        consumption_energy_entity="sensor.energy_total",
    )

    assert metrics["cost_today"] == -0.25
    assert metrics["cost_today_incl_basic_fee"] == pytest.approx(-0.15)
    assert metrics["avg_paid_price_today"] == pytest.approx(-0.15)


def test_consumption_metrics_include_daily_rollups_for_yesterday():
    tz = ZoneInfo("Europe/Berlin")
    yesterday = (datetime.now(tz) - timedelta(days=1)).date()
    metrics = build_consumption_metrics(
        slots=[],
        daily_rollups={
            yesterday.isoformat(): {
                "date": yesterday.isoformat(),
                "consumption_kwh": 2.0,
                "energy_cost": 0.6,
                "updated_at": datetime.now(tz).isoformat(timespec="seconds"),
            }
        },
        monthly_rollups={},
        power_buckets=[],
        power_active_block=None,
        timezone_name="Europe/Berlin",
        round_decimals=4,
        fixed_fee_monthly_amount=0.0,
        fixed_fee_daily_amount=0.0,
        fixed_fee_tax_percent=0.0,
        fixed_fee_values_include_tax=True,
        current_month_fixed_fee_mode="prorated",
        avg_price_include_basic_fee=False,
        consumption_energy_entity="sensor.energy_total",
    )

    assert metrics["consumption_yesterday_kwh"] == 2.0
    assert metrics["cost_yesterday"] == 0.6
    assert metrics["avg_paid_price_yesterday"] == 0.3
