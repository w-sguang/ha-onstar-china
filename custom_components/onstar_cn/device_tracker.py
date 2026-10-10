"""车辆位置：device_tracker（GPS）。

位置不是自动轮询的：安吉星要通过 `location` 远程指令唤醒车机上报，
属于写操作（要校验服务密码），且会消耗车辆电量。所以由「获取车辆位置」
按钮手动触发，结果推给本实体，可长期保留（RestoreEntity）。
"""
from __future__ import annotations

import logging

import aiohttp
from homeassistant.components.device_tracker import SourceType, TrackerEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.restore_state import RestoreEntity

from .const import CONF_GEOCODE, DOMAIN
from .entity import build_device_info
from .geo import gcj02_to_wgs84

_LOGGER = logging.getLogger(__name__)

NOMINATIM = "https://nominatim.openstreetmap.org/reverse"
_UA = "ha-onstar-china/1.4 (+https://github.com/w-sguang/ha-onstar-china)"


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    data = hass.data[DOMAIN][entry.entry_id]
    tracker = OnStarTracker(hass, entry, data.get("vehicle"))
    async_add_entities([tracker])
    # 供 button.py 里的「获取车辆位置」按钮回调
    data["location_updater"] = tracker.async_set_location


class OnStarTracker(TrackerEntity, RestoreEntity):
    _attr_has_entity_name = True
    _attr_name = "车辆位置"
    _attr_icon = "mdi:car-connected"
    _attr_source_type = SourceType.GPS

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry,
                 vehicle: dict | None = None) -> None:
        self.hass = hass
        self._attr_unique_id = f"{entry.data['vin']}_location"
        self._attr_device_info = build_device_info(entry.data["vin"], vehicle)
        self._geocode = bool(entry.data.get(CONF_GEOCODE, False))
        # WGS-84（给 HA 地图用）
        self._lat: float | None = None
        self._lon: float | None = None
        # GCJ-02（安吉星原始值）
        self._raw_lat: float | None = None
        self._raw_lon: float | None = None
        self._updated: str | None = None
        self._address: str | None = None

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        last = await self.async_get_last_state()
        if not last or last.state in ("unknown", "unavailable"):
            return
        attrs = last.attributes

        def _f(key):
            try:
                return float(attrs.get(key))
            except (TypeError, ValueError):
                return None

        self._lat = _f("latitude")
        self._lon = _f("longitude")
        self._raw_lat = _f("原始纬度")
        self._raw_lon = _f("原始经度")
        self._updated = attrs.get("数据时间")
        self._address = attrs.get("地址")
        self._attr_location_name = self._address

    # ---------- TrackerEntity ----------
    @property
    def latitude(self):
        return self._lat

    @property
    def longitude(self):
        return self._lon

    @property
    def extra_state_attributes(self):
        attrs: dict = {}
        if self._raw_lat is not None and self._raw_lon is not None:
            attrs["原始纬度"] = round(self._raw_lat, 6)
            attrs["原始经度"] = round(self._raw_lon, 6)
            attrs["原始坐标系"] = "GCJ-02（安吉星返回，已转换为 WGS-84 供 HA 地图显示）"
        if self._updated:
            attrs["数据时间"] = self._updated
        if self._address:
            attrs["地址"] = self._address
        return attrs

    # ---------- 更新 ----------
    async def async_set_location(self, info: dict) -> None:
        """由「获取车辆位置」按钮调用。info 来自 OnStarApi.parse_location。"""
        raw_lat, raw_lon = info["lat"], info["lon"]
        lat, lon = gcj02_to_wgs84(raw_lat, raw_lon)
        self._raw_lat, self._raw_lon = raw_lat, raw_lon
        self._lat, self._lon = lat, lon
        self._updated = info.get("updated")
        self._address = None
        if self._geocode:
            self._address = await self._reverse_geocode(lat, lon)
        self.async_write_ha_state()
        _LOGGER.debug("车辆位置已更新: %s,%s (原始 %s,%s)", lat, lon, raw_lat, raw_lon)

    async def _reverse_geocode(self, lat: float, lon: float) -> str | None:
        """尽力把坐标换成地址；失败就返回 None（不影响定位）。"""
        session = async_get_clientsession(self.hass)
        try:
            async with session.get(
                NOMINATIM,
                params={"format": "jsonv2", "lat": lat, "lon": lon,
                        "zoom": 18, "accept-language": "zh-CN"},
                headers={"User-Agent": _UA},
                timeout=aiohttp.ClientTimeout(total=8),
            ) as resp:
                if resp.status != 200:
                    return None
                j = await resp.json(content_type=None)
                return j.get("display_name")
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("逆地理编码失败（忽略）: %s", err)
            return None
