"""车况传感器。"""
from __future__ import annotations

import datetime as _dt
import logging

from homeassistant.components.sensor import (
    SensorDeviceClass, SensorEntity, SensorStateClass,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .freshness import snapshot_time
from .const import DOMAIN, EVENT_COMMAND
from .entity import build_device_info, vehicle_display

_LOGGER = logging.getLogger(__name__)

# key, 显示名, 诊断字段名, 单位, device_class, state_class, 图标
SENSORS = [
    ("fuel_level", "油量", "FUEL LEVEL", "%", None,
     SensorStateClass.MEASUREMENT, "mdi:gas-station"),
    ("fuel_amount", "油量(升)", "FUEL AMOUNT", "L", None,
     SensorStateClass.MEASUREMENT, "mdi:gas-station"),
    ("fuel_capacity", "油箱容量", "FUEL CAPACITY", "L", None,
     SensorStateClass.MEASUREMENT, "mdi:gas-station-outline"),
    ("range", "剩余续航", "GAS RANGE", "km", SensorDeviceClass.DISTANCE,
     SensorStateClass.MEASUREMENT, "mdi:map-marker-distance"),
    ("odometer", "总里程", "ODOMETER", "km", SensorDeviceClass.DISTANCE,
     SensorStateClass.TOTAL_INCREASING, "mdi:counter"),
    ("oil_life", "机油寿命", "OIL LIFE", "%", None,
     SensorStateClass.MEASUREMENT, "mdi:oil"),
    ("tire_lf", "胎压 左前", "TIRE PRESSURE LF", "kPa",
     SensorDeviceClass.PRESSURE, SensorStateClass.MEASUREMENT, "mdi:tire"),
    ("tire_rf", "胎压 右前", "TIRE PRESSURE RF", "kPa",
     SensorDeviceClass.PRESSURE, SensorStateClass.MEASUREMENT, "mdi:tire"),
    ("tire_lr", "胎压 左后", "TIRE PRESSURE LR", "kPa",
     SensorDeviceClass.PRESSURE, SensorStateClass.MEASUREMENT, "mdi:tire"),
    ("tire_rr", "胎压 右后", "TIRE PRESSURE RR", "kPa",
     SensorDeviceClass.PRESSURE, SensorStateClass.MEASUREMENT, "mdi:tire"),
    ("last_trip_distance", "上次行程里程", "LAST TRIP TOTAL DISTANCE", "km",
     SensorDeviceClass.DISTANCE, None, "mdi:road-variant"),
    ("last_trip_econ", "上次行程油耗", "LAST TRIP FUEL ECON", "km/L", None,
     SensorStateClass.MEASUREMENT, "mdi:fuel"),
    ("lifetime_econ", "综合油耗", "LIFETIME FUEL ECON", "km/L", None,
     SensorStateClass.MEASUREMENT, "mdi:fuel"),
]


def _parse_dt(value):
    """把 ISO 时间字符串转成带时区的 datetime（解析失败返回 None）。"""
    if not value:
        return None
    try:
        return _dt.datetime.fromisoformat(str(value).strip())
    except (TypeError, ValueError):
        return None


def _round(value, digits: int):
    if value is None:
        return None
    try:
        return round(float(value), digits)
    except (TypeError, ValueError):
        return None


def _latest_trip(data: dict) -> dict:
    return data.get("_trip") or {}


def _latest_track(data: dict) -> list:
    return data.get("_track") or []


def _route_text(data: dict):
    trip = _latest_trip(data)
    if not trip:
        return None
    start = trip.get("startPOI") or trip.get("startAddress") or "未知"
    end = trip.get("endPOI") or trip.get("endAddress") or "未知"
    return f"{start} → {end}"


def _today_distance(data: dict):
    total = 0.0
    for t in data.get("_today") or []:
        try:
            total += float(t.get("distance") or 0)
        except (TypeError, ValueError):
            continue
    return round(total, 2)


def _last_trip_time(data: dict):
    return _parse_dt(_latest_trip(data).get("end"))


def _trip_summary(t: dict) -> dict:
    """给仪表盘卡片用的行程摘要（中文键名）。"""
    start = _parse_dt(t.get("start"))
    end = _parse_dt(t.get("end"))
    return {
        "日期": t.get("date") or "",
        "开始": start.strftime("%H:%M") if start else "",
        "结束": end.strftime("%H:%M") if end else "",
        "起点": t.get("startPOI") or "",
        "终点": t.get("endPOI") or "",
        "起点地址": t.get("startAddress") or "",
        "终点地址": t.get("endAddress") or "",
        "里程": t.get("distance"),
        "时长": t.get("duration"),
        "均速": t.get("avgSpeed"),
        "最高速": t.get("maxSpeed"),
        "急加速": t.get("hardAccel"),
        "急刹车": t.get("hardBrake"),
        "行程ID": t.get("tripID") or "",
    }


# key, 显示名, 单位, device_class, state_class, 图标, 取值函数
TRIP_SENSORS = [
    ("trip_time", "最近行程时间", None, SensorDeviceClass.TIMESTAMP, None,
     "mdi:clock-outline", _last_trip_time),
    ("trip_distance", "最近行程里程", "km", SensorDeviceClass.DISTANCE,
     SensorStateClass.MEASUREMENT, "mdi:map-marker-distance",
     lambda d: _round(_latest_trip(d).get("distance"), 2)),
    ("trip_duration", "最近行程时长", "min", None,
     SensorStateClass.MEASUREMENT, "mdi:timer-outline",
     lambda d: _round(_latest_trip(d).get("duration"), 1)),
    ("trip_avg_speed", "最近行程平均速度", "km/h", SensorDeviceClass.SPEED,
     SensorStateClass.MEASUREMENT, "mdi:speedometer",
     lambda d: _round(_latest_trip(d).get("avgSpeed"), 1)),
    ("trip_max_speed", "最近行程最高速度", "km/h", SensorDeviceClass.SPEED,
     SensorStateClass.MEASUREMENT, "mdi:speedometer",
     lambda d: _round(_latest_trip(d).get("maxSpeed"), 1)),
    ("today_trips", "今日行程次数", None, None,
     SensorStateClass.MEASUREMENT, "mdi:car-multiple",
     lambda d: len(d.get("_today") or [])),
    ("today_distance", "今日行程里程", "km", SensorDeviceClass.DISTANCE,
     SensorStateClass.MEASUREMENT, "mdi:road-variant", _today_distance),
    ("trip_route", "最近行程路线", None, None, None, "mdi:map-marker-path",
     _route_text),
    ("trip_track", "最近行程轨迹", None, None, None, "mdi:map-marker-path",
     lambda d: len(_latest_track(d))),
    ("trip_score", "最近驾驶评分", None, None, SensorStateClass.MEASUREMENT,
     "mdi:steering", lambda d: (d.get("_score") or {}).get("score")),
]


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    data = hass.data[DOMAIN][entry.entry_id]
    coordinator = data["coordinator"]
    vehicle = data.get("vehicle") or {}
    async_add_entities(
        OnStarSensor(coordinator, entry, vehicle, *spec) for spec in SENSORS
    )
    async_add_entities(
        OnStarTripSensor(coordinator, entry, vehicle, *spec) for spec in TRIP_SENSORS
    )
    async_add_entities([
        OnStarSnapshotTime(coordinator, entry, vehicle),
        OnStarVehicleInfo(entry, vehicle),
        OnStarLastCommand(hass, entry, vehicle),
    ])


class OnStarSensor(CoordinatorEntity, SensorEntity):
    _attr_has_entity_name = True

    def __init__(self, coordinator, entry, vehicle, key, name, field, unit, dclass,
                 sclass, icon):
        super().__init__(coordinator)
        self._field = field
        self._attr_name = name
        self._attr_native_unit_of_measurement = unit
        self._attr_device_class = dclass
        self._attr_state_class = sclass
        self._attr_icon = icon
        self._attr_unique_id = f"{entry.data['vin']}_{key}"
        self._attr_device_info = build_device_info(entry.data["vin"], vehicle)

    @property
    def native_value(self):
        item = (self.coordinator.data or {}).get(self._field)
        if not item:
            return None
        try:
            return round(float(item["value"]), 2)
        except (TypeError, ValueError):
            return None

    @property
    def extra_state_attributes(self):
        item = (self.coordinator.data or {}).get(self._field) or {}
        attrs = {}
        msg = (item.get("message") or "").strip()
        if msg and msg.lower() != "na":
            attrs["状态"] = "正常" if msg.upper() == "GREEN" else msg
        meta = (self.coordinator.data or {}).get("_meta") or {}
        if meta.get("updated"):
            attrs["数据时间"] = meta["updated"]
        return attrs


class OnStarTripSensor(CoordinatorEntity, SensorEntity):
    """近期行程的数值型/信息型传感器（里程/时长/速度/今日统计/路线/轨迹/评分）。"""

    _attr_has_entity_name = True
    _unrecorded_attributes = frozenset({"行程", "近期行程", "近期轨迹"})

    def __init__(self, coordinator, entry, vehicle, key, name, unit, dclass,
                 sclass, icon, value_fn):
        super().__init__(coordinator)
        self._key = key
        self._value_fn = value_fn
        self._attr_name = name
        self._attr_native_unit_of_measurement = unit
        self._attr_device_class = dclass
        self._attr_state_class = sclass
        self._attr_icon = icon
        self._attr_unique_id = f"{entry.data['vin']}_{key}"
        self._attr_device_info = build_device_info(entry.data["vin"], vehicle)

    @property
    def native_value(self):
        try:
            return self._value_fn(self.coordinator.data or {})
        except (KeyError, TypeError, ValueError):
            return None

    @property
    def extra_state_attributes(self):
        data = self.coordinator.data or {}
        if self._key == "today_trips":
            return {
                "行程": [_trip_summary(t) for t in (data.get("_today") or [])[:10]],
                "近期行程": [_trip_summary(t) for t in (data.get("_trips") or [])[:6]],
            }
        if self._key == "trip_route":
            trip = _latest_trip(data)
            if not trip:
                return {}
            return {
                "起点地址": trip.get("startAddress") or "",
                "终点地址": trip.get("endAddress") or "",
                "开始时间": trip.get("start") or "",
                "结束时间": trip.get("end") or "",
                "里程(km)": trip.get("distance"),
                "时长(min)": trip.get("duration"),
                "行程ID": trip.get("tripID") or "",
                "急加速": trip.get("hardAccel"),
                "急刹车": trip.get("hardBrake"),
            }
        if self._key == "trip_track":
            points = _latest_track(data)
            attrs = {"点数": len(points)}
            if points:
                attrs["起点"] = [points[0][0], points[0][1]]
                attrs["终点"] = [points[-1][0], points[-1][1]]
                attrs["开始时间"] = points[0][2]
                attrs["结束时间"] = points[-1][2]
            tracks = data.get("_tracks") or {}
            if tracks:
                attrs["近期轨迹"] = tracks
            return attrs
        if self._key != "trip_score":
            return {}
        score = data.get("_score") or {}
        attrs = {}
        if data.get("_score_date"):
            attrs["日期"] = data["_score_date"]
        if score.get("level") is not None:
            attrs["等级"] = score["level"]
        if score.get("drvBhavRanking") is not None:
            attrs["驾驶行为排名"] = score["drvBhavRanking"]
        return attrs


class OnStarSnapshotTime(CoordinatorEntity, SensorEntity):
    _attr_has_entity_name = True
    _attr_name = "车况上报时间"
    _attr_device_class = SensorDeviceClass.TIMESTAMP

    def __init__(self, coordinator, entry, vehicle):
        super().__init__(coordinator)
        self._attr_unique_id = f"{entry.data['vin']}_snapshot_time"
        self._attr_device_info = build_device_info(entry.data["vin"], vehicle)

    @property
    def native_value(self):
        return snapshot_time(self.coordinator.data)


class OnStarVehicleInfo(SensorEntity):
    """车辆品牌 / 车型 / 年款（来自 /suite 接口，静态信息）。"""

    _attr_has_entity_name = True
    _attr_name = "车辆信息"
    _attr_icon = "mdi:car-info"
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, entry: ConfigEntry, vehicle: dict | None) -> None:
        self._vehicle = vehicle or {}
        self._attr_unique_id = f"{entry.data['vin']}_vehicle_info"
        self._attr_device_info = build_device_info(entry.data["vin"], vehicle)

    @property
    def native_value(self):
        _, model = vehicle_display(self._vehicle)
        return model or None

    @property
    def extra_state_attributes(self):
        v = self._vehicle
        brand, _ = vehicle_display(v)
        attrs = {}
        if brand:
            attrs["品牌"] = brand
        if (v.get("brand") or "").strip():
            attrs["品牌代码"] = v["brand"].strip()
        if (v.get("seriesNameCN") or "").strip():
            attrs["车系"] = v["seriesNameCN"].strip()
        if (v.get("year") or "").strip():
            attrs["年款"] = v["year"].strip()
        if (v.get("makeDesc") or "").strip():
            attrs["制造商"] = v["makeDesc"].strip()
        if (v.get("generationDescription") or "").strip():
            attrs["车机世代"] = v["generationDescription"].strip()
        return attrs


