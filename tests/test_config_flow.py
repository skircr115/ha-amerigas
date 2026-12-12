"""Config and options flow tests."""
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from homeassistant.const import CONF_PASSWORD, CONF_USERNAME
from homeassistant.data_entry_flow import FlowResultType

from custom_components.amerigas.config_flow import OptionsFlow

NEW_CREDS = {CONF_USERNAME: "user@example.com", CONF_PASSWORD: "new-password"}


@pytest.mark.asyncio
async def test_options_flow_reloads_entry_with_new_credentials():
    """The API client is built at setup, so new credentials need a reload."""
    hass = MagicMock()
    entry = MagicMock(entry_id="entry-1", data={CONF_USERNAME: "user@example.com"})

    flow = OptionsFlow()
    flow.hass = hass
    flow.flow_id = "flow-1"
    flow.handler = "entry-1"

    with (
        patch.object(OptionsFlow, "config_entry", entry),
        patch(
            "custom_components.amerigas.config_flow.validate_input",
            AsyncMock(return_value={"title": "AmeriGas Propane"}),
        ),
    ):
        result = await flow.async_step_init(NEW_CREDS)

    assert result["type"] is FlowResultType.CREATE_ENTRY
    hass.config_entries.async_update_entry.assert_called_once_with(entry, data=NEW_CREDS)
    hass.config_entries.async_schedule_reload.assert_called_once_with("entry-1")


@pytest.mark.asyncio
async def test_options_flow_does_not_save_rejected_credentials():
    from custom_components.amerigas.config_flow import InvalidAuth

    hass = MagicMock()
    entry = MagicMock(entry_id="entry-1", data={CONF_USERNAME: "user@example.com"})

    flow = OptionsFlow()
    flow.hass = hass
    flow.flow_id = "flow-1"
    flow.handler = "entry-1"

    with (
        patch.object(OptionsFlow, "config_entry", entry),
        patch(
            "custom_components.amerigas.config_flow.validate_input",
            AsyncMock(side_effect=InvalidAuth),
        ),
    ):
        result = await flow.async_step_init(NEW_CREDS)

    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "invalid_auth"}
    hass.config_entries.async_update_entry.assert_not_called()
    hass.config_entries.async_schedule_reload.assert_not_called()
