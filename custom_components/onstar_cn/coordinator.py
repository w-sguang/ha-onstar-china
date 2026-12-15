"""数据协调器：轮询车况。"""
from __future__ import annotations

import logging
from datetime import timedelta

from homeassistant.config_entries import ConfigEntry, ConfigEntryAuthFailed
from homeassistant.core import HomeAssistant
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .api import EmptyDiagnostics, OnStarApi, OnStarAuthError, RateLimited
from .const import DOMAIN, UPDATE_INTERVAL
from .freshness import snapshot_time

_LOGGER = logging.getLogger(__name__)
RETRY_MINUTES = (5, 15, 30, 60)


class OnStarCoordinator(DataUpdateCoordinator):
    def __init__(self, hass: HomeAssistant, api: OnStarApi, entry: ConfigEntry | None) -> None:
        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            config_entry=entry,
            update_interval=timedelta(seconds=UPDATE_INTERVAL),
        )
        self.api = api
        self._failures = 0

    async def _async_update_data(self) -> dict:
        try:
            res = await self.api.async_diagnostics()
            data = self.api.parse_diagnostics(res)
            if not data.keys() - {"_meta"}:
                raise EmptyDiagnostics("未返回车况数据")
        except OnStarAuthError as err:
            raise ConfigEntryAuthFailed(str(err)) from err
        except Exception as err:
            if isinstance(err, RateLimited):
                self._failures = len(RETRY_MINUTES)
            else:
                self._failures = min(self._failures + 1, len(RETRY_MINUTES))
            minutes = RETRY_MINUTES[self._failures - 1]
            self.update_interval = timedelta(minutes=minutes)
            raise UpdateFailed(
                f"车况读取失败 ({type(err).__name__})，{minutes} 分钟后重试"
            ) from err
        self._failures = 0
        self.update_interval = timedelta(seconds=UPDATE_INTERVAL)
        return self.prefer_recent(data)

    def prefer_recent(self, data):
        previous = getattr(self, "data", None)
        old = snapshot_time(previous)
        new = snapshot_time(data)
        if old and (not new or new < old):
            return previous
        return data
