"""Live-shaped bench for bulk enqueue: the real library check against a fake Navidrome.

The fake Navidrome answers ``search3`` at ~50 requests/s however many are in flight
(measured on the live server), so this shows what the per-track library check costs
and what the enqueue costs once it is skipped. Usage: python scripts/bench_enqueue.py [N]
"""

from __future__ import annotations

import asyncio
import sys
import tempfile
import threading
import time
from pathlib import Path

import httpx
import uvicorn
from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.routing import Route

from metaphora.acquire.download import Downloader
from metaphora.config import Settings
from metaphora.db.engine import Database, migrate
from metaphora.db.tables import Track
from metaphora.services import Services

RATE = 50.0  # search3 per second the live Navidrome sustains
PORT = 45533


def fake_navidrome() -> uvicorn.Server:
    lock = asyncio.Lock()

    async def search3(request: object) -> JSONResponse:
        async with lock:  # one at a time: throughput, not latency, is the limit
            await asyncio.sleep(1 / RATE)
        return JSONResponse({"subsonic-response": {"status": "ok", "searchResult3": {}}})

    app = Starlette(routes=[Route("/rest/search3", search3, methods=["GET", "POST"])])
    server = uvicorn.Server(uvicorn.Config(app, port=PORT, log_level="error"))
    threading.Thread(target=server.run, daemon=True).start()
    while not server.started:
        time.sleep(0.05)
    return server


async def main(total: int) -> None:
    tmp = Path(tempfile.mkdtemp())
    fake_navidrome()
    settings = Settings(
        data_dir=tmp,
        _env_file=None,  # type: ignore[call-arg]
        inbox_dir=tmp / "inbox",
        library_dir=tmp / "library",
        navidrome_url=f"http://127.0.0.1:{PORT}",
        navidrome_user="u",
        navidrome_password="p",  # type: ignore[arg-type]
        import_nd_dedup=True,
    )
    svc = Services(settings)
    svc.http = httpx.AsyncClient()
    check = svc._build_library_check()
    assert check is not None
    for label, check_library in (("with per-track library check", True), ("check skipped", False)):
        path = tmp / f"{check_library}.db"
        migrate(path)
        db = Database(path)
        async with db.session() as s:
            s.add_all(
                Track(
                    source_id=f"b{i:05d}",
                    title=f"Song {i}",
                    artists=["Band"],
                    url=f"https://open.spotify.com/track/b{i:05d}",
                )
                for i in range(total)
            )
        dl = Downloader(db, settings, library_has=check)
        t0 = time.perf_counter()
        queued = await dl.enqueue([f"b{i:05d}" for i in range(total)], check_library=check_library)
        print(f"{label}: {total} tracks, {queued} queued in {time.perf_counter() - t0:.1f}s")
        await db.close()
    await svc.http.aclose()


if __name__ == "__main__":
    asyncio.run(main(int(sys.argv[1]) if len(sys.argv) > 1 else 4604))
