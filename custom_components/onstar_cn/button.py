"""远程控制按钮。"""
from __future__ import annotations

import asyncio
import time

import aiohttp

from homeassistant.components import persistent_notification
from homeassistant.components.button import ButtonEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.event import async_track_time_change
from homeassistant.util import dt as dt_util

from .smart_refresh import LAST_ATTEMPT, LAST_DAY, due

from .api import CommandError, OnStarApi, OnStarError, OnStarPinError
from .const import (
    CMD_CANCEL_FLASH, CMD_CANCEL_START, CMD_DIAGNOSTICS, CMD_FLASH, CMD_LOCK,
    CMD_LOCATION, CMD_START, CMD_UNLOCK, DOMAIN, EVENT_COMMAND,
)
from .entity import build_device_info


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
        self._entry = entry
        self._entry_id = entry.entry_id
        self._coordinator = coordinator
        self._cmd = cmd
        self._action = action
        self._attr_name = name
        self._attr_unique_id = f"{entry.data['vin']}_{key}"
        self._attr_device_info = build_device_info(entry.data["vin"], vehicle)

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        if self._cmd == CMD_DIAGNOSTICS:
            self.async_on_remove(
                async_track_time_change(self.hass, self._check_schedule, second=0)
            )

    async def _check_schedule(self, now) -> None:
        if (not self.hass.is_running or not self._coordinator.last_update_success
                or self._api.command_lock.locked()
                or time.monotonic() < self._api.control_ready_at):
            return
        reason = due(self._entry.options, self._entry.data, self._coordinator.data, now)
        if not reason:
            return
        async with self._api.command_lock:
            self._remember_attempt(now, reason)
            try:
                await self._execute(automatic=True)
            except HomeAssistantError:
                # _execute already published the failure. Never retry immediately.
                return

    def _remember_attempt(self, now, reason):
        updates = {LAST_ATTEMPT: now.timestamp()}
        if reason == "daily":
            updates[LAST_DAY] = now.date().isoformat()
        self.hass.config_entries.async_update_entry(
            self._entry, data={**self._entry.data, **updates}
        )

    async def async_press(self) -> None:
        lock = self._api.cancel_locks.get(self._cmd, self._api.command_lock)
        if lock.locked():
            raise HomeAssistantError("该车辆有指令正在执行，请稍后核实结果")
        async with lock:
            if self._cmd == CMD_DIAGNOSTICS and time.monotonic() >= self._api.control_ready_at:
                self._remember_attempt(dt_util.now(), "manual")
            await self._execute()

    async def _execute(self, automatic=False) -> None:
        try:
            res = await self._api.async_run(self._cmd)
        except (OnStarError, aiohttp.ClientError, asyncio.TimeoutError,
                ValueError, TypeError, AttributeError, KeyError) as err:
            result = {
                "status": "unknown", "message": "无法确认执行结果，请核实车辆状态",
            }
            if isinstance(err, CommandError):
                result = {"status": err.status, "message": str(err)}
            elif isinstance(err, OnStarPinError):
                result = {"status": "failed", "message": "服务密码未配置或校验失败"}
            self._report(ok=False, res=result, automatic=automatic)
            raise HomeAssistantError(
                f"安吉星「{self.name}」：{result['message']}"
            ) from err

        if self._action == "refresh":
            await self._apply_status(res)
        elif self._action == "location":
            if not await self._apply_location(res):
                self._report(ok=False, res={
                    "status": "failed", "message": "未返回位置数据"})
                raise HomeAssistantError("安吉星未返回车辆位置（车辆可能在地库/无信号）")

        self._report(ok=True, res={"status": res["status"], "message": ""}, automatic=automatic)

    # ---------- 后处理 ----------
    async def _apply_status(self, res: dict) -> None:
        """把 diagnostics 指令返回的车况灌进 coordinator（保留行程等附加数据）。"""
        parsed = OnStarApi.parse_diagnostics(res)
        has_data = any(k for k in parsed if k != "_meta")
        if has_data and self._coordinator is not None:
            recent = self._coordinator.prefer_recent(parsed)
            if recent is parsed:
                # 只更新车况字段，保留行程等附加数据
                self._coordinator.async_set_updated_data(
                    {**(self._coordinator.data or {}), **parsed})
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

    def _report(self, ok: bool, res: dict, automatic=False) -> None:
        notification_id = f"onstar_cn_cmd_{self._entry_id}"
        if automatic:
            notification_id = f"onstar_cn_auto_{self._entry_id}"
        self.hass.bus.async_fire(EVENT_COMMAND, {
            "automatic": automatic,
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
