"""安吉星(中国) API 客户端 —— 逆向自安吉星微信小程序。

加密: AES-128-CBC, key=iv="360fe65ae392fec2", base64(PKCS7)
刷新: POST /sos/miniapp/v1/oauth/refresh {permToken, username}
指令: POST /sos/vehoa/v2/remote/control {type, vin, requestChannel}
写操作(锁车/解锁/启动/鸣笛)需先校验服务密码:
      POST /sos/personoa/v1/pin/verifyPin {pin, vin}  —— 服务端下发会话 cookie，
      后续指令必须带上同一 cookie，否则报 E7011。
"""
from __future__ import annotations

import asyncio
import base64
import datetime as _dt
import json
import logging
import time
import urllib.parse
from collections.abc import Callable

import aiohttp
from cryptography.hazmat.primitives import padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from .const import (
    AES_KEY,
    BASE,
    CLIENT_INFO,
    CLIENT_VERSION,
    CMDS_NEED_PIN,
    CMD_CANCEL_START,
    CMD_CANCEL_FLASH,
    PIN_TTL,
    TOKEN_MARGIN,
    TRAIL_BASE,
)

_LOGGER = logging.getLogger(__name__)


class OnStarError(Exception):
    """安吉星接口错误。"""


class RateLimited(OnStarError):
    """Cloud requested fewer requests."""


class EmptyDiagnostics(OnStarError):
    """No usable diagnostics in a response."""


class CommandError(OnStarError):
    def __init__(self, status: str, message: str) -> None:
        super().__init__(message)
        self.status = status


class OnStarAuthError(OnStarError):
    """凭据/令牌失效，需要重新提供 perm_token。"""


class OnStarPinError(OnStarError):
    """服务密码(PIN)缺失或校验失败。"""


def encrypt_body(plaintext: str) -> str:
    """与小程序 utils/encryption.js encryptBody 一致。"""
    padder = padding.PKCS7(128).padder()
    data = padder.update(plaintext.encode()) + padder.finalize()
    cipher = Cipher(algorithms.AES(AES_KEY), modes.CBC(AES_KEY))
    enc = cipher.encryptor()
    return base64.b64encode(enc.update(data) + enc.finalize()).decode()