class OnStarLastCommand(SensorEntity):
    """显示最近一次远程指令的执行结果。"""

    _attr_has_entity_name = True
    _attr_name = "最后指令结果"
    _attr_icon = "mdi:history"

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry,
                 vehicle: dict | None = None) -> None:
        self.hass = hass
        self._attr_unique_id = f"{entry.data['vin']}_last_command"
        self._attr_device_info = build_device_info(entry.data["vin"], vehicle)
        self._entry_id = entry.entry_id
        self._state = "无"
        self._attrs: dict = {}

    async def async_added_to_hass(self) -> None:
        self.async_on_remove(
            self.hass.bus.async_listen(EVENT_COMMAND, self._handle)
        )

    async def _handle(self, event) -> None:
        # 注意：必须是协程。HA 会把同步监听回调放到执行器线程里跑，
        # 那里调 async_write_ha_state 会变成空操作（状态不更新）。
        d = event.data
        if d.get("entry_id") != self._entry_id:
            return
        ok = d.get("success")
        self._state = "成功" if ok else "失败"
        if d.get("status") in {"timeout", "unknown"}:
            self._state = "结果未知"
        self._attrs = {
            "指令": d.get("name"),
            "状态": d.get("status"),
            "信息": d.get("message") or "",
        }
        self.async_write_ha_state()

    @property
    def native_value(self):
        return self._state

    @property
    def extra_state_attributes(self):
        return self._attrs
