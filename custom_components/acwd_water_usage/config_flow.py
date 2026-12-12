"""Config flow for ACWD Water Usage.

Steps: username/password -> where to send the code (email or text) -> code.
The same code steps are used when Home Assistant asks to re-authenticate
because the portal session ended.
"""
from __future__ import annotations

from collections.abc import Mapping
import logging
from typing import Any

import voluptuous as vol

from homeassistant.config_entries import ConfigEntry, ConfigFlow, ConfigFlowResult
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME

from .api import (
    MFA_EMAIL,
    MFA_SMS,
    AcwdClient,
    AcwdError,
    CannotConnect,
    InvalidAuth,
    MfaChallenge,
    SessionExpired,
    VerificationError,
)
from .const import CONF_MFA_METHOD, CONF_SESSION, DOMAIN

_LOGGER = logging.getLogger(__name__)

CONF_CODE = "code"
CONF_RESEND = "resend"

USER_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_USERNAME): str,
        vol.Required(CONF_PASSWORD): str,
    }
)


class AcwdWaterUsageConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle a config flow for ACWD Water Usage."""

    VERSION = 1

    def __init__(self) -> None:
        """Initialize the flow."""
        self._username = ""
        self._password = ""
        self._method: str | None = None
        self._client: AcwdClient | None = None
        self._challenge: MfaChallenge | None = None
        self._reauth_entry: ConfigEntry | None = None
        # Message to show the next time the code form is displayed.
        self._notice: str | None = None

    # ------------------------------------------------------------------
    # Entry points
    # ------------------------------------------------------------------
    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask for the portal username and password."""
        errors: dict[str, str] = {}
        if user_input is not None:
            self._username = user_input[CONF_USERNAME].strip()
            self._password = user_input[CONF_PASSWORD]
            await self.async_set_unique_id(self._username.lower())
            self._abort_if_unique_id_configured()
            self._async_abort_entries_match({CONF_USERNAME: self._username})
            if (result := await self._async_start_login(errors)) is not None:
                return result
        return self.async_show_form(
            step_id="user",
            data_schema=self.add_suggested_values_to_schema(
                USER_SCHEMA, {CONF_USERNAME: self._username}
            ),
            errors=errors,
        )

    async def async_step_reauth(
        self, entry_data: Mapping[str, Any]
    ) -> ConfigFlowResult:
        """Start re-authentication when the portal wants a new code."""
        self._reauth_entry = self.hass.config_entries.async_get_entry(
            self.context["entry_id"]
        )
        self._username = entry_data[CONF_USERNAME]
        self._password = entry_data[CONF_PASSWORD]
        self._method = entry_data.get(CONF_MFA_METHOD)
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Confirm before a code is sent (and take a new password if needed)."""
        errors: dict[str, str] = {}
        if user_input is not None:
            if user_input.get(CONF_PASSWORD):
                self._password = user_input[CONF_PASSWORD]
            if (result := await self._async_start_login(errors)) is not None:
                return result
        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=vol.Schema({vol.Optional(CONF_PASSWORD): str}),
            description_placeholders={"username": self._username},
            errors=errors,
        )

    # ------------------------------------------------------------------
    # Verification code steps
    # ------------------------------------------------------------------
    async def async_step_mfa_method(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask where the verification code should be sent."""
        assert self._challenge is not None
        errors: dict[str, str] = {}
        if user_input is not None:
            self._method = user_input[CONF_MFA_METHOD]
            if (error := await self._async_send_code()) is None:
                return await self.async_step_mfa_code()
            errors["base"] = error

        labels = {
            MFA_EMAIL: f"Email ({self._challenge.masked_email})",
            MFA_SMS: f"Text message ({self._challenge.masked_phone})",
        }
        options = {m: labels[m] for m in self._challenge.methods}
        default = self._method if self._method in options else next(iter(options))
        return self.async_show_form(
            step_id="mfa_method",
            data_schema=vol.Schema(
                {vol.Required(CONF_MFA_METHOD, default=default): vol.In(options)}
            ),
            errors=errors,
        )

    async def async_step_mfa_code(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask for the verification code."""
        assert self._client is not None and self._challenge is not None
        assert self._method is not None
        errors: dict[str, str] = {}
        if self._notice is not None:
            errors["base"] = self._notice
            self._notice = None
        if user_input is not None:
            if user_input.get(CONF_RESEND):
                errors["base"] = await self._async_resend_code() or "code_resent"
            else:
                try:
                    await self.hass.async_add_executor_job(
                        self._client.verify_code, user_input.get(CONF_CODE, ""), self._method
                    )
                except SessionExpired:
                    # The pending login timed out; start over and send a new code.
                    self._notice = "session_expired"
                    if (result := await self._async_start_login(errors)) is not None:
                        return result
                    self._notice = None
                except VerificationError as err:
                    _LOGGER.info("ACWD did not accept the code: %s", err)
                    errors["base"] = "invalid_code"
                except CannotConnect:
                    errors["base"] = "cannot_connect"
                except Exception:  # noqa: BLE001
                    _LOGGER.exception("Unexpected error verifying the ACWD code")
                    errors["base"] = "unknown"
                else:
                    return await self._async_finish()

        return self.async_show_form(
            step_id="mfa_code",
            data_schema=vol.Schema(
                {
                    vol.Optional(CONF_CODE): str,
                    vol.Optional(CONF_RESEND, default=False): bool,
                }
            ),
            description_placeholders={
                "destination": self._challenge.destination(self._method),
                "length": str(self._challenge.code_length),
            },
            errors=errors,
        )

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------
    async def _async_start_login(
        self, errors: dict[str, str]
    ) -> ConfigFlowResult | None:
        """Submit the password; return the next step, or None with errors set."""
        self._client = AcwdClient(self._username, self._password)
        try:
            challenge = await self.hass.async_add_executor_job(self._client.login)
        except InvalidAuth as err:
            _LOGGER.info("ACWD rejected the login: %s", err)
            errors["base"] = "invalid_auth"
            return None
        except VerificationError as err:
            _LOGGER.warning("ACWD verification is not possible: %s", err)
            errors["base"] = "no_mfa_method"
            return None
        except (CannotConnect, SessionExpired):
            errors["base"] = "cannot_connect"
            return None
        except Exception:  # noqa: BLE001
            _LOGGER.exception("Unexpected error logging in to ACWD")
            errors["base"] = "unknown"
            return None

        if challenge is None:
            return await self._async_finish()
        self._challenge = challenge
        if self._method in challenge.methods or len(challenge.methods) == 1:
            if self._method not in challenge.methods:
                self._method = challenge.methods[0]
            if (error := await self._async_send_code()) is not None:
                errors["base"] = error
                return None
            return await self.async_step_mfa_code()
        return await self.async_step_mfa_method()

    async def _async_send_code(self) -> str | None:
        """Send the verification code; return an error key on failure."""
        assert self._client is not None and self._method is not None
        try:
            await self.hass.async_add_executor_job(self._client.send_code, self._method)
        except VerificationError as err:
            _LOGGER.warning("ACWD could not send a verification code: %s", err)
            return "send_failed"
        except (CannotConnect, SessionExpired):
            return "cannot_connect"
        except AcwdError:
            return "send_failed"
        return None

    async def _async_resend_code(self) -> str | None:
        """Send a new verification code; return an error key on failure."""
        assert self._client is not None and self._method is not None
        try:
            await self.hass.async_add_executor_job(self._client.resend_code, self._method)
        except VerificationError as err:
            _LOGGER.warning("ACWD could not resend the verification code: %s", err)
            return "send_failed"
        except (CannotConnect, SessionExpired):
            return "cannot_connect"
        except AcwdError:
            return "send_failed"
        return None

    async def _async_finish(self) -> ConfigFlowResult:
        """Create (or update) the config entry once logged in."""
        assert self._client is not None
        data = {
            CONF_USERNAME: self._username,
            CONF_PASSWORD: self._password,
            CONF_MFA_METHOD: self._method,
            CONF_SESSION: await self.hass.async_add_executor_job(
                self._client.export_session
            ),
        }
        if self._reauth_entry is not None:
            self.hass.config_entries.async_update_entry(
                self._reauth_entry, data={**self._reauth_entry.data, **data}
            )
            await self.hass.config_entries.async_reload(self._reauth_entry.entry_id)
            return self.async_abort(reason="reauth_successful")
        return self.async_create_entry(title="ACWD Water Usage", data=data)
