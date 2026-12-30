"""Offline room-interface contract. Use an isolated copy with the normal HA test dependencies."""

from copy import deepcopy
from datetime import datetime, timezone
from types import SimpleNamespace
import time
import unittest
from unittest.mock import AsyncMock, Mock, patch

from custom_components.tado_hijack import room_gateway as target
from custom_components.tado_hijack.lib.tadox_api import RoomHttpError, TadoXApi


def room():
    return SimpleNamespace(
        room_id=51, name="Synthetic",
        setting=SimpleNamespace(type="HEATING", power="ON", temperature=SimpleNamespace(value=20)),
        open_window=None, boost_mode=None, manual_control_termination=None,
        next_time_block=None, connection_state="CONNECTED",
    )


def week():
    return {"room": {"id": 51, "name": "Synthetic"},
            "schedule": [{"dayType": day, "start": "00:00", "end": "24:00",
                          "setting": {"power": "ON", "temperature": {"value": 20}}}
                         for day in reversed(target.DAYS)]}


class Bridge:
    def __init__(self):
        self.row = room()
        self.plan = week()
        self.calls = []
        self.rate_limit_data = {"remaining": 500, "updated_at": 1}
        self.hook = lambda: None
        self.drop = False

    async def async_get_room_states(self):
        self.room_check("GET", None)
        return [self.row]

    async def async_get_room_schedule(self, rid):
        self.room_check("GET", None)
        return deepcopy(self.plan)

    async def async_set_room_schedule(self, rid, payload):
        self.hook()
        self.room_check("POST", payload)
        self.calls.append(("day", rid, payload))
        self.plan["schedule"] = [block for block in self.plan["schedule"]
                                 if block["dayType"] != payload["dayType"]] + payload["daySchedule"]
        if self.drop:
            raise TimeoutError

    async def async_set_manual_control(self, rid, value, *, termination_type, duration_seconds):
        data = {"termination": {"type": termination_type, "durationInSeconds": duration_seconds}}
        self.hook()
        self.room_check("POST", data)
        duration = data["termination"]["durationInSeconds"]
        self.calls.append(("hold", rid, value, termination_type, duration))
        self.row.setting.temperature.value = value
        projected = (datetime.fromtimestamp(time.time() + duration, tz=timezone.utc).isoformat()
                     if duration else None)
        self.row.manual_control_termination = SimpleNamespace(
            type=termination_type, projected_expiry=projected, remaining_time_in_seconds=duration,
        )
        if self.drop:
            raise TimeoutError

    async def async_resume_schedule(self, rid):
        self.room_check("DELETE", None)
        self.calls.append(("resume", rid))
        self.row.manual_control_termination = None


class GatewayTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.api = Bridge()
        with patch.object(target, "TadoXApi", return_value=self.api):
            self.gateway = target.RoomGateway(None, controls=True, schedules=True)
        self.expected = target.project(self.api.row)
        self.ok = True

    def guard(self):
        return self.ok

    def timer(self, **args):
        defaults = dict(room=51, expected=self.expected, target=30, mode="TIMER",
                        end=int(time.time()) + 1800, guard=self.guard)
        return self.gateway.async_control(**{**defaults, **args})

    async def test_no_access_by_default(self):
        with patch.object(target, "TadoXApi", return_value=self.api):
            self.gateway = target.RoomGateway(None)
        with self.assertRaisesRegex(target.RoomError, "disabled"):
            await self.timer()
        with self.assertRaisesRegex(target.RoomError, "disabled"):
            await self.gateway.async_day(51, "Synthetic", [], 1, [[0, 20]], self.guard)
        self.assertFalse(self.api.calls)

    async def test_bounded_control_has_one_room_and_verified_resume(self):
        observed = await self.timer()
        self.assertEqual(self.api.calls[0][:4], ("hold", 51, 30, "TIMER"))
        self.assertTrue(0 < self.api.calls[0][-1] <= 1800)
        self.assertEqual(observed["target"], 30)
        after = await self.timer(expected=observed, target=None, mode="plan", end=None)
        self.assertEqual(after["mode"], "plan")
        self.assertEqual(self.api.calls[-1], ("resume", 51))

    async def test_guard_after_auth_and_expiry(self):
        with self.assertRaisesRegex(target.RoomError, "expired"):
            await self.timer(end=int(time.time())-1)
        self.api.hook = lambda: setattr(self, "ok", False)
        with self.assertRaisesRegex(target.RoomError, "changed"):
            await self.timer()
        self.assertFalse(self.api.calls)

    async def test_contact_and_external_change(self):
        self.api.row.open_window = {"activated": False}
        with self.assertRaisesRegex(target.RoomError, "window"):
            await self.timer()
        self.api.row.open_window = None
        self.api.row.setting.temperature.value = 21
        with self.assertRaisesRegex(target.RoomError, "changed"):
            await self.timer()
        self.assertFalse(self.api.calls)

    async def test_never_uses_an_unknown_or_exhausted_budget_for_writes(self):
        for stats in ({}, {"updated_at": 1, "remaining": 6}):
            self.api.rate_limit_data = stats
            with self.assertRaisesRegex(target.RoomError, "quota"):
                await self.timer()
        self.assertFalse(self.api.calls)
        self.assertEqual(RoomHttpError(429, {"RateLimit": '"perday";r=0;t=301'}).wait, 301)
        self.assertEqual(RoomHttpError(429, {"Retry-After": "1000"}).wait, 1000)
        self.assertEqual(RoomHttpError(429, {}).wait, 86400)

    async def test_no_replay_after_uncertain_delivery(self):
        self.api.drop = True
        with self.assertRaisesRegex(target.RoomError, "uncertain"):
            await self.timer()
        with self.assertRaisesRegex(target.RoomError, "offline"):
            await self.timer()
        self.assertEqual(len(self.api.calls), 1)

    async def test_day_requires_complete_pre_and_post_images(self):
        original = await self.gateway.async_week(51, "Synthetic", self.guard)
        self.assertEqual(original, [[[0, 20]]] * 7)
        day = [[0, 18], [390, 21], [1320, 17]]
        after = await self.gateway.async_day(51, "Synthetic", original, 1, day, self.guard)
        self.assertEqual(after[1], day)
        self.assertEqual(self.api.calls[0][2]["daySchedule"][-1]["end"], "24:00")
        with self.assertRaisesRegex(target.RoomError, "changed"):
            await self.gateway.async_day(51, "Synthetic", original, 2, day, self.guard)
        self.assertEqual(len(self.api.calls), 1)

    async def test_day_lost_reply_is_not_compensated(self):
        original = await self.gateway.async_week(51, "Synthetic", self.guard)
        self.api.drop = True
        with self.assertRaisesRegex(target.RoomError, "uncertain"):
            await self.gateway.async_day(51, "Synthetic", original, 6, [[0, 21]], self.guard)
        self.assertEqual(len(self.api.calls), 1)

    async def test_malformed_inputs_refused(self):
        for day in [[], [[0, 20], [0, 18]], [[15, 20]], [[0, 18.25]], [[0, True]], [[0, 30.5]]]:
            with self.assertRaises(target.RoomError):
                target.day_payload(0, day)
        for key, value in [("start", "00:15"), ("end", "23:59"), ("dayType", "NOT_A_DAY"),
                           ("setting", {"power": "FUTURE"}), ("unmapped", True)]:
            data = week()
            data["schedule"][0][key] = value
            with self.assertRaises(target.RoomError):
                target.parse_week(data, 51, "Synthetic")

    async def test_no_queue_when_busy_or_unloaded(self):
        async with self.gateway._lock:
            with self.assertRaisesRegex(target.RoomError, "busy"):
                await self.timer()
        self.gateway.close()
        with self.assertRaisesRegex(target.RoomError, "offline"):
            await self.timer()
        self.assertFalse(self.api.calls)

    async def test_last_response_can_lower_the_budget_immediately(self):
        await self.gateway.async_rooms(self.guard)
        self.api.rate_limit_data = {"updated_at": 2, "remaining": 5}
        self.assertEqual(self.gateway.remaining, 5)
        with self.assertRaisesRegex(target.RoomError, "quota"):
            await self.timer()
        self.assertFalse(self.api.calls)

    async def test_unrepresentable_observations_cannot_authorise_writes(self):
        for value in (float("nan"), 800, None, False):
            self.api.row.setting.temperature.value = value
            with self.assertRaisesRegex(target.RoomError, "unsupported"):
                await self.timer()
        self.assertFalse(self.api.calls)

    async def test_do_not_change_a_day_under_an_existing_timer(self):
        original = await self.gateway.async_week(51, "Synthetic", self.guard)
        await self.timer()
        with self.assertRaisesRegex(target.RoomError, "hold"):
            await self.gateway.async_day(51, "Synthetic", original, 0, [[0, 18]], self.guard)
        self.assertEqual(len(self.api.calls), 1)

    async def test_projected_next_block_is_mandatory(self):
        self.api.row.next_time_block = SimpleNamespace(
            start=datetime.fromtimestamp(time.time() + 300, tz=timezone.utc).isoformat()
        )
        with self.assertRaisesRegex(target.RoomError, "changed"):
            await self.timer(mode="NEXT_TIME_BLOCK", end=int(time.time()) + 600)
        self.assertFalse(self.api.calls)


class TransportTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.session = Mock()
        self.response = AsyncMock(status=204, headers={})
        self.session.request.return_value = context = AsyncMock()
        context.__aenter__.return_value = self.response
        context.__aexit__.return_value = False
        client = SimpleNamespace(_home_id=42, _headers={}, _access_token=None,
                                 _refresh_auth=AsyncMock(), _ensure_session=lambda: self.session)
        self.api = TadoXApi(client)
        self.guard = Mock()
        self.api.room_check = self.guard

    async def test_synthetic_no_content_and_no_redirects(self):
        await self.api.async_resume_schedule(51)
        self.guard.assert_called_once_with("DELETE", None)
        self.session.request.assert_called_once()
        self.assertIs(self.session.request.call_args.kwargs["allow_redirects"], False)
        self.response.json.assert_not_called()

    async def test_guard_after_auth_failure_never_reaches_transport(self):
        self.guard.side_effect = target.RoomError("changed")
        with self.assertRaisesRegex(target.RoomError, "changed"):
            await self.api.async_set_manual_control(51, 22)
        self.session.request.assert_not_called()

    async def test_404_429_and_redirect_are_never_empty_successes(self):
        for status in (302, 404, 429):
            self.response.status = status
            with self.assertRaises(RoomHttpError) as raised:
                await self.api.async_get_room_schedule(51)
            self.assertEqual(raised.exception.status, status)
        self.assertEqual(self.session.request.call_count, 3)
        self.response.json.assert_not_called()


class StartupTests(unittest.IsolatedAsyncioTestCase):
    """Use the real entry boundary with a synthetic client. No login or polling."""

    def setUp(self):
        from custom_components import tado_hijack as integration
        from custom_components.tado_hijack import const

        self.integration = integration
        self.keys = const
        self.entry = SimpleNamespace(
            domain="tado_hijack", entry_id="test-entry", unique_id="42",
            title="private title", options={"irrelevant": "ignored"},
            data={
                const.CONF_REFRESH_TOKEN: None,
                const.CONF_GENERATION: const.GEN_X,
                const.CONF_HOME_ID: 42,
                const.CONF_ROOM_GATEWAY: True,
            },
        )
        self.entries = [self.entry]
        self.hass = SimpleNamespace(
            config_entries=SimpleNamespace(async_entries=lambda _: self.entries),
            data={}, bus=SimpleNamespace(async_fire=Mock()),
        )
        self.client = SimpleNamespace(_home_id=42, _ensure_session=lambda: None)
        self.login = self.enterContext(
            patch.object(integration, "_async_connect_client", AsyncMock(return_value=self.client))
        )
        self.normal = self.enterContext(patch.object(integration, "TadoDataUpdateCoordinator"))
        self.services = self.enterContext(patch.object(integration, "async_setup_services"))

    async def start(self):
        return await self.integration.async_setup_entry(self.hass, self.entry)

    async def test_no_normal_writers_start_and_unload_invalidates_the_port(self):
        self.assertTrue(await self.start())
        port = self.hass.data[target.PORTS][self.entry.entry_id]
        self.assertTrue(port.available)
        self.assertFalse(port.controls or port.schedules)
        self.assertFalse(hasattr(self.entry, "runtime_data"))
        self.normal.assert_not_called()
        self.services.assert_not_called()
        self.assertTrue(await self.integration.async_unload_entry(self.hass, self.entry))
        self.assertFalse(self.hass.data[target.PORTS])
        self.assertFalse(port.available)
        self.assertEqual(self.hass.bus.async_fire.call_count, 2)
        with self.assertRaisesRegex(target.RoomError, "offline"):
            await port.async_rooms(lambda: True)

    async def test_invalid_home_wrong_type_or_competing_entry_never_authenticates(self):
        original = dict(self.entry.data)
        for key, value in ((self.keys.CONF_HOME_ID, False), (self.keys.CONF_HOME_ID, -1),
                           (self.keys.CONF_ROOM_CONTROLS, 1),
                           (self.keys.CONF_ROOM_SCHEDULES, "true"),
                           (self.keys.CONF_API_PROXY_URL, "invalid")):
            with self.subTest(key=key):
                self.entry.data = {**original, key: value}
                with self.assertRaises(self.integration.ConfigEntryNotReady):
                    await self.start()
        self.entry.data = original
        self.entries.append(SimpleNamespace(entry_id="other"))
        with self.assertRaises(self.integration.ConfigEntryNotReady):
            await self.start()
        self.login.assert_not_awaited()
        self.assertFalse(self.hass.data)

    async def test_concurrent_registration_during_authentication_blocks_publication(self):
        async def change(*_):
            self.entries.append(SimpleNamespace(entry_id="competing"))
            return self.client

        self.login.side_effect = change
        with self.assertRaises(self.integration.ConfigEntryNotReady):
            await self.start()
        self.assertFalse(self.hass.data)
        self.hass.bus.async_fire.assert_not_called()
        self.normal.assert_not_called()

    async def test_changed_permission_after_login_requires_a_fresh_setup(self):
        async def change(*_):
            self.entry.data[self.keys.CONF_ROOM_CONTROLS] = True
            return self.client

        self.login.side_effect = change
        with self.assertRaises(self.integration.ConfigEntryNotReady):
            await self.start()
        self.assertFalse(self.hass.data)
        self.hass.bus.async_fire.assert_not_called()

    async def test_wrong_client_home_is_never_exposed(self):
        self.client._home_id = 43
        with self.assertRaises(self.integration.ConfigEntryNotReady):
            await self.start()
        self.assertFalse(self.hass.data)

    async def test_diagnostics_contain_only_four_flags_even_before_setup(self):
        from custom_components.tado_hijack.diagnostics import async_get_config_entry_diagnostics

        empty = dict(registered=False, available=False, controls=False, schedules=False)
        self.assertEqual(await async_get_config_entry_diagnostics(self.hass, self.entry),
                         {"room_gateway": empty})
        self.entry.data[self.keys.CONF_ROOM_SCHEDULES] = True
        self.assertTrue(await self.start())
        active = dict(registered=True, available=True, controls=False, schedules=True)
        self.assertEqual(await async_get_config_entry_diagnostics(self.hass, self.entry),
                         {"room_gateway": active})
        self.assertTrue(await self.integration.async_unload_entry(self.hass, self.entry))
        self.assertEqual(await async_get_config_entry_diagnostics(self.hass, self.entry),
                         {"room_gateway": empty})


