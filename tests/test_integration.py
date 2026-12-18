"""Offline tests. Stub HA and HTTP dependencies, load the actual integration."""
import asyncio
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

modules = {key: Mock() for key in (
    "aiohttp", "cryptography.hazmat.primitives", "cryptography.hazmat.primitives.ciphers",
    "homeassistant.config_entries", "homeassistant.core", "homeassistant.const",
    "homeassistant.helpers.aiohttp_client", "homeassistant.helpers.entity_platform",
    "homeassistant.helpers.update_coordinator", "homeassistant.helpers.storage",
    "homeassistant.components",
    "homeassistant.components.binary_sensor", "homeassistant.components.button",
    "homeassistant.components.sensor", "homeassistant.exceptions",
)}
for module, name in (
    ("components.button", "ButtonEntity"), ("components.sensor", "SensorEntity"),
    ("components.binary_sensor", "BinarySensorEntity"),
    ("helpers.update_coordinator", "CoordinatorEntity"),
    ("helpers.update_coordinator", "DataUpdateCoordinator"),
):
    setattr(modules["homeassistant." + module], name, type(name, (), {}))
modules["homeassistant.exceptions"].HomeAssistantError = RuntimeError
modules["homeassistant.config_entries"].ConfigEntryAuthFailed = PermissionError
modules["homeassistant.helpers.update_coordinator"].UpdateFailed = RuntimeError
modules["aiohttp"].ClientError = ConnectionError

class Flow:
    def __init_subclass__(cls, **kwargs):
        pass


modules["homeassistant.config_entries"].ConfigFlow = Flow
modules["homeassistant.config_entries"].OptionsFlow = Flow
modules["homeassistant.helpers.event"] = Mock()
modules["homeassistant.util"] = Mock()
modules["voluptuous"] = Mock()
with patch.dict(sys.modules, modules):
    from custom_components.onstar_cn.smart_refresh import due, LAST_ATTEMPT, LAST_DAY
    from custom_components.onstar_cn.freshness import snapshot_time, is_stale
    from custom_components.onstar_cn.api import RateLimited
    from custom_components.onstar_cn.config_flow import OnStarConfigFlow
    from custom_components.onstar_cn import async_setup_entry
    from custom_components.onstar_cn.api import OnStarApi, CommandError, OnStarAuthError, OnStarError
    from custom_components.onstar_cn.button import OnStarButton
    from custom_components.onstar_cn.binary_sensor import OnStarTirePressure
    from custom_components.onstar_cn.sensor import OnStarLastCommand
    from custom_components.onstar_cn.coordinator import OnStarCoordinator


class IntegrationTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.api = OnStarApi(None, "test", "old", "car")
        self.api.async_control = AsyncMock(return_value="id")
        self.api.async_result = AsyncMock()
        self.entry = SimpleNamespace(entry_id="one", data={
            "vin": "car", "perm_token": "old", "username": "test",
        })
        self.hass = Mock(data={})
        self.button = OnStarButton(self.hass, self.api, self.entry, {}, None,
                                   "test", "test", "test")
        self.button.name = "test"

    def event(self):
        return self.hass.bus.async_fire.call_args.args[1]

    async def test_terminal_states(self):
        for status in ("failed", "rejected", "unexpected", "timeout"):
            self.api.async_result.return_value = {"status": status}
            with self.assertRaises(RuntimeError):
                await self.button.async_press()
            self.assertFalse(self.event()["success"])
        self.api.async_result.side_effect = [{"status": "pending"}, {"status": "SUCCESS"}]
        with patch("asyncio.sleep", new=AsyncMock()):
            await self.button.async_press()
        self.assertTrue(self.event()["success"])

    async def test_deadline(self):
        with self.assertRaises(CommandError) as error:
            await self.api.async_run("test", timeout=0)
        self.assertEqual(error.exception.status, "timeout")
        self.api.async_result.side_effect = asyncio.TimeoutError
        with self.assertRaises(RuntimeError):
            await self.button.async_press()
        self.assertEqual(self.event()["status"], "timeout")
        self.assertFalse(self.event()["success"])

    async def test_no_stale_result(self):
        self.api.async_result.side_effect = [{"status": "success"}, ConnectionError()]
        await self.button.async_press()
        with self.assertRaises(RuntimeError):
            await self.button.async_press()
        self.assertEqual(self.event()["status"], "unknown")

    async def test_busy_and_cancel(self):
        async with self.api.command_lock:
            with self.assertRaises(RuntimeError):
                await self.button.async_press()
            self.api.async_control.assert_not_called()
            self.button._cmd = "cancelStart"
            self.api.async_result.return_value = {"status": "success"}
            await self.button.async_press()
            self.api.async_control.assert_awaited_once_with("cancelStart")

    async def test_vehicle_filter(self):
        sensor = OnStarLastCommand(self.hass, self.entry)
        sensor.async_write_ha_state = Mock()
        data = {"entry_id": "two", "status": "timeout", "success": False}
        await sensor._handle(SimpleNamespace(data=data))
        self.assertEqual(sensor.native_value, "无")
        data["entry_id"] = "one"
        await sensor._handle(SimpleNamespace(data=data))
        self.assertEqual(sensor.native_value, "结果未知")

    def test_tires(self):
        data = {}
        tire = object.__new__(OnStarTirePressure)
        tire.coordinator = SimpleNamespace(data=data)
        for code in ("LF", "RF", "LR", "RR"):
            self.assertIsNone(tire.is_on)
            data["TIRE PRESSURE " + code] = {"message": "GREEN"}
        self.assertIs(tire.is_on, False)
        data.clear()
        data["TIRE PRESSURE LF"] = {"message": "RED"}
        self.assertIs(tire.is_on, True)

    async def test_rotate(self):
        self.api._on_rotate = Mock()

        async def post(*args, **kwargs):
            await asyncio.sleep(0)
            return {"bizCode": "E0000", "bizData": {"data": {
                "access_token": "access", "perm_token": "new"}}}

        self.api._post = AsyncMock(side_effect=post)
        await asyncio.gather(*(self.api.async_ensure_token() for _ in range(5)))
        self.api._post.assert_awaited_once()
        self.api._on_rotate.assert_called_once_with("old", "new")

    async def test_persistence(self):
        self.hass.config_entries.async_forward_entry_setups = AsyncMock()
        response = {"bizCode": "E0000", "bizData": {"data": {
            "access_token": "access", "perm_token": "new"}}}
        with patch.object(OnStarApi, "_post", AsyncMock(return_value=response)), \
                patch.object(OnStarApi, "async_vehicle_info", AsyncMock(return_value={})), \
                patch.dict(async_setup_entry.__globals__, {"OnStarCoordinator": Mock(return_value=AsyncMock())}):
            await async_setup_entry(self.hass, self.entry)
        self.hass.config_entries.async_update_entry.assert_called_once_with(
            self.entry, data={**self.entry.data, "perm_token": "new"})

    async def test_auth(self):
        self.api._post = AsyncMock(return_value={"bizCode": "E0000",
                                                 "bizData": {"subStatusCode": "C401_1"}})
        with self.assertRaises(OnStarAuthError):
            await self.api.async_refresh()
        self.api._post.return_value = {"bizCode": "temporary"}
        with self.assertRaises(OnStarError) as error:
            await self.api.async_refresh()
        self.assertNotIsInstance(error.exception, OnStarAuthError)

    async def test_backoff(self):
        c = object.__new__(OnStarCoordinator)
        c._failures = 0
        c.api = self.api
        self.api.async_diagnostics = AsyncMock(return_value={})
        for seconds in (300, 900, 1800, 3600, 3600):
            with self.assertRaises(RuntimeError):
                await c._async_update_data()
            self.assertEqual(c.update_interval.total_seconds(), seconds)
        self.api.async_diagnostics.return_value = {"body": {"diagnosticResponse": {
            "diagnosticElement": [{"name": "fuel", "value": 5}]}}}
        await c._async_update_data()
        self.assertEqual(c.update_interval.total_seconds(), 1800)

    async def test_initial_rotation(self):
        flow = OnStarConfigFlow()
        flow.hass = self.hass
        flow.async_set_unique_id = AsyncMock()
        flow._abort_if_unique_id_configured = Mock()
        flow.async_create_entry = Mock()
        response = {"bizCode": "E0000", "bizData": {"data": {
            "access_token": "access", "perm_token": "rotated"}}}
        with patch.object(OnStarApi, "_post", AsyncMock(return_value=response)):
            await flow.async_step_user(self.entry.data)
        self.assertEqual(flow.async_create_entry.call_args.kwargs["data"]["perm_token"], "rotated")

    async def test_vin_change(self):
        flow = OnStarConfigFlow()
        flow._get_reconfigure_entry = Mock(return_value=self.entry)
        flow.async_abort = Mock()
        await flow.async_step_reconfigure({**self.entry.data, "vin": "different"})
        flow.async_abort.assert_called_once_with(reason="wrong_vehicle")

    async def test_cloud_timeout(self):
        self.api.async_result.return_value = {"status": "timeout"}
        with self.assertRaises(RuntimeError):
            await self.button.async_press()
        self.assertEqual(self.event()["status"], "timeout")

    async def test_startup_guard(self):
        api = OnStarApi(None, "test", "old", "car")
        api.control_ready_at = float("inf")
        api.async_ensure_token = AsyncMock()
        api.async_verify_pin = AsyncMock()
        api._post = AsyncMock(return_value={"bizCode": "E0000", "data": {"requestId": "id"}})
        for cmd in ("unlockDoor", "lockDoor", "start", "alert", "diagnostics", "location"):
            with self.assertRaises(CommandError) as error:
                await api.async_control(cmd)
            self.assertEqual(error.exception.status, "blocked")
        api._post.assert_not_called()
        for cmd in ("cancelStart", "cancelAlert"):
            self.assertEqual(await api.async_control(cmd), "id")
        api.control_ready_at = 0
        self.assertEqual(await api.async_control("lockDoor"), "id")

    def test_snapshot_age(self):
        from datetime import datetime, timezone
        now = datetime(2026, 12, 15, 7, tzinfo=timezone.utc)
        for raw, expected in (
            ("2026-10-01T12:00:00.000Z", True),
            ("2026-12-14T15:00:00+08:00", True),
            ("2026-12-14T15:00:01+08:00", False),
            ("2026-12-15T07:06:00Z", None),
            ("2026-12-15T07:00:00", None),
            (None, None), ("bad", None), (1, None),
        ):
            self.assertIs(is_stale({"_meta": {"updated": raw}}, now), expected)
        self.assertIsNone(snapshot_time({}))

    async def test_throttle(self):
        c = object.__new__(OnStarCoordinator)
        c._failures = 0
        c.api = self.api
        self.api.async_diagnostics = AsyncMock(side_effect=RateLimited())
        with self.assertRaisesRegex(RuntimeError, "RateLimited"):
            await c._async_update_data()
        self.assertEqual(c.update_interval.total_seconds(), 3600)

    def test_schedule(self):
        from datetime import datetime
        now = datetime.fromisoformat("2026-12-15T08:00:00+08:00")
        old = {"_meta": {"updated": "2026-12-14T00:00:00Z"}}
        daily = {"daily_enabled": True}
        aging = {"age_enabled": True}
        self.assertIsNone(due({}, {}, old, now))
        self.assertEqual(due(daily, {}, old, now), "daily")
        self.assertIsNone(due(daily, {}, old, now.replace(minute=1)))
        self.assertIsNone(due(daily, {LAST_DAY: "2026-12-15"}, old, now))
        self.assertEqual(due(aging, {}, old, now), "age")
        self.assertIsNone(due(aging, {}, {}, now))
        self.assertIsNone(due(dict(aging, age_hours=25), {}, old, now))
        self.assertIsNone(due(dict(aging, min_hours=0), {}, old, now))
        self.assertEqual(due({**daily, **aging}, {}, old, now), "daily")
        self.assertIsNone(due(daily, {LAST_ATTEMPT: now.timestamp()-3600}, old, now))
        self.assertIsNone(due(daily, {}, {"_meta":{"updated":now.isoformat()}}, now))

    async def test_timer_failure_cooldown(self):
        from datetime import datetime, timezone, timedelta
        now = datetime(2026,12,15,8,tzinfo=timezone.utc)
        self.entry.options = {"age_enabled": True}
        self.button._cmd = "diagnostics"
        self.button._coordinator = SimpleNamespace(last_update_success=True,
            data={"_meta":{"updated":"2026-10-01T12:00:00.000Z"}})
        self.hass.config_entries.async_update_entry.side_effect = lambda e,data: setattr(e,"data",data)
        self.api.async_result.return_value = {"status":"failed"}
        async with self.api.command_lock:
            await self.button._check_schedule(now)
        self.api.async_control.assert_not_called()
        await self.button._check_schedule(now)
        await self.button._check_schedule(now + timedelta(minutes=1))
        self.api.async_control.assert_awaited_once_with("diagnostics")
        self.assertTrue(self.event()["automatic"])
        self.assertFalse(self.event()["success"])

    def test_old_snapshot_does_not_replace_new(self):
        c = object.__new__(OnStarCoordinator)
        c.data = {"_meta":{"updated":"2026-12-15T12:00:00.000Z"}}
        self.assertIs(c.prefer_recent({"_meta":{"updated":"2026-10-01T12:00:00.000Z"}}), c.data)
        newer = {"_meta":{"updated":"2026-12-16T00:00:00Z"}}
        self.assertIs(c.prefer_recent(newer), newer)

    async def test_adopted_snapshot_survives_restart(self):
        c = object.__new__(OnStarCoordinator)
        c.data = None
        c._snapshot_loaded = True
        c._snapshot_store = None
        c._adopted_snapshot = snapshot_time({"_meta":{"updated":"2026-12-15T12:00:00.000Z"}})
        stale = {"_meta":{"updated":"2026-12-14T12:00:00.000Z"}}
        self.assertIs(await c.async_prefer_recent(stale), stale)
        self.assertEqual(c._adopted_snapshot, snapshot_time({"_meta":{"updated":"2026-12-15T12:00:00.000Z"}}))
        newer = {"_meta":{"updated":"2026-12-16T00:00:00Z"}}
        self.assertIs(await c.async_prefer_recent(newer), newer)
        self.assertEqual(c._adopted_snapshot, snapshot_time(newer))
        c.data = newer
        self.assertIs(await c.async_prefer_recent(stale), newer)

    async def test_adopted_snapshot_store_roundtrip(self):
        store = SimpleNamespace(
            async_load=AsyncMock(return_value={"updated":"2026-12-15T12:00:00+00:00"}),
            async_save=AsyncMock(),
        )
        c = object.__new__(OnStarCoordinator)
        c.data = None
        c._snapshot_loaded = False
        c._snapshot_store = store
        c._adopted_snapshot = None
        newer = {"_meta":{"updated":"2026-12-16T00:00:00Z"}}
        await c.async_prefer_recent(newer)
        store.async_load.assert_awaited_once()
        store.async_save.assert_awaited_once_with({"updated":"2026-12-16T00:00:00+00:00"})
