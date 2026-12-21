"""Short-lived Messaging agent token cache keyed by `agent_sub`."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta

from campusly_ai.auth.dev_messaging_tokens import DevMessagingTokenMinter
from campusly_ai.core.models import AgentCredential

RENEW_LEAD_SECONDS = 60


def dev_minter_provider(
    minter: DevMessagingTokenMinter,
    *,
    clock: Callable[[], datetime] | None = None,
) -> Callable[[str], Awaitable[AgentCredential]]:
    """Wrap a local DevMessagingTokenMinter as an async AgentTokenCache provider."""

    async def _mint(agent_sub: str) -> AgentCredential:
        now = clock() if clock is not None else datetime.now(UTC)
        token, expires_at = minter.mint_agent_token(agent_sub, now=now)
        return AgentCredential(token=token, expires_at=expires_at)

    return _mint


class AgentTokenCache:
    """Caches `kind=agent` Messaging credentials keyed strictly by `agent_sub`."""

    def __init__(self, provider: Callable[[str], Awaitable[AgentCredential]]) -> None:
        self._provider = provider
        self._cache: dict[str, AgentCredential] = {}
        self._locks: dict[str, asyncio.Lock] = {}

    def _lock_for(self, agent_sub: str) -> asyncio.Lock:
        lock = self._locks.get(agent_sub)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[agent_sub] = lock
        return lock

    def invalidate(self, agent_sub: str) -> None:
        """Drop any cached credential for `agent_sub` (e.g. after 401)."""
        self._cache.pop(agent_sub, None)

    async def token(self, agent_sub: str, *, now: datetime | None = None) -> str:
        """Return a cached credential for `agent_sub`, renewing when < 60s remain."""
        current = now if now is not None else datetime.now(UTC)
        cached = self._cache.get(agent_sub)
        threshold = current + timedelta(seconds=RENEW_LEAD_SECONDS)
        if cached is not None and cached.expires_at > threshold:
            return cached.token

        async with self._lock_for(agent_sub):
            cached = self._cache.get(agent_sub)
            if cached is not None and cached.expires_at > threshold:
                return cached.token
            fresh = await self._provider(agent_sub)
            self._cache[agent_sub] = fresh
            return fresh.token
