"""End-to-end tests for the portal login sequence (issue #38).

The portal is mocked with Home Assistant's aioclient_mock, using the
request/response shapes seen in a HAR capture of a real browser login.
"""
from aiohttp import ClientError, ServerTimeoutError
from aiohttp.http import SERVER_SOFTWARE as AIOHTTP_USER_AGENT
import pytest
from yarl import URL

from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_create_clientsession
from pytest_homeassistant_custom_component.test_util.aiohttp import (
    AiohttpClientMocker,
    AiohttpClientMockResponse,
)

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
BAD_CREDS_MSG = "The User ID or password is incorrect. Please try again."
BLOCKED_MSG = (
    "Sorry, we are unable to process your request at this time."
    "Please check back later.We apologize for any inconvenience"
)
LOGIN_OK = {"success": True, "redirectUrl": "/eSign/eSign"}


@pytest.fixture
async def api(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker) -> AmeriGasAPI:
    """API client on a Home Assistant session that aioclient_mock answers."""
    return AmeriGasAPI("user@example.com", "pw", async_create_clientsession(hass))


def _redirect(method: str, target: str, text: str):
    """Side effect for a request the portal answers with a redirect.

    aiohttp follows redirects itself, so the response the code sees is the
    target page, with the target as its final URL.
    """

    async def side_effect(*_):
        return AiohttpClientMockResponse(method, URL(target), text=text)

    return side_effect


def _login_responses(*payloads: dict):
    """Side effect that answers successive login POSTs with these payloads."""
    remaining = list(payloads)

    async def side_effect(*_):
        return AiohttpClientMockResponse("post", URL(API_LOGIN_URL), json=remaining.pop(0))

    return side_effect


def _sent(aioclient_mock: AiohttpClientMocker) -> list[tuple[str, str]]:
    return [(method.upper(), str(url)) for method, url, _, _ in aioclient_mock.mock_calls]


def _headers_of(aioclient_mock: AiohttpClientMocker, method: str, url: str) -> list[dict]:
    return [
        headers
        for m, u, _, headers in aioclient_mock.mock_calls
        if m.upper() == method and str(u) == url
    ]


def _mock_esign_to_dashboard(aioclient_mock: AiohttpClientMocker) -> None:
    aioclient_mock.get(
        ESIGN_URL, side_effect=_redirect("get", API_DASHBOARD_URL, DASHBOARD_HTML)
    )


def _mock_pre_login(aioclient_mock: AiohttpClientMocker) -> None:
    aioclient_mock.get(API_LOGIN_PAGE_URL, text="<html>login</html>")
    aioclient_mock.post(API_VALIDATE_EMAIL_URL, json=True)


async def test_direct_login_is_tried_first_and_goes_straight_to_dashboard(
    api: AmeriGasAPI, aioclient_mock: AiohttpClientMocker
) -> None:
    """A working direct login must not load the login page or run the email
    check: doing so got a working account rejected. The slow eSign redirect is
    skipped."""
    aioclient_mock.post(API_LOGIN_URL, json=LOGIN_OK)
    aioclient_mock.get(API_DASHBOARD_URL, text=DASHBOARD_HTML)

    data = await api.async_get_data()

    assert data["tank_level"] == 62
    assert data["tank_size"] == 500
    assert _sent(aioclient_mock) == [("POST", API_LOGIN_URL), ("GET", API_DASHBOARD_URL)]
    # Same login headers as v3.2.3
    (login_headers,) = _headers_of(aioclient_mock, "POST", API_LOGIN_URL)
    assert login_headers["User-Agent"] == (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
    )
    assert "Referer" not in login_headers
    # Pages keep the plain aiohttp User-Agent, not Home Assistant's default
    (page_headers,) = _headers_of(aioclient_mock, "GET", API_DASHBOARD_URL)
    assert page_headers == {"User-Agent": AIOHTTP_USER_AGENT}


async def test_each_login_starts_without_old_cookies(
    api: AmeriGasAPI, aioclient_mock: AiohttpClientMocker
) -> None:
    """The session is long-lived, so cookies from the last poll are dropped."""
    api._session.cookie_jar.update_cookies(
        {".AspNetCore.Session": "stale"}, URL(BASE)
    )
    cookies_at_login = []

    async def login(*_):
        cookies_at_login.append(len(api._session.cookie_jar))
        return AiohttpClientMockResponse("post", URL(API_LOGIN_URL), json=LOGIN_OK)

    aioclient_mock.post(API_LOGIN_URL, side_effect=login)
    aioclient_mock.get(API_DASHBOARD_URL, text=DASHBOARD_HTML)

    await api.async_get_data()

    assert cookies_at_login == [0]


