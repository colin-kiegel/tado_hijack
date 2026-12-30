"""Cancel an older pending resume when the window opens again."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

import custom_components.tado_hijack.helpers.linked_resume as lr
from custom_components.tado_hijack.const import DEFAULT_LINKED_RESUME_DELAY_S
from custom_components.tado_hijack.helpers.window_controller import WindowController


def _coord(zone_id: int = 1, delay_s: int = 120) -> MagicMock:
    coord = MagicMock()
    coord.config_entry.data = {"linked_resume_delay_s": delay_s}
    coord.full_cloud_mode = False
    zone = SimpleNamespace(type="HEATING", devices=[])
    coord.zones_meta.get.return_value = zone
    coord.optimistic.get_zone_overlay.return_value = None
    coord.data.zone_states.get.return_value = None
    coord.api_manager.pending_keys = set()
    return coord


def _linked_coord(monkeypatch: pytest.MonkeyPatch) -> MagicMock:
    """Coordinator whose zone looks linked and has a schedule block."""
    coord = _coord()

    monkeypatch.setattr(lr, "local_heating_zone", lambda c, z: True)
    monkeypatch.setattr(lr, "linked_climate_ids", lambda c, z: ["climate.kitchen"])
    monkeypatch.setattr(
        lr,
        "cached_current_span",
        lambda cache, z, now: SimpleNamespace(power="ON", temperature=20.0),
    )
    monkeypatch.setattr(lr, "known_zone_power_temp", lambda c, z: None)
    monkeypatch.setattr(lr, "climate_power_temp", lambda state: None)
    coord.hass.states = {}

    sent: list[int] = []

    def _fake_execute(
        zone_id: int, operation_mode: Any = None, grace_period: Any = None
    ) -> None:
        sent.append(zone_id)

    coord._execute_resume_command = _fake_execute
    object.__setattr__(coord, "_test_sent", sent)
    return coord


def _with_timer(coord: MagicMock, monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """Capture async_call_later delays; return the stored fire callbacks."""
    armed: list[float] = []

    def _fake_call_later(hass: Any, delay: float, action: Any) -> Any:
        armed.append(delay)

        async def _fire(_now: object) -> None:
            await action(1)

        return lambda: None

    monkeypatch.setattr(lr, "async_call_later", _fake_call_later)
    object.__setattr__(coord, "_test_armed", armed)
    return armed


def test_window_off_cancels_only_its_own_linked_resume(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A previous close handed its resume to LinkedResume before the re-open."""
    coord = _linked_coord(monkeypatch)
    _with_timer(coord, monkeypatch)
    tracker = lr.LinkedResume(coord)
    coord.linked_resume = tracker
    windows = WindowController(coord)
    monkeypatch.setattr(windows, "_local_entity_ids", lambda z: ["climate.kitchen"])
    monkeypatch.setattr(windows, "_schedule_persist", lambda: None)

    # The old timer can come due while the local off is in progress.
    off = AsyncMock(side_effect=tracker._on_due)
    monkeypatch.setattr(windows, "_async_local_off", off)

    async def _run() -> None:
        assert tracker.hold(1)
        assert tracker.hold(2)
        await windows._async_handle_open(1, startup=False)
        await tracker._on_due(2)

    asyncio.run(_run())
    off.assert_awaited_once_with(1)
    assert object.__getattribute__(coord, "_test_sent") == [2]


def test_cancelled_callback_never_finishes_a_new_hold(monkeypatch: pytest.MonkeyPatch) -> None:
    coord = _linked_coord(monkeypatch)
    pending = []

    def arm(hass, delay, action):
        pending.append(action)
        return lambda: None

    monkeypatch.setattr(lr, "async_call_later", arm)
    tracker = lr.LinkedResume(coord)

    async def run():
        assert tracker.hold(1)
        assert tracker.hold(1)
        await pending[0](None)
        assert object.__getattribute__(coord, "_test_sent") == []
        await pending[1](None)

    asyncio.run(run())
    assert object.__getattribute__(coord, "_test_sent") == [1]


def test_a_closed_contact_cannot_speak_for_an_unavailable_one(monkeypatch):
    coord = _linked_coord(monkeypatch)
    windows = WindowController(coord)
    monkeypatch.setattr(windows, "zone_window_contacts", lambda z: ["a", "b"])
    coord.hass.states = {"a": SimpleNamespace(state="unavailable"), "b": SimpleNamespace(state="off")}
    windows._async_commit_open = AsyncMock()
    asyncio.run(windows._make_delay_action(1, opened=True)())
    windows._async_commit_open.assert_awaited_once_with(1)
    coord.hass.states["a"].state = "off"
    asyncio.run(windows._make_delay_action(1, opened=True)())
    windows._async_commit_open.assert_awaited_once_with(1)
