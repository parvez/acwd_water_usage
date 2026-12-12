"""Client for the ACWD customer portal (https://portal.acwd.org/portal/).

Since December 2026 the portal requires multi-factor authentication (MFA):
``default.aspx/validateLogin`` no longer returns the user record; it returns the
masked email/phone the one-time code can be sent to, and the browser moves on
to ``Authentication.aspx``:

1. ``Authentication.aspx/CreateTwoFactorAuthenticationToken`` sends the code
   (``authenticationType`` 1 = text message, 2 = email).
2. ``Authentication.aspx/VerifyTwoFactorAuthenticationTokenAsync`` checks the
   code and returns the user record that ``validateLogin`` used to return.

The CSRF token changes once the password is accepted, so it is re-read from
each page that is loaded. Because every new login needs a code, the session
is kept alive and reused instead of logging in and out on every poll.

This module has no Home Assistant imports so it can be run on its own
(see ``scripts/acwd_cli.py``). All calls are blocking.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
import json
import logging
import re
from typing import Any
from urllib.parse import urljoin, urlparse

from bs4 import BeautifulSoup
import requests
from requests.cookies import create_cookie

_LOGGER = logging.getLogger(__name__)

PORTAL_ORIGIN = "https://portal.acwd.org"
BASE_URL = f"{PORTAL_ORIGIN}/portal/"
LOGIN_PAGE = "default.aspx"
AUTH_PAGE = "Authentication.aspx"
DEFAULT_DASHBOARD = "Dashboard.aspx"
DASHBOARD_PAGES = {
    "1": "Dashboard.aspx",
    "2": "DashboardCustom.aspx",
    "3": "DashboardCustom3_3.aspx",
}

MFA_SMS = "sms"
MFA_EMAIL = "email"
_AUTH_TYPES = {MFA_SMS: 1, MFA_EMAIL: 2}

REQUEST_TIMEOUT = 30
USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


class AcwdError(Exception):
    """Base error for the ACWD portal."""


class CannotConnect(AcwdError):
    """The portal could not be reached or answered with a server error."""


class InvalidAuth(AcwdError):
    """The portal rejected the username or password."""


class SessionExpired(AcwdError):
    """The portal session is not (or no longer) logged in."""


class VerificationError(AcwdError):
    """The verification code could not be sent or was not accepted."""


@dataclass
class MfaChallenge:
    """Where the portal can send a one-time verification code."""

    masked_email: str | None = None
    masked_phone: str | None = None
    code_length: int = 6

    @property
    def methods(self) -> list[str]:
        """Return the delivery methods that are available."""
        methods = []
        if self.masked_email:
            methods.append(MFA_EMAIL)
        if self.masked_phone:
            methods.append(MFA_SMS)
        return methods

    def destination(self, method: str) -> str:
        """Return the masked address for a delivery method."""
        if method == MFA_SMS:
            return self.masked_phone or ""
        return self.masked_email or ""


@dataclass
class AcwdUsage:
    """Data returned by one poll of the portal."""

    meter_number: str
    billing: dict[str, Any] = field(default_factory=dict)
    records: list[tuple[str, float]] = field(default_factory=list)
    dates: list[str] = field(default_factory=list)


def _first_row(result: Any, key: str) -> dict[str, Any]:
    """Return the first row of a ``{key: [row, ...]}`` portal result."""
    if isinstance(result, dict):
        rows = result.get(key)
        if isinstance(rows, list) and rows and isinstance(rows[0], dict):
            return rows[0]
    return {}


class AcwdClient:
    """Blocking client for the ACWD portal."""

    def __init__(self, username: str, password: str) -> None:
        """Initialize the client."""
        self.username = username
        self.password = password
        self.session = requests.Session()
        self.session.headers["User-Agent"] = USER_AGENT
        self.csrf_token: str | None = None
        self.dashboard_page = DEFAULT_DASHBOARD
        self.user: dict[str, Any] | None = None
        self.challenge: MfaChallenge | None = None

    # ------------------------------------------------------------------
    # Session persistence
    # ------------------------------------------------------------------
    @property
    def has_session(self) -> bool:
        """Return True if there is a session that may still be logged in."""
        return bool(self.csrf_token) and len(self.session.cookies) > 0

    def export_session(self) -> dict[str, Any]:
        """Return the session cookies and CSRF token so they can be stored."""
        return {
            "csrf_token": self.csrf_token,
            "dashboard_page": self.dashboard_page,
            "cookies": [
                {
                    "name": c.name,
                    "value": c.value,
                    "domain": c.domain,
                    "path": c.path,
                    "secure": c.secure,
                    "expires": c.expires,
                }
                for c in self.session.cookies
            ],
        }

    def import_session(self, data: dict[str, Any] | None) -> None:
        """Restore a session saved with ``export_session``."""
        if not data:
            return
        self.session.cookies.clear()
        for item in data.get("cookies") or []:
            self.session.cookies.set_cookie(
                create_cookie(
                    item["name"],
                    item["value"],
                    domain=item.get("domain") or "portal.acwd.org",
                    path=item.get("path") or "/",
                    secure=bool(item.get("secure")),
                    expires=item.get("expires"),
                )
            )
        self.csrf_token = data.get("csrf_token")
        self.dashboard_page = data.get("dashboard_page") or DEFAULT_DASHBOARD

    # ------------------------------------------------------------------
    # Low-level helpers
    # ------------------------------------------------------------------
    def _api_headers(self) -> dict[str, str]:
        return {
            "Accept": "application/json, text/javascript, */*; q=0.01",
            "Content-Type": "application/json; charset=UTF-8",
            "X-Requested-With": "XMLHttpRequest",
            "isajax": "1",
            "csrftoken": self.csrf_token or "",
            "Origin": PORTAL_ORIGIN,
            "Referer": f"{PORTAL_ORIGIN}/",
        }

    def _load_page(self, page: str) -> BeautifulSoup:
        """GET a portal page and pick up its CSRF token."""
        url = urljoin(BASE_URL, page)
        try:
            response = self.session.get(url, timeout=REQUEST_TIMEOUT)
        except requests.RequestException as err:
            raise CannotConnect(f"Error loading {page}: {err}") from err
        if response.status_code >= 400:
            raise CannotConnect(f"{page} returned HTTP {response.status_code}")
        final_page = urlparse(response.url).path.rsplit("/", 1)[-1].lower()
        if final_page in ("", LOGIN_PAGE) and page.lower() != LOGIN_PAGE:
            raise SessionExpired(f"Redirected to the login page when loading {page}")
        soup = BeautifulSoup(response.text, "html.parser")
        token = soup.find("input", {"id": "hdnCSRFToken"})
        if token is not None and token.get("value"):
            self.csrf_token = token["value"]
        elif page.lower() == LOGIN_PAGE:
            raise CannotConnect("Login page did not contain a CSRF token")
        return soup

    def _call(self, method: str, payload: dict[str, Any] | None = None) -> Any:
        """POST to an ASP.NET page method and return its decoded ``d`` value."""
        url = urljoin(BASE_URL, method)
        _LOGGER.debug("POST %s", method)
        try:
            response = self.session.post(
                url,
                data=json.dumps(payload) if payload is not None else None,
                headers=self._api_headers(),
                timeout=REQUEST_TIMEOUT,
                allow_redirects=False,
            )
        except requests.RequestException as err:
            raise CannotConnect(f"Error calling {method}: {err}") from err

        if response.is_redirect or response.status_code in (401, 403):
            raise SessionExpired(f"{method} returned HTTP {response.status_code}")
        if response.status_code >= 400:
            raise CannotConnect(f"{method} returned HTTP {response.status_code}")
        try:
            body = response.json()
        except ValueError as err:
            # An HTML page instead of JSON means the session is gone.
            raise SessionExpired(f"{method} did not return JSON") from err

        value = body.get("d") if isinstance(body, dict) else None
        if value == "SessionExpired":
            raise SessionExpired(f"{method}: SessionExpired")
        if isinstance(value, str):
            try:
                return json.loads(value)
            except ValueError:
                return value
        return value

    # ------------------------------------------------------------------
    # Login
    # ------------------------------------------------------------------
    def login(self) -> MfaChallenge | None:
        """Submit the username and password.

        Returns ``None`` if the portal logged in straight away, or an
        ``MfaChallenge`` if a verification code is needed; call
        ``send_code`` and then ``verify_code`` to finish logging in.
        """
        self.session.cookies.clear()
        self.csrf_token = None
        self.user = None
        self.challenge = None
        self._load_page(LOGIN_PAGE)

        try:
            # The browser always calls this before validateLogin.
            self._call("default.aspx/updateState")
        except AcwdError as err:
            _LOGGER.debug("updateState failed (ignored): %s", err)

        result = self._call(
            "default.aspx/validateLogin",
            {
                "username": self.username,
                "password": self.password,
                "rememberme": True,
                "calledFrom": "LN",
                "ExternalLoginId": "",
                "LoginMode": "1",
                "utilityAcountNumber": "",
                "isEdgeBrowser": False,
            },
        )

        if isinstance(result, list):
            # Account without MFA: the old response with the user record.
            self._accept_user(result)
            return None

        if result == "Migrated User Found":
            raise InvalidAuth(
                "ACWD needs you to reset your password on portal.acwd.org first"
            )

        table = _first_row(result, "Table")
        if table.get("IsRegistration") in (True, "True", "true"):
            raise InvalidAuth("Finish registering your account on portal.acwd.org first")
        if "MaskedEmail" in table or "MaskedPhone" in table:
            challenge = MfaChallenge(
                masked_email=table.get("MaskedEmail") or None,
                masked_phone=table.get("MaskedPhone") or None,
            )
            soup = self._load_page(AUTH_PAGE)
            self._read_auth_page(soup, challenge)
            if not challenge.methods:
                raise VerificationError(
                    "ACWD has no email address or phone number to send a code to"
                )
            self.challenge = challenge
            return challenge

        message = _first_row(result, "dtResponse").get("Message")
        if message:
            raise InvalidAuth(message)
        raise InvalidAuth(f"Unexpected login response: {str(result)[:200]}")

    @staticmethod
    def _read_auth_page(soup: BeautifulSoup, challenge: MfaChallenge) -> None:
        """Apply what Authentication.aspx says about the code options."""
        length = soup.find("input", {"id": "hdnOtpLength"})
        if length is not None and str(length.get("value", "")).isdigit():
            challenge.code_length = int(length["value"])
        for div_id, attr in (("divEmail", "masked_email"), ("divMobile", "masked_phone")):
            div = soup.find(id=div_id)
            style = (div.get("style") or "").replace(" ", "").lower() if div else ""
            if "display:none" in style:
                setattr(challenge, attr, None)

    def send_code(self, method: str) -> str:
        """Ask the portal to send a verification code; return its message."""
        result = self._call(
            "Authentication.aspx/CreateTwoFactorAuthenticationToken",
            {"authenticationType": _AUTH_TYPES[method], "isEdgeBrowser": False},
        )
        row = _first_row(result, "dtResponse")
        if str(row.get("Status")) != "1":
            raise VerificationError(row.get("Message") or "The code could not be sent")
        return row.get("Message") or "Authentication code has been sent."

    def resend_code(self, method: str) -> str:
        """Ask the portal to send a new verification code; return its message."""
        result = self._call(
            "Authentication.aspx/ResentTwoFactorAuthenticationToken",
            {"token": "", "authenticationType": _AUTH_TYPES[method], "isEdgeBrowser": False},
        )
        row = _first_row(result, "dtResponse")
        if not row:
            raise VerificationError("The code could not be sent again")
        if str(row.get("Status", "1")) not in ("1", ""):
            raise VerificationError(row.get("Message") or "The code could not be sent again")
        return row.get("Message") or "A new code has been sent."

    def verify_code(self, code: str, method: str) -> None:
        """Submit the verification code and finish logging in."""
        token = re.sub(r"\D", "", code or "")
        if not token:
            raise VerificationError("Enter the code from the email or text message")
        result = self._call(
            "Authentication.aspx/VerifyTwoFactorAuthenticationTokenAsync",
            {"token": token, "authenticationType": _AUTH_TYPES[method], "isEdgeBrowser": False},
        )
        if isinstance(result, list):
            self._accept_user(result)
            return
        message = _first_row(result, "dtResponse").get("Message")
        raise VerificationError(message or "The verification code was not accepted")

    def _accept_user(self, result: list[Any]) -> None:
        """Handle the user record returned by a successful login."""
        user = result[0] if result and isinstance(result[0], dict) else None
        counts = result[1] if len(result) > 1 and isinstance(result[1], dict) else {}
        try:
            column_count = int(counts.get("CoulmnCount", 0))
        except (TypeError, ValueError):
            column_count = 0
        if user is None or column_count <= 2:
            raise InvalidAuth((user or {}).get("Message") or "Login failed")
        if str(user.get("STATUS")) == "0":
            raise InvalidAuth(user.get("Message") or "Login failed")
        self.user = user
        self.challenge = None
        self.dashboard_page = DASHBOARD_PAGES.get(
            str(user.get("DashboardOption")), DEFAULT_DASHBOARD
        )
        # The browser opens the dashboard next; it also carries the CSRF
        # token used for the rest of the session.
        self._load_page(self.dashboard_page)
        _LOGGER.debug("Logged in to the ACWD portal")

    def clear_session(self) -> None:
        """Forget the session (e.g. a login that is waiting for a code)."""
        self.session.cookies.clear()
        self.csrf_token = None
        self.user = None
        self.challenge = None

    # ------------------------------------------------------------------
    # Keeping the session alive
    # ------------------------------------------------------------------
    def keep_alive(self) -> float | None:
        """Touch the session so the portal's 20-minute idle timeout doesn't end it.

        Returns the seconds left on the portal's login token (about 5 hours
        after login), or 0 if the portal says it has run out. The portal page
        script posts the page back when it runs out (see ``refresh_token``).
        """
        result = self._call("Common.aspx/getTokentime")
        if not isinstance(result, list) or len(result) < 2:
            return None
        if str(result[0]) == "1":
            return 0.0
        try:
            return max(float(result[1]) / 1000, 0.0)
        except (TypeError, ValueError):
            return None

    def refresh_token(self) -> float | None:
        """Do what the portal's page script does when the login token runs out.

        The page script (``getTokentime`` in master.js) posts the current
        page back to the server at that moment. Returns the new seconds left,
        as ``keep_alive`` does.
        """
        page_url = urljoin(BASE_URL, self.dashboard_page)
        soup = self._load_page(self.dashboard_page)
        form = soup.find("form")
        if form is None:
            raise SessionExpired("Dashboard page has no form to post back")
        data = {
            tag["name"]: tag.get("value", "")
            for tag in form.find_all("input")
            if tag.get("name") and (tag.get("type") or "text").lower() == "hidden"
        }
        data["__EVENTTARGET"] = ""
        data["__EVENTARGUMENT"] = ""
        action = urljoin(page_url, form.get("action") or self.dashboard_page)
        try:
            response = self.session.post(
                action,
                data=data,
                headers={"Origin": PORTAL_ORIGIN, "Referer": page_url},
                timeout=REQUEST_TIMEOUT,
            )
        except requests.RequestException as err:
            raise CannotConnect(f"Error refreshing the session: {err}") from err
        final_page = urlparse(response.url).path.rsplit("/", 1)[-1].lower()
        if final_page in ("", LOGIN_PAGE):
            raise SessionExpired("Posting back the dashboard returned the login page")
        token = BeautifulSoup(response.text, "html.parser").find("input", {"id": "hdnCSRFToken"})
        if token is not None and token.get("value"):
            self.csrf_token = token["value"]
        return self.keep_alive()

    # ------------------------------------------------------------------
    # Data
    # ------------------------------------------------------------------
    def bind_multi_meter(self) -> str:
        """Return the water meter number, preferring a smart (AMI) meter."""
        result = self._call("Usages.aspx/BindMultiMeter", {"MeterType": "W"})
        if not isinstance(result, dict) or "MeterDetails" not in result:
            raise SessionExpired(f"Unexpected meter response: {str(result)[:200]}")
        meters = [m for m in result.get("MeterDetails") or [] if isinstance(m, dict)]
        for meter in meters:
            if meter.get("IsAMI"):
                return str(meter.get("MeterNumber") or "")
        if meters:
            return str(meters[0].get("MeterNumber") or "")
        raise AcwdError("No water meter found on this ACWD account")

    def get_billing_data(self) -> dict[str, Any]:
        """Return the current bill summary."""
        result = self._call("BillDashboard.aspx/LoadBilling", {"IsDashboard": 1})
        return result if isinstance(result, dict) else {}

    def load_water_usage(
        self, usage_type: str, mode: str, date_str: str, meter_number: str
    ) -> dict[str, Any]:
        """Call Usages.aspx/LoadWaterUsage (unchanged by the MFA update)."""
        result = self._call(
            "Usages.aspx/LoadWaterUsage",
            {
                "Type": usage_type,
                "Mode": mode,
                "strDate": date_str,
                "hourlyType": "H",
                "seasonId": 0,
                "weatherOverlay": 0,
                "usageyear": "",
                "MeterNumber": meter_number,
                "DateFromDaily": "",
                "DateToDaily": "",
                "isNoDashboard": True,
            },
        )
        return result if isinstance(result, dict) else {}

    def fetch_usage(self, num_days: int = 7) -> AcwdUsage:
        """Fetch hourly usage (gallons) for the past ``num_days`` days."""
        meter_number = self.bind_multi_meter()
        billing = self.get_billing_data()
        usage = AcwdUsage(meter_number=meter_number, billing=billing)
        now = datetime.now()
        for day in range(num_days, 0, -1):
            date_str = (now - timedelta(days=day)).strftime("%B %d, %Y")
            usage.dates.append(date_str)
            data = self.load_water_usage("G", "H", date_str, meter_number)
            records = data.get("objUsageGenerationResultSetTwo") or []
            if not records:
                _LOGGER.debug("No hourly usage returned for %s", date_str)
            for record in records:
                try:
                    stamp = datetime.strptime(
                        f"{record.get('UsageDate')} {record.get('Hourly')}",
                        "%B %d, %Y %I:%M %p",
                    )
                except (TypeError, ValueError):
                    _LOGGER.debug("Skipping usage record %s", record)
                    continue
                usage.records.append(
                    (stamp.isoformat(), float(record.get("UsageValue") or 0))
                )
        return usage
