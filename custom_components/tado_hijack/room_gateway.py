"""Opt-in X room interface for an external controller. No services or background writes."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from contextlib import asynccontextmanager
from datetime import datetime
import math
import time
from typing import Any

from .helpers.schedule import build_x_payload
from .lib.tadox_api import TadoXApi

PROTOCOL = "tado-x-room/1"
PORTS = "tado_hijack.room_ports"
CHANGED = "tado_hijack_room_ports_changed"
DAYS = ("MONDAY", "TUESDAY", "WEDNESDAY", "THURSDAY", "FRIDAY", "SATURDAY", "SUNDAY")
GUARD = Callable[[], bool]
RESERVE = 5


class RoomError(Exception):
    """Fixed codes only. No raw diagnostics, tokens, IDs or payloads."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def check(ok: Any, reason: str = "unsupported") -> None:
    if not ok:
        raise RoomError(reason)


def temperature(value: Any) -> bool:
    return type(value) in (float, int) and 16 <= value <= 30 and value * 2 % 1 == 0


def minute(value: str) -> int:
    check(isinstance(value, str) and len(value) == 5 and value[2] == ":")
    check(value.isascii() and value[:2].isdigit() and value[3:].isdigit())
    hour, mins = int(value[:2]), int(value[3:])
    check(hour <= 24 and mins in (0, 15, 30, 45) and (hour < 24 or mins == 0))
    return hour * 60 + mins


def parse_week(raw: Any, room: int, name: str) -> list:
    """Strictly project an editable subset. Never repair malformed input."""
    check(isinstance(raw, dict) and isinstance(raw.get("room"), dict))
    ref = raw["room"]
    check(type(ref.get("id")) is int and ref["id"] == room and ref.get("name") == name, "mapping")
    rows = raw.get("schedule")
    check(isinstance(rows, list) and 7 <= len(rows) <= 7 * 96)
    week: list[list] = [[] for _ in DAYS]
    for row in rows:
        check(isinstance(row, dict) and set(row) == {"dayType", "start", "end", "setting"})
        check(row["dayType"] in DAYS)
        setting = row["setting"]
        check(isinstance(setting, dict))
        if setting.get("power") == "OFF":
            check(set(setting) == {"power"})
            value = 0
        else:
            check(setting.get("power") == "ON" and set(setting) == {"power", "temperature"})
            target = setting["temperature"]
            check(isinstance(target, dict) and set(target) <= {"value", "unit"})
            check(target.get("unit") in (None, "CELSIUS", "°C", "C") and temperature(target.get("value")))
            value = target["value"]
        week[DAYS.index(row["dayType"])].append([minute(row["start"]), value, minute(row["end"])])
    for day in week:
        day.sort(key=lambda block: block[0])
        last = 0
        for row in day:
            end = row.pop()
            check(row[0] == last and 15 <= end - last)
            last = end
        check(last == 1440)
    return week


def day_payload(index: int, day: list) -> dict:
    check(type(index) is int and 0 <= index < 7 and isinstance(day, list) and 1 <= len(day) <= 96)
    out = []
    end = 1440
    for row in reversed(day):
        check(isinstance(row, list) and len(row) == 2)
        start, target = row
        check(type(start) is int and 0 <= start < end and start % 15 == 0)
        check(temperature(target) or type(target) is int and target == 0)
        out.append({"start_min": start, "end_min": end, "power": "ON" if target else "OFF",
                    "temperature": target or None})
        end = start
    check(end == 0)
    return build_x_payload(DAYS[index], out[::-1])


def instant(iso: Any) -> int | None:
    if not isinstance(iso, str):
        return None
    try:
        date = datetime.fromisoformat(iso)
        return int(date.timestamp()) if date.tzinfo is not None else None
    except (ValueError, OverflowError, OSError):
        return None


def project(row: Any) -> dict:
    """Expose the heating subset. Reject an unknown overlay instead of overwriting it."""
    check(type(row.room_id) is int and row.room_id > 0 and isinstance(row.name, str)
          and 0 < len(row.name) <= 128, "mapping")
    setting = row.setting
    check(setting.type in (None, "HEATING") and setting.power in ("ON", "OFF"))
    check(getattr(setting, "mode", None) in (None, "HEAT"))
    target = setting.temperature.value if setting.temperature and setting.power == "ON" else None
    if setting.power == "ON":
        check(type(target) in (float, int) and 0 < target <= 30)
    term = row.manual_control_termination
    mode = term.type if term else "plan"
    end = instant(term.projected_expiry) if term else None
    if term and mode == "TIMER" and end is None:
        seconds = term.remaining_time_in_seconds
        end = int(time.time()) + seconds if type(seconds) is int and seconds > 0 else None
    following = instant(row.next_time_block.start) if row.next_time_block else None
    if mode == "NEXT_TIME_BLOCK" and end is None:
        end = following
    check(mode in ("MANUAL", "TIMER", "NEXT_TIME_BLOCK", "plan"))
    check(mode in ("MANUAL", "plan") or end is not None)
    return {"name": row.name, "target": target, "mode": mode, "end": end, "next": following,
            "connected": row.connection_state == "CONNECTED",
            "protected": row.open_window is not None or row.boost_mode is not None}


def unchanged(row: dict, expected: dict) -> bool:
    if any(row[key] != expected.get(key) for key in ("name", "target", "mode", "protected", "connected")):
        return False
    return row["end"] == expected.get("end") or (
        type(row["end"]) is int and type(expected.get("end")) is int
        and abs(row["end"] - expected["end"]) <= 3
    )


