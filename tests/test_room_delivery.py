"""Synthetic Tado X delivery through the queue, merger, executor and HTTP client."""

import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock, patch

import pytest

from custom_components.tado_hijack.const import GEN_X
from custom_components.tado_hijack.coordinator import TadoDataUpdateCoordinator
from custom_components.tado_hijack.exceptions import TadoBridgeError, TadoOfflineError
from custom_components.tado_hijack.helpers.api_manager import TadoApiManager
from custom_components.tado_hijack.helpers.overlay_builder import build_overlay_data
from custom_components.tado_hijack.lib.tadox_api import TadoXApi
from custom_components.tado_hijack.models import CommandType, TadoCommand


class Trial:
    def __init__(self, *rooms):
        self.now = 1800000000
        self.auth_delay = 0
        self.sent = []
        self.coord = c = MagicMock()
        c.config_entry.data = {"jitter_percent": 0}
        c.generation = GEN_X
        c.zones_meta = {r: SimpleNamespace(type="HEATING", room_id=r) for r in rooms}
        c.get_active_zones.return_value = list(rooms)
        c.window_controller.zone_window_guards_writes.return_value = False
        c.window_controller.zone_window_contacts.return_value = []
        c.storage = c.dummy_handler = None
        c._suppress_redundant_calls = c._suppress_redundant_buttons = False
        c.offline_fallback.active = False
        c.rate_limit.is_throttled = False
        client = c.client
        client._home_id = 101
        client._headers = {}
        client._access_token = "test-only"
        client._refresh_auth = AsyncMock(side_effect=self.refresh)
        client._ensure_session.return_value.request.side_effect = self.request
        c._execute_zone_plan_refreshes = TadoDataUpdateCoordinator._execute_zone_plan_refreshes.__get__(c)
        c.tadox_bridge = TadoXApi(client)
        self.manager = c.api_manager = TadoApiManager(c.hass, c, 2)
        self.manager._maybe_apply_call_jitter = AsyncMock()
        self.manager._arm_key_timer = Mock()

    def refresh(self):
        self.now += self.auth_delay

    def request(self, method, url, **kw):
        assert url.startswith("https://hops.tado.com/homes/101/")
        self.sent.append((method, url.split("/101/")[1], kw["json"]))
        response = MagicMock()
        response.__aenter__.return_value = SimpleNamespace(status=204, headers={})
        return response

    def enqueue(self, room, minutes, target):
        data = build_overlay_data(
            zone_id=room, zones_meta=self.coord.zones_meta, temperature=target,
            power="OFF" if target is None else "ON", duration=minutes,
            overlay_mode="timer" if minutes else "manual",
        )
        self.manager.queue_command(
            f"zone_{room}", TadoCommand(CommandType.SET_OVERLAY, zone_id=room, data=data)
        )

    def flush(self):
        batch = list(self.manager._action_queue.items())
        self.manager._action_queue.clear()
        asyncio.run(self.manager._process_batch(batch))


@pytest.fixture
def trial():
    active = None

    def create(*rooms):
        nonlocal active
        active = Trial(*rooms)
        return active

    with (
        patch("homeassistant.util.dt.utcnow",
              side_effect=lambda: datetime.fromtimestamp(active.now, timezone.utc)),
        patch("custom_components.tado_hijack.lib.tadox_api.time", autospec=True) as clock,
    ):
        clock.time.side_effect = lambda: active.now
        yield create


def payload(target, seconds):
    setting = {"power": "OFF" if target is None else "ON", "isBoost": False}
    if target is not None:
        setting["temperature"] = {"value": target}
    return {"setting": setting, "termination": {"type": "TIMER", "durationInSeconds": seconds}}


@pytest.mark.parametrize("target", [None, 25.0, 30.0])
def test_one_room_timer(trial, target):
    lab = trial(3)
    lab.enqueue(3, 20, target)
    lab.flush()
    assert lab.sent == [("POST", "rooms/3/manualControl", payload(target, 1200))]


@pytest.mark.parametrize("target", [None, 25.0])
def test_two_rooms_different_deadlines(trial, target):
    lab = trial(3, 4)
    lab.enqueue(3, 10, target)
    lab.enqueue(4, 30, target)
    lab.now += 30
    lab.flush()
    assert lab.sent == [
        ("POST", "rooms/3/manualControl", payload(target, 570)),
        ("POST", "rooms/4/manualControl", payload(target, 1770)),
    ]


def test_last_timer_wins(trial):
    lab = trial(3)
    lab.enqueue(3, 10, 25)
    lab.enqueue(3, 45, None)
    lab.flush()
    assert lab.sent == [("POST", "rooms/3/manualControl", payload(None, 2700))]


@pytest.mark.parametrize("delay", [9, 60, 65])
def test_authentication_counts_towards_deadline(trial, delay):
    lab = trial(3)
    lab.enqueue(3, 1, None)
    lab.auth_delay = delay
    lab.flush()
    if delay < 60:
        assert lab.sent == [("POST", "rooms/3/manualControl", payload(None, 60 - delay))]
    else:
        assert lab.sent == []


