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
from tests.keys import KeyPair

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
