"""Health endpoint smoke test."""

from __future__ import annotations

from httpx import ASGITransport, AsyncClient

from campusly_ai.api.app import create_app
from campusly_ai.settings import Settings


async def test_healthz(settings: Settings) -> None:
    app = create_app(settings)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as client:
        resp = await client.get("/healthz")
    assert resp.status_code == 200
    assert resp.json() == {"status": "ok"}
