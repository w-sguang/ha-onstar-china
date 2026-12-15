"""安吉星(中国) 集成入口。"""
from __future__ import annotations

import asyncio
import logging
import time

import aiohttp

from homeassistant.config_entries import (
    ConfigEntry,
    ConfigEntryAuthFailed,
    ConfigEntryNotReady,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.const import EVENT_HOMEASSISTANT_STARTED
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .api import OnStarApi, OnStarAuthError, OnStarError
from .const import CONF_PERM_TOKEN, CONF_PIN, CONF_USERNAME, CONF_VIN, DOMAIN
from .coordinator import OnStarCoordinator

_LOGGER = logging.getLogger(__name__)

PLATFORMS = ["button", "sensor", "binary_sensor", "device_tracker"]


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    session = async_get_clientsession(hass)

    def save_token(previous: str, current: str) -> None:
        if entry.data[CONF_PERM_TOKEN] == previous:
            hass.config_entries.async_update_entry(
                entry, data={**entry.data, CONF_PERM_TOKEN: current}
            )

    api = OnStarApi(
        on_rotate=save_token,
        session=session,
        username=entry.data[CONF_USERNAME],
        perm_token=entry.data[CONF_PERM_TOKEN],
        vin=entry.data[CONF_VIN],
        pin=entry.data.get(CONF_PIN),
    )
    if not hass.is_running:
        api.control_ready_at = float("inf")

        @callback
        def on_started(_event) -> None:
            api.control_ready_at = time.monotonic() + 90

        entry.async_on_unload(hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STARTED, on_started))

    coordinator = OnStarCoordinator(hass, api, entry)
    try:
        await api.async_refresh()
    except OnStarAuthError as err:
        raise ConfigEntryAuthFailed(str(err)) from err
    except (aiohttp.ClientError, asyncio.TimeoutError, OnStarError) as err:
        # 重启后网络还没起来、服务端返回非 JSON 等都属于临时故障，
        # 交给 HA 自动重试，而不是让配置条目直接变成 setup error。
        raise ConfigEntryNotReady(f"暂时无法连接安吉星: {type(err).__name__}") from err

    # 车辆品牌/车型/年款（非关键，失败也不影响集成）
    vehicle: dict = {}
    try:
        vehicle = await api.async_vehicle_info()
    except Exception as err:  # noqa: BLE001
        _LOGGER.warning("获取车辆品牌/型号失败（不影响使用）: %s", type(err).__name__)

    await coordinator.async_config_entry_first_refresh()

    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = {
        "api": api,
        "coordinator": coordinator,
        "vehicle": vehicle,
    }
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    unloaded = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unloaded:
        hass.data[DOMAIN].pop(entry.entry_id, None)
    return unloaded
