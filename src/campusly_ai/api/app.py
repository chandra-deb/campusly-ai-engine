"""FastAPI application factory for the Campusly AI Engine."""

from __future__ import annotations

import logging
from collections.abc import AsyncGenerator, Awaitable, Callable, Mapping
from contextlib import asynccontextmanager
from datetime import UTC, datetime

import httpx
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from fastapi import FastAPI, Request, Response, status
from fastapi.responses import JSONResponse, PlainTextResponse
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from campusly_ai.agents.gateway import ModelGateway
from campusly_ai.agents.pydantic_ai_gateway import PydanticAIGateway
from campusly_ai.api.activities import router as activities_router
from campusly_ai.api.draft_reply import ActorRateLimiter
from campusly_ai.api.draft_reply import router as draft_reply_router
from campusly_ai.api.escalations import router as escalations_router
from campusly_ai.api.groups import AuthError
from campusly_ai.api.groups import router as groups_router
from campusly_ai.api.knowledge import router as knowledge_router
from campusly_ai.api.personal_dms import router as personal_dms_router
from campusly_ai.api.proposals import router as proposals_router
from campusly_ai.auth.ai_tokens import load_ed25519_private_key, sign_ai_token
from campusly_ai.auth.core_tokens import load_core_keys
from campusly_ai.core.client import CoreClient
from campusly_ai.db.session import make_engine, make_session_factory
from campusly_ai.metrics import METRICS
from campusly_ai.settings import Settings, get_settings

logger = logging.getLogger(__name__)


def _build_default_core_client(
    settings: Settings,
    *,
    clock: Callable[[], datetime],
) -> tuple[CoreClient | None, httpx.AsyncClient | None]:
    if not settings.ai_jwt_private_key_path.exists():
        return None, None
    try:
        private_key = load_ed25519_private_key(settings.ai_jwt_private_key_path)
    except Exception:
        logger.warning("ai_jwt_private_key_unreadable; draft-reply will return 503")
        return None, None

    http = httpx.AsyncClient(follow_redirects=False, timeout=15.0)

    def _sign(scopes: frozenset[str]) -> str:
        return sign_ai_token(
            private_key=private_key,
            kid=settings.ai_jwt_kid,
            issuer=settings.ai_jwt_issuer,
            scopes=scopes,
            now=clock(),
        )

    return CoreClient(http, settings.core_base_url, _sign), http


def create_app(
    settings: Settings | None = None,
    *,
    session_factory: async_sessionmaker[AsyncSession] | None = None,
    core_keys: Mapping[str, Ed25519PublicKey] | None = None,
    clock: Callable[[], datetime] | None = None,
    core_client: CoreClient | None = None,
    model_gateway: ModelGateway | None = None,
) -> FastAPI:
    """Create the FastAPI application with health/ready/metrics and Core -> AI endpoints."""
    resolved_settings = settings or get_settings()
    owned_engine: AsyncEngine | None = None
    resolved_factory = session_factory
    if resolved_factory is None:
        owned_engine = make_engine(resolved_settings.database_url)
        resolved_factory = make_session_factory(owned_engine)

    resolved_keys = (
        dict(core_keys)
        if core_keys is not None
        else load_core_keys(resolved_settings.core_jwt_public_keys_dir)
    )
    resolved_clock = clock or (lambda: datetime.now(UTC))

    owned_http: httpx.AsyncClient | None = None
    resolved_core = core_client
    if resolved_core is None:
        resolved_core, owned_http = _build_default_core_client(
            resolved_settings, clock=resolved_clock
        )

    resolved_gateway: ModelGateway | None = model_gateway
    if resolved_gateway is None and resolved_core is not None:
        resolved_gateway = PydanticAIGateway(resolved_settings)

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncGenerator[None]:
        try:
            yield
        finally:
            if owned_http is not None:
                await owned_http.aclose()
            if owned_engine is not None:
                await owned_engine.dispose()

    app = FastAPI(title="Campusly AI Engine", version="0.1.0", lifespan=lifespan)
    app.state.settings = resolved_settings
    app.state.session_factory = resolved_factory
    app.state.core_keys = resolved_keys
    app.state.clock = resolved_clock
    app.state.core_client = resolved_core
    app.state.model_gateway = resolved_gateway
    app.state.draft_rate_limiter = ActorRateLimiter(window_seconds=60)
    app.state.draft_in_flight = 0

    def _is_no_store_path(path: str) -> bool:
        return (
            path.startswith("/v1/personal-dms")
            or path.startswith("/v1/proposals")
            or path.startswith("/v1/draft-reply")
            or (
                path.startswith("/v1/groups/")
                and ("/escalations" in path or "/knowledge" in path or "/conflicts" in path)
            )
        )

    @app.middleware("http")
    async def _v2_no_store_middleware(
        request: Request,
        call_next: Callable[[Request], Awaitable[Response]],
    ) -> Response:
        resp = await call_next(request)
        if _is_no_store_path(request.url.path):
            resp.headers["Cache-Control"] = "no-store"
        return resp

    @app.exception_handler(AuthError)
    async def _handle_auth_error(request: Request, exc: AuthError) -> JSONResponse:
        headers: dict[str, str] | None = (
            {"Cache-Control": "no-store"} if _is_no_store_path(request.url.path) else None
        )
        return JSONResponse(
            status_code=exc.status_code,
            content={"error": exc.code},
            headers=headers,
        )

    @app.get("/healthz")
    async def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/readyz")
    async def readyz() -> Response:
        try:
            async with resolved_factory() as session:
                await session.execute(text("SELECT 1"))
        except Exception:
            return JSONResponse(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                content={"status": "not_ready"},
            )
        return JSONResponse(status_code=status.HTTP_200_OK, content={"status": "ready"})

    @app.get("/metrics")
    async def metrics() -> PlainTextResponse:
        return PlainTextResponse(
            content=METRICS.render_prometheus(),
            media_type="text/plain; version=0.0.4; charset=utf-8",
        )

    app.include_router(groups_router)
    app.include_router(knowledge_router)
    app.include_router(escalations_router)
    app.include_router(draft_reply_router)
    app.include_router(activities_router)
    app.include_router(personal_dms_router)
    app.include_router(proposals_router)
    return app
