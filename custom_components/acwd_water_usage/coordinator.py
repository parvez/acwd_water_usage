"""Data update coordinator for ACWD Water Usage."""
from __future__ import annotations

import asyncio
from collections.abc import Callable
from datetime import datetime
import logging
from typing import Any, TypeVar

from homeassistant.components.recorder.models import StatisticData, StatisticMetaData
from homeassistant.components.recorder.statistics import async_add_external_statistics
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import UnitOfVolume
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util
from homeassistant.util.unit_conversion import VolumeConverter

from .api import (
    AcwdClient,
    AcwdError,
    AcwdUsage,
    InvalidAuth,
    SessionExpired,
    VerificationError,
)
from .const import CONF_SESSION, DOMAIN, KEEPALIVE_INTERVAL, SCAN_INTERVAL, USAGE_DAYS

_LOGGER = logging.getLogger(__name__)
_T = TypeVar("_T")

try:  # HA 2025.x and later
    from homeassistant.components.recorder.models import StatisticMeanType
except ImportError:  # pragma: no cover - older Home Assistant
    StatisticMeanType = None  # type: ignore[assignment,misc]


def _statistic_metadata(statistic_id: str) -> StatisticMetaData:
    """Build statistics metadata for the running Home Assistant version.

    ``has_mean`` was replaced by ``mean_type`` (removed in 2026.4), and
    ``unit_class`` is required from 2026.11.
    """
    keys = getattr(StatisticMetaData, "__annotations__", {})
    metadata: dict[str, Any] = {
        "has_sum": True,
        "name": "ACWD Water Usage",
        "source": DOMAIN,
        "statistic_id": statistic_id,
        "unit_of_measurement": UnitOfVolume.GALLONS,
    }
    if "mean_type" in keys and StatisticMeanType is not None:
        metadata["mean_type"] = StatisticMeanType.NONE
    else:
        metadata["has_mean"] = False
    if "unit_class" in keys:
        metadata["unit_class"] = VolumeConverter.UNIT_CLASS
    return StatisticMetaData(**metadata)  # type: ignore[typeddict-item]


class VerificationNeeded(AcwdError):
    """The portal wants a new verification code before it will log in."""


class AcwdCoordinator(DataUpdateCoordinator[AcwdUsage]):
    """Fetch data from the portal and keep the login alive between updates."""

    config_entry: ConfigEntry

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry, client: AcwdClient) -> None:
        """Initialize the coordinator."""
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=DOMAIN,
            update_interval=SCAN_INTERVAL,
        )
        self.client = client
        self._lock = asyncio.Lock()
        self._cancel_token_refresh: CALLBACK_TYPE | None = None
        self._closed = False

    async def _async_run(self, func: Callable[..., _T], *args: Any) -> _T:
        """Run a blocking client call, one at a time, and save the session."""
        async with self._lock:
            try:
                return await self.hass.async_add_executor_job(func, *args)
            finally:
                self._async_save_session()

    @callback
    def _async_save_session(self) -> None:
        """Store the session so a restart doesn't need a new code."""
        if self._closed:
            return
        session = self.client.export_session()
        if session != self.config_entry.data.get(CONF_SESSION):
            self.hass.config_entries.async_update_entry(
                self.config_entry, data={**self.config_entry.data, CONF_SESSION: session}
            )

    def _fetch(self) -> AcwdUsage:
        """Fetch usage, logging in again with the password if needed."""
        if self.client.has_session:
            try:
                return self.client.fetch_usage(USAGE_DAYS)
            except SessionExpired as err:
                _LOGGER.info("ACWD portal session ended (%s); logging in again", err)
        try:
            challenge = self.client.login()
        except (InvalidAuth, VerificationError):
            # Forget the session so the keep-alive stops; nothing retries the
            # password until the user re-authenticates.
            self.client.clear_session()
            raise
        if challenge is not None:
            self.client.clear_session()
            raise VerificationNeeded
        return self.client.fetch_usage(USAGE_DAYS)

    async def _async_update_data(self) -> AcwdUsage:
        """Fetch the latest data."""
        try:
            usage = await self._async_run(self._fetch)
        except VerificationNeeded as err:
            raise ConfigEntryAuthFailed(
                "ACWD needs a new verification code to log in"
            ) from err
        except (InvalidAuth, VerificationError) as err:
            raise ConfigEntryAuthFailed(str(err)) from err
        except AcwdError as err:
            raise UpdateFailed(f"Error fetching ACWD data: {err}") from err
        self._async_import_statistics(usage)
        return usage

    @callback
    def _async_import_statistics(self, usage: AcwdUsage) -> None:
        """Add the hourly usage as external statistics (for the Energy dashboard)."""
        if not usage.records or not usage.meter_number:
            return
        metadata = _statistic_metadata(f"{DOMAIN}:{usage.meter_number}_usage")
        usage_sum = 0.0
        statistics: list[StatisticData] = []
        for stamp, value in usage.records:
            start = datetime.fromisoformat(stamp).replace(tzinfo=dt_util.DEFAULT_TIME_ZONE)
            usage_sum += value
            statistics.append(StatisticData(start=start, state=value, sum=usage_sum))
        async_add_external_statistics(self.hass, metadata, statistics)

    # ------------------------------------------------------------------
    # Keeping the portal session alive
    # ------------------------------------------------------------------
    async def async_keep_alive(self, _now: datetime | None = None) -> None:
        """Touch the session so it doesn't time out between updates."""
        if self._closed or self._lock.locked() or not self.client.has_session:
            return
        try:
            remaining = await self._async_run(self.client.keep_alive)
        except SessionExpired as err:
            _LOGGER.info("ACWD portal session ended (%s)", err)
            await self.async_request_refresh()
            return
        except AcwdError as err:
            _LOGGER.debug("ACWD keep-alive failed: %s", err)
            return
        _LOGGER.debug("ACWD login token has %s seconds left", remaining)
        if remaining is None:
            return
        if remaining <= 0:
            await self._async_refresh_token()
        elif remaining <= KEEPALIVE_INTERVAL.total_seconds():
            # Post back right after it runs out, as the portal's page does.
            self._async_cancel_token_refresh()
            self._cancel_token_refresh = async_call_later(
                self.hass, remaining + 5, self._async_refresh_token
            )

    async def _async_refresh_token(self, _now: datetime | None = None) -> None:
        """Renew the portal's login token when it runs out."""
        self._cancel_token_refresh = None
        if self._closed:
            return
        try:
            remaining = await self._async_run(self.client.refresh_token)
        except SessionExpired as err:
            _LOGGER.info("ACWD portal session could not be renewed (%s)", err)
            await self.async_request_refresh()
            return
        except AcwdError as err:
            _LOGGER.warning("Could not renew the ACWD portal session: %s", err)
            return
        _LOGGER.debug("ACWD login token renewed; %s seconds left", remaining)

    @callback
    def _async_cancel_token_refresh(self) -> None:
        if self._cancel_token_refresh:
            self._cancel_token_refresh()
            self._cancel_token_refresh = None

    async def async_shutdown(self) -> None:
        """Stop timers when the entry is unloaded."""
        self._closed = True
        self._async_cancel_token_refresh()
        await super().async_shutdown()
