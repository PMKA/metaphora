"""When scheduled syncs run.

The schedule is set in the UI and kept in the database. The environment only
supplies the starting value. Three modes:

- ``off``: only manual syncs.
- ``interval``: every N minutes, counted from the start of the last sync, so a
  restart doesn't push the next run back.
- ``daily``: at fixed times of day, in the configured time zone.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import re
from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime, time, timedelta
from typing import Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from metaphora.core.plugins import KeyValueStore

log = logging.getLogger(__name__)

Mode = Literal["off", "interval", "daily"]
KEY = "schedule"
MIN_INTERVAL = 5
_HHMM = re.compile(r"^([01]?\d|2[0-3]):([0-5]\d)$")


class ScheduleError(ValueError):
    pass


@dataclass(frozen=True, slots=True)
class Schedule:
    mode: Mode = "interval"
    interval_minutes: int = 360
    times: tuple[str, ...] = field(default_factory=tuple)
    timezone: str = "UTC"

    def validated(self) -> Schedule:
        if self.mode not in ("off", "interval", "daily"):
            raise ScheduleError(f"Unknown schedule mode {self.mode!r}.")
        try:
            ZoneInfo(self.timezone)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ScheduleError(f"Unknown time zone {self.timezone!r}.") from exc
        times = tuple(sorted({_normal(t) for t in self.times}))
        if self.mode == "interval" and self.interval_minutes < MIN_INTERVAL:
            raise ScheduleError(f"The interval must be at least {MIN_INTERVAL} minutes.")
        if self.mode == "daily" and not times:
            raise ScheduleError("Add at least one time of day.")
        return Schedule(self.mode, int(self.interval_minutes), times, self.timezone)

    def next_run(self, now: datetime, last_started: datetime | None) -> datetime | None:
        if self.mode == "off":
            return None
        if self.mode == "interval":
            step = timedelta(minutes=self.interval_minutes)
            if last_started is None:
                return now + step
            return max(now, last_started + step)
        tz = ZoneInfo(self.timezone)
        local = now.astimezone(tz)
        for day in range(0, 3):
            date = (local + timedelta(days=day)).date()
            for t in self.times:
                hh, mm = map(int, t.split(":"))
                at = datetime.combine(date, time(hh, mm), tz)
                if at > local:
                    return at.astimezone(UTC)
        return None

    def to_json(self) -> str:
        return json.dumps(asdict(self))

    @classmethod
    def from_json(cls, raw: str) -> Schedule:
        data = json.loads(raw)
        data["times"] = tuple(data.get("times") or ())
        return cls(**data)


def _normal(value: str) -> str:
    m = _HHMM.match(value.strip())
    if not m:
        raise ScheduleError(f"{value!r} isn't a time like 03:00 or 18:30.")
    return f"{int(m.group(1)):02d}:{m.group(2)}"


class Scheduler:
    """Sleeps until the next run, and wakes early whenever the schedule changes."""

    def __init__(
        self,
        kv: KeyValueStore,
        default: Schedule,
        run: Callable[[], Awaitable[object]],
        last_started: Callable[[], Awaitable[datetime | None]],
    ) -> None:
        self._kv = kv
        self._default = default
        self._run = run
        self._last_started = last_started
        self._changed = asyncio.Event()
        self.schedule = default
        self.next_run_at: datetime | None = None
        self._last_attempt: datetime | None = None

    async def load(self) -> Schedule:
        raw = await self._kv.get(KEY)
        if raw:
            try:
                self.schedule = Schedule.from_json(raw).validated()
            except (ScheduleError, TypeError, ValueError) as exc:
                log.warning("Ignoring the stored schedule (%s); using the default.", exc)
                self.schedule = self._default
        return self.schedule

    async def update(self, schedule: Schedule) -> Schedule:
        schedule = schedule.validated()
        await self._kv.set(KEY, schedule.to_json())
        self.schedule = schedule
        self._changed.set()
        return schedule

    async def reset(self) -> Schedule:
        await self._kv.set(KEY, None)
        self.schedule = self._default
        self._changed.set()
        return self.schedule

    async def compute_next(self) -> datetime | None:
        last = await self._last_started()
        if self._last_attempt and (last is None or self._last_attempt > last):
            last = self._last_attempt
        self.next_run_at = self.schedule.next_run(datetime.now(UTC), last)
        return self.next_run_at

    async def run_forever(self) -> None:
        await self.load()
        while True:
            self._changed.clear()
            nxt = await self.compute_next()
            wait = None if nxt is None else max(0.0, (nxt - datetime.now(UTC)).total_seconds())
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._changed.wait(), timeout=wait)
                continue  # schedule changed; work out the next run again
            self._last_attempt = datetime.now(UTC)
            try:
                await self._run()
            except Exception:
                log.exception("Scheduled sync failed")
            # Guard against a clock or schedule that would fire again at once.
            await asyncio.sleep(1)
