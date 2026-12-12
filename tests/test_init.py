"""Tests for setting up the integration, the sensor and the keep-alive."""
from __future__ import annotations

from unittest.mock import patch

from homeassistant.config_entries import SOURCE_REAUTH, ConfigEntryState
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME
from homeassistant.core import HomeAssistant
from homeassistant.util.unit_system import US_CUSTOMARY_SYSTEM
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.acwd_water_usage.api import MFA_EMAIL, AcwdClient
from custom_components.acwd_water_usage.const import CONF_MFA_METHOD, CONF_SESSION, DOMAIN

from .fake_portal import CODE, METER, PASSWORD, USERNAME, FakePortal


def _session_for(portal: FakePortal) -> dict:
    client = AcwdClient(USERNAME, PASSWORD)
    client.login()
    client.send_code(MFA_EMAIL)
    client.verify_code(CODE, MFA_EMAIL)
    return client.export_session()


async def _setup(hass: HomeAssistant, session: dict | None) -> MockConfigEntry:
    hass.config.units = US_CUSTOMARY_SYSTEM  # show gallons, as in the US
    data = {CONF_USERNAME: USERNAME, CONF_PASSWORD: PASSWORD, CONF_MFA_METHOD: MFA_EMAIL}
    if session is not None:
        data[CONF_SESSION] = session
    entry = MockConfigEntry(domain=DOMAIN, data=data)
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


async def test_setup_creates_sensor_and_unloads(
    hass: HomeAssistant, portal: FakePortal
) -> None:
    """The sensor platform loads (issue #8/#9) and the entry unloads cleanly."""
    entry = await _setup(hass, await hass.async_add_executor_job(_session_for, portal))
    assert entry.state is ConfigEntryState.LOADED

    state = hass.states.get("sensor.acwd_water_usage")
    assert state is not None
    assert float(state.state) == 7 * 24 * 1.5
    assert state.attributes["unit_of_measurement"] == "gal"
    assert state.attributes["meter_number"] == METER
    assert state.attributes["bill_due_amount"] == "$12.34"
    assert len(state.attributes["time_series"]) == 7 * 24
    # The live session must not be exposed in state attributes any more.
    assert "ASP.NET_SessionId" not in state.attributes
    assert "csrf_token" not in state.attributes

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.NOT_LOADED


async def test_statistics_metadata_is_current(
    hass: HomeAssistant, portal: FakePortal
) -> None:
    """Statistics use mean_type/unit_class (has_mean is gone in new HA)."""
    with patch(
        "custom_components.acwd_water_usage.coordinator.async_add_external_statistics"
    ) as add_stats:
        await _setup(hass, await hass.async_add_executor_job(_session_for, portal))
    metadata, statistics = add_stats.call_args.args[1:]
    assert metadata["statistic_id"] == f"{DOMAIN}:{METER}_usage"
    assert "has_mean" not in metadata
    assert metadata["mean_type"] == 0  # StatisticMeanType.NONE
    assert metadata["unit_class"] == "volume"
    assert len(statistics) == 7 * 24


async def test_entry_without_session_asks_for_code(
    hass: HomeAssistant, portal: FakePortal
) -> None:
    """Entries from the old version (no session) start re-authentication."""
    entry = await _setup(hass, None)
    assert entry.state is ConfigEntryState.SETUP_ERROR
    flows = hass.config_entries.flow.async_progress_by_handler(DOMAIN)
    assert [f["context"]["source"] for f in flows] == [SOURCE_REAUTH]
    assert portal.codes_sent == []  # no code is sent until the user asks


async def test_expired_session_without_mfa_logs_in_again(
    hass: HomeAssistant, portal: FakePortal
) -> None:
    """If the portal lets the password through, no user action is needed."""
    session = await hass.async_add_executor_job(_session_for, portal)
    portal.expire_session()
    portal.mfa = False
    entry = await _setup(hass, session)
    assert entry.state is ConfigEntryState.LOADED
    assert hass.states.get("sensor.acwd_water_usage").state == str(7 * 24 * 1.5)


async def test_keep_alive_refreshes_token_and_detects_expiry(
    hass: HomeAssistant, portal: FakePortal
) -> None:
    """Keep-alive posts back an expired token, and an ended session triggers reauth."""
    entry = await _setup(hass, await hass.async_add_executor_job(_session_for, portal))
    coordinator = hass.data[DOMAIN][entry.entry_id]

    portal.token_expired = True
    await coordinator.async_keep_alive()
    assert portal.postbacks == 1

    portal.expire_session()
    await coordinator.async_keep_alive()
    await hass.async_block_till_done()
    # The debounced refresh logs in again, the portal wants a code -> reauth.
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    flows = hass.config_entries.flow.async_progress_by_handler(DOMAIN)
    assert [f["context"]["source"] for f in flows] == [SOURCE_REAUTH]


async def test_no_password_retries_after_auth_failure(
    hass: HomeAssistant, portal: FakePortal
) -> None:
    """Once a code is needed, the keep-alive stops touching the portal."""
    entry = await _setup(hass, await hass.async_add_executor_job(_session_for, portal))
    coordinator = hass.data[DOMAIN][entry.entry_id]

    portal.expire_session()
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    logins = portal.calls.count("default.aspx/validateLogin")
    assert not coordinator.last_update_success
    assert not entry.data[CONF_SESSION]["cookies"]

    portal.calls.clear()
    for _ in range(3):
        await coordinator.async_keep_alive()
    await hass.async_block_till_done()
    assert portal.calls == []
    assert logins == 2  # the original login and one retry, no more