@pytest.mark.parametrize("remaining", [None, -30, 0, 1, 309, 601])
def test_restart_never_restarts_a_full_timer(trial, remaining):
    lab = trial(3)
    lab.enqueue(3, 10, 25.0)
    cmd = lab.manager._action_queue["zone_3"]
    fresh = trial(3)
    fresh.manager.restore_held([{
        "cmd_type": cmd.cmd_type.value, "key": "zone_3",
        "zone_id": 3, "data": cmd.data,
        "expires_utc": None if remaining is None else fresh.now + remaining,
    }])
    fresh.manager.release_held()
    fresh.flush()
    if remaining is not None and 1 <= remaining <= 600:
        assert fresh.sent == [("POST", "rooms/3/manualControl", payload(25.0, remaining))]
    else:
        assert fresh.sent == []


@pytest.mark.parametrize("reason", ["disabled", "window", "unknown", "changed"])
def test_no_automatic_delivery_while_protected(trial, reason):
    lab = trial(3)
    lab.coord.offline_fallback.active = True
    with pytest.raises(TadoOfflineError):
        lab.enqueue(3, 10, 25.0)
    lab.coord.offline_fallback.active = False
    if reason == "disabled":
        lab.coord.config_entry.data["automatic_heating_recovery"] = False
    elif reason == "unknown":
        lab.coord.window_controller.zone_window_contacts.return_value = ["binary_sensor.example"]
        lab.coord.hass.states.get.return_value = None
    elif reason == "window":
        lab.coord.window_controller.zone_window_guards_writes.return_value = True
    lab.manager.release_held()
    if reason == "changed":
        lab.coord.config_entry.data["automatic_heating_recovery"] = False
    lab.flush()
    assert lab.sent == []


def test_reopen_drops_only_the_old_resume(trial):
    lab = trial(3, 4)
    lab.manager.queue_command("zone_3", TadoCommand(CommandType.RESUME_SCHEDULE, zone_id=3))
    lab.enqueue(4, 20, 25)
    lab.manager.cancel_window_resume(3)
    lab.manager.cancel_window_resume(4)
    lab.flush()
    assert lab.sent == [("POST", "rooms/4/manualControl", payload(25, 1200))]


def test_room_and_house_conflict_stops_before_writing(trial):
    lab = trial(3)
    lab.enqueue(3, 20, 25)
    lab.manager.queue_command("x_quick_action", TadoCommand(
        CommandType.QUICK_ACTION, data={"action": "all_off"}))
    with pytest.raises(TadoBridgeError):
        lab.flush()
    assert lab.sent == []


def test_no_offline_house_boost(trial):
    lab = trial(3)
    lab.coord.offline_fallback.active = True
    with pytest.raises(TadoBridgeError):
        asyncio.run(TadoDataUpdateCoordinator.async_boost_all_zones(lab.coord))
    lab.coord.offline_fallback.async_take_manual.assert_not_called()
    assert lab.sent == []


def test_thirty_minute_room_boost_and_classic_limit(trial):
    lab = trial(3)
    lab.enqueue(3, 30, 30)
    lab.flush()
    assert lab.sent == [("POST", "rooms/3/manualControl", payload(30, 1800))]
    classic = build_overlay_data(
        zone_id=3, zones_meta={3: SimpleNamespace(type="HEATING")}, temperature=30
    )
    assert classic["setting"]["temperature"]["celsius"] == 25


@pytest.mark.parametrize("target", [None, 30])
def test_bounded_control_is_never_an_unbounded_local_write(trial, target):
    lab = trial(3)
    c = lab.coord
    c.offline_fallback.active = True
    c.offline_fallback.async_take_manual = AsyncMock()
    c._resolve_zone_temperature.return_value = target
    c._async_room_overlay = AsyncMock(return_value=("timer", 30, None))
    c.data.zone_states = {}
    power = "OFF" if target is None else "ON"
    with pytest.raises(TadoOfflineError):
        asyncio.run(TadoDataUpdateCoordinator.async_set_zone_overlay(
            c, 3, power=power, temperature=target, duration=30, overlay_mode="timer"
        ))
    c.offline_fallback.async_take_manual.assert_not_awaited()
    assert lab.sent == []


def test_reopen_while_resume_is_waiting_in_worker(trial):
    lab = trial(3)
    lab.manager.queue_command("zone_3", TadoCommand(CommandType.RESUME_SCHEDULE, zone_id=3))
    lab.manager._maybe_apply_call_jitter.side_effect = (
        lambda **kw: lab.manager.cancel_window_resume(3)
    )
    lab.flush()
    assert lab.sent == []


def test_unconfirmed_write_is_not_replayed(trial):
    lab = trial(3)
    lab.enqueue(3, 20, None)

    def offline(*args):
        lab.coord.offline_fallback.active = True
        raise TimeoutError

    lab.coord.client._ensure_session.return_value.request.side_effect = offline
    lab.flush()
    assert not lab.manager.pending_keys
    assert not lab.manager._action_queue
    assert lab.coord.client._ensure_session.return_value.request.call_count == 1