class OnStarApi:
    def __init__(self, session: aiohttp.ClientSession, username: str,
                 perm_token: str, vin: str, pin: str | None = None,
                 on_rotate: Callable[[str, str], None] | None = None) -> None:
        self._on_rotate = on_rotate
        self._refresh_lock = asyncio.Lock()
        self.command_lock = asyncio.Lock()
        self.control_ready_at = 0.0
        self._session = session
        self.username = username
        self.perm_token = perm_token
        self.vin = vin
        self.pin = (pin or "").strip() or None
        self.access_token: str | None = None
        self.expires_at: float = 0.0
        self.expires_in: int = 0
        self.cancel_locks = {cmd: asyncio.Lock() for cmd in (CMD_CANCEL_START, CMD_CANCEL_FLASH)}
        # PIN 校验会话
        self._pin_verified_at: float = 0.0
        self._cookies: dict[str, str] = {}

    # ---------- 底层 ----------
    async def _post(self, path: str, body: dict | None, extra: dict | None = None,
                    auth: bool = True) -> dict:
        headers = {
            "CLIENT-INFO": CLIENT_INFO,
            "CLIENT-VERSION": CLIENT_VERSION,
            "Content-Type": "application/json",
        }
        if auth and self.access_token:
            headers["Authorization"] = "Bearer " + self.access_token
        if self._cookies:
            headers["Cookie"] = "; ".join(f"{k}={v}" for k, v in self._cookies.items())
        if extra:
            headers.update(extra)
        async with self._session.post(
            BASE + path, headers=headers,
            data=json.dumps(body) if body is not None else "",
            timeout=aiohttp.ClientTimeout(total=30),
        ) as resp:
            # 服务端的会话 cookie 必须留存，写指令时回传
            for k, v in resp.cookies.items():
                self._cookies[k] = v.value
            if resp.status == 401:
                if not auth:
                    raise OnStarAuthError("登录凭据失效，请重新认证")
                self.access_token = None
                raise OnStarError("会话过期，下次请求时刷新")
            if resp.status == 429:
                raise RateLimited("请求受限")
            if resp.status >= 500:
                raise OnStarError(f"服务暂不可用 ({resp.status})")
            text = await resp.text()
            try:
                result = json.loads(text)
                if not isinstance(result, dict):
                    raise OnStarError("响应格式异常")
                return result
            except ValueError as err:
                raise OnStarError(f"非 JSON 响应 ({resp.status})") from err

    async def _get(self, path: str, extra: dict | None = None,
                   auth: bool = True) -> dict:
        headers = {
            "CLIENT-INFO": CLIENT_INFO,
            "CLIENT-VERSION": CLIENT_VERSION,
        }
        if auth and self.access_token:
            headers["Authorization"] = "Bearer " + self.access_token
        if self._cookies:
            headers["Cookie"] = "; ".join(f"{k}={v}" for k, v in self._cookies.items())
        if extra:
            headers.update(extra)
        async with self._session.get(
            BASE + path, headers=headers,
            timeout=aiohttp.ClientTimeout(total=30),
        ) as resp:
            for k, v in resp.cookies.items():
                self._cookies[k] = v.value
            if resp.status == 401:
                if not auth:
                    raise OnStarAuthError("登录凭据失效，请重新认证")
                self.access_token = None
                raise OnStarError("会话过期，下次请求时刷新")
            if resp.status == 429:
                raise RateLimited("请求受限")
            if resp.status >= 500:
                raise OnStarError(f"服务暂不可用 ({resp.status})")
            text = await resp.text()
            try:
                result = json.loads(text)
                if not isinstance(result, dict):
                    raise OnStarError("响应格式异常")
                return result
            except ValueError as err:
                raise OnStarError(f"非 JSON 响应 ({resp.status})") from err

    # ---------- 车辆信息（品牌/车型/年款） ----------
    async def async_vehicle_info(self) -> dict:
        """GET /sos/mobileaggr/v1/user/<idpUserId>/suite → currentSuite.vehicle。

        含 modelDesc(别克 君威)、year(2023)、brand(BUICK)、makeDesc(上汽通用) 等。
        """
        await self.async_ensure_token()
        d = await self._get(f"/sos/mobileaggr/v1/user/{self.username}/suite")
        suite = d.get("currentSuite") or {}
        vehicle = suite.get("vehicle") or {}
        if vehicle.get("vin") and vehicle["vin"].upper() != self.vin.upper():
            return {}
        return vehicle

    # ---------- token ----------
    async def async_refresh(self) -> None:
        d = await self._post(
            "/sos/miniapp/v1/oauth/refresh",
            {"permToken": self.perm_token, "username": self.username},
            auth=False,
        )
        biz = d.get("bizData") or {}
        if not isinstance(biz, dict):
            raise OnStarError("令牌响应格式异常")
        codes = {str(d.get("bizCode")), str(biz.get("statusCode")),
                 str(biz.get("subStatusCode"))}
        if codes & {"401", "C401_1"}:
            raise OnStarAuthError("登录凭据失效，请重新认证")
        if d.get("bizCode") != "E0000" or str(biz.get("statusCode")) not in ("200", "None"):
            raise OnStarError("暂时无法刷新令牌")
        inner = biz.get("data")
        if not isinstance(inner, dict) or not inner.get("access_token"):
            # bizData/data 缺失通常是服务端临时异常或网络中断，属临时故障。
            raise OnStarError("token 刷新响应缺少 bizData/data")
        self.access_token = inner["access_token"]
        # 若服务端轮换 perm_token，则保存新的（防御性）
        if inner.get("perm_token") and inner["perm_token"] != self.perm_token:
            if self._on_rotate:
                self._on_rotate(self.perm_token, inner["perm_token"])
            self.perm_token = inner["perm_token"]
        self.expires_in = int(inner.get("expires_in", 1800000)) // 1000
        self.expires_at = time.time() + self.expires_in
        _LOGGER.debug("onstar token 刷新成功, 有效期 %ss", self.expires_in)

    async def async_ensure_token(self) -> None:
        async with self._refresh_lock:
            if not self.access_token or time.time() > self.expires_at - TOKEN_MARGIN:
                await self.async_refresh()

    # ---------- 服务密码(PIN) ----------
    @property
    def pin_configured(self) -> bool:
        return self.pin is not None

    async def async_verify_pin(self) -> None:
        """校验服务密码，并保留服务端下发的会话 cookie。"""
        if not self.pin:
            raise OnStarPinError(
                "未配置服务密码。安吉星对锁车/解锁/远程启动等**写操作**要求校验服务密码："
                "请在「设置 → 设备与服务 → 安吉星 → 配置」里填写后重试。")
        await self.async_ensure_token()
        d = await self._post(
            "/sos/personoa/v1/pin/verifyPin",
            {"pin": self.pin, "vin": self.vin},
            {"client-user-id": self.username, "channel": "SOSWMP"},
        )
        if d.get("bizCode") != "E0000":
            raise OnStarPinError(
                f"服务密码校验失败：{d.get('bizCode')}（请确认配置里的服务密码是否正确）")
        self._pin_verified_at = time.time()

    def _pin_fresh(self) -> bool:
        return bool(self._pin_verified_at) and (
            time.time() - self._pin_verified_at < PIN_TTL)

    # ---------- 远程指令 ----------
    async def async_control(self, cmd: str) -> str:
        if cmd not in self.cancel_locks and time.monotonic() < self.control_ready_at:
            raise CommandError("blocked", "HA 启动保护期间已拦截指令，请稍后核实状态")
        await self.async_ensure_token()
        need_pin = cmd in CMDS_NEED_PIN
        last_msg = ""
        for attempt in (1, 2):
            if need_pin and (attempt == 2 or not self._pin_fresh()):
                await self.async_verify_pin()
            d = await self._post(
                "/sos/vehoa/v2/remote/control",
                {"type": cmd, "vin": self.vin, "requestChannel": "legacy"},
                {"client-user-id": self.username, "channel": "SOSWMP"},
            )
            code = d.get("bizCode")
            if code == "E0000":
                request_id = (d.get("data") or {}).get("requestId")
                if not request_id:
                    raise OnStarError("未返回指令编号，请核实车辆状态")
                return request_id
            last_msg = str(code)
            # E7011 = 需验证 PIN：重新校验一次后再试（最多重试一次）
            if need_pin and code == "E7011" and attempt == 1:
                _LOGGER.debug("收到 E7011，重新校验服务密码后重试")
                self._pin_verified_at = 0.0
                continue
            if code == "E7011":
                raise OnStarPinError(
                    f"指令被拒绝（{last_msg}）：服务密码校验未通过，请在集成配置里检查服务密码。")
            raise CommandError("failed", "服务端拒绝指令")
        raise CommandError("failed", "服务端拒绝指令")

    async def async_result(self, request_id: str) -> dict:
        await self.async_ensure_token()
        d = await self._post(
            "/sos/vehoa/v2/remote/result",
            {"requestChannel": "legacy", "vin": self.vin, "requestId": request_id},
            {"client-user-id": self.username, "channel": "SOSWMP"},
        )
        return (d.get("data") or {}).get("commandResponse") or {}

    async def async_run(self, cmd: str, timeout: int = 120, interval: int = 3) -> dict:
        """只在云端明确返回成功时交付本次结果。"""
        rid = await self.async_control(cmd)
        deadline = time.monotonic() + timeout
        while (remaining := deadline - time.monotonic()) > 0:
            try:
                res = await asyncio.wait_for(self.async_result(rid), remaining)
            except asyncio.TimeoutError:
                break
            status = str(res.get("status") or "").strip().lower()
            if status in {"success", "succeeded"}:
                return res
            if status == "timeout":
                raise CommandError("timeout", "云端等待超时，请核实车辆状态")
            if status in {"failed", "failure", "rejected", "canceled", "cancelled", "error"}:
                raise CommandError(status, "车辆指令执行失败")
            if status not in {"", "inprogress", "in_progress", "pending", "request_success"}:
                raise CommandError("unknown", "无法确认执行结果，请核实车辆状态")
            await asyncio.sleep(min(interval, max(0, deadline - time.monotonic())))
        raise CommandError("timeout", "等待结果超时，请核实车辆状态")

    async def async_diagnostics(self) -> dict:
        await self.async_ensure_token()
        d = await self._post(
            "/sos/vehoa/v1/remote/result/lastDiagnostics",
            {"vin": self.vin},
            {"client-user-id": self.username, "user-token": self.username,
             "channel": "SOSWMP"},
        )
        return (d.get("data") or {}).get("commandResponse") or {}

    @staticmethod
    def parse_diagnostics(res: dict) -> dict:
        """把诊断结果解析成 {name: {value, unit, message}}（_meta 为数据时间）。"""
        out: dict = {}
        body = (res or {}).get("body") or {}
        groups = body.get("diagnosticResponse") or []
        if isinstance(groups, dict):
            groups = [groups]
        for grp in groups:
            for el in (grp or {}).get("diagnosticElement") or []:
                name = el.get("name")
                if not name:
                    continue
                out[name] = {
                    "value": el.get("value"),
                    "unit": el.get("unit", ""),
                    "message": el.get("message", ""),
                }
        out["_meta"] = {
            "updated": (res or {}).get("completionTime"),
            "requested": (res or {}).get("requestTime"),
        }
        return out

    # ---------- 车辆位置 ----------
    @staticmethod
    def parse_location(res: dict) -> dict:
        """从 location 指令结果里取坐标。

        结构：commandResponse.body.location = {"lat": .., "long": ..}
        返回 {"lat","lon","updated","raw"}；无数据返回 {}。
        """
        body = (res or {}).get("body") or {}
        loc = body.get("location") or {}
        lat, lon = loc.get("lat"), loc.get("long")
        if lat is None or lon is None:
            return {}
        try:
            lat = float(lat)
            lon = float(lon)
        except (TypeError, ValueError):
            return {}
        if not (-90 <= lat <= 90 and -180 <= lon <= 180):
            return {}
        return {
            "lat": lat,
            "lon": lon,
            "updated": (res or {}).get("completionTime"),
            "raw": loc,
        }

    # ---------- 近期行程（trail 服务，走 www 的 mssos 网关） ----------
    async def _trail_request(self, method: str, path: str,
                             params: dict | None = None,
                             body: dict | None = None):
        await self.async_ensure_token()
        url = TRAIL_BASE + path
        if params:
            url += "?" + urllib.parse.urlencode(params)
        headers = {
            "CLIENT-INFO": CLIENT_INFO,
            "CLIENT-VERSION": CLIENT_VERSION,
            "Authorization": "Bearer " + (self.access_token or ""),
            "client-user-id": self.username,
            "user-token": self.username,
            "channel": "SOSWMP",
        }
        if body is not None:
            headers["Content-Type"] = "application/json"
        try:
            async with self._session.request(
                method, url, headers=headers,
                data=json.dumps(body) if body is not None else None,
                timeout=aiohttp.ClientTimeout(total=30),
            ) as resp:
                if resp.status == 429:
                    raise RateLimited("请求受限")
                if resp.status >= 500:
                    raise OnStarError(f"服务暂不可用 ({resp.status})")
                text = await resp.text()
        except (aiohttp.ClientError, asyncio.TimeoutError) as err:
            raise OnStarError(f"行程接口请求失败 ({type(err).__name__})") from err
        try:
            return json.loads(text)
        except ValueError as err:
            raise OnStarError(f"行程接口非 JSON 响应") from err

    @staticmethod
    def _trip_iso(raw) -> str:
        """把 "2026-12-08:17:30:52" 转成带 +08:00 时区的 ISO 字符串。"""
        text = str(raw or "").strip()
        if not text:
            return ""
        try:
            dt = _dt.datetime.strptime(text, "%Y-%m-%d:%H:%M:%S")
        except ValueError:
            return ""
        return dt.replace(tzinfo=_dt.timezone(_dt.timedelta(hours=8))).isoformat()

    async def async_trips(self, size: int = 20) -> list[dict]:
        """近期行程列表（按时间倒序，规范化成统一字段）。"""
        d = await self._trail_request(
            "GET", "/sos/trail/v2/trip/home/show/mobile",
            params={"pn": 1, "ps": int(size), "selectFlag": "false"},
        )
        if isinstance(d, dict) and d.get("bizCode") not in (None, "E0000"):
            raise OnStarError(f"近期行程获取失败: {d.get('bizCode')} {d.get('bizMsg')}")
        groups = ((d or {}).get("data") or {}).get("trips") or [] if isinstance(d, dict) else []
        trips: list[dict] = []
        for grp in groups:
            for t in (grp or {}).get("list") or []:
                start = self._trip_iso(t.get("firstRecordTimstm"))
                if not start:
                    continue
                end = self._trip_iso(t.get("lastRecordTimstm")) or start
                try:
                    trip_time = float(t.get("tripTime") or 0)
                except (TypeError, ValueError):
                    trip_time = 0.0
                try:
                    distance = round(float(t.get("tripMileage") or 0), 2)
                except (TypeError, ValueError):
                    distance = 0.0
                try:
                    avg_speed = round(float(t.get("speedAverage") or 0), 1)
                except (TypeError, ValueError):
                    avg_speed = 0.0
                try:
                    max_speed = round(float(t.get("speedMaximum") or 0), 1)
                except (TypeError, ValueError):
                    max_speed = 0.0
                trips.append({
                    "tripID": t.get("tripID") or "",
                    "date": t.get("formatFirstRecordTimstm") or start[:10],
                    "start": start,
                    "end": end,
                    "startPOI": t.get("ignitionPOI") or "",
                    "endPOI": t.get("parkPOI") or "",
                    "startAddress": t.get("ignitionPOIAddress") or "",
                    "endAddress": t.get("parkPOIAddress") or "",
                    "distance": distance,
                    "duration": round(trip_time / 60000.0, 1),
                    "avgSpeed": avg_speed,
                    "maxSpeed": max_speed,
                    "hardAccel": int(t.get("haCounter") or 0),
                    "hardBrake": int(t.get("hbCounter") or 0),
                })
        trips.sort(key=lambda x: x.get("start") or "", reverse=True)
        return trips

    async def async_trip_track(self, trip_id: str) -> list[dict]:
        """单趟行程的轨迹点（原始结构：LATITUDE/LONGITUDE/CREATE_DATE/avgSpeed）。"""
        if not trip_id:
            return []
        d = await self._trail_request(
            "GET", "/sos/trail/v2/vehicles/trip/track",
            params={"vin": self.vin, "tripId": trip_id},
        )
        if isinstance(d, dict) and d.get("bizCode") not in (None, "E0000"):
            raise OnStarError(f"行程轨迹获取失败: {d.get('bizCode')} {d.get('bizMsg')}")
        if isinstance(d, dict):
            d = d.get("data") or []
        return d if isinstance(d, list) else []

    async def async_day_score(self, date_str: str = "") -> dict:
        """最近一次驾驶行为评分（含等级 / 排名）。"""
        d = await self._trail_request(
            "POST", "/sos/trail/v2/drive/main/page/daily/behavior", body={},
        )
        if isinstance(d, dict) and d.get("bizCode") not in (None, "E0000"):
            raise OnStarError(f"驾驶评分获取失败: {d.get('bizCode')} {d.get('bizMsg')}")
        bs = ((d or {}).get("data") or {}).get("behaviorScore") or {} if isinstance(d, dict) else {}
        if not bs or bs.get("score") is None:
            return {}
        day = ""
        raw_day = bs.get("date")
        if raw_day not in (None, ""):
            try:
                day = str(int(float(raw_day)))
            except (TypeError, ValueError):
                day = str(raw_day)
        if len(day) == 8:
            day = f"{day[0:4]}-{day[4:6]}-{day[6:8]}"
        return {
            "score": bs.get("score"),
            "level": bs.get("level"),
            "drvBhavRanking": bs.get("drvBhavRanking"),
            "date": day,
        }