async def test_blocked_direct_login_retries_with_browser_sequence(
    api: AmeriGasAPI, aioclient_mock: AiohttpClientMocker
) -> None:
    aioclient_mock.post(
        API_LOGIN_URL,
        side_effect=_login_responses({"success": False, "message": BLOCKED_MSG}, LOGIN_OK),
    )
    _mock_pre_login(aioclient_mock)
    aioclient_mock.get(API_DASHBOARD_URL, text=DASHBOARD_HTML)

    data = await api.async_get_data()

    assert data["tank_level"] == 62
    # direct login, then the browser order: login page, email check, login
    assert _sent(aioclient_mock)[:4] == [
        ("POST", API_LOGIN_URL),
        ("GET", API_LOGIN_PAGE_URL),
        ("POST", API_VALIDATE_EMAIL_URL),
        ("POST", API_LOGIN_URL),
    ]
    # The retry sends full browser headers
    _, retry_headers = _headers_of(aioclient_mock, "POST", API_LOGIN_URL)
    assert retry_headers["Referer"] == API_LOGIN_PAGE_URL


async def test_blocked_twice_raises_login_blocked(
    api: AmeriGasAPI, aioclient_mock: AiohttpClientMocker
) -> None:
    aioclient_mock.post(API_LOGIN_URL, json={"success": False, "message": BLOCKED_MSG})
    _mock_pre_login(aioclient_mock)

    with pytest.raises(AmeriGasLoginBlockedError):
        await api.async_get_data()

    assert _sent(aioclient_mock).count(("POST", API_LOGIN_URL)) == 2


async def test_bad_credentials_are_not_retried(
    api: AmeriGasAPI, aioclient_mock: AiohttpClientMocker
) -> None:
    aioclient_mock.post(API_LOGIN_URL, json={"success": False, "message": BAD_CREDS_MSG})

    with pytest.raises(AmeriGasAuthError):
        await api.async_get_data()

    assert _sent(aioclient_mock) == [("POST", API_LOGIN_URL)]


async def test_browser_retry_still_works_when_priming_steps_fail(
    api: AmeriGasAPI, aioclient_mock: AiohttpClientMocker
) -> None:
    """Login page and email check are best effort: failures must not block login."""
    aioclient_mock.post(
        API_LOGIN_URL,
        side_effect=_login_responses({"success": False, "message": BLOCKED_MSG}, LOGIN_OK),
    )
    aioclient_mock.get(API_LOGIN_PAGE_URL, status=500)
    aioclient_mock.post(API_VALIDATE_EMAIL_URL, exc=ClientError("boom"))
    aioclient_mock.get(API_DASHBOARD_URL, text=DASHBOARD_HTML)

    data = await api.async_get_data()

    assert data["tank_level"] == 62


async def test_missing_redirect_url_still_loads_dashboard(
    api: AmeriGasAPI, aioclient_mock: AiohttpClientMocker
) -> None:
    aioclient_mock.post(API_LOGIN_URL, json={"success": True})
    aioclient_mock.get(API_DASHBOARD_URL, text=DASHBOARD_HTML)

    data = await api.async_get_data()

    assert data["tank_level"] == 62


@pytest.mark.parametrize("dashboard", [{"text": "<html>nothing</html>"}, {"status": 500}])
async def test_dashboard_without_data_follows_login_redirect(
    api: AmeriGasAPI, aioclient_mock: AiohttpClientMocker, dashboard
) -> None:
    aioclient_mock.post(API_LOGIN_URL, json=LOGIN_OK)
    aioclient_mock.get(API_DASHBOARD_URL, **dashboard)
    _mock_esign_to_dashboard(aioclient_mock)

    data = await api.async_get_data()

    assert data["tank_level"] == 62
    assert _sent(aioclient_mock)[1:] == [("GET", API_DASHBOARD_URL), ("GET", ESIGN_URL)]


async def test_dashboard_timeout_is_retried_on_the_same_login(
    api: AmeriGasAPI, aioclient_mock: AiohttpClientMocker
) -> None:
    aioclient_mock.post(API_LOGIN_URL, json=LOGIN_OK)
    attempts = []

    async def slow_once(*_):
        attempts.append(1)
        if len(attempts) == 1:
            raise TimeoutError
        return AiohttpClientMockResponse("get", URL(API_DASHBOARD_URL), text=DASHBOARD_HTML)

    aioclient_mock.get(API_DASHBOARD_URL, side_effect=slow_once)

    data = await api.async_get_data()

    assert data["tank_level"] == 62
    assert len(attempts) == 2
    assert _sent(aioclient_mock).count(("POST", API_LOGIN_URL)) == 1