class FirstSetupTests(unittest.IsolatedAsyncioTestCase):
    async def test_x_default_is_a_direct_read_only_entry(self):
        from custom_components.tado_hijack import const as k
        from custom_components.tado_hijack.config_flow import TadoHijackConfigFlow

        flow = TadoHijackConfigFlow()
        flow._generation = k.GEN_X
        flow._chosen_home = (42, "Demo")
        flow.refresh_token = "test-only"
        with (
            patch.object(flow, "_async_current_entries", return_value=[]),
            patch.object(flow, "async_show_form", side_effect=lambda **kw: kw),
            patch.object(flow, "async_set_unique_id", new_callable=AsyncMock),
            patch.object(flow, "_abort_if_unique_id_configured"),
            patch.object(flow, "async_create_entry", side_effect=lambda **kw: kw),
        ):
            form = await flow.async_step_hardware()
            defaults = form["data_schema"]({})
            self.assertIs(defaults[k.CONF_ROOM_GATEWAY], True)
            result = await flow.async_step_hardware(defaults)
        entry = result["data"]
        self.assertEqual(entry[k.CONF_HOME_ID], 42)
        self.assertIs(entry[k.CONF_ROOM_GATEWAY], True)
        for key in (k.CONF_ROOM_CONTROLS, k.CONF_ROOM_SCHEDULES, k.CONF_RECOVERY_CLOUD_REPLAY,
                    k.CONF_AUTOMATIC_HEATING_RECOVERY, k.CONF_LINK_LOCAL_DEVICES):
            self.assertIs(entry[key], False)

    async def test_rotation_keeps_permissions_and_other_fields(self):
        from custom_components.tado_hijack import const
        from custom_components.tado_hijack.helpers.auth_manager import persist_refresh_token

        hass = Mock()
        data = {const.CONF_ROOM_GATEWAY: True, const.CONF_ROOM_CONTROLS: False,
                const.CONF_REFRESH_TOKEN: "synthetic-old"}
        entry = SimpleNamespace(data=data)
        persist_refresh_token(hass, entry, "synthetic-new")
        hass.config_entries.async_update_entry.assert_called_once_with(
            entry, data={**data, const.CONF_REFRESH_TOKEN: "synthetic-new"}
        )

    async def test_auth_log_redaction(self):
        from custom_components.tado_hijack.helpers.logging_utils import redact

        for value in ("?user_code=SYNTHETIC", "Bearer SYNTHETIC", "refresh_token=SYNTHETIC"):
            self.assertNotIn("SYNTHETIC", redact(value))

    async def test_token_refresh_refuses_redirects(self):
        from custom_components.tado_hijack.helpers.tado_request_handler import TadoRequestHandler
        from tadoasync import TadoConnectionError
        from unittest.mock import MagicMock

        client = MagicMock(_refresh_token="synthetic", _token_expiry=0, _request_timeout=5)
        session = client._ensure_session.return_value
        session.post.return_value.__aenter__.return_value = SimpleNamespace(status=307)
        with self.assertRaises(TadoConnectionError):
            await TadoRequestHandler().refresh_auth(client)
        self.assertIs(session.post.call_args.kwargs["allow_redirects"], False)

    async def test_complete_read_only_setup_with_synthetic_http(self):
        import json
        from unittest.mock import MagicMock

        from custom_components import tado_hijack as integration
        from custom_components.tado_hijack import const as k
        from custom_components.tado_hijack.lib import patches

        entry = SimpleNamespace(
            domain="tado_hijack", entry_id="test", unique_id="42", title="Example",
            options={}, data={
                k.CONF_REFRESH_TOKEN: "synthetic-old", k.CONF_GENERATION: k.GEN_X,
                k.CONF_HOME_ID: 42, k.CONF_ROOM_GATEWAY: True,
            },
        )
        hass = MagicMock()
        hass.data = {}
        hass.config_entries.async_entries.return_value = [entry]
        hass.config_entries.async_update_entry.side_effect = (
            lambda item, data: setattr(item, "data", data)
        )
        session = MagicMock(closed=False)
        session.closed = False
        events = []

        def response(value):
            context = MagicMock()
            context.__aenter__.return_value = SimpleNamespace(
                status=200, headers={}, json=AsyncMock(return_value=value),
                text=AsyncMock(return_value=json.dumps(value)),
            )
            return context

        def post(url, **kw):
            self.assertEqual(str(url), "https://login.tado.com/oauth2/token")
            self.assertIs(kw["allow_redirects"], False)
            self.assertEqual(kw["data"]["grant_type"], "refresh_token")
            events.append("login")
            return response({
                "refresh_token": "synthetic-new", "access_token": "test-only",
                "expires_in": 600,
            })

        def request(method, url, **kw):
            self.assertEqual(method, "GET")
            self.assertIs(kw["allow_redirects"], False)
            self.assertEqual(entry.data[k.CONF_REFRESH_TOKEN], "synthetic-new")
            if str(url) == "https://my.tado.com/api/v2/me":
                events.append("account")
                return response({
                    "name": "Test", "email": "test@example.invalid", "id": "test",
                    "username": "demo", "locale": "de",
                    "homes": [{"id": 40, "name": "Other"}, {"id": 42, "name": "Selected"}],
                })
            if str(url) == "https://hops.tado.com/homes/42/rooms":
                events.append("rooms")
                return response([{
                    "id": 51, "name": "Synthetic", "connection": {"state": "CONNECTED"},
                    "setting": {"type": "HEATING", "power": "ON", "temperature": {"value": 20}},
                }])
            self.assertEqual(str(url), "https://hops.tado.com/homes/42/rooms/51/schedule")
            events.append("week")
            return response(week())

        session.post.side_effect = post
        session.request.side_effect = request
        prior = patches._PATCHES_APPLIED
        with (
            patch.object(integration, "async_get_clientsession", return_value=session),
            patch.object(integration, "TadoDataUpdateCoordinator") as normal,
            patch.object(integration, "async_setup_services") as services,
        ):
            self.assertTrue(await integration.async_setup_entry(hass, entry))
            self.assertEqual(events, ["login", "account"])
            self.assertEqual(prior, patches._PATCHES_APPLIED)
            port = hass.data[target.PORTS][entry.entry_id]
            self.assertFalse(port.controls or port.schedules)
            rows = await port.async_rooms(lambda: True)
            self.assertEqual(rows[51]["target"], 20)
            self.assertEqual(len(await port.async_week(51, "Synthetic", lambda: True)), 7)
            self.assertTrue(await integration.async_unload_entry(hass, entry))
            self.assertFalse(port.available)
            normal.assert_not_called()
            services.assert_not_called()
        self.assertEqual(events, ["login", "account", "rooms", "week"])
