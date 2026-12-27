"""Worker loop combining F8 durable intake (or poll fallback) with leased run execution."""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime

import httpx
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncEngine

from campusly_ai.agents.activity_recheck import run_activity_recheck
from campusly_ai.agents.gateway import ModelError
from campusly_ai.agents.leader_run import run_leader_statement
from campusly_ai.agents.personal_dm_run import (
    run_personal_dm_confirmation,
    run_personal_dm_inbound_card,
    run_personal_dm_notification,
    run_personal_dm_turn,
)
from campusly_ai.agents.pydantic_ai_gateway import PydanticAIGateway
from campusly_ai.agents.question_run import run_question
from campusly_ai.auth.ai_tokens import load_ed25519_private_key, sign_ai_token
from campusly_ai.auth.dev_messaging_tokens import DevMessagingTokenMinter
from campusly_ai.core.client import CoreClient, CorePermissionDenied, CoreUnavailable
from campusly_ai.core.credentials import AgentTokenCache, dev_minter_provider
from campusly_ai.db.session import make_engine, make_session_factory
from campusly_ai.deps import Deps
from campusly_ai.execution.queue import (
    ResyncInProgressError,
    claim_next,
    complete,
    defer_for_resync,
    fail,
)
from campusly_ai.execution.retention import sweep_retention
from campusly_ai.intake.f8_consumer import F8Consumer
from campusly_ai.intake.poller import poll_all
from campusly_ai.messaging.client import MessagingRetryable
from campusly_ai.metrics import METRICS
from campusly_ai.settings import Settings

logger = logging.getLogger(__name__)


def build_deps(settings: Settings) -> tuple[Deps, AsyncEngine]:
    """Construct live production or dev runtime dependencies from Settings."""
    engine = make_engine(settings.database_url)
    session_factory = make_session_factory(engine)
    http = httpx.AsyncClient(follow_redirects=False, timeout=15.0)

    ai_private_key = load_ed25519_private_key(settings.ai_jwt_private_key_path)

    def _sign_core_token(scopes: frozenset[str]) -> str:
        return sign_ai_token(
            private_key=ai_private_key,
            kid=settings.ai_jwt_kid,
            issuer=settings.ai_jwt_issuer,
            scopes=scopes,
            now=datetime.now(UTC),
        )

    core = CoreClient(http, settings.core_base_url, _sign_core_token)

    if settings.dev_messaging_signing_key_path is not None:
        dev_key = load_ed25519_private_key(settings.dev_messaging_signing_key_path)
        minter = DevMessagingTokenMinter(
            private_key=dev_key,
            kid=settings.dev_messaging_signing_kid,
            app_id=settings.dev_messaging_app_id,
            issuer=settings.dev_messaging_issuer,
            ttl_seconds=settings.dev_messaging_token_ttl_seconds,
        )
        tokens = AgentTokenCache(dev_minter_provider(minter))
    else:
        tokens = AgentTokenCache(core.agent_credential)

    gateway = PydanticAIGateway(settings)
    deps = Deps(
        settings=settings,
        session_factory=session_factory,
        core=core,
        tokens=tokens,
        http=http,
        gateway=gateway,
    )
    return deps, engine


