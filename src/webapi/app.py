"""HTTP API + static GUI.

Run (from the project root):
    .venv\\Scripts\\python -m uvicorn webapi.app:app_factory --factory --app-dir src

Run with a single worker until a shared run-slot store exists (runs are
throttled in-process). Nothing happens at import time: settings, .env and the
database are loaded by app_factory()/create_app().
"""

from __future__ import annotations

import logging

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.middleware.trustedhost import TrustedHostMiddleware

from agentcore.llm import LLMProvider
from auth import AuthError
from auth.passwords import HashingBusy
from storage import Database

from .config import ROOT, Settings, load_env_file
from .routes import agents as agents_routes
from .routes import auth as auth_routes
from .security import BodySizeLimitMiddleware, OriginCheckMiddleware, SecurityHeadersMiddleware
from .services import Services, build_services

log = logging.getLogger(__name__)


OPTIONAL_MODULES = ("oauth", "user_sources")


def create_app(
    settings: Settings | None = None,
    *,
    services: Services | None = None,
    provider: LLMProvider | None = None,
    database: Database | None = None,
    optional_modules: tuple[str, ...] = OPTIONAL_MODULES,
) -> FastAPI:
    settings = settings or Settings()
    settings.validate()
    services = services or build_services(settings, provider=provider, database=database)

    prod = settings.is_production
    app = FastAPI(
        title="Agent Platform",
        version="0.2.0",
        # No API schema or docs pages in production
        openapi_url=None if prod else "/openapi.json",
        docs_url=None if prod else "/docs",
        redoc_url=None if prod else "/redoc",
    )
    app.state.services = services

    # Optional modules: OAuth connections and user-defined sources.
    _install_optional_modules(app, services, optional_modules)

    app.include_router(auth_routes.router)
    app.include_router(agents_routes.router)

    @app.exception_handler(AuthError)
    async def _auth_error(request: Request, exc: AuthError):
        headers = {"Retry-After": str(exc.retry_after)} if exc.retry_after else None
        return JSONResponse({"detail": exc.message}, status_code=exc.status, headers=headers)

    @app.exception_handler(HashingBusy)
    async def _hashing_busy(request: Request, exc: HashingBusy):
        return JSONResponse(
            {"detail": "Serwer jest chwilowo przeciążony. Spróbuj ponownie za chwilę."},
            status_code=503,
            headers={"Retry-After": "3"},
        )

    @app.exception_handler(RequestValidationError)
    async def _validation_error(request: Request, exc: RequestValidationError):
        # FastAPI's shape (a list with loc/msg/type) but WITHOUT the submitted
        # input: it could hold passwords, keys or tokens.
        errors = []
        for err in exc.errors()[:20]:
            item: dict = {"type": err.get("type"), "loc": list(err.get("loc", ())), "msg": err.get("msg")}
            ctx = {k: v for k, v in (err.get("ctx") or {}).items() if isinstance(v, (str, int, float, bool))}
            if ctx:
                item["ctx"] = ctx
            errors.append(item)
        return JSONResponse({"detail": errors}, status_code=422)

    @app.get("/api/health")
    def health() -> dict:
        return {"status": "ok", "provider": services.provider.name}

    # Middleware order: the last added runs first.
    if settings.cors_origins:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=settings.cors_origins,
            allow_credentials=True,
            allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE"],
            allow_headers=["content-type", "x-csrf-token"],
        )
    app.add_middleware(OriginCheckMiddleware, allowed_origins=settings.allowed_origins)
    app.add_middleware(BodySizeLimitMiddleware, max_bytes=settings.max_body_bytes)
    app.add_middleware(SecurityHeadersMiddleware, hsts=settings.cookie_secure)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=settings.allowed_hosts)

    if settings.frontend_dir.is_dir():
        app.mount("/", FrontendFiles(directory=settings.frontend_dir, html=True), name="frontend")
    return app


class FrontendFiles(StaticFiles):
    """The static GUI; development-only folders (frontend/tests) are never served.

    Every file is revalidated on each load (Cache-Control: no-cache, answered with
    304 while unchanged): the ES modules import each other by name, so a cached old
    module next to a fresh one would break the whole GUI after an update.
    """

    HIDDEN = {"tests"}

    async def get_response(self, path: str, scope):
        first = path.replace("\\", "/").lstrip("/").split("/", 1)[0]
        if first in self.HIDDEN:
            raise StarletteHTTPException(status_code=404)
        response = await super().get_response(path, scope)
        response.headers["Cache-Control"] = "no-cache"
        return response


def _install_optional_modules(app: FastAPI, services: Services, modules: tuple[str, ...]) -> None:
    """Wire OAuth connections and user sources (each exposes install(app, services))."""
    if "oauth" in modules:
        from auth.oauth import install as install_oauth

        install_oauth(app, services)
    if "user_sources" in modules:
        from user_sources import install as install_user_sources

        install_user_sources(app, services)


def app_factory() -> FastAPI:
    load_env_file(ROOT / ".env")
    logging.basicConfig(level=logging.INFO)
    quiet_http_logs()
    return create_app()


def quiet_http_logs() -> None:
    """httpx logs every request URL at INFO: with connectors those URLs carry account ids and Meta's
    appsecret_proof. Warnings and errors still get through."""
    for name in ("httpx", "httpcore"):
        logging.getLogger(name).setLevel(logging.WARNING)
