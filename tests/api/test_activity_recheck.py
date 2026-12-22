"""Real-PostgreSQL tests for activity-edit conflict re-checks (API + worker)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import httpx
import jwt
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from campusly_ai.agents.decisions import ActivityRecheckConflict, ActivityRecheckDecision
from campusly_ai.api.app import create_app
from campusly_ai.auth.core_tokens import CORE_TO_AI_AUDIENCE
from campusly_ai.core.client import CoreClient
from campusly_ai.core.credentials import AgentTokenCache
from campusly_ai.core.models import ActivitySession, GroupContext, Leader, PublicActivity
from campusly_ai.db.models import Escalation, Group, Run
from campusly_ai.deps import Deps
from campusly_ai.knowledge.store import (
    add_item,
    add_manual_item,
    dismiss_escalation,
    open_escalation,
    resolve_conflict,
)
from campusly_ai.messaging.models import ChatMessage
from campusly_ai.settings import Settings
from campusly_ai.worker import tick
from tests.fakes.core import FakeCore
from tests.fakes.messaging import FakeMessaging
from tests.fakes.model import FakeGateway
from tests.keys import KeyPair, generate_keypair

T0 = datetime(2026, 12, 22, 13, 0, 0, tzinfo=UTC)


def _mint_core_jwt(pair: KeyPair, *, scope: str = "activities:recheck") -> str:
    payload = {
        "iss": "campusly-core",
        "aud": CORE_TO_AI_AUDIENCE,
        "iat": int(T0.timestamp()),
        "exp": int((T0 + timedelta(seconds=120)).timestamp()),
        "scope": scope,
    }
    return jwt.encode(payload, pair.private_pem, algorithm="EdDSA", headers={"kid": pair.kid})


def _make_deps(
    settings: Settings,
    session_factory: async_sessionmaker[AsyncSession],
    fake_core: FakeCore,
    fake_msg: FakeMessaging,
    gateway: FakeGateway,
) -> Deps:
    core = CoreClient(
        httpx.AsyncClient(transport=fake_core.transport),
        "http://core.test",
        lambda scopes: " ".join(scopes),
    )
    tokens = AgentTokenCache(core.agent_credential)
    return Deps(
        settings=settings.model_copy(update={"intake_transport": "poll"}),
        session_factory=session_factory,
        core=core,
        tokens=tokens,
        http=httpx.AsyncClient(transport=fake_msg.transport),
        gateway=gateway,
        clock=lambda: fake_core.now,
    )


async def test_recheck_api_discovers_union_drops_foreign_org_and_coalesces_pending(
    settings: Settings,
    session_factory: async_sessionmaker[AsyncSession],
    core_keypair: tuple[KeyPair, Path],
) -> None:
    pair, _ = core_keypair
    async with session_factory() as session:
        async with session.begin():
            session.add_all(
                [
                    Group(
                        id="grp-linked",
                        org_id="org-1",
                        conversation_id=uuid4(),
                        agent_sub="org-1-assistant",
                        mode="auto",
                    ),
                    Group(
                        id="grp-unlinked-has-item",
                        org_id="org-1",
                        conversation_id=uuid4(),
                        agent_sub="org-1-assistant",
                        mode="auto",
                    ),
                    Group(
                        id="grp-off",
                        org_id="org-1",
                        conversation_id=uuid4(),
                        agent_sub="org-1-assistant",
                        mode="off",
                    ),
                    Group(
                        id="grp-other-org",
                        org_id="org-2",
                        conversation_id=uuid4(),
                        agent_sub="org-2-assistant",
                        mode="auto",
                    ),
                ]
            )
            await session.flush()
            await add_manual_item(
                session,
                "grp-unlinked-has-item",
                org_id="org-1",
                activity_id=101,
                topic="venue",
                statement="Room B201",
                status="answer",
                author_sub="u-lead",
                stated_at=T0,
            )

    app = create_app(
        settings,
        session_factory=session_factory,
        core_keys={pair.kid: pair.public_key},
        clock=lambda: T0,
    )
    tok = _mint_core_jwt(pair)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://ai.test"
    ) as client:
        # Missing scope -> 403
        bad = _mint_core_jwt(pair, scope="groups:read")
        r_bad = await client.post(
            "/v1/activities/101/recheck-conflicts",
            json={"org_id": "org-1"},
            headers={"Authorization": f"Bearer {bad}"},
        )
        assert r_bad.status_code == 403

        # Rapid edit 1 & edit 2 coalesce into 1 pending run per target group!
        r1 = await client.post(
            "/v1/activities/101/recheck-conflicts",
            json={
                "org_id": "org-1",
                "group_ids": ["grp-linked", "grp-off", "grp-other-org", "grp-missing"],
                "reason": "session_updated",
                "activity_version": "v1",
            },
            headers={"Authorization": f"Bearer {tok}"},
        )
        assert r1.status_code == 202
        assert r1.json() == {
            "activity_id": 101,
            "enqueued_group_ids": ["grp-linked", "grp-unlinked-has-item"],
        }

        r2 = await client.post(
            "/v1/activities/101/recheck-conflicts",
            json={
                "org_id": "org-1",
                "group_ids": ["grp-linked"],
                "reason": "registration_close_updated",
                "activity_version": "v2",
            },
            headers={"Authorization": f"Bearer {tok}"},
        )
        assert r2.status_code == 202

    async with session_factory() as session:
        runs = list((await session.execute(select(Run).order_by(Run.group_id.asc()))).scalars())
    assert len(runs) == 2
    assert all(r.kind == "activity_recheck" and r.activity_id == 101 for r in runs)
    assert runs[0].payload["activity_version"] == "v2"


async def test_recheck_worker_resolves_opens_refreshes_reopens_and_respects_dismissed_version(
    settings: Settings,
    session_factory: async_sessionmaker[AsyncSession],
    core_keypair: tuple[KeyPair, Path],
) -> None:
    pair, _ = core_keypair
    conv = uuid4()
    async with session_factory() as session:
        async with session.begin():
            session.add(
                Group(
                    id="grp-1",
                    org_id="org-cess",
                    conversation_id=conv,
                    agent_sub="org-cess-assistant",
                    cursor_seq=14,
                    mode="auto",
                )
            )
            await session.flush()
            # Existing open chat-origin Core conflict (will be resolved by v1 edit!)
            chat_msg = ChatMessage(
                id=uuid4(),
                seq=10,
                sender="human:u-chandra",
                text="Deadline is Thursday",
                created_at=T0 - timedelta(hours=2),
            )
            old_core_conf, _ = await open_escalation(
                session,
                "grp-1",
                kind="conflict",
                message=chat_msg,
                topic="deadline",
                activity_id=101,
                asker_sub=None,
                knowledge_item_ids=[],
                conflict_details={
                    "summary": "Thursday vs Friday",
                    "leader_quote": "Deadline is Thursday",
                    "core_field": "registration_close",
                    "core_value": "Friday",
                },
            )
            # Existing leader-vs-leader conflict (MUST NEVER be auto-closed by Core edit!)
            k_a = await add_item(
                session,
                "grp-1",
                org_id="org-cess",
                activity_id=101,
                topic="snacks",
                statement="Pizza",
                status="answer",
                source=ChatMessage(
                    id=uuid4(),
                    seq=11,
                    sender="human:u-chandra",
                    text="Pizza",
                    created_at=T0 - timedelta(hours=1),
                ),
                stated_at=T0 - timedelta(hours=1),
            )
            k_b = await add_item(
                session,
                "grp-1",
                org_id="org-cess",
                activity_id=101,
                topic="snacks",
                statement="Sandwiches",
                status="answer",
                source=ChatMessage(
                    id=uuid4(),
                    seq=12,
                    sender="human:u-lin",
                    text="Sandwiches",
                    created_at=T0 - timedelta(minutes=50),
                ),
                stated_at=T0 - timedelta(minutes=50),
            )
            lvl_conf, _ = await open_escalation(
                session,
                "grp-1",
                kind="conflict",
                message=ChatMessage(
                    id=uuid4(),
                    seq=12,
                    sender="human:u-lin",
                    text="Sandwiches",
                    created_at=T0 - timedelta(minutes=50),
                ),
                topic="snacks",
                activity_id=101,
                asker_sub=None,
                knowledge_item_ids=[k_a.id, k_b.id],
                conflict_details={"summary": "Pizza vs Sandwiches"},
            )
            # Manual knowledge item stating Room B201 (no source_message_id!)
            k_manual = await add_manual_item(
                session,
                "grp-1",
                org_id="org-cess",
                activity_id=101,
                topic="venue",
                statement="Held in Room B201",
                status="answer",
                author_sub="u-chandra",
                stated_at=T0 - timedelta(minutes=40),
            )
            old_core_conf_id = old_core_conf.id
            lvl_conf_id = lvl_conf.id
            k_manual_id = k_manual.id

    fake_core = FakeCore(now=T0)
    fake_core.add_group(
        GroupContext(
            group_id="grp-1",
            org_id="org-cess",
            conversation_id=conv,
            leaders=[Leader(sub="u-chandra", name="Chandra")],
            activity_ids=[101],
        )
    )
    fake_core.add_activity(
        PublicActivity(
            id=101,
            org_id="org-cess",
            title="Code Sprint 2026",
            status="PUBLISHED",
            sessions=[
                ActivitySession(
                    starts_at=T0 + timedelta(days=2),
                    venue="Hall C301",
                )
            ],
        )
    )
    fake_msg = FakeMessaging(now=T0)
    fake_msg.add_group(conv, {"human:u-chandra", "agent:org-cess-assistant"})

    gateway = FakeGateway(
        rechecks=[
            # Run 1 (v1): resolves old_core_conf, attempts to resolve lvl_conf (validator drops!),
            # opens new Core conflict against manual item k_manual -> Hall C301
            ActivityRecheckDecision(
                resolved_conflict_ids=[old_core_conf_id, lvl_conf_id],
                new_conflicts=[
                    ActivityRecheckConflict(
                        topic="venue",
                        item_ids=[k_manual_id],
                        core_field="venue",
                        core_value="Hall C301",
                        description="Manual note says Room B201 but Core says Hall C301",
                    )
                ],
            ),
            # Run 2 (v2): while still open, Core edits venue to Hall D401 -> refreshes in place!
            ActivityRecheckDecision(
                resolved_conflict_ids=[],
                new_conflicts=[
                    ActivityRecheckConflict(
                        topic="venue",
                        item_ids=[k_manual_id],
                        core_field="venue",
                        core_value="Hall D401",
                        description="Manual note says Room B201 but Core says Hall D401",
                    )
                ],
            ),
            # Run 3 (same v2 after dismissal): MUST NOT reopen dismissed conflict!
            ActivityRecheckDecision(
                resolved_conflict_ids=[],
                new_conflicts=[
                    ActivityRecheckConflict(
                        topic="venue",
                        item_ids=[k_manual_id],
                        core_field="venue",
                        core_value="Hall D401",
                        description="Same v2 mismatch",
                    )
                ],
            ),
            # Run 4 (new v3 after dismissal): DOES reopen a fresh open conflict!
            ActivityRecheckDecision(
                resolved_conflict_ids=[],
                new_conflicts=[
                    ActivityRecheckConflict(
                        topic="venue",
                        item_ids=[k_manual_id],
                        core_field="venue",
                        core_value="Main Auditorium",
                        description="Manual note says Room B201 but Core says Main Auditorium",
                    )
                ],
            ),
        ]
    )

    deps = _make_deps(
        settings.model_copy(update={"recheck_coalesce_seconds": 0.0}),
        session_factory,
        fake_core,
        fake_msg,
        gateway,
    )
    app = create_app(
        deps.settings,
        session_factory=session_factory,
        core_keys={pair.kid: pair.public_key},
        clock=lambda: fake_core.now,
    )
    tok = _mint_core_jwt(pair)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://ai.test"
    ) as client:
        # Trigger v1 -> execute
        r = await client.post(
            "/v1/activities/101/recheck-conflicts",
            json={"org_id": "org-cess", "group_ids": ["grp-1"], "activity_version": "v1"},
            headers={"Authorization": f"Bearer {tok}"},
        )
        assert r.status_code == 202
        assert await tick(deps, now=T0) == 1

        async with session_factory() as session:
            c_old = (
                await session.execute(select(Escalation).where(Escalation.id == old_core_conf_id))
            ).scalar_one()
            c_lvl = (
                await session.execute(select(Escalation).where(Escalation.id == lvl_conf_id))
            ).scalar_one()
            recheck_confs = list(
                (
                    await session.execute(
                        select(Escalation).where(Escalation.origin == "activity_recheck")
                    )
                ).scalars()
            )
        assert c_old.status == "closed"
        assert c_old.closed_reason == "resolved"
        assert c_old.resolution is not None and c_old.resolution["action"] == "core_updated"
        assert c_lvl.status == "open"  # Never touched!
        assert len(recheck_confs) == 1
        assert recheck_confs[0].message_seq == 14  # group.cursor_seq for manual item!
        assert recheck_confs[0].conflict_details is not None
        assert recheck_confs[0].conflict_details["core_value"] == "Hall C301"
        assert len(fake_core.notifications) == 1
        first_recheck_id = recheck_confs[0].id

        # Trigger v2 while still open -> refreshes core_value in place without duplicate!
        r = await client.post(
            "/v1/activities/101/recheck-conflicts",
            json={"org_id": "org-cess", "group_ids": ["grp-1"], "activity_version": "v2"},
            headers={"Authorization": f"Bearer {tok}"},
        )
        assert r.status_code == 202
        assert await tick(deps, now=T0 + timedelta(seconds=10)) == 1

        async with session_factory() as session:
            recheck_confs = list(
                (
                    await session.execute(
                        select(Escalation).where(Escalation.origin == "activity_recheck")
                    )
                ).scalars()
            )
        assert len(recheck_confs) == 1
        assert recheck_confs[0].id == first_recheck_id
        assert recheck_confs[0].conflict_details is not None
        assert recheck_confs[0].conflict_details["core_value"] == "Hall D401"
        assert len(fake_core.notifications) == 1  # No duplicate notification!

        # Leader dismisses conflict at v2 -> re-triggering v2 does NOT reopen!
        async with session_factory() as session:
            async with session.begin():
                await dismiss_escalation(
                    session, "grp-1", first_recheck_id, now=T0 + timedelta(seconds=20)
                )
        r = await client.post(
            "/v1/activities/101/recheck-conflicts",
            json={"org_id": "org-cess", "group_ids": ["grp-1"], "activity_version": "v2"},
            headers={"Authorization": f"Bearer {tok}"},
        )
        assert r.status_code == 202
        assert await tick(deps, now=T0 + timedelta(seconds=30)) == 1
        async with session_factory() as session:
            open_rechecks = list(
                (
                    await session.execute(
                        select(Escalation).where(
                            Escalation.origin == "activity_recheck", Escalation.status == "open"
                        )
                    )
                ).scalars()
            )
        assert open_rechecks == []

        # New edit v3 -> opens a brand-new conflict row cleanly & can be resolved with confirm_core!
        r = await client.post(
            "/v1/activities/101/recheck-conflicts",
            json={"org_id": "org-cess", "group_ids": ["grp-1"], "activity_version": "v3"},
            headers={"Authorization": f"Bearer {tok}"},
        )
        assert r.status_code == 202
        assert await tick(deps, now=T0 + timedelta(seconds=40)) == 1
        async with session_factory() as session:
            open_rechecks = list(
                (
                    await session.execute(
                        select(Escalation).where(
                            Escalation.origin == "activity_recheck", Escalation.status == "open"
                        )
                    )
                ).scalars()
            )
        assert len(open_rechecks) == 1
        assert open_rechecks[0].id != first_recheck_id
        assert len(fake_core.notifications) == 2

        # Verify M2 1-tap resolve_conflict(action="confirm_core") works seamlessly on recheck row!
        async with session_factory() as session:
            async with session.begin():
                resolved = await resolve_conflict(
                    session,
                    "grp-1",
                    open_rechecks[0].id,
                    org_id="org-cess",
                    action="confirm_core",
                    now=T0 + timedelta(seconds=50),
                    actor_id="u-chandra",
                )
        assert resolved.conflict.status == "closed"
        assert resolved.conflict.closed_reason == "resolved"


async def test_recheck_fail_coalesces_with_newer_pending_run_without_integrity_error(
    session_factory: async_sessionmaker[AsyncSession],
    sample_group: Group,
) -> None:
    """Blocking #2 regression: running activity_recheck failing while a newer pending run exists."""
    from campusly_ai.execution.queue import claim_next, enqueue_activity_recheck, fail

    async with session_factory() as session:
        async with session.begin():
            run_a_id = await enqueue_activity_recheck(
                session,
                sample_group.id,
                101,
                reason="session_updated",
                activity_version="v1",
                now=T0,
                coalesce_seconds=0.0,
            )

    lease_a = await claim_next(session_factory, now=T0, lease_seconds=60)
    assert lease_a is not None and lease_a.run_id == run_a_id

    # While run A is running, a second Core edit enqueues run B as pending!
    async with session_factory() as session:
        async with session.begin():
            run_b_id = await enqueue_activity_recheck(
                session,
                sample_group.id,
                101,
                reason="registration_close_updated",
                activity_version="v2",
                now=T0 + timedelta(seconds=1),
                coalesce_seconds=0.0,
            )
    assert run_b_id != run_a_id

    # Run A fails -> coalesces into done without violating uq_runs_pending_activity_recheck!
    async with session_factory() as session:
        async with session.begin():
            ok = await fail(
                session,
                lease_a,
                category="core_unavailable",
                now=T0 + timedelta(seconds=2),
                max_attempts=5,
            )
    assert ok is True

    async with session_factory() as session:
        run_a = (await session.execute(select(Run).where(Run.id == run_a_id))).scalar_one()
        run_b = (await session.execute(select(Run).where(Run.id == run_b_id))).scalar_one()
    assert run_a.status == "done"
    assert run_a.last_error == "core_unavailable:coalesced"
    assert run_b.status == "pending"
    assert run_b.payload["activity_version"] == "v2"