class RoomGateway:
    """Single-home single-flight interface. All calls are explicit, bounded and cancellable."""

    protocol = PROTOCOL

    def __init__(self, client: Any, *, controls: bool = False, schedules: bool = False) -> None:
        self._api = TadoXApi(client)
        self._api.room_check = self._before_transport
        self.controls = controls is True
        self.schedules = schedules is True
        self._lock = asyncio.Lock()
        self._alive = True
        self._guard: GUARD | None = None
        self._deadline: int | None = None
        self._maximum: float | None = None
        self._attempted = False
        self._cooldown = 0.0
        self._budget: int | None = None
        self._seen_at = None

    @property
    def available(self) -> bool:
        return self._alive and time.monotonic() >= self._cooldown

    @property
    def remaining(self) -> int | None:
        self._ingest_budget()
        return self._budget

    def close(self) -> None:
        self._alive = False

    def _ingest_budget(self) -> None:
        stats = self._api.rate_limit_data
        if stats.get("updated_at") is not None and stats["updated_at"] != self._seen_at:
            self._seen_at = stats["updated_at"]
            value = stats.get("remaining")
            self._budget = value if type(value) is int and value >= 0 else None

    def _budget_check(self, minimum: int, *, known: bool = False) -> None:
        check(self.available, "offline")
        self._ingest_budget()
        if self._budget is None:
            check(not known, "quota")
        else:
            check(type(self._budget) is int and self._budget >= RESERVE + minimum, "quota")

    def _before_transport(self, method: str, data: dict | None) -> None:
        """Run after token refresh and immediately before each HTTP attempt."""
        write = method != "GET"
        self._budget_check(2 if write else 1, known=write)
        check(self._guard is not None and self._guard() is True, "changed")
        if write:
            check(not self._attempted, "uncertain")
            if self._deadline is not None:
                seconds = math.floor(min(self._deadline - time.time(), self._maximum - time.monotonic()))
                check(seconds > 0, "expired")
                if data and data.get("termination", {}).get("type") == "TIMER":
                    data["termination"]["durationInSeconds"] = seconds
            self._attempted = True
        if self._budget is not None:
            self._budget -= 1

    @asynccontextmanager
    async def _session(self, guard: GUARD):
        check(not self._lock.locked(), "busy")
        async with self._lock:
            self._guard, self._attempted = guard, False
            try:
                self._budget_check(1)
                check(guard() is True, "changed")
                async with asyncio.timeout(30):
                    yield
            except RoomError:
                if self._attempted:
                    raise RoomError("uncertain") from None
                raise
            except Exception as exc:
                if getattr(exc, "status", None) == 429:
                    self._cooldown = time.monotonic() + max(60, getattr(exc, "wait", 0))
                    self._budget = None
                else:
                    self._cooldown = time.monotonic() + 30
                raise RoomError("uncertain" if self._attempted else "offline") from None
            finally:
                self._guard = self._deadline = self._maximum = None

    async def _rooms(self) -> dict[int, dict]:
        rows = await self._api.async_get_room_states()
        result = {row.room_id: project(row) for row in rows}
        check(result and len(result) == len(rows), "mapping")
        return result

    async def _room(self, room: int, name: str) -> dict:
        check(type(room) is int and room > 0, "mapping")
        row = (await self._rooms()).get(room)
        check(row and row["name"] == name, "mapping")
        check(row["connected"] and not row["protected"], "window")
        return row

    async def async_rooms(self, guard: GUARD) -> dict[int, dict]:
        async with self._session(guard):
            return await self._rooms()

    async def async_week(self, room: int, name: str, guard: GUARD) -> list:
        check(type(room) is int and room > 0, "mapping")
        async with self._session(guard):
            return parse_week(await self._api.async_get_room_schedule(room), room, name)

    async def async_control(
        self, room: int, expected: dict, target: float | None, mode: str, end: int | None, guard: GUARD
    ) -> dict:
        check(self.controls, "disabled")
        check(mode in ("plan", "TIMER", "NEXT_TIME_BLOCK", "MANUAL"))
        check((target is None) if mode == "plan" else temperature(target))
        async with self._session(guard):
            if mode in ("TIMER", "NEXT_TIME_BLOCK"):
                check(type(end) is int and 0 < end - time.time() <= 86400, "expired")
                self._deadline = end
                self._maximum = time.monotonic() + (end - time.time())
            else:
                check(end is None)
            row = await self._room(room, expected["name"])
            check(unchanged(row, expected), "changed")
            self._budget_check(2, known=True)
            if mode == "plan":
                if row["mode"] == "plan":
                    return row
                await self._api.async_resume_schedule(room)
            else:
                if mode == "NEXT_TIME_BLOCK":
                    check(row["next"] == end, "changed")
                await self._api.async_set_manual_control(
                    room, target, termination_type=mode,
                    duration_seconds=1 if mode == "TIMER" else None,
                )
            after = await self._room(room, expected["name"])
            check(after["mode"] == mode and (mode == "plan" or after["target"] == target), "uncertain")
            if end is not None:
                check(after["end"] is not None and abs(after["end"] - end) <= 3, "uncertain")
            return after

    async def async_day(
        self, room: int, name: str, expected: list, day: int, values: list, guard: GUARD
    ) -> list:
        check(self.schedules, "disabled")
        check(type(room) is int and room > 0 and isinstance(name, str) and name, "mapping")
        payload = day_payload(day, values)
        async with self._session(guard):
            current = parse_week(await self._api.async_get_room_schedule(room), room, name)
            check(current == expected, "changed")
            if current[day] == values:
                return current
            self._budget_check(3, known=True)
            row = await self._room(room, name)
            check(row["mode"] == "plan", "hold")
            current[day] = [row[:] for row in values]
            await self._api.async_set_room_schedule(room, payload)
            after = parse_week(await self._api.async_get_room_schedule(room), room, name)
            check(after == current, "uncertain")
            return after