async def _execute_one(deps: Deps, *, now: datetime) -> bool:
    """Claim and run a single pending/reclaimed run. Returns False when queue is empty."""
    lease = await claim_next(
        deps.session_factory,
        now=now,
        lease_seconds=deps.settings.lease_seconds,
    )
    if lease is None:
        return False

    category: str | None = None
    deferred_resync = False
    is_personal_dm = lease.kind in (
        "personal_dm_turn",
        "personal_dm_confirmation",
        "personal_dm_inbound_card",
        "personal_dm_notification",
    )
    try:
        async with asyncio.timeout(deps.settings.run_wall_clock_seconds):
            if lease.kind == "question":
                await run_question(lease, deps, now=now)
            elif lease.kind == "activity_recheck":
                await run_activity_recheck(lease, deps, now=now)
            elif lease.kind == "personal_dm_turn":
                await run_personal_dm_turn(lease, deps, now=now)
            elif lease.kind == "personal_dm_confirmation":
                await run_personal_dm_confirmation(lease, deps, now=now)
            elif lease.kind == "personal_dm_inbound_card":
                await run_personal_dm_inbound_card(lease, deps, now=now)
            elif lease.kind == "personal_dm_notification":
                await run_personal_dm_notification(lease, deps, now=now)
            else:
                await run_leader_statement(lease, deps, now=now)
    except ResyncInProgressError:
        deferred_resync = True
    except CorePermissionDenied:
        category = "permission_denied"
    except CoreUnavailable:
        category = "core_unavailable"
    except MessagingRetryable:
        category = "messaging_unavailable"
    except ModelError:
        category = "model_error"
    except TimeoutError:
        category = "timeout"
    except ValidationError:
        category = "invalid_model_output"

    async with deps.session_factory() as session:
        async with session.begin():
            if deferred_resync:
                logger.info("run_deferred_resync kind=%s", lease.kind)
                await defer_for_resync(session, lease, now=now)
            elif category is None:
                await complete(session, lease, now=now)
                METRICS.inc("campusly_ai_runs_completed_total")
                if is_personal_dm:
                    METRICS.inc("campusly_ai_personal_dm_runs_completed_total")
            else:
                logger.warning("run_failed kind=%s category=%s", lease.kind, category)
                METRICS.inc("campusly_ai_runs_failed_total")
                if is_personal_dm:
                    METRICS.inc("campusly_ai_personal_dm_runs_failed_total")
                await fail(
                    session,
                    lease,
                    category=category,
                    now=now,
                    max_attempts=deps.settings.max_attempts,
                )
    return True


async def tick(
    deps: Deps,
    *,
    now: datetime,
    f8_consumer: F8Consumer | None = None,
) -> int:
    """Run one intake cycle (F8 primary or poll fallback) then drain all claimable runs."""
    if deps.settings.intake_transport == "f8":
        consumer = f8_consumer or F8Consumer()
        await consumer.consume_all(deps, now=now)
    else:
        await poll_all(deps, now=now)

    executed = 0
    while await _execute_one(deps, now=now):
        executed += 1
    return executed


async def run_worker(deps: Deps, stop: asyncio.Event) -> None:
    """Continuously run intake + execution ticks and periodic retention sweeps until `stop`."""
    consumer = F8Consumer()
    last_retention_sweep: datetime | None = None
    while not stop.is_set():
        now = deps.clock()
        try:
            await tick(deps, now=now, f8_consumer=consumer)
        except Exception:
            logger.exception("worker_tick_error")

        if (
            last_retention_sweep is None
            or (now - last_retention_sweep).total_seconds()
            >= deps.settings.retention_sweep_interval_seconds
        ):
            try:
                summary = await sweep_retention(
                    deps.session_factory,
                    now=now,
                    processed_events_retention_days=deps.settings.processed_events_retention_days,
                    terminal_runs_retention_days=deps.settings.terminal_runs_retention_days,
                    proposals_retention_days=deps.settings.proposals_retention_days,
                    executing_timeout_seconds=deps.settings.proposal_executing_timeout_seconds,
                    batch_size=deps.settings.retention_batch_size,
                )
                METRICS.inc(
                    "campusly_ai_retention_processed_events_deleted_total",
                    summary.processed_events_deleted,
                )
                METRICS.inc(
                    "campusly_ai_retention_terminal_runs_deleted_total",
                    summary.terminal_runs_deleted,
                )
                METRICS.inc(
                    "campusly_ai_retention_proposals_deleted_total",
                    summary.proposals_deleted,
                )
                METRICS.inc(
                    "campusly_ai_proposals_expired_total",
                    summary.proposals_expired,
                )
                last_retention_sweep = now
            except Exception:
                logger.exception("retention_sweep_error")

        try:
            await asyncio.wait_for(stop.wait(), timeout=deps.settings.poll_interval_seconds)
        except TimeoutError:
            continue
