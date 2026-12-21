from __future__ import annotations

import base64
import logging
import secrets
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request, Response
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from metaphora import __version__
from metaphora.api.routes import router
from metaphora.config import Settings
from metaphora.services import Services

log = logging.getLogger(__name__)
WEB_DIR = Path(__file__).resolve().parent.parent / "web"
OPEN_PATHS = ("/api/health",)


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or Settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        svc = Services(settings)
        await svc.start()
        app.state.services = svc
        log.info("Metaphora %s ready on %s", __version__, settings.base_url)
        try:
            yield
        finally:
            await svc.stop()

    app = FastAPI(
        title="Metaphora",
        version=__version__,
        lifespan=lifespan,
        docs_url="/api/docs",
        openapi_url="/api/openapi.json",
        redoc_url=None,
    )
    app.include_router(router)

    if settings.ui_password:
        expected = settings.ui_password.get_secret_value()

        @app.middleware("http")
        async def basic_auth(
            request: Request, call_next: Callable[[Request], Awaitable[Response]]
        ) -> Response:
            if request.url.path in OPEN_PATHS:
                return await call_next(request)
            header = request.headers.get("Authorization", "")
            if header.startswith("Basic "):
                try:
                    _user, _, pw = base64.b64decode(header[6:]).decode().partition(":")
                except ValueError:
                    pw = ""
                if secrets.compare_digest(pw.encode(), expected.encode()):
                    return await call_next(request)
            return JSONResponse(
                {"detail": "Sign in"},
                status_code=401,
                headers={"WWW-Authenticate": 'Basic realm="Metaphora"'},
            )

    if WEB_DIR.is_dir():
        app.mount("/assets", StaticFiles(directory=WEB_DIR / "assets"), name="assets")

        @app.get("/{path:path}", include_in_schema=False)
        async def spa(path: str) -> FileResponse:
            candidate = (WEB_DIR / path).resolve()
            if path and candidate.is_file() and candidate.is_relative_to(WEB_DIR):
                return FileResponse(candidate)
            return FileResponse(WEB_DIR / "index.html")

    return app
