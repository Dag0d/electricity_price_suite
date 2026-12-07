from __future__ import annotations

import pytest

from custom_components.electricity_price_suite.tariff_schedule import (
    derive_absolute_surcharge_from_final_prices,
    parse_effective_from,
    parse_final_price_lines,
    round_absolute_surcharge,
)


def test_parse_final_price_lines_supports_sequence_format():
    values = parse_final_price_lines(
        effective_from=parse_effective_from("2026-06-01"),
        timezone_name="Europe/Berlin",
        billing_slot_minutes=15,
        final_price_lines="0.2100\n0.3760\n0.2980",
        sequence_start="00:15",
    )

    assert values == [
        ("2026-06-01T00:15:00+02:00", 0.21),
        ("2026-06-01T00:30:00+02:00", 0.376),
        ("2026-06-01T00:45:00+02:00", 0.298),
    ]


def test_derive_absolute_surcharge_from_final_prices_uses_matching_market_slots():
    result = derive_absolute_surcharge_from_final_prices(
        market_prices_by_start={
            "2026-06-01T00:00:00+02:00": 0.10,
            "2026-06-01T00:15:00+02:00": 0.20,
            "2026-06-01T00:30:00+02:00": -0.05,
        },
        final_prices=[
            ("2026-06-01T00:00:00+02:00", 0.1785),
            ("2026-06-01T00:15:00+02:00", 0.2975),
            ("2026-06-01T00:30:00+02:00", 0.0),
        ],
        surcharge_percent=0.0,
        tax_percent=19.0,
    )

    assert result["samples_total"] == 3
    assert result["samples_used"] == 3
    assert round(result["derived_absolute_surcharge"], 6) == 0.05


def test_round_absolute_surcharge_limits_precision_to_5_decimals():
    assert round_absolute_surcharge(0.16582697478991598) == 0.16583


@pytest.mark.parametrize(("value", "error"), [
    ("", "missing_effective_from"), ("2026-02-31", "invalid_effective_from"),
])
def test_effective_date_validation(value, error):
    with pytest.raises(ValueError, match=error):
        parse_effective_from(value)


@pytest.mark.parametrize(("lines", "start", "error"), [
    ("", None, "missing_final_price_lines"),
    ("0.1", "25:00", "invalid_sequence_start"),
    ("0.1", "xx:00", "invalid_sequence_start"),
    ("no-price", None, "invalid_final_price_line"),
    ("00:00 not-a-price", None, "invalid_final_price_line"),
    ("10 123", None, "invalid_final_price_line"),
    ("00:00 0.2 extra", None, "invalid_final_price_line"),
    ("00:00 0.2\n0.1", None, "mixed_final_price_line_formats"),
])
def test_final_price_input_validation(lines, start, error):
    with pytest.raises(ValueError, match=error):
        parse_final_price_lines(
            effective_from=parse_effective_from("2026-06-01"), timezone_name="Europe/Berlin",
            billing_slot_minutes=15, final_price_lines=lines, sequence_start=start,
        )


def test_explicit_final_prices_use_configured_timezone_and_decimal_separator():
    result = parse_final_price_lines(
        effective_from=parse_effective_from("2026-06-01"), timezone_name="Europe/Berlin",
        billing_slot_minutes=60, final_price_lines="13:00 0,10\n16:00 -0,20", sequence_start=None,
    )
    assert result == [("2026-06-01T13:00:00+02:00", 0.1), ("2026-06-01T16:00:00+02:00", -0.2)]


@pytest.mark.parametrize(("markets", "sample_count", "tax", "error"), [
    ({}, 2, 19, "need_at_least_3_final_price_samples"),
    ({}, 3, 19, "not_enough_matching_market_slots"),
    ({}, 3, -100, "invalid_tax_factor"),
])
def test_calibration_rejects_insufficient_samples_and_invalid_tax(markets, sample_count, tax, error):
    with pytest.raises(ValueError, match=error):
        derive_absolute_surcharge_from_final_prices(
            market_prices_by_start=markets,
            final_prices=[(f"2026-06-01T0{index}:00:00+02:00", 0.2) for index in range(sample_count)],
            surcharge_percent=0, tax_percent=tax,
        )
