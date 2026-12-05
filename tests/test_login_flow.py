"""End-to-end tests for the portal login sequence (v3.2.4, issue #38).

The portal is mocked with aioresponses using the request/response shapes seen
in a HAR capture of a real browser login.
"""
import re

import pytest
from aioresponses import aioresponses

from custom_components.amerigas.api import (
    AmeriGasAPI,
    AmeriGasAPIError,
    AmeriGasAuthError,
    AmeriGasLoginBlockedError,
    AmeriGasMultipleLocationsError,
)
from custom_components.amerigas.const import (
    API_DASHBOARD_URL,
    API_LOGIN_PAGE_URL,
    API_LOGIN_URL,
    API_VALIDATE_EMAIL_URL,
)

BASE = "https://www.myamerigas.com"
ESIGN_URL = f"{BASE}/eSign/eSign"
SELECT_URL = f"{BASE}/Dashboard/SelectLocationsV1"
DASHBOARD_HTML = (
    "<html><script>var accountSummaryViewModel = "
    '{"ForecastTankLevel": "62", "TankSize": "500", "ShipToAccount": "123"};'
    "</script></html>"
)
PICKER_HTML = "<html><h1>Select a location</h1></html>"


def _mock_pre_login(m: aioresponses) -> None:
    m.get(API_LOGIN_PAGE_URL, status=200, body="<html>login</html>")
    m.post(API_VALIDATE_EMAIL_URL, status=200, payload=True)


def _requests(m: aioresponses) -> list[tuple[str, str]]:
    return [(method, str(url)) for (method, url) in m.requests]


@pytest.mark.asyncio
async def test_single_location_follows_esign_redirect_to_dashboard():
    api = AmeriGasAPI("user@example.com", "pw")
    with aioresponses() as m:
        _mock_pre_login(m)
        m.post(API_LOGIN_URL, payload={"success": True, "redirectUrl": "/eSign/eSign"})
        m.get(ESIGN_URL, status=302, headers={"Location": "/Dashboard/Dashboard"})
        m.get(API_DASHBOARD_URL, status=200, body=DASHBOARD_HTML)

        data = await api.async_get_data()

        assert data["tank_level"] == 62
        assert data["tank_size"] == 500
        sent = _requests(m)
        # Browser order: login page, email check, login, redirect target
        assert sent[0] == ("GET", API_LOGIN_PAGE_URL)
        assert sent[1] == ("POST", API_VALIDATE_EMAIL_URL)
        assert sent[2] == ("POST", API_LOGIN_URL)
        assert ("GET", ESIGN_URL) in sent


@pytest.mark.asyncio
async def test_login_still_works_when_priming_steps_fail():
    """Login page and email check are best effort: failures must not block login."""
    api = AmeriGasAPI("user@example.com", "pw")
    with aioresponses() as m:
        m.get(API_LOGIN_PAGE_URL, status=500)
        m.post(API_VALIDATE_EMAIL_URL, exception=__import__("aiohttp").ClientError("boom"))
        m.post(API_LOGIN_URL, payload={"success": True, "redirectUrl": "/eSign/eSign"})
        m.get(ESIGN_URL, status=302, headers={"Location": "/Dashboard/Dashboard"})
        m.get(API_DASHBOARD_URL, status=200, body=DASHBOARD_HTML)

        data = await api.async_get_data()
        assert data["tank_level"] == 62


@pytest.mark.asyncio
async def test_missing_redirect_url_falls_back_to_dashboard():
    """Pre-v3.2.4 behavior is kept when the portal gives no redirectUrl."""
    api = AmeriGasAPI("user@example.com", "pw")
    with aioresponses() as m:
        _mock_pre_login(m)
        m.post(API_LOGIN_URL, payload={"success": True})
        m.get(API_DASHBOARD_URL, status=200, body=DASHBOARD_HTML)

        data = await api.async_get_data()
        assert data["tank_level"] == 62


@pytest.mark.asyncio
async def test_unexpected_redirect_page_falls_back_to_dashboard():
    api = AmeriGasAPI("user@example.com", "pw")
    with aioresponses() as m:
        _mock_pre_login(m)
        m.post(API_LOGIN_URL, payload={"success": True, "redirectUrl": "/Notice/Terms"})
        m.get(f"{BASE}/Notice/Terms", status=200, body="<html>terms</html>")
        m.get(API_DASHBOARD_URL, status=200, body=DASHBOARD_HTML)

        data = await api.async_get_data()
        assert data["tank_level"] == 62


@pytest.mark.asyncio
async def test_multi_location_raises_clear_error():
    api = AmeriGasAPI("user@example.com", "pw")
    with aioresponses() as m:
        _mock_pre_login(m)
        m.post(
            API_LOGIN_URL,
            payload={"success": True, "redirectUrl": "/Dashboard/SelectLocationsV1"},
        )
        # Dashboard sends a multi-location account back to the picker
        m.get(API_DASHBOARD_URL, status=302, headers={"Location": "/Dashboard/SelectLocationsV1"})
        m.get(SELECT_URL, status=200, body=PICKER_HTML)

        with pytest.raises(AmeriGasMultipleLocationsError):
            await api.async_get_data()


@pytest.mark.asyncio
async def test_multi_location_uses_dashboard_if_portal_shows_one():
    """If the dashboard loads anyway (e.g. a default location), use it."""
    api = AmeriGasAPI("user@example.com", "pw")
    with aioresponses() as m:
        _mock_pre_login(m)
        m.post(
            API_LOGIN_URL,
            payload={"success": True, "redirectUrl": "/Dashboard/SelectLocationsV1"},
        )
        m.get(API_DASHBOARD_URL, status=200, body=DASHBOARD_HTML)

        data = await api.async_get_data()
        assert data["tank_level"] == 62


@pytest.mark.asyncio
async def test_dashboard_without_account_data_raises_api_error():
    api = AmeriGasAPI("user@example.com", "pw")
    with aioresponses() as m:
        _mock_pre_login(m)
        m.post(API_LOGIN_URL, payload={"success": True, "redirectUrl": "/eSign/eSign"})
        m.get(ESIGN_URL, status=200, body="<html>nothing</html>")
        m.get(API_DASHBOARD_URL, status=200, body="<html>nothing</html>")

        with pytest.raises(AmeriGasAPIError) as exc:
            await api.async_get_data()
        assert not isinstance(exc.value, AmeriGasMultipleLocationsError)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("message", "expected"),
    [
        ("The User ID or password is incorrect. Please try again.", AmeriGasAuthError),
        (
            "Sorry, we are unable to process your request at this time. Please check back later.",
            AmeriGasLoginBlockedError,
        ),
    ],
)
async def test_rejected_login_is_classified(message, expected):
    api = AmeriGasAPI("user@example.com", "pw")
    with aioresponses() as m:
        _mock_pre_login(m)
        m.post(API_LOGIN_URL, payload={"success": False, "message": message})

        with pytest.raises(expected):
            await api.async_get_data()
