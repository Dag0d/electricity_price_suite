"""Verify the program identifiers and profile formats exchanged by EPS actions."""

from unittest.mock import Mock

import pytest

from custom_components.electricity_price_suite.logger_utils import display_program_name, normalize_program_key
from custom_components.electricity_price_suite.plan_manager import build_no_candidate_result, load_profile_logger_profile
from custom_components.electricity_price_suite.profile_utils import (
    loaded_profile_from_export,
    resample_profile_slots,
    service_profile_result_from_export,
)
from custom_components.electricity_price_suite.validation import parse_program_list


@pytest.mark.parametrize(("name", "key"), [(None, None), (" ", None), ("!?", None), ("Öko + Heiß", "oko_heiss")])
def test_program_key_normalization(name, key):
    assert normalize_program_key(name) == key
    assert display_program_name("oko_heiss") == "Oko Heiss"


def test_program_lists_allow_ui_tags_and_legacy_comma_separated_names():
    assert parse_program_list("") == []
    assert parse_program_list(" Eco, Fast, , !? ") == ["eco", "fast"]
    assert parse_program_list([" Eco ", "", "Fast"]) == ["eco", "fast"]


@pytest.mark.parametrize(("original", "target", "expected"), [
    (15, 15, [1.0, 0.5, 0.25]),
    (15, 30, [1.5, 0.25]),
    (30, 15, [0.5, 0.5, 0.25, 0.25, 0.125, 0.125]),
    (15, 20, None), (20, 15, None), (0, 15, None),
])
def test_resampling_preserves_energy(original, target, expected):
    values = [1.0, 0.5, 0.25]
    result = resample_profile_slots(values, original, target)
    if expected is None:
        assert result is None
    else:
        assert result == expected
        assert sum(result) == pytest.approx(sum(values))


@pytest.mark.parametrize(("slots", "length"), [([], 15), (["invalid"], 15), ([0.1], None), ([0.1], 0)])
def test_invalid_profile_export_is_rejected(slots, length):
    assert loaded_profile_from_export(
        {"slots_kwh": slots, "slot_minutes": length}, entity_id="sensor.logger",
    ) is None


def test_profile_export_default_runtime_and_resample_errors():
    exported = {"slots_kwh": ["0.25", "0.5"], "slot_minutes": 15, "program_key": "eco"}
    profile = loaded_profile_from_export(exported, entity_id="sensor.logger")
    assert profile.energy_profile == [0.25, 0.5]
    assert profile.runtime_minutes == 30
    assert profile.profile_meta["program_key"] == "eco"
    result = service_profile_result_from_export(
        None, runtime_data={"internal_slot_minutes": 15}, desired_slot_minutes=23,
    )
    assert not result.ok
    assert result.reason == "invalid_desired_slot_minutes"
    assert result.payload["stored_slot_minutes"] == 15
    assert service_profile_result_from_export(
        None, runtime_data={"internal_slot_minutes": 15}, desired_slot_minutes=None,
    ).reason == "profile_not_found"


@pytest.mark.parametrize(("key", "exported", "metadata", "error"), [
    (None, None, None, "missing_program_key"),
    ("eco", None, None, "profile_not_found"),
    ("eco", None, {"run_count": 1}, "profile_export_unavailable"),
    ("eco", {"slots_kwh": []}, {}, "profile_missing_slots"),
    ("eco", {"slots_kwh": [0.1], "slot_minutes": "bad"}, {}, "profile_invalid_slot_minutes"),
    ("eco", {"slots_kwh": ["bad"], "slot_minutes": 15}, {}, "profile_invalid_slots"),
])
def test_plan_distinguishes_unusable_logger_profiles(key, exported, metadata, error):
    logger = Mock()
    logger.get_profile_export.return_value = exported
    logger.get_profile_runtime_data.return_value = metadata
    assert load_profile_logger_profile(logger, profile_logger_entity="sensor.logger", program_key=key) == (
        None, None, None, None, error,
    )
    result = build_no_candidate_result("UTC", error)
    assert result.status == "no-candidate"
    assert result.reason == error
    assert result.best_start is None
