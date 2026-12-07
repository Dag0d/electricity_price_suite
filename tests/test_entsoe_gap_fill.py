from __future__ import annotations

from datetime import datetime, timezone
import xml.etree.ElementTree as ET

from custom_components.electricity_price_suite.providers import _append_entsoe_period_rows as append_rows


def test_entsoe_gap_fill_repeats_previous_price_for_missing_positions():
    xml = """
    <Period xmlns="urn:iec62325.351:tc57wg16:451-3:publicationdocument:7:3">
      <Point><position>6</position><price.amount>103.16</price.amount></Point>
      <Point><position>8</position><price.amount>101.10</price.amount></Point>
    </Period>
    """
    period = ET.fromstring(xml)
    rows: list[dict] = []

    append_rows(
        rows,
        period_start=datetime(2026, 4, 30, 22, 0, tzinfo=timezone.utc),
        period_end=datetime(2026, 5, 1, 0, 0, tzinfo=timezone.utc),
        source_minutes=15,
        curve_type="A03",
        points=period.findall("{urn:iec62325.351:tc57wg16:451-3:publicationdocument:7:3}Point"),
    )

    assert len(rows) == 3
    assert rows[0]["start_time"] == "2026-04-30T23:15:00+00:00"
    assert rows[0]["market_price_per_kwh"] == 0.10316
    assert rows[1]["start_time"] == "2026-04-30T23:30:00+00:00"
    assert rows[1]["market_price_per_kwh"] == 0.10316
    assert rows[2]["start_time"] == "2026-04-30T23:45:00+00:00"
    assert rows[2]["market_price_per_kwh"] == 0.1011


def test_entsoe_gap_fill_extends_last_block_to_period_end_for_a03():
    xml = """
    <Period xmlns="urn:iec62325.351:tc57wg16:451-3:publicationdocument:7:3">
      <Point><position>1</position><price.amount>100.00</price.amount></Point>
      <Point><position>6</position><price.amount>103.16</price.amount></Point>
    </Period>
    """
    period = ET.fromstring(xml)
    rows: list[dict] = []

    append_rows(
        rows,
        period_start=datetime(2026, 4, 30, 22, 0, tzinfo=timezone.utc),
        period_end=datetime(2026, 5, 1, 0, 0, tzinfo=timezone.utc),
        source_minutes=15,
        curve_type="A03",
        points=period.findall("{urn:iec62325.351:tc57wg16:451-3:publicationdocument:7:3}Point"),
    )

    assert len(rows) == 8
    assert rows[-3]["start_time"] == "2026-04-30T23:15:00+00:00"
    assert rows[-3]["market_price_per_kwh"] == 0.10316
    assert rows[-2]["start_time"] == "2026-04-30T23:30:00+00:00"
    assert rows[-2]["market_price_per_kwh"] == 0.10316
    assert rows[-1]["start_time"] == "2026-04-30T23:45:00+00:00"
    assert rows[-1]["market_price_per_kwh"] == 0.10316