async def test_repeated_dashboard_timeout_raises_a_described_error(
    api: AmeriGasAPI, aioclient_mock: AiohttpClientMocker
) -> None:
    aioclient_mock.post(API_LOGIN_URL, json=LOGIN_OK)
    aioclient_mock.get(API_DASHBOARD_URL, exc=TimeoutError())

    with pytest.raises(AmeriGasAPIError, match="did not respond within 90 seconds"):
        await api.async_get_data()

    assert _sent(aioclient_mock)[1:] == [("GET", API_DASHBOARD_URL)] * 2


@pytest.mark.parametrize("error", [TimeoutError(), ServerTimeoutError()])
async def test_login_timeout_raises_a_described_error(
    api: AmeriGasAPI, aioclient_mock: AiohttpClientMocker, error
) -> None:
    aioclient_mock.post(API_LOGIN_URL, exc=error)

    with pytest.raises(AmeriGasAPIError, match="Timed out waiting"):
        await api.async_get_data()


async def test_multi_location_raises_clear_error(
    api: AmeriGasAPI, aioclient_mock: AiohttpClientMocker
) -> None:
    aioclient_mock.post(
        API_LOGIN_URL, json={"success": True, "redirectUrl": "/Dashboard/SelectLocationsV1"}
    )
    # Dashboard sends a multi-location account back to the picker
    aioclient_mock.get(
        API_DASHBOARD_URL, side_effect=_redirect("get", SELECT_URL, PICKER_HTML)
    )

    with pytest.raises(AmeriGasMultipleLocationsError):
        await api.async_get_data()


async def test_multi_location_uses_dashboard_if_portal_shows_one(
    api: AmeriGasAPI, aioclient_mock: AiohttpClientMocker
) -> None:
    """If the dashboard loads anyway (e.g. a default location), use it."""
    aioclient_mock.post(
        API_LOGIN_URL, json={"success": True, "redirectUrl": "/Dashboard/SelectLocationsV1"}
    )
    aioclient_mock.get(API_DASHBOARD_URL, text=DASHBOARD_HTML)

    data = await api.async_get_data()

    assert data["tank_level"] == 62


async def test_dashboard_without_account_data_raises_api_error(
    api: AmeriGasAPI, aioclient_mock: AiohttpClientMocker
) -> None:
    aioclient_mock.post(API_LOGIN_URL, json=LOGIN_OK)
    aioclient_mock.get(ESIGN_URL, text="<html>nothing</html>")
    aioclient_mock.get(API_DASHBOARD_URL, text="<html>nothing</html>")

    with pytest.raises(AmeriGasAPIError) as exc:
        await api.async_get_data()

    assert not isinstance(exc.value, AmeriGasMultipleLocationsError)


@pytest.mark.parametrize(
    ("message", "expected"),
    [
        (BAD_CREDS_MSG, AmeriGasAuthError),
        (
            "Sorry, we are unable to process your request at this time. Please check back later.",
            AmeriGasLoginBlockedError,
        ),
    ],
)
async def test_rejected_login_is_classified(
    api: AmeriGasAPI, aioclient_mock: AiohttpClientMocker, message, expected
) -> None:
    aioclient_mock.post(API_LOGIN_URL, json={"success": False, "message": message})
    _mock_pre_login(aioclient_mock)

    with pytest.raises(expected):
        await api.async_get_data()


@pytest.mark.parametrize("status", [500, 503])
async def test_login_server_error_is_not_bad_credentials(
    api: AmeriGasAPI, aioclient_mock: AiohttpClientMocker, status
) -> None:
    """An outage or maintenance page says nothing about the password."""
    aioclient_mock.post(API_LOGIN_URL, status=status, text="<html>maintenance</html>")

    with pytest.raises(AmeriGasAPIError) as excinfo:
        await api.async_get_data()

    assert not isinstance(excinfo.value, AmeriGasAuthError)


async def test_network_error_is_api_error(
    api: AmeriGasAPI, aioclient_mock: AiohttpClientMocker
) -> None:
    aioclient_mock.post(API_LOGIN_URL, exc=ClientError("connection reset"))

    with pytest.raises(AmeriGasAPIError):
        await api.async_get_data()
