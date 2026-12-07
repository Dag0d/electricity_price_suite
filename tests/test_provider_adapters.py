"""Verify provider requests and normalized responses without network access."""

import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from custom_components.electricity_price_suite import providers

START = datetime(2026, 6, 1, tzinfo=timezone.utc)
STAMP = int(START.timestamp())


class MockResponse:
    def __init__(self, *, json_data=None, xml=""):
        self.response = Mock()
        self.response.json = AsyncMock(return_value=json_data)
        self.response.text = AsyncMock(return_value=xml)

    async def __aenter__(self):
        return self.response

    async def __aexit__(self, *_):
        return False


def fetch(monkeypatch, provider, responses, **data):
    session = Mock()
    session.get.side_effect = responses
    session.post.side_effect = responses
    monkeypatch.setattr(providers, "async_get_clientsession", lambda _: session)
    hass = SimpleNamespace(config=SimpleNamespace(time_zone="Europe/Berlin"))
    slots, attempt = asyncio.run(providers.fetch_from_source(
        hass, {"id": "test-provider", "type": provider, "market_area": "DE-LU", **data},
    ))
    return slots, attempt, session


def test_smard_hourly_and_negative_prices(monkeypatch):
    slots, attempt, session = fetch(monkeypatch, "smard", [
        MockResponse(json_data={"timestamps": [123, 456]}),
        MockResponse(json_data={"series": [[STAMP * 1000, -50], [STAMP * 1000, None], [], None]}),
        MockResponse(json_data={"series": [[(STAMP + 3600) * 1000, 40]]}),
    ], duration_minutes=60)
    assert attempt.success
    assert [slot.market_price_per_kwh for slot in slots] == [-0.05, 0.04]
    assert session.get.call_args_list[0].args[0].endswith("index_hour.json")


@pytest.mark.parametrize(("duration", "expected"), [(15, [-0.02, 0.0, 0.02, 0.04]), (60, [0.01])])
def test_energy_charts_aggregates_only_complete_hours(monkeypatch, duration, expected):
    result = MockResponse(json_data={
        "unix_seconds": [STAMP + i * 900 for i in range(5)],
        "price": [-20, 0, 20, 40, None],
    })
    slots, attempt, session = fetch(monkeypatch, "energy_charts", [result],
                                    market_area="DE", duration_minutes=duration)
    assert attempt.success
    assert [slot.market_price_per_kwh for slot in slots] == pytest.approx(expected)
    assert session.get.call_args.kwargs["params"]["bzn"] == "DE-LU"


def test_entsoe_hourly_prefers_quarter_hour_prices_and_filters_other_sequences(monkeypatch):
    def period(resolution, points):
        return (
            "<Period><timeInterval><start>2026-06-01T00:00Z</start>"
            "<end>2026-06-01T01:00Z</end></timeInterval>"
            f"<resolution>{resolution}</resolution>"
            + "".join(f"<Point><position>{i}</position><price.amount>{p}</price.amount></Point>" for i, p in points)
            + "</Period>"
        )

    xml = (
        '<Publication_MarketDocument xmlns="urn:iec62325.351:tc57wg16:451-3:publicationdocument:7:3">'
        "<TimeSeries><sequenceNumber>2</sequenceNumber>"
        + period("PT60M", [(1, 200)])
        + "</TimeSeries><TimeSeries><curveType>A03</curveType><sequenceNumber>1</sequenceNumber>"
        + period("PT60M", [(1, 500)])
        + period("PT15M", [(1, -60), (3, 20)])
        + "</TimeSeries></Publication_MarketDocument>"
    )
    slots, attempt, session = fetch(monkeypatch, "entsoe", [MockResponse(xml=xml)],
                                    token="mock-token", duration_minutes=60)
    assert attempt.success
    assert len(slots) == 1
    assert slots[0].market_price_per_kwh == pytest.approx(-0.02)
    assert session.get.call_args.kwargs["params"]["documentType"] == "A44"


