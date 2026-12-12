"""Tests for the portal client (no Home Assistant involved)."""
from __future__ import annotations

import pytest

from custom_components.acwd_water_usage.api import (
    MFA_EMAIL,
    MFA_SMS,
    AcwdClient,
    InvalidAuth,
    SessionExpired,
    VerificationError,
)

from .fake_portal import CODE, METER, PASSWORD, SESSION_TOKEN, USERNAME, FakePortal


def test_login_with_email_code(portal: FakePortal) -> None:
    """The new MFA login: password, then a code sent by email."""
    client = AcwdClient(USERNAME, PASSWORD)
    challenge = client.login()

    assert challenge is not None
    assert challenge.methods == [MFA_EMAIL, MFA_SMS]
    assert challenge.destination(MFA_EMAIL) == "t******r@example.com"
    assert challenge.code_length == 6
    # The token changes once the password is accepted.
    assert client.csrf_token == SESSION_TOKEN

    client.send_code(MFA_EMAIL)
    assert portal.codes_sent == [2]
    client.verify_code(f" {CODE[:3]} {CODE[3:]} ", MFA_EMAIL)
    assert client.user["UserName"] == USERNAME
    assert portal.logged_in


def test_text_message_code(portal: FakePortal) -> None:
    """Text message codes use authenticationType 1."""
    client = AcwdClient(USERNAME, PASSWORD)
    client.login()
    client.send_code(MFA_SMS)
    client.verify_code(CODE, MFA_SMS)
    assert portal.codes_sent == [1]


def test_only_methods_shown_on_page_are_offered(portal: FakePortal) -> None:
    """A method hidden on Authentication.aspx is not offered."""
    portal.sms = False
    challenge = AcwdClient(USERNAME, PASSWORD).login()
    assert challenge.methods == [MFA_EMAIL]


def test_login_without_mfa_still_works(portal: FakePortal) -> None:
    """Accounts the portal doesn't challenge log in directly (old behavior)."""
    portal.mfa = False
    client = AcwdClient(USERNAME, PASSWORD)
    assert client.login() is None
    assert client.user["UserName"] == USERNAME


def test_wrong_password(portal: FakePortal) -> None:
    """The portal's message is raised as InvalidAuth."""
    with pytest.raises(InvalidAuth, match="Invalid User ID or Password"):
        AcwdClient(USERNAME, "wrong").login()


def test_wrong_code(portal: FakePortal) -> None:
    """A rejected code raises VerificationError and doesn't log in."""
    client = AcwdClient(USERNAME, PASSWORD)
    client.login()
    client.send_code(MFA_EMAIL)
    with pytest.raises(VerificationError, match="Invalid verification code"):
        client.verify_code("000000", MFA_EMAIL)
    assert not portal.logged_in


def test_fetch_usage(portal: FakePortal) -> None:
    """Usage, meter and billing are parsed as before."""
    client = _logged_in_client()
    usage = client.fetch_usage(3)
    assert usage.meter_number == METER  # the AMI meter is preferred
    assert len(usage.dates) == 3
    assert len(usage.records) == 72
    assert usage.records[0][0].endswith("T00:00:00")
    assert sum(value for _, value in usage.records) == pytest.approx(108)
    assert usage.billing["TotalBill"] == "$12.34"


def test_expired_session_is_detected(portal: FakePortal) -> None:
    """An ended session raises SessionExpired instead of returning junk."""
    client = _logged_in_client()
    portal.expire_session()
    with pytest.raises(SessionExpired):
        client.fetch_usage(1)


def test_session_round_trip(portal: FakePortal) -> None:
    """A saved session can be restored in a new client without a new code."""
    client = _logged_in_client()
    saved = client.export_session()

    restored = AcwdClient(USERNAME, PASSWORD)
    assert not restored.has_session
    restored.import_session(saved)
    assert restored.has_session
    assert restored.fetch_usage(1).meter_number == METER
    assert portal.codes_sent == [2]  # only the original login sent a code


def test_keep_alive_and_token_refresh(portal: FakePortal) -> None:
    """getTokentime is parsed, and an expired token is posted back."""
    client = _logged_in_client()
    assert client.keep_alive() == pytest.approx(17995.0)

    portal.token_expired = True
    assert client.keep_alive() == 0
    assert client.refresh_token() == pytest.approx(18000.0)
    assert portal.postbacks == 1


def _logged_in_client() -> AcwdClient:
    client = AcwdClient(USERNAME, PASSWORD)
    client.login()
    client.send_code(MFA_EMAIL)
    client.verify_code(CODE, MFA_EMAIL)
    return client
