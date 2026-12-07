"""Keep credentials out of provider results and logs."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from aiohttp import ClientResponseError, RequestInfo
from yarl import URL

from custom_components.electricity_price_suite import providers


@pytest.mark.parametrize(("status", "reason"), [(401, "invalid_auth"), (403, "invalid_auth"), (503, "http_503")])
def test_entsoe_http_errors_do_not_expose_request_url(monkeypatch, caplog, status, reason):
    url = URL("https://example.invalid/?securityToken=test-private-token")
    request = RequestInfo(url=url, method="GET", headers={}, real_url=url)
    error = ClientResponseError(request, (), status=status)
    monkeypatch.setattr(providers, "_fetch_entsoe", AsyncMock(side_effect=error))
    slots, attempt = asyncio.run(providers.fetch_from_source(None, {"type": "entsoe", "token": "test-private-token"}))
    assert slots == []
    assert attempt.reason == reason
    assert "test-private-token" not in repr(attempt.to_dict()) + caplog.text


@pytest.mark.parametrize(("payload", "reason"), [
    ({"errors": [{"extensions": {"code": "UNAUTHENTICATED"}, "message": "test-private-token"}]}, "invalid_auth"),
    ({"data": {"viewer": {"homes": [{"currentSubscription": {}}]}}}, "invalid_tibber_home"),
])
def test_tibber_returns_safe_error_for_auth_and_home_selection(monkeypatch, payload, reason):
    response = Mock()
    response.json = AsyncMock(return_value=payload)

    class Request:
        async def __aenter__(self):
            return response

        async def __aexit__(self, *exc):
            return False

    request = Request()
    monkeypatch.setattr(providers, "async_get_clientsession", lambda hass: SimpleNamespace(post=lambda *args, **kwargs: request))
    slots, attempt = asyncio.run(providers.fetch_from_source(None, {
        "id": "tibber", "type": "tibber", "token": "test-private-token", "home_index": 1,
    }))
    assert slots == []
    assert attempt.reason == reason
    assert "test-private-token" not in repr(attempt.to_dict())
