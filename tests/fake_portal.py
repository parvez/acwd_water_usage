"""A fake ACWD portal for tests, built on the ``responses`` library.

Response shapes follow a browser capture of the real portal (December 2026)
with made-up data. Like the real portal, the CSRF token changes once the
password is accepted, and requests carrying the wrong token are refused.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
import json

import responses

BASE = "https://portal.acwd.org/portal/"
LOGIN_TOKEN = "csrf-before-login"
SESSION_TOKEN = "csrf-after-password"

USERNAME = "tester@example.com"
PASSWORD = "correct-horse"
CODE = "246810"
METER = "900000001"


def _page(token: str, extra: str = "") -> str:
    return (
        '<html><body><form method="post" action="./Dashboard.aspx" id="form1">'
        '<input type="hidden" name="__VIEWSTATE" id="__VIEWSTATE" value="vs" />'
        '<input type="hidden" name="__EVENTVALIDATION" id="__EVENTVALIDATION" value="ev" />'
        f'<input type="hidden" name="OuterHeader$hdnCSRFToken" id="hdnCSRFToken" value="{token}" />'
        f"{extra}</form></body></html>"
    )


AUTH_PAGE_EXTRA = (
    '<input type="hidden" name="hdnOtpLength" id="hdnOtpLength" value="6" />'
    '<div id="divEmail" style="display:block"><span id="spnMaskEmail">t******r@example.com</span></div>'
    '<div id="divMobile" style="display:block"><span id="spnMaskPhone">XXXXXX1234</span></div>'
)


def _d(value) -> dict:
    """Wrap a value the way ASP.NET page methods do (JSON inside ``d``)."""
    return {"d": json.dumps(value) if not isinstance(value, str) else value}


@dataclass
class FakePortal:
    """State of the fake portal."""

    mfa: bool = True
    email: bool = True
    sms: bool = True
    logged_in: bool = False
    password_ok: bool = False
    codes_sent: list[int] = field(default_factory=list)
    token_seconds: float = 17995.0
    token_expired: bool = False
    postbacks: int = 0
    calls: list[str] = field(default_factory=list)
    session_id: int = 0

    def install(self, rsps: responses.RequestsMock) -> None:
        """Register the fake endpoints."""
        rsps.add_callback(responses.GET, BASE + "default.aspx", callback=self._login_page)
        rsps.add_callback(responses.GET, BASE + "Authentication.aspx", callback=self._auth_page)
        rsps.add_callback(responses.GET, BASE + "Dashboard.aspx", callback=self._dashboard)
        rsps.add_callback(responses.POST, BASE + "Dashboard.aspx", callback=self._postback)
        for path, handler in {
            "default.aspx/updateState": lambda req, body: {"d": True},
            "default.aspx/validateLogin": self._validate_login,
            "Authentication.aspx/CreateTwoFactorAuthenticationToken": self._create_token,
            "Authentication.aspx/ResentTwoFactorAuthenticationToken": self._create_token,
            "Authentication.aspx/VerifyTwoFactorAuthenticationTokenAsync": self._verify,
            "Common.aspx/getTokentime": self._token_time,
            "Usages.aspx/BindMultiMeter": self._meters,
            "BillDashboard.aspx/LoadBilling": self._billing,
            "Usages.aspx/LoadWaterUsage": self._usage,
        }.items():
            rsps.add_callback(
                responses.POST, BASE + path, callback=self._json(path, handler)
            )

    def expire_session(self) -> None:
        """End the session, as the portal does after 20 idle minutes."""
        self.logged_in = False
        self.password_ok = False

    # -- helpers ---------------------------------------------------------
    def _json(self, path, handler):
        def callback(request):
            self.calls.append(path)
            token = request.headers.get("csrftoken")
            expected = SESSION_TOKEN if (self.password_ok or self.logged_in) else LOGIN_TOKEN
            needs_login = path.startswith(("Usages", "BillDashboard", "Common"))
            if path.startswith("Authentication") and not self.password_ok:
                return (200, {"Content-Type": "application/json"}, json.dumps({"d": "SessionExpired"}))
            if needs_login and not self.logged_in:
                # Real behavior for an ended session isn't captured; an HTML
                # redirect to the login page is the usual ASP.NET response.
                return (302, {"Location": "/portal/default.aspx"}, "")
            if token != expected:
                return (500, {}, json.dumps({"Message": "Invalid CSRF token"}))
            body = json.loads(request.body) if request.body else {}
            return (200, {"Content-Type": "application/json"}, json.dumps(handler(request, body)))

        return callback

    def _html(self, text, new_session: bool = False):
        headers = [("Content-Type", "text/html")]
        if new_session:
            # Like ASP.NET, a new session cookie on the login page and again
            # once the password is accepted.
            self.session_id += 1
            headers.append(
                ("Set-Cookie", f"ASP.NET_SessionId=s{self.session_id}; path=/; secure; HttpOnly")
            )
        return (200, headers, text)

    # -- pages -------------------------------------------------------------
    def _login_page(self, request):
        return self._html(_page(LOGIN_TOKEN), new_session=True)

    def _auth_page(self, request):
        if not self.password_ok:
            return (302, {"Location": "/portal/default.aspx"}, "")
        extra = AUTH_PAGE_EXTRA
        if not self.sms:
            extra = extra.replace('divMobile" style="display:block"', 'divMobile" style="display:none"')
        return self._html(_page(SESSION_TOKEN, extra), new_session=True)

    def _dashboard(self, request):
        if not self.logged_in:
            return (302, {"Location": "/portal/default.aspx"}, "")
        return self._html(_page(SESSION_TOKEN))

    def _postback(self, request):
        if not self.logged_in:
            return (302, {"Location": "/portal/default.aspx"}, "")
        self.postbacks += 1
        self.token_expired = False
        self.token_seconds = 18000.0
        return self._html(_page(SESSION_TOKEN))

    # -- page methods ------------------------------------------------------
    def _validate_login(self, request, body):
        if body.get("username") != USERNAME or body.get("password") != PASSWORD:
            return _d({"dtResponse": [{"Message": "Invalid User ID or Password."}]})
        self.password_ok = True
        if not self.mfa:
            self.logged_in = True
            return _d([self._user(), {"CoulmnCount": "74"}])
        return _d(
            {
                "Table": [
                    {
                        "MaskedPhone": "XXXXXX1234" if self.sms else "",
                        "MaskedEmail": "t******r@example.com" if self.email else "",
                    }
                ]
            }
        )

    def _create_token(self, request, body):
        if not self.password_ok:
            return {"d": "SessionExpired"}
        self.codes_sent.append(body["authenticationType"])
        return _d({"dtResponse": [{"Status": "1", "Message": "Authentication code has been sent."}]})

    def _verify(self, request, body):
        if not self.password_ok:
            return {"d": "SessionExpired"}
        if body.get("token") != CODE:
            return _d({"dtResponse": [{"Message": "Invalid verification code."}]})
        self.logged_in = True
        return _d([self._user(), {"CoulmnCount": "74"}])

    def _token_time(self, request, body):
        return {"d": ["1" if self.token_expired else "0", str(self.token_seconds * 1000)]}

    def _meters(self, request, body):
        return _d(
            {
                "MeterDetails": [
                    {"MeterType": "W", "MeterNumber": "800000002", "IsAMI": False},
                    {"MeterType": "W", "MeterNumber": METER, "IsAMI": True},
                ]
            }
        )

    def _billing(self, request, body):
        return {"d": {"BillDue": "December 11, 2026", "TotalBill": "$12.34"}}

    def _usage(self, request, body):
        date = body["strDate"]
        datetime.strptime(date, "%B %d, %Y")  # the integration sends a real date
        records = [
            {
                "UsageDate": date,
                "Hourly": datetime(2000, 1, 1, hour).strftime("%I:%M %p"),
                "UsageValue": 1.5,
            }
            for hour in range(24)
        ]
        return _d({"objUsageGenerationResultSetTwo": records})

    def _user(self) -> dict:
        return {
            "UserName": USERNAME,
            "STATUS": "1",
            "DashboardOption": "1",
            "IsTwoFactor": "True" if self.mfa else "False",
            "IsFirstLogin": "False",
        }
