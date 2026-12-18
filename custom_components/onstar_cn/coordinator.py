"""数据协调器：轮询车况。"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta

from homeassistant.config_entries import ConfigEntry, ConfigEntryAuthFailed
from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store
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
        self._snapshot_store = (
            Store(hass, 1, f"{DOMAIN}.{entry.entry_id}.snapshot")
            if entry is not None
            else None
        )
        self._snapshot_loaded = False
        self._adopted_snapshot: datetime | None = None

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
        return await self.async_prefer_recent(data)

    def prefer_recent(self, data):
        previous = getattr(self, "data", None)
        old = snapshot_time(previous) or getattr(self, "_adopted_snapshot", None)
        new = snapshot_time(data)
        if old and (not new or new < old):
            return previous if previous is not None else data
        return data

    async def async_prefer_recent(self, data: dict) -> dict:
        """prefer_recent()，并把已采用的最新车况时间持久化，重启后也不倒退。"""
        await self._async_load_adopted_snapshot()
        result = self.prefer_recent(data)
        if result is not data:
            return result
        stamp = snapshot_time(data)
        adopted = getattr(self, "_adopted_snapshot", None)
        if stamp is not None and (adopted is None or stamp >= adopted):
            await self._async_save_adopted_snapshot(stamp)
        return data

    async def _async_load_adopted_snapshot(self) -> None:
        if getattr(self, "_snapshot_loaded", False):
            return
        self._snapshot_loaded = True
        store = getattr(self, "_snapshot_store", None)
        if store is None:
            return
        try:
            stored = await store.async_load()
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("读取车况快照时间失败: %s", err)
            return
        raw = (stored or {}).get("updated")
        if not isinstance(raw, str):
            return
        try:
            self._adopted_snapshot = datetime.fromisoformat(raw)
        except ValueError:
            pass

    async def _async_save_adopted_snapshot(self, stamp: datetime) -> None:
        if getattr(self, "_adopted_snapshot", None) == stamp:
            return
        self._adopted_snapshot = stamp
        store = getattr(self, "_snapshot_store", None)
        if store is not None:
            try:
                await store.async_save({"updated": stamp.isoformat()})
            except Exception as err:  # noqa: BLE001
                _LOGGER.warning("保存车况快照时间失败: %s", err)
