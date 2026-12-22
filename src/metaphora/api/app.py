from __future__ import annotations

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
from metaphora.api.session import cookie_token
from metaphora.config import Settings
from metaphora.services import Services

log = logging.getLogger(__name__)
WEB_DIR = Path(__file__).resolve().parent.parent / "web"
OPEN_API_PATHS = frozenset(
    {
        "/api/health",
        "/api/auth/state",
        "/api/auth/setup",
        "/api/auth/setup/totp-secret",
        "/api/auth/login",
        "/api/auth/login/totp",
        "/api/auth/logout",
    }
)
SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})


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

    @app.middleware("http")
    async def session_auth(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        path = request.url.path
        if not path.startswith("/api") or path in OPEN_API_PATHS:
            return await call_next(request)
        svc: Services | None = getattr(request.app.state, "services", None)
        if svc is None:
            return JSONResponse({"detail": "Starting"}, status_code=503)
        token = cookie_token(request)
        session = await svc.auth.get_session(token)
        if session is None or session.pending:
            return JSONResponse({"detail": "Sign in"}, status_code=401)
        if request.method not in SAFE_METHODS:
            csrf = request.headers.get("X-CSRF-Token", "")
            if not csrf or not secrets.compare_digest(csrf, session.csrf_token):
                return JSONResponse({"detail": "Bad CSRF token"}, status_code=403)
        request.state.session = session
        request.state.session_token = token or ""
        return await call_next(request)

    if WEB_DIR.is_dir():
        app.mount("/assets", StaticFiles(directory=WEB_DIR / "assets"), name="assets")

        @app.get("/{path:path}", include_in_schema=False)
        async def spa(path: str) -> FileResponse:
            candidate = (WEB_DIR / path).resolve()
            if path and candidate.is_file() and candidate.is_relative_to(WEB_DIR):
                return FileResponse(candidate)
            return FileResponse(WEB_DIR / "index.html")

    return app