async def test_activity_recheck_fails_closed_and_defers_while_group_needs_resync(
    session_factory: async_sessionmaker[AsyncSession],
    tmp_path: Path,
) -> None:
    """Activity recheck must fail closed when group.needs_resync=True:
    1. claim_next/tick skips resyncing groups (0 attempts burned) while other groups proceed.
    2. Direct run_activity_recheck raises GroupResyncInProgressError with zero LLM/Core calls.
    3. Mid-run TOCTOU flip to needs_resync=True aborts before committing escalations and defers
       cleanly via worker without burning attempts (or coalesces if a newer pending run exists).
    4. Clearing needs_resync=False allows the deferred run to execute and record the conflict.
    """
    import pytest
    from sqlalchemy import update

    from campusly_ai.agents.activity_recheck import run_activity_recheck
    from campusly_ai.execution.queue import (
        GroupResyncInProgressError,
        Lease,
        claim_next,
        defer_for_resync,
        enqueue_activity_recheck,
    )
    from campusly_ai.worker import _execute_one

    pair = generate_keypair("core-k1")
    settings = Settings(
        database_url="postgresql+asyncpg://x:x@localhost/x",
        ai_jwt_private_key_path=tmp_path / "ai.pem",
        core_jwt_public_keys_dir=tmp_path,
        recheck_coalesce_seconds=0.0,
    )
    conv_resync = uuid4()
    conv_healthy = uuid4()

    async with session_factory() as session:
        async with session.begin():
            session.add_all(
                [
                    Group(
                        id="grp-resync",
                        org_id="org-cess",
                        conversation_id=conv_resync,
                        agent_sub="org-cess-assistant",
                        mode="auto",
                        needs_resync=True,
                        created_at=T0,
                    ),
                    Group(
                        id="grp-healthy",
                        org_id="org-cess",
                        conversation_id=conv_healthy,
                        agent_sub="org-cess-assistant",
                        mode="auto",
                        needs_resync=False,
                        created_at=T0,
                    ),
                ]
            )
            await session.flush()
            msg_resync = ChatMessage(
                id=uuid4(),
                seq=4,
                sender="human:u-chandra",
                text="Meet in Room B201.",
                created_at=T0,
            )
            msg_healthy = ChatMessage(
                id=uuid4(),
                seq=4,
                sender="human:u-chandra",
                text="Meet in Room B201.",
                created_at=T0,
            )
            k_resync = await add_item(
                session,
                "grp-resync",
                org_id="org-cess",
                activity_id=101,
                topic="venue",
                statement="Meet in Room B201.",
                status="answer",
                source=msg_resync,
                stated_at=T0,
            )
            k_healthy = await add_item(
                session,
                "grp-healthy",
                org_id="org-cess",
                activity_id=101,
                topic="venue",
                statement="Meet in Room B201.",
                status="answer",
                source=msg_healthy,
                stated_at=T0,
            )
            k_resync_id = k_resync.id
            k_healthy_id = k_healthy.id

    fake_core = FakeCore(now=T0)
    fake_core.add_activity(
        PublicActivity(
            id=101,
            org_id="org-cess",
            title="Code Sprint",
            status="PUBLISHED",
            sessions=[ActivitySession(starts_at=T0 + timedelta(days=1), venue="Auditorium A101")],
        )
    )
    fake_core.add_group(
        GroupContext(
            group_id="grp-resync",
            org_id="org-cess",
            conversation_id=conv_resync,
            leaders=[Leader(sub="u-chandra", name="Chandra")],
            activity_ids=[101],
        )
    )
    fake_core.add_group(
        GroupContext(
            group_id="grp-healthy",
            org_id="org-cess",
            conversation_id=conv_healthy,
            leaders=[Leader(sub="u-chandra", name="Chandra")],
            activity_ids=[101],
        )
    )
    fake_msg = FakeMessaging(now=T0)
    fake_msg.add_group(conv_resync, {"human:u-chandra", "agent:org-cess-assistant"})
    fake_msg.add_group(conv_healthy, {"human:u-chandra", "agent:org-cess-assistant"})

    gateway = FakeGateway(
        rechecks=[
            ActivityRecheckDecision(
                new_conflicts=[
                    ActivityRecheckConflict(
                        topic="venue",
                        item_ids=[k_healthy_id],
                        core_field="venue",
                        core_value="Auditorium A101",
                        description="Venue changed to Auditorium A101.",
                    )
                ]
            ),
            ActivityRecheckDecision(
                new_conflicts=[
                    ActivityRecheckConflict(
                        topic="venue",
                        item_ids=[k_resync_id],
                        core_field="venue",
                        core_value="Auditorium A101",
                        description="Venue changed to Auditorium A101.",
                    )
                ]
            ),
            ActivityRecheckDecision(
                new_conflicts=[
                    ActivityRecheckConflict(
                        topic="venue",
                        item_ids=[k_resync_id],
                        core_field="venue",
                        core_value="Auditorium A101",
                        description="Venue changed to Auditorium A101.",
                    )
                ]
            ),
        ]
    )
    deps = _make_deps(settings, session_factory, fake_core, fake_msg, gateway)
    app = create_app(
        settings,
        session_factory=session_factory,
        core_keys={pair.kid: pair.public_key},
        clock=lambda: T0,
    )
    tok = _mint_core_jwt(pair)

    # 1. Enqueue both groups; tick executes ONLY grp-healthy while grp-resync stays pending.
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://ai.test"
    ) as client:
        r = await client.post(
            "/v1/activities/101/recheck-conflicts",
            json={
                "org_id": "org-cess",
                "group_ids": ["grp-resync", "grp-healthy"],
                "reason": "session_updated",
                "activity_version": "v1",
            },
            headers={"Authorization": f"Bearer {tok}"},
        )
        assert r.status_code == 202
        assert sorted(r.json()["enqueued_group_ids"]) == ["grp-healthy", "grp-resync"]

    executed = await tick(deps, now=T0)
    assert executed == 1

    async with session_factory() as session:
        resync_run = (
            await session.execute(select(Run).where(Run.group_id == "grp-resync"))
        ).scalar_one()
        healthy_run = (
            await session.execute(select(Run).where(Run.group_id == "grp-healthy"))
        ).scalar_one()
        resync_escs = list(
            (await session.execute(select(Escalation).where(Escalation.group_id == "grp-resync")))
            .scalars()
            .all()
        )
    assert healthy_run.status == "done"
    assert resync_run.status == "pending"
    assert resync_run.attempts == 0
    assert resync_escs == []
    assert len(gateway.received_rechecks) == 1

    # 2. Direct call to run_activity_recheck while needs_resync=True fails closed (zero LLM calls).
    direct_lease = Lease(
        run_id=resync_run.id,
        token=uuid4(),
        group_id="grp-resync",
        kind="activity_recheck",
        messages=[],
        maybe=False,
        attempts=1,
        activity_id=101,
        payload=dict(resync_run.payload),
    )
    with pytest.raises(GroupResyncInProgressError):
        await run_activity_recheck(direct_lease, deps, now=T0)
    assert len(gateway.received_rechecks) == 1

    # 3. Mid-run TOCTOU: clear needs_resync so worker claims the run, then flip needs_resync=True
    #    during the gateway call -> commit transaction fails closed without opening a conflict!
    async with session_factory() as session:
        async with session.begin():
            await session.execute(
                update(Group).where(Group.id == "grp-resync").values(needs_resync=False)
            )

    orig_recheck = gateway.recheck_activity_conflicts

    async def _flip_mid_llm(ctx: object) -> ActivityRecheckDecision:
        async with session_factory() as session:
            async with session.begin():
                await session.execute(
                    update(Group).where(Group.id == "grp-resync").values(needs_resync=True)
                )
        return await orig_recheck(ctx)  # type: ignore[arg-type]

    gateway.recheck_activity_conflicts = _flip_mid_llm  # type: ignore[method-assign]
    did_run = await _execute_one(deps, now=T0 + timedelta(seconds=1))
    assert did_run is True
    gateway.recheck_activity_conflicts = orig_recheck  # type: ignore[method-assign]

    async with session_factory() as session:
        resync_run = (
            await session.execute(select(Run).where(Run.group_id == "grp-resync"))
        ).scalar_one()
        resync_escs = list(
            (await session.execute(select(Escalation).where(Escalation.group_id == "grp-resync")))
            .scalars()
            .all()
        )
    assert resync_run.status == "pending"
    assert resync_run.attempts == 0
    assert resync_run.last_error == "resync_in_progress"
    assert resync_escs == []
    assert len(fake_core.notifications) == 1  # Only grp-healthy notified!

    # 4. Once needs_resync clears back to False and backoff passes, deferred recheck succeeds!
    async with session_factory() as session:
        async with session.begin():
            await session.execute(
                update(Group).where(Group.id == "grp-resync").values(needs_resync=False)
            )
    executed_after = await tick(deps, now=T0 + timedelta(seconds=10))
    assert executed_after == 1

    async with session_factory() as session:
        resync_run = (
            await session.execute(select(Run).where(Run.group_id == "grp-resync"))
        ).scalar_one()
        resync_escs = list(
            (await session.execute(select(Escalation).where(Escalation.group_id == "grp-resync")))
            .scalars()
            .all()
        )
    assert resync_run.status == "done"
    assert len(resync_escs) == 1
    assert len(fake_core.notifications) == 2

    # 5. defer_for_resync coalesces cleanly if a newer pending activity_recheck exists!
    async with session_factory() as session:
        async with session.begin():
            run_old = await enqueue_activity_recheck(
                session,
                "grp-resync",
                101,
                reason="session_updated",
                activity_version="v2",
                now=T0 + timedelta(seconds=20),
                coalesce_seconds=0.0,
            )
    lease_old = await claim_next(session_factory, now=T0 + timedelta(seconds=20), lease_seconds=60)
    assert lease_old is not None and lease_old.run_id == run_old
    async with session_factory() as session:
        async with session.begin():
            run_new = await enqueue_activity_recheck(
                session,
                "grp-resync",
                101,
                reason="session_updated",
                activity_version="v3",
                now=T0 + timedelta(seconds=21),
                coalesce_seconds=0.0,
            )
            ok = await defer_for_resync(session, lease_old, now=T0 + timedelta(seconds=22))
    assert ok is True
    assert run_new != run_old
    async with session_factory() as session:
        old_row = (await session.execute(select(Run).where(Run.id == run_old))).scalar_one()
        new_row = (await session.execute(select(Run).where(Run.id == run_new))).scalar_one()
    assert old_row.status == "done"
    assert old_row.last_error == "resync_in_progress:coalesced"
    assert new_row.status == "pending"
