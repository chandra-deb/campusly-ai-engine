"""FastAPI application factory for the Campusly AI Engine."""

from __future__ import annotations

from collections.abc import AsyncGenerator, Callable, Mapping
from contextlib import asynccontextmanager
from datetime import UTC, datetime

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from campusly_ai.api.escalations import router as escalations_router
from campusly_ai.api.groups import AuthError
from campusly_ai.api.groups import router as groups_router
from campusly_ai.api.knowledge import router as knowledge_router
from campusly_ai.auth.core_tokens import load_core_keys
from campusly_ai.db.session import make_engine, make_session_factory
from campusly_ai.settings import Settings


def create_app(
    settings: Settings,
    *,
    session_factory: async_sessionmaker[AsyncSession] | None = None,
    core_keys: Mapping[str, Ed25519PublicKey] | None = None,
    clock: Callable[[], datetime] | None = None,
) -> FastAPI:
    """Create the FastAPI application with health check and Core -> AI endpoints."""
    owned_engine: AsyncEngine | None = None
    resolved_factory = session_factory
    if resolved_factory is None:
        owned_engine = make_engine(settings.database_url)
        resolved_factory = make_session_factory(owned_engine)

    resolved_keys = (
        dict(core_keys)
        if core_keys is not None
        else load_core_keys(settings.core_jwt_public_keys_dir)
    )

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncGenerator[None]:
        try:
            yield
        finally:
            if owned_engine is not None:
                await owned_engine.dispose()

    app = FastAPI(title="Campusly AI Engine", version="0.1.0", lifespan=lifespan)
    app.state.settings = settings
    app.state.session_factory = resolved_factory
    app.state.core_keys = resolved_keys
    app.state.clock = clock or (lambda: datetime.now(UTC))

    @app.exception_handler(AuthError)
    async def _handle_auth_error(_request: Request, exc: AuthError) -> JSONResponse:
        return JSONResponse(status_code=exc.status_code, content={"error": exc.code})

    @app.get("/healthz")
    async def healthz() -> dict[str, str]:
        return {"status": "ok"}

    app.include_router(groups_router)
    app.include_router(knowledge_router)
    app.include_router(escalations_router)
    return app
