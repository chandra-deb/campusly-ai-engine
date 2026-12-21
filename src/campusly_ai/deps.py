"""Shared runtime dependency container for intake and worker execution."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime

import httpx
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from campusly_ai.agents.gateway import ModelGateway
from campusly_ai.core.client import CoreClient
from campusly_ai.core.credentials import AgentTokenCache
from campusly_ai.messaging.client import MessagingClient
from campusly_ai.settings import Settings


@dataclass
class Deps:
    """Injected services used by intake transports and run handlers."""

    settings: Settings
    session_factory: async_sessionmaker[AsyncSession]
    core: CoreClient
    tokens: AgentTokenCache
    http: httpx.AsyncClient
    gateway: ModelGateway
    clock: Callable[[], datetime] = field(default_factory=lambda: lambda: datetime.now(UTC))

    def messaging_for_agent(self, agent_sub: str) -> MessagingClient:
        """Build a MessagingClient authenticated as multi-room `agent:<agent_sub>`."""

        async def _get_token() -> str:
            return await self.tokens.token(agent_sub, now=self.clock())

        return MessagingClient(
            self.http,
            self.settings.messaging_base_url,
            _get_token,
        )
