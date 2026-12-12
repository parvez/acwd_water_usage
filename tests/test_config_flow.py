"""Tests for the config flow."""
from __future__ import annotations

from homeassistant.config_entries import SOURCE_USER, ConfigEntryState
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.acwd_water_usage.const import CONF_MFA_METHOD, CONF_SESSION, DOMAIN

from .fake_portal import CODE, PASSWORD, USERNAME, FakePortal


async def _start(hass: HomeAssistant, password: str = PASSWORD):
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "user"
    return await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_USERNAME: USERNAME, CONF_PASSWORD: password}
    )


async def test_full_flow_with_email_code(
    hass: HomeAssistant, portal: FakePortal
) -> None:
    """Username/password, choose email, enter the code."""
    result = await _start(hass)
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "mfa_method"

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_MFA_METHOD: "email"}
    )
    assert result["step_id"] == "mfa_code"
    assert result["description_placeholders"]["destination"] == "t******r@example.com"
    assert portal.codes_sent == [2]

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"code": CODE}
    )
    await hass.async_block_till_done()
    assert result["type"] is FlowResultType.CREATE_ENTRY
    data = result["data"]
    assert data[CONF_USERNAME] == USERNAME
    assert data[CONF_MFA_METHOD] == "email"
    assert data[CONF_SESSION]["cookies"] is not None
    assert data[CONF_SESSION]["csrf_token"]
    # Setting up the entry reused the session: still only one code sent.
    entry = hass.config_entries.async_entries(DOMAIN)[0]
    assert entry.state is ConfigEntryState.LOADED
    assert portal.codes_sent == [2]


async def test_wrong_password(hass: HomeAssistant, portal: FakePortal) -> None:
    """A rejected password is shown on the first form."""
    result = await _start(hass, password="wrong")
    assert result["step_id"] == "user"
    assert result["errors"] == {"base": "invalid_auth"}


async def test_wrong_code_then_resend_then_right_code(
    hass: HomeAssistant, portal: FakePortal
) -> None:
    """A wrong code can be retried, and a new code can be requested."""
    portal.sms = False  # only email -> the method step is skipped
    result = await _start(hass)
    assert result["step_id"] == "mfa_code"

    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"code": "111111"})
    assert result["step_id"] == "mfa_code"
    assert result["errors"] == {"base": "invalid_code"}

    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"resend": True})
    assert result["errors"] == {"base": "code_resent"}
    assert portal.codes_sent == [2, 2]

    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"code": CODE})
    await hass.async_block_till_done()
    assert result["type"] is FlowResultType.CREATE_ENTRY


async def test_timed_out_login_sends_new_code(
    hass: HomeAssistant, portal: FakePortal
) -> None:
    """If the pending login times out, a new code is sent automatically."""
    portal.sms = False
    result = await _start(hass)
    portal.expire_session()

    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"code": CODE})
    assert result["step_id"] == "mfa_code"
    assert result["errors"] == {"base": "session_expired"}
    assert portal.codes_sent == [2, 2]

    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"code": CODE})
    await hass.async_block_till_done()
    assert result["type"] is FlowResultType.CREATE_ENTRY


async def test_already_configured(hass: HomeAssistant, portal: FakePortal) -> None:
    """An account set up before (even without a unique ID) is not added twice."""
    MockConfigEntry(
        domain=DOMAIN, data={CONF_USERNAME: USERNAME, CONF_PASSWORD: PASSWORD}
    ).add_to_hass(hass)
    result = await _start(hass)
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"


async def test_reauth_uses_saved_method(
    hass: HomeAssistant, portal: FakePortal
) -> None:
    """Re-authentication sends a code to the saved method and reloads."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_USERNAME: USERNAME, CONF_PASSWORD: PASSWORD, CONF_MFA_METHOD: "sms"},
    )
    entry.add_to_hass(hass)

    result = await entry.start_reauth_flow(hass)
    assert result["step_id"] == "reauth_confirm"
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    assert result["step_id"] == "mfa_code"
    assert portal.codes_sent == [1]

    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"code": CODE})
    await hass.async_block_till_done()
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reauth_successful"
    assert entry.data[CONF_SESSION]["csrf_token"]
    assert entry.state is ConfigEntryState.LOADED
