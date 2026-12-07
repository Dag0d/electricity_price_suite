from __future__ import annotations

import pytest

from custom_components.electricity_price_suite.optimizer import optimize_runtime


@pytest.mark.parametrize(("overrides", "reason"), [
    ({"deadline_minutes": -10}, "invalid_deadline_minutes"),
    ({"latest_finish": "broken"}, "invalid_latest_finish"),
    ({"energy_profile": ["broken"]}, "invalid_energy_profile"),
    ({"duration_minutes": None}, "no_duration_or_profile"),
    ({"slots": [{"start_time": "invalid", "price_per_kwh": 0.1}]}, "no_valid_slots_after_parse"),
])
def test_optimizer_distinguishes_invalid_inputs(overrides, reason):
    kwargs = {
        "slots": [{"start_time": "2026-03-06T10:15:00+00:00", "price_per_kwh": 0.1}],
        "timezone_name": "UTC", "billing_slot_minutes": 15, "duration_minutes": 15,
        "energy_profile": None, "profile_slot_minutes": None, "max_extra_cost_percent": 0,
        "prefer_earliest": True, "start_mode": "now", "start_in_minutes": 0,
        "deadline_mode": "none", "deadline_minutes": None, "latest_start": None,
        "latest_finish": None, "align_start_to_billing_slot": True,
        "reference_time": "2026-03-06T10:00:00+00:00",
    }
    assert optimize_runtime(**(kwargs | overrides)).reason == reason


@pytest.mark.parametrize(("duration", "energy", "expected"), [
    (None, [0.2, 0.4], [0.2, 0.4]),
    (22.5, [0.2], [0.2, 0.5]),
    (15, [0.2, 0.4], [0.2]),
])
def test_optimizer_shapes_profiles_and_honors_finish_deadline(duration, energy, expected):
    result = optimize_runtime(
        slots=[{"start_time": f"2026-03-06T10:{minute:02d}:00+00:00", "price_per_kwh": 0.1}
               for minute in (0, 15, 30, 45)],
        timezone_name="UTC", billing_slot_minutes=15, duration_minutes=duration,
        energy_profile=energy, profile_slot_minutes=15, max_extra_cost_percent=0,
        prefer_earliest=True, start_mode="in", start_in_minutes=7, deadline_mode="finish_within",
        deadline_minutes=60, latest_start=None, latest_finish=None, align_start_to_billing_slot=True,
        reference_time="2026-03-06T10:00:00+00:00",
    )
    assert result.status == "ok"
    assert result.best_start == "2026-03-06T10:15+00:00"
    assert result.profile_used == expected


@pytest.mark.parametrize(("reference", "reason"), [
    ("09:59", "incomplete_price_coverage_for_candidates"),
    ("10:00", "candidates_blocked_by_time_and_price_coverage"),
])
def test_optimizer_does_not_schedule_a_run_across_price_gaps(reference, reason):
    result = optimize_runtime(
        slots=[{"start_time": f"2026-03-06T10:{minute}:00+00:00", "price_per_kwh": 0.1}
               for minute in ("00", "45")],
        timezone_name="UTC", billing_slot_minutes=15, duration_minutes=30, energy_profile=None,
        profile_slot_minutes=None, max_extra_cost_percent=0, prefer_earliest=True,
        start_mode="now", start_in_minutes=0, deadline_mode="none", deadline_minutes=None,
        latest_start=None, latest_finish=None, align_start_to_billing_slot=True,
        reference_time=f"2026-03-06T{reference}:00+00:00",
    )
    assert result.status == "no-candidate"
    assert result.reason == reason


def test_optimizer_allows_fine_grained_profile_start():
    slots = [
        {"start_time": "2026-03-06T10:00:00+01:00", "price_per_kwh": 0.40},
        {"start_time": "2026-03-06T10:15:00+01:00", "price_per_kwh": 0.10},
        {"start_time": "2026-03-06T10:30:00+01:00", "price_per_kwh": 0.10},
        {"start_time": "2026-03-06T10:45:00+01:00", "price_per_kwh": 0.40},
    ]

    result = optimize_runtime(
        slots=slots,
        timezone_name="Europe/Berlin",
        billing_slot_minutes=15,
        duration_minutes=20,
        energy_profile=[1.0, 1.0, 1.0, 1.0],
        profile_slot_minutes=5,
        max_extra_cost_percent=0.0,
        prefer_earliest=False,
        start_mode="now",
        start_in_minutes=0,
        deadline_mode="none",
        deadline_minutes=None,
        latest_start="2026-03-06T10:25:00+01:00",
        latest_finish=None,
        align_start_to_billing_slot=False,
        reference_time="2026-03-06T10:00:00+01:00",
    )

    assert result.status == "ok"
    assert result.best_start == "2026-03-06T10:15+01:00"
    assert result.best_end == "2026-03-06T10:35+01:00"


def test_optimizer_no_candidate_when_window_too_short():
    slots = [
        {"start_time": "2026-03-06T10:00:00+01:00", "price_per_kwh": 0.20},
        {"start_time": "2026-03-06T10:15:00+01:00", "price_per_kwh": 0.22},
    ]

    result = optimize_runtime(
        slots=slots,
        timezone_name="Europe/Berlin",
        billing_slot_minutes=15,
        duration_minutes=45,
        energy_profile=None,
        profile_slot_minutes=None,
        max_extra_cost_percent=1.0,
        prefer_earliest=True,
        start_mode="now",
        start_in_minutes=0,
        deadline_mode="none",
        deadline_minutes=None,
        latest_start="2026-03-06T10:00:00+01:00",
        latest_finish="2026-03-06T10:30:00+01:00",
        align_start_to_billing_slot=False,
        reference_time="2026-03-06T10:00:00+01:00",
    )

    assert result.status == "no-candidate"
    assert result.reason == "window_too_short_for_duration"