def test_tibber_uses_selected_home_and_keeps_gross_price(monkeypatch):
    data = {"data": {"viewer": {"homes": [
        {"currentSubscription": None},
        {"currentSubscription": {"priceInfo": {
            "today": [{"startsAt": START.isoformat(), "energy": -0.02, "total": 0.12}],
            "tomorrow": [{"startsAt": None, "energy": 0.2}],
        }}},
    ]}}}
    slots, attempt, session = fetch(monkeypatch, "tibber", [MockResponse(json_data=data)],
                                    token="mock-token", home_index=1)
    assert attempt.success
    assert len(slots) == 1
    assert slots[0].market_price_per_kwh == -0.02
    assert slots[0].provider_final_price_per_kwh == 0.12
    assert "QUARTER_HOURLY" in session.post.call_args.kwargs["json"]["query"]
    assert session.post.call_args.kwargs["headers"]["Authorization"] == "Bearer mock-token"


@pytest.mark.parametrize(("provider", "data", "response", "reason"), [
    ("tibber", {}, None, "invalid_auth"),
    ("tibber", {"token": "mock-token"}, {"data": {"viewer": {"homes": []}}}, "no_tibber_homes"),
    ("smard", {"market_area": ""}, None, "missing_market_area"),
    ("smard", {"market_area": "absent"}, None, "unsupported_market_area"),
    ("energy_charts", {}, {"unix_seconds": [STAMP], "price": []}, "cannot_connect"),
    ("unknown", {}, None, "unsupported_source_type"),
])
def test_provider_failures_are_safe(monkeypatch, provider, data, response, reason):
    slots, attempt, _ = fetch(monkeypatch, provider, [MockResponse(json_data=response)], **data)
    assert not slots
    assert not attempt.success
    assert attempt.reason == reason


@pytest.mark.parametrize(("message", "reason"), [
    ("Security token is not authorized", "invalid_auth"),
    ("No matching publication for the requested period", "cannot_connect"),
])
def test_entsoe_xml_acknowledgement_is_not_treated_as_prices(monkeypatch, message, reason):
    xml = f'<Acknowledgement_MarketDocument xmlns="urn:ack"><Reason><text>{message}</text></Reason></Acknowledgement_MarketDocument>'
    slots, attempt, _ = fetch(monkeypatch, "entsoe", [MockResponse(xml=xml)], token="mock-token")
    assert not slots
    assert attempt.reason == reason


def test_entsoe_accepts_legacy_hourly_series_only_for_hourly_billing(monkeypatch):
    xml = (
        '<Publication_MarketDocument xmlns="urn:iec62325.351:tc57wg16:451-3:publicationdocument:7:3">'
        '<TimeSeries><Period><resolution>PT60M</resolution></Period>'
        '<Period><timeInterval><start>2026-06-01T00:00Z</start><end>2026-06-01T01:00Z</end></timeInterval>'
        '<resolution>PT30M</resolution></Period>'
        '<Period><timeInterval><start>2026-06-01T00:00Z</start><end>2026-06-01T01:00Z</end></timeInterval>'
        '<resolution>PT60M</resolution><Point><position>invalid</position></Point>'
        '<Point><position>1</position><price.amount>80</price.amount></Point></Period></TimeSeries>'
        '</Publication_MarketDocument>'
    )
    slots, attempt, _ = fetch(monkeypatch, "entsoe", [MockResponse(xml=xml)],
                              token="mock-token", duration_minutes=60, market_area="de-lu")
    assert attempt.success
    assert [row.price_per_kwh for row in slots] == [0.08]
    slots, attempt, _ = fetch(monkeypatch, "entsoe", [MockResponse(xml=xml)], token="mock-token")
    assert not slots
    assert attempt.reason == "no_slots"


def test_normalization_ignores_invalid_rows_and_incomplete_hours():
    assert not providers.normalize_slots({}, {})
    assert not providers.normalize_slots([
        None, {"start_time": START.isoformat(), "price_per_kwh": "invalid"},
    ], {"id": "test"})
    assert not providers._aggregate_15_to_60_rows([
        {"start_time": "invalid"},
        {"start_time": START.isoformat()},
        {"start_time": START.isoformat(), "price_per_kwh": 0.1},
    ])
    aggregated = providers._aggregate_15_to_60_rows([
        {"start_time": f"2026-06-01T00:{minute:02d}:00+00:00",
         "market_price_per_kwh": 0.1, "provider_final_price_per_kwh": 0.2}
        for minute in (0, 15, 30, 45)
    ])
    assert aggregated[0]["provider_final_price_per_kwh"] == 0.2
