"""远程控制按钮。"""
from __future__ import annotations

import asyncio
import logging

import aiohttp

from homeassistant.components import persistent_notification
from homeassistant.components.button import ButtonEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .api import CommandError, OnStarApi, OnStarAuthError, OnStarError, OnStarPinError
from .const import (
    CMD_CANCEL_FLASH, CMD_CANCEL_START, CMD_DIAGNOSTICS, CMD_FLASH, CMD_LOCK,
    CMD_LOCATION, CMD_START, CMD_UNLOCK, DOMAIN, EVENT_COMMAND,
)
from .entity import build_device_info

_LOGGER = logging.getLogger(__name__)

# (key, 显示名, 指令, 后处理 action)
BUTTONS = [
    ("unlock_door", "解锁车门", CMD_UNLOCK, None),
    ("lock_door", "上锁车门", CMD_LOCK, None),
    ("remote_start", "远程启动", CMD_START, None),
    ("cancel_start", "取消启动", CMD_CANCEL_START, None),
    ("flash_horn", "闪灯鸣笛", CMD_FLASH, None),
    ("cancel_flash", "取消闪灯鸣笛", CMD_CANCEL_FLASH, None),
    ("refresh_status", "刷新车况", CMD_DIAGNOSTICS, "refresh"),
    ("get_location", "获取车辆位置", CMD_LOCATION, "location"),
]


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    data = hass.data[DOMAIN][entry.entry_id]
    api: OnStarApi = data["api"]
    vehicle = data.get("vehicle")
    coordinator = data.get("coordinator")
    async_add_entities(
        OnStarButton(hass, api, entry, vehicle, coordinator, key, name, cmd, action)
        for key, name, cmd, action in BUTTONS
    )


class OnStarButton(ButtonEntity):
    _attr_has_entity_name = True

    def __init__(self, hass: HomeAssistant, api: OnStarApi, entry: ConfigEntry,
                 vehicle: dict | None, coordinator, key: str, name: str,
                 cmd: str, action: str | None = None) -> None:
        self.hass = hass
        self._api = api
        self._entry_id = entry.entry_id
        self._coordinator = coordinator
        self._cmd = cmd
        self._action = action
        self._attr_name = name
        self._attr_unique_id = f"{entry.data['vin']}_{key}"
        self._attr_device_info = build_device_info(entry.data["vin"], vehicle)

    async def async_press(self) -> None:
        _LOGGER.debug("按下 %s -> %s", self.name, self._cmd)
        try:
            res = await self._api.async_run(self._cmd)
            status = str(res.get("status") or "").strip().lower()
            if status not in {"success", "succeeded"}:
                raise CommandError("unknown", "无法确认执行结果，请核实车辆状态")
            if self._action == "refresh":
                await self._apply_status(res)
            elif self._action == "location":
                if not await self._apply_location(res):
                    raise CommandError("failed", "未返回位置数据")
        except (OnStarError, aiohttp.ClientError, asyncio.TimeoutError,
                ValueError, TypeError, AttributeError, KeyError) as err:
            result = {"status": "unknown", "message": "无法确认执行结果，请核实车辆状态"}
            if isinstance(err, CommandError):
                result = {"status": err.status, "message": str(err)}
            elif isinstance(err, OnStarPinError):
                result = {"status": "failed", "message": "服务密码未配置或校验失败"}
            elif isinstance(err, OnStarAuthError):
                result = {"status": "failed", "message": "认证失败，请检查登录凭据"}
            self._report(ok=False, res=result)
            raise HomeAssistantError(
                f"安吉星「{self.name}」：{result['message']}"
            ) from err

        self._report(ok=True, res={
            "status": status, "message": "",
        })

    # ---------- 后处理 ----------
    async def _apply_status(self, res: dict) -> None:
        """把 diagnostics 指令返回的车况直接灌进 coordinator。"""
        parsed = OnStarApi.parse_diagnostics(res)
        has_data = any(k for k in parsed if k != "_meta")
        if has_data and self._coordinator is not None:
            self._coordinator.async_set_updated_data(parsed)
        elif self._coordinator is not None:
            # 指令成功但没带 body → 退回读 lastDiagnostics
            await self._coordinator.async_request_refresh()

    async def _apply_location(self, res: dict) -> bool:
        info = OnStarApi.parse_location(res)
        if not info:
            return False
        updater = (self.hass.data.get(DOMAIN, {})
                   .get(self._entry_id, {}).get("location_updater"))
        if updater is not None:
            await updater(info)
        return True

    def _report(self, ok: bool, res: dict) -> None:
        notification_id = f"onstar_cn_cmd_{self._entry_id}"
        self.hass.bus.async_fire(EVENT_COMMAND, {
            "entry_id": self._entry_id,
            "name": self.name, "cmd": self._cmd,
            "success": ok, "status": res.get("status"),
            "message": res.get("message"),
        })
        if ok:
            persistent_notification.async_dismiss(self.hass, notification_id)
            return
        msg = res.get("message") or "未知错误"
        title = "需要服务密码" if "服务密码" in msg else "安吉星指令失败"
        if res.get("status") in {"unknown", "timeout"}:
            title = "安吉星指令结果未知"
        persistent_notification.async_create(
            self.hass,
            f"「{self.name}」未确认成功\n状态：{res.get('status')}\n信息：{msg}",
            title=title, notification_id=notification_id,
        )