def test_optimizer_ceil_does_not_return_already_passed_slot_start():
    slots = [
        {"start_time": "2026-03-07T15:45:00+01:00", "price_per_kwh": 0.20},
        {"start_time": "2026-03-07T16:00:00+01:00", "price_per_kwh": 0.25},
        {"start_time": "2026-03-07T16:15:00+01:00", "price_per_kwh": 0.30},
    ]

    result = optimize_runtime(
        slots=slots,
        timezone_name="Europe/Berlin",
        billing_slot_minutes=15,
        duration_minutes=15,
        energy_profile=None,
        profile_slot_minutes=None,
        max_extra_cost_percent=0.0,
        prefer_earliest=True,
        start_mode="now",
        start_in_minutes=0,
        deadline_mode="start_within",
        deadline_minutes=60,
        latest_start=None,
        latest_finish=None,
        align_start_to_billing_slot=True,
        reference_time="2026-03-07T15:45:15+01:00",
    )

    assert result.status == "ok"
    assert result.best_start == "2026-03-07T16:00+01:00"


def test_optimizer_rejects_invalid_latest_start():
    slots = [
        {"start_time": "2026-03-07T16:00:00+01:00", "price_per_kwh": 0.20},
        {"start_time": "2026-03-07T16:15:00+01:00", "price_per_kwh": 0.25},
    ]

    result = optimize_runtime(
        slots=slots,
        timezone_name="Europe/Berlin",
        billing_slot_minutes=15,
        duration_minutes=15,
        energy_profile=None,
        profile_slot_minutes=None,
        max_extra_cost_percent=0.0,
        prefer_earliest=True,
        start_mode="now",
        start_in_minutes=0,
        deadline_mode="none",
        deadline_minutes=None,
        latest_start="not-a-date",
        latest_finish=None,
        align_start_to_billing_slot=True,
        reference_time="2026-03-07T15:45:15+01:00",
    )

    assert result.status == "no-candidate"
    assert result.reason == "invalid_latest_start"


def test_optimizer_rejects_negative_extra_cost_percent():
    slots = [
        {"start_time": "2026-03-07T16:00:00+01:00", "price_per_kwh": 0.20},
        {"start_time": "2026-03-07T16:15:00+01:00", "price_per_kwh": 0.25},
    ]

    result = optimize_runtime(
        slots=slots,
        timezone_name="Europe/Berlin",
        billing_slot_minutes=15,
        duration_minutes=15,
        energy_profile=None,
        profile_slot_minutes=None,
        max_extra_cost_percent=-1.0,
        prefer_earliest=True,
        start_mode="now",
        start_in_minutes=0,
        deadline_mode="none",
        deadline_minutes=None,
        latest_start=None,
        latest_finish=None,
        align_start_to_billing_slot=True,
        reference_time="2026-03-07T15:45:15+01:00",
    )

    assert result.status == "no-candidate"
    assert result.reason == "invalid_max_extra_cost_percent"


def test_optimizer_reports_all_candidates_in_past():
    slots = [
        {"start_time": "2026-03-07T15:45:00+01:00", "price_per_kwh": 0.20},
        {"start_time": "2026-03-07T16:00:00+01:00", "price_per_kwh": 0.25},
    ]

    result = optimize_runtime(
        slots=slots,
        timezone_name="Europe/Berlin",
        billing_slot_minutes=15,
        duration_minutes=15,
        energy_profile=None,
        profile_slot_minutes=None,
        max_extra_cost_percent=0.0,
        prefer_earliest=True,
        start_mode="in",
        start_in_minutes=-15,
        deadline_mode="none",
        deadline_minutes=None,
        latest_start="2026-03-07T15:45:00+01:00",
        latest_finish=None,
        align_start_to_billing_slot=True,
        reference_time="2026-03-07T15:45:15+01:00",
    )

    assert result.status == "no-candidate"
    assert result.reason == "all_candidates_in_past"


def test_optimizer_handles_negative_prices_with_prefer_earliest():
    slots = [
        {"start_time": "2026-04-26T10:00:00+02:00", "price_per_kwh": -0.3665},
        {"start_time": "2026-04-26T10:15:00+02:00", "price_per_kwh": -0.3700},
        {"start_time": "2026-04-26T10:30:00+02:00", "price_per_kwh": -0.3000},
    ]

    result = optimize_runtime(
        slots=slots,
        timezone_name="Europe/Berlin",
        billing_slot_minutes=15,
        duration_minutes=15,
        energy_profile=None,
        profile_slot_minutes=None,
        max_extra_cost_percent=1.0,
        prefer_earliest=True,
        start_mode="now",
        start_in_minutes=0,
        deadline_mode="none",
        deadline_minutes=None,
        latest_start="2026-04-26T10:30:00+02:00",
        latest_finish=None,
        align_start_to_billing_slot=True,
        reference_time="2026-04-26T09:59:00+02:00",
    )

    assert result.status == "ok"
    assert result.best_start == "2026-04-26T10:00+02:00"
    assert result.best_cost == -0.3665
