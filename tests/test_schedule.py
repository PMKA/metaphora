from datetime import UTC, datetime, timedelta

import pytest

from metaphora.core.schedule import Schedule, ScheduleError, Scheduler


def test_interval_counts_from_last_start() -> None:
    now = datetime(2026, 12, 21, 12, 0, tzinfo=UTC)
    s = Schedule("interval", 60)
    assert s.next_run(now, None) == now + timedelta(minutes=60)
    assert s.next_run(now, now - timedelta(minutes=20)) == now + timedelta(minutes=40)
    assert s.next_run(now, now - timedelta(hours=5)) == now  # overdue runs now


def test_daily_uses_time_zone_and_rolls_over() -> None:
    s = Schedule("daily", times=("03:00", "15:30"), timezone="Pacific/Auckland").validated()
    # 12:00 UTC on 21 Dec is 01:00 on 22 Dec in Auckland (NZDT, +13)
    now = datetime(2026, 12, 21, 12, 0, tzinfo=UTC)
    assert s.next_run(now, None) == datetime(2026, 12, 21, 14, 0, tzinfo=UTC)
    # after 15:30 local the next run is 03:00 the following day
    late = datetime(2026, 12, 22, 3, 0, tzinfo=UTC)  # 16:00 local
    assert s.next_run(late, None) == datetime(2026, 12, 22, 14, 0, tzinfo=UTC)


def test_off_and_validation() -> None:
    assert Schedule("off").next_run(datetime.now(UTC), None) is None
    assert Schedule("daily", times=("9:05", "09:05")).validated().times == ("09:05",)
    for bad in (
        Schedule("interval", 1),
        Schedule("daily"),
        Schedule("daily", times=("25:00",)),
        Schedule("off", timezone="Mars/Olympus"),
    ):
        with pytest.raises(ScheduleError):
            bad.validated()


class MemKV:
    def __init__(self) -> None:
        self.d: dict[str, str] = {}

    async def get(self, key: str) -> str | None:
        return self.d.get(key)

    async def set(self, key: str, value: str | None) -> None:
        if value is None:
            self.d.pop(key, None)
        else:
            self.d[key] = value


async def test_scheduler_persists_and_reloads() -> None:
    kv = MemKV()

    async def run() -> None: ...

    async def last() -> datetime | None:
        return None

    sch = Scheduler(kv, Schedule("interval", 360), run, last)
    await sch.update(Schedule("daily", times=("04:00",), timezone="UTC"))
    again = Scheduler(kv, Schedule("interval", 360), run, last)
    assert (await again.load()).times == ("04:00",)
    assert (await again.compute_next()) is not None
    await again.reset()
    assert again.schedule.mode == "interval" and "schedule" not in kv.d
