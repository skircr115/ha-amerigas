"""Config and options flow tests."""
from unittest.mock import AsyncMock, patch

import pytest

from homeassistant import config_entries
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from pytest_homeassistant_custom_component.common import MockConfigEntry
from pytest_homeassistant_custom_component.test_util.aiohttp import (
    AiohttpClientMocker,
    AiohttpClientMockResponse,
)
from yarl import URL

from custom_components.amerigas.const import (
    API_DASHBOARD_URL,
    API_LOGIN_PAGE_URL,
    API_LOGIN_URL,
    API_VALIDATE_EMAIL_URL,
    DOMAIN,
)

ESIGN_URL = "https://www.myamerigas.com/eSign/eSign"
DASHBOARD_HTML = (
    "<html><script>var accountSummaryViewModel = "
    '{"ForecastTankLevel": "62", "TankSize": "500"};</script></html>'
)
CREDS = {CONF_USERNAME: "user@example.com", CONF_PASSWORD: "pw"}
NEW_CREDS = {CONF_USERNAME: "user@example.com", CONF_PASSWORD: "new-password"}


def _mock_portal(aioclient_mock: AiohttpClientMocker, login: dict) -> None:
    async def esign_redirect(*_):
        return AiohttpClientMockResponse("get", URL(API_DASHBOARD_URL), text=DASHBOARD_HTML)

    aioclient_mock.post(API_LOGIN_URL, json=login)
    aioclient_mock.get(ESIGN_URL, side_effect=esign_redirect)
    aioclient_mock.get(API_LOGIN_PAGE_URL, text="<html>login</html>")
    aioclient_mock.post(API_VALIDATE_EMAIL_URL, json=True)


@pytest.fixture
def mock_setup_entry():
    """Keep the flow tests from setting up the whole integration."""
    with (
        patch("custom_components.amerigas.async_setup_entry", AsyncMock(return_value=True)) as setup,
        patch("custom_components.amerigas.async_unload_entry", AsyncMock(return_value=True)),
    ):
        yield setup


async def test_user_flow_creates_entry(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, mock_setup_entry
) -> None:
    _mock_portal(aioclient_mock, {"success": True, "redirectUrl": "/eSign/eSign"})

    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    assert result["type"] is FlowResultType.FORM

    result = await hass.config_entries.flow.async_configure(result["flow_id"], CREDS)

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"] == CREDS


@pytest.mark.parametrize(
    ("login", "error"),
    [
        ({"success": False, "message": "The User ID or password is incorrect."}, "invalid_auth"),
        ({"success": False, "message": "Sorry, we are unable to process your request."}, "login_blocked"),
    ],
)
async def test_user_flow_shows_login_errors(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, mock_setup_entry, login, error
) -> None:
    _mock_portal(aioclient_mock, login)

    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    result = await hass.config_entries.flow.async_configure(result["flow_id"], CREDS)

    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": error}


async def test_user_flow_outage_is_cannot_connect(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, mock_setup_entry
) -> None:
    aioclient_mock.post(API_LOGIN_URL, status=503, text="<html>maintenance</html>")

    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    result = await hass.config_entries.flow.async_configure(result["flow_id"], CREDS)

    assert result["errors"] == {"base": "cannot_connect"}


async def test_options_flow_reloads_entry_with_new_credentials(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, mock_setup_entry
) -> None:
    """The API client is built at setup, so new credentials need a reload."""
    entry = MockConfigEntry(domain=DOMAIN, data=CREDS)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    assert mock_setup_entry.call_count == 1
    _mock_portal(aioclient_mock, {"success": True, "redirectUrl": "/eSign/eSign"})

    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(result["flow_id"], NEW_CREDS)
    await hass.async_block_till_done()

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.data == NEW_CREDS
    assert mock_setup_entry.call_count == 2


async def test_options_flow_does_not_save_rejected_credentials(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, mock_setup_entry
) -> None:
    entry = MockConfigEntry(domain=DOMAIN, data=CREDS)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    _mock_portal(
        aioclient_mock, {"success": False, "message": "The User ID or password is incorrect."}
    )

    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(result["flow_id"], NEW_CREDS)
    await hass.async_block_till_done()

    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "invalid_auth"}
    assert entry.data == CREDS
    assert mock_setup_entry.call_count == 1
