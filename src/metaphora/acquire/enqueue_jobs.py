"""In-process registry of bulk enqueue runs.

POST /api/downloads on a big list (the Missing page can hold ~5,000 tracks) must not
hold the HTTP request open: a reverse proxy gives up after ~60 s. The route registers
a job here, returns 202 at once and the job runs as a background task that reports
progress. Rows already queued stay queued if the process restarts mid-run, and
re-posting the same list is safe (one track, one job), so the registry is memory only.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import uuid
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime

from metaphora.db.tables import utcnow

log = logging.getLogger(__name__)

KEEP_FINISHED = 20


@dataclass
class EnqueueJob:
    id: str
    total: int
    status: str = "running"  # running | done | failed
    processed: int = 0
    queued: int = 0
    result: dict[str, object] = field(default_factory=dict)
    error: str = ""
    started_at: datetime = field(default_factory=utcnow)
    finished_at: datetime | None = None


# The runner gets the job (to report progress) and returns the final result fields.
Runner = Callable[[EnqueueJob], Awaitable[dict[str, object]]]


class EnqueueJobs:
    def __init__(self) -> None:
        self._jobs: OrderedDict[str, EnqueueJob] = OrderedDict()
        self._tasks: set[asyncio.Task[None]] = set()

    def get(self, job_id: str) -> EnqueueJob | None:
        return self._jobs.get(job_id)

    def latest(self) -> EnqueueJob | None:
        return next(reversed(self._jobs.values()), None)

    def start(self, total: int, runner: Runner) -> EnqueueJob:
        job = EnqueueJob(id=uuid.uuid4().hex[:12], total=total)
        self._jobs[job.id] = job
        self._trim()
        task = asyncio.create_task(self._run(job, runner), name=f"enqueue-{job.id}")
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return job

    async def _run(self, job: EnqueueJob, runner: Runner) -> None:
        try:
            job.result = await runner(job)
            job.status = "done"
        except asyncio.CancelledError:
            job.status = "failed"
            job.error = "Cancelled: the server is shutting down"
            raise
        except Exception as exc:
            log.exception("Bulk enqueue %s failed", job.id)
            job.status = "failed"
            job.error = str(exc) or exc.__class__.__name__
        finally:
            job.finished_at = utcnow()

    def _trim(self) -> None:
        finished = [j for j in self._jobs.values() if j.status != "running"]
        for old in finished[:-KEEP_FINISHED]:
            self._jobs.pop(old.id, None)

    async def stop(self) -> None:
        for task in list(self._tasks):
            task.cancel()
        with contextlib.suppress(Exception):
            await asyncio.gather(*self._tasks, return_exceptions=True)
