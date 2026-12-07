from __future__ import annotations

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
