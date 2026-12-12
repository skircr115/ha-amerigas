"""End-to-end tests for the portal login sequence (v3.2.4, issue #38).

The portal is mocked with aioresponses using the request/response shapes seen
in a HAR capture of a real browser login.
"""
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


BLOCKED_MSG = (
    "Sorry, we are unable to process your request at this time."
    "Please check back later.We apologize for any inconvenience"
)


@pytest.mark.asyncio
async def test_direct_login_is_tried_first_and_follows_esign_redirect():
    """A working direct login (v3.2.3 behavior) must not load the login page
    or run the email check: doing so got a working account rejected."""
    api = AmeriGasAPI("user@example.com", "pw")
    with aioresponses() as m:
        m.post(API_LOGIN_URL, payload={"success": True, "redirectUrl": "/eSign/eSign"})
        m.get(ESIGN_URL, status=302, headers={"Location": "/Dashboard/Dashboard"})
        m.get(API_DASHBOARD_URL, status=200, body=DASHBOARD_HTML)

        data = await api.async_get_data()

        assert data["tank_level"] == 62
        assert data["tank_size"] == 500
        sent = _requests(m)
        assert sent[0] == ("POST", API_LOGIN_URL)
        assert ("GET", API_LOGIN_PAGE_URL) not in sent
        assert ("POST", API_VALIDATE_EMAIL_URL) not in sent
        assert ("GET", ESIGN_URL) in sent
        # Same login headers as v3.2.3
        login_call = m.requests[("POST", __import__("yarl").URL(API_LOGIN_URL))][0]
        assert login_call.kwargs["headers"]["User-Agent"] == (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
        )
        assert "Referer" not in login_call.kwargs["headers"]


@pytest.mark.asyncio
async def test_blocked_direct_login_retries_with_browser_sequence():
    api = AmeriGasAPI("user@example.com", "pw")
    with aioresponses() as m:
        m.post(API_LOGIN_URL, payload={"success": False, "message": BLOCKED_MSG})
        m.post(API_LOGIN_URL, payload={"success": True, "redirectUrl": "/eSign/eSign"})
        m.get(ESIGN_URL, status=302, headers={"Location": "/Dashboard/Dashboard"})
        m.get(API_DASHBOARD_URL, status=200, body=DASHBOARD_HTML)

        data = await api.async_get_data()

        assert data["tank_level"] == 62
        sent = _requests(m)
        # direct login, then the browser order: login page, email check, login
        assert sent[0] == ("POST", API_LOGIN_URL)
        assert sent[1] == ("GET", API_LOGIN_PAGE_URL)
        assert sent[2] == ("POST", API_VALIDATE_EMAIL_URL)
        assert len(m.requests[("POST", __import__("yarl").URL(API_LOGIN_URL))]) == 2


@pytest.mark.asyncio
async def test_blocked_twice_raises_login_blocked():
    api = AmeriGasAPI("user@example.com", "pw")
    with aioresponses() as m:
        m.post(API_LOGIN_URL, payload={"success": False, "message": BLOCKED_MSG})
        _mock_pre_login(m)
        m.post(API_LOGIN_URL, payload={"success": False, "message": BLOCKED_MSG})

        with pytest.raises(AmeriGasLoginBlockedError):
            await api.async_get_data()


@pytest.mark.asyncio
async def test_bad_credentials_are_not_retried():
    api = AmeriGasAPI("user@example.com", "pw")
    with aioresponses() as m:
        m.post(
            API_LOGIN_URL,
            payload={"success": False, "message": "The User ID or password is incorrect. Please try again."},
        )

        with pytest.raises(AmeriGasAuthError):
            await api.async_get_data()
        assert _requests(m) == [("POST", API_LOGIN_URL)]


@pytest.mark.asyncio
async def test_browser_retry_still_works_when_priming_steps_fail():
    """Login page and email check are best effort: failures must not block login."""
    api = AmeriGasAPI("user@example.com", "pw")
    with aioresponses() as m:
        m.post(API_LOGIN_URL, payload={"success": False, "message": BLOCKED_MSG})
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
        m.post(API_LOGIN_URL, payload={"success": True})
        m.get(API_DASHBOARD_URL, status=200, body=DASHBOARD_HTML)

        data = await api.async_get_data()
        assert data["tank_level"] == 62


@pytest.mark.asyncio
async def test_unexpected_redirect_page_falls_back_to_dashboard():
    api = AmeriGasAPI("user@example.com", "pw")
    with aioresponses() as m:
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
        m.post(API_LOGIN_URL, payload={"success": False, "message": message}, repeat=True)
        _mock_pre_login(m)

        with pytest.raises(expected):
            await api.async_get_data()


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [500, 503])
async def test_login_server_error_is_not_bad_credentials(status):
    """An outage or maintenance page says nothing about the password."""
    api = AmeriGasAPI("user@example.com", "pw")
    with aioresponses() as m:
        m.post(API_LOGIN_URL, status=status, body="<html>maintenance</html>")

        with pytest.raises(AmeriGasAPIError) as excinfo:
            await api.async_get_data()

        assert not isinstance(excinfo.value, AmeriGasAuthError)
