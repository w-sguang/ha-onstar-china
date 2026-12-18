"""数据协调器：轮询车况 + 近期行程。"""
from __future__ import annotations

import logging
from datetime import timedelta

from homeassistant.config_entries import ConfigEntry, ConfigEntryAuthFailed
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .api import EmptyDiagnostics, OnStarApi, OnStarAuthError, RateLimited
from .const import (
    CMD_DIAGNOSTICS,
    DOMAIN,
    SCORE_CACHE_MAX,
    TRACK_CACHE_MAX,
    TRAIL_PAGE_SIZE,
    TRIP_REFRESH_DELAY,
    TRIP_REFRESH_MIN_GAP,
    UPDATE_INTERVAL,
)
from .freshness import snapshot_time

_LOGGER = logging.getLogger(__name__)
RETRY_MINUTES = (5, 15, 30, 60)


def track_points(raw) -> list[list]:
    """把接口返回的轨迹点压成 [[纬度, 经度, "HHMMSS", 速度], ...]。"""
    points: list[list] = []
    for p in raw or []:
        try:
            lat = float(p["LATITUDE"])
            lon = float(p["LONGITUDE"])
        except (KeyError, TypeError, ValueError):
            continue
        stamp = str(p.get("CREATE_DATE") or "")
        speed = p.get("avgSpeed")
        try:
            speed = None if speed in (None, "") else round(float(speed), 1)
        except (TypeError, ValueError):
            speed = None
        points.append([lat, lon, stamp[-6:] if len(stamp) >= 6 else "", speed])
    return points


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
        self._track_cache: dict[str, list[list]] = {}
        self._score_cache: dict[str, dict] = {}
        # 最近一次见过的行程 ID：轮询到新行程时才刷新车况
        self._last_trip_id: str | None = None
        self._auto_refresh_cancel = None
        self._auto_refresh_running = False
        self._last_auto_refresh = None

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
        result = self.prefer_recent(data)
        # 行程属于「附加数据」，失败不应该拖垮整个车况轮询
        await self._async_update_trail(result)
        return result

    def prefer_recent(self, data):
        previous = getattr(self, "data", None)
        old = snapshot_time(previous)
        new = snapshot_time(data)
        if old and (not new or new < old):
            return previous
        return data

    async def _async_update_trail(self, data: dict) -> None:
        try:
            trips = await self.api.async_trips(size=TRAIL_PAGE_SIZE)
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("近期行程获取失败（不影响车况）: %s", type(err).__name__)
            return

        data["_trips"] = trips
        today = dt_util.now().date().isoformat()
        data["_today"] = [t for t in trips if t.get("date") == today]
        if not trips:
            return

        trip = trips[0]
        data["_trip"] = trip
        tid = trip.get("tripID") or ""
        if tid:
            self._note_trip(tid)
        # 轨迹只在「最近一趟」自动拉取；其它行程由仪表盘点开时按需拉（见 async_get_trip_track）。
        if tid and tid not in self._track_cache:
            self._track_cache[tid] = await self._fetch_track(tid)
        data["_track"] = self._track_cache.get(tid) or []
        data["_tracks"] = {k: v for k, v in self._track_cache.items() if v}
        # 驾驶评分按「有行程的日期」查询：当天还没出分时回退到最近一天。
        # 已经出分的日期不会再变，缓存住，避免每轮重复请求。
        data["_score"] = {}
        dates: list[str] = []
        for t in trips:
            d = t.get("date")
            if d and d not in dates:
                dates.append(d)
        for d in dates[:2]:
            cached = self._score_cache.get(d)
            if cached:
                data["_score"] = cached
                data["_score_date"] = d
                break
            try:
                score = await self.api.async_day_score(d.replace("-", ""))
            except Exception as err:  # noqa: BLE001
                _LOGGER.debug("驾驶评分获取失败: %s", type(err).__name__)
                continue
            if score:
                self._score_cache[d] = score
                if len(self._score_cache) > SCORE_CACHE_MAX:
                    for key in list(self._score_cache)[:-SCORE_CACHE_MAX]:
                        self._score_cache.pop(key, None)
                data["_score"] = score
                data["_score_date"] = d
                break

    def _note_trip(self, trip_id: str) -> None:
        """记下最近一趟行程；出现新行程时安排一次车况刷新。"""
        previous = self._last_trip_id
        if previous is None:
            # 首次运行（或刚重启）只记录基准，不为了「已有行程」白刷一次车况
            self._last_trip_id = trip_id
            _LOGGER.debug("记录当前最近行程 %s，暂不触发车况刷新", trip_id)
            return
        if trip_id == previous:
            return
        self._last_trip_id = trip_id
        _LOGGER.info("轮询发现新行程（%s → %s），准备刷新车况", previous, trip_id)
        self._schedule_status_refresh()

    @callback
    def _schedule_status_refresh(self) -> None:
        """稍等片刻再下发 diagnostics，避免刚结束的行程还没在云端结算完。"""
        if self._auto_refresh_cancel is not None:
            _LOGGER.debug("已有待执行的车况刷新，跳过本次")
            return
        now = dt_util.utcnow()
        if (self._last_auto_refresh is not None
                and (now - self._last_auto_refresh).total_seconds()
                < TRIP_REFRESH_MIN_GAP):
            _LOGGER.debug("距上次新行程刷新不足 %s 秒，跳过本次", TRIP_REFRESH_MIN_GAP)
            return
        self._auto_refresh_cancel = async_call_later(
            self.hass, TRIP_REFRESH_DELAY, self._async_auto_refresh_status)

    async def _async_auto_refresh_status(self, _now=None) -> None:
        """新行程触发：下发一次 diagnostics，让车辆重新上报车况并合并结果。"""
        self._auto_refresh_cancel = None
        if self._auto_refresh_running:
            return
        self._auto_refresh_running = True
        self._last_auto_refresh = dt_util.utcnow()
        try:
            async with self.api.command_lock:
                res = await self.api.async_run(CMD_DIAGNOSTICS)
            parsed = OnStarApi.parse_diagnostics(res)
            fields = {k: v for k, v in parsed.items() if k != "_meta"}
            if fields:
                recent = self.prefer_recent(parsed)
                if recent is parsed:
                    # 只更新车况字段，保留行程等附加数据
                    self.async_set_updated_data({**(self.data or {}), **parsed})
                    _LOGGER.info("新行程已触发车况刷新，更新车况字段 %s 项", len(fields))
                else:
                    _LOGGER.debug("新行程触发的车况刷新返回了旧快照，已忽略")
            else:
                await self.async_request_refresh()
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("新行程触发的车况刷新失败: %s", type(err).__name__)
        finally:
            self._auto_refresh_running = False

    @callback
    def async_cancel_pending_refresh(self) -> None:
        """配置条目卸载时取消还没执行的刷新。"""
        if self._auto_refresh_cancel is not None:
            self._auto_refresh_cancel()
            self._auto_refresh_cancel = None

    async def _fetch_track(self, trip_id: str) -> list[list]:
        try:
            return track_points(await self.api.async_trip_track(trip_id))
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("行程轨迹获取失败(%s): %s", trip_id, type(err).__name__)
            return []

    async def async_get_trip_track(self, trip_id: str) -> list[list]:
        """按需获取某趟行程的轨迹（带缓存），供仪表盘点开行程时调用。"""
        if not trip_id:
            return []
        if trip_id in self._track_cache:
            return self._track_cache[trip_id]
        points = await self._fetch_track(trip_id)
        if not points:
            return []
        self._track_cache[trip_id] = points
        if len(self._track_cache) > TRACK_CACHE_MAX:
            for key in list(self._track_cache)[:-TRACK_CACHE_MAX]:
                self._track_cache.pop(key, None)
        # 顺手回填到实体属性里，下次点开同一趟就不用再等
        data = dict(self.data or {})
        data["_tracks"] = {k: v for k, v in self._track_cache.items() if v}
        self.async_set_updated_data(data)
        return points
