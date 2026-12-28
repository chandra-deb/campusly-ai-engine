"""Real-PostgreSQL API & security tests for POST /v1/draft-reply (M4 DM Draft Reply)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import httpx
import jwt
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from campusly_ai.agents.decisions import DraftOutcome, DraftReplyDecision, SourceRef
from campusly_ai.api.app import create_app
from campusly_ai.auth.core_tokens import CORE_TO_AI_AUDIENCE
from campusly_ai.core.client import CoreClient
from campusly_ai.core.models import PublicActivity
from campusly_ai.db.models import Escalation, Group, Run
from campusly_ai.knowledge.store import add_item, add_manual_item, open_escalation
from campusly_ai.messaging.models import ChatMessage
from campusly_ai.settings import Settings
from tests.fakes.core import FakeCore
from tests.fakes.model import FakeGateway
from tests.keys import KeyPair, generate_keypair

T0 = datetime(2026, 12, 22, 12, 0, 0, tzinfo=UTC)


def _mint_core_jwt(
    pair: KeyPair,
    *,
    scope: str = "drafts:write",
    actor_id: str | None = "u-leader",
    now: datetime = T0,
) -> str:
    payload: dict[str, object] = {
        "iss": "campusly-core",
        "aud": CORE_TO_AI_AUDIENCE,
        "iat": int(now.timestamp()),
        "exp": int((now + timedelta(seconds=120)).timestamp()),
        "scope": scope,
    }
    if actor_id is not None:
        payload["actor_id"] = actor_id
    return jwt.encode(payload, pair.private_pem, algorithm="EdDSA", headers={"kid": pair.kid})


def _make_client(
    settings: Settings,
    session_factory: async_sessionmaker[AsyncSession],
    core_pair: KeyPair,
    fake_core: FakeCore,
    gateway: FakeGateway,
    *,
    now: datetime = T0,
) -> tuple[httpx.AsyncClient, object]:
    core_client = CoreClient(
        httpx.AsyncClient(transport=fake_core.transport),
        "http://core.test",
        lambda scopes: " ".join(scopes),
    )
    app = create_app(
        settings,
        session_factory=session_factory,
        core_keys={core_pair.kid: core_pair.public_key},
        clock=lambda: now,
        core_client=core_client,
        model_gateway=gateway,
    )
    client = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://ai.test",
    )
    return client, app


async def test_draft_reply_auth_scope_and_validation_matrix(
    settings: Settings,
    session_factory: async_sessionmaker[AsyncSession],
    core_keypair: tuple[KeyPair, Path],
) -> None:
    pair, _ = core_keypair
    fake_core = FakeCore(now=T0)
    gateway = FakeGateway()
    client, _ = _make_client(settings, session_factory, pair, fake_core, gateway)

    body = {
        "message_text": "Can we submit in Java?",
        "led_groups": [
            {"group_id": "grp-1", "org_id": "org-1", "name": "Code Sprint", "activity_ids": [101]}
        ],
    }

    async with client:
        # Missing auth -> 401
        r = await client.post("/v1/draft-reply", json=body)
        assert r.status_code == 401

        # Wrong scope -> 403
        bad_scope = _mint_core_jwt(pair, scope="groups:read")
        r = await client.post(
            "/v1/draft-reply", json=body, headers={"Authorization": f"Bearer {bad_scope}"}
        )
        assert r.status_code == 403

        # Missing actor_id -> 401
        no_actor = _mint_core_jwt(pair, actor_id=None)
        r = await client.post(
            "/v1/draft-reply", json=body, headers={"Authorization": f"Bearer {no_actor}"}
        )
        assert r.status_code == 401

        # Blank actor_id -> 401
        blank_actor = _mint_core_jwt(pair, actor_id="   ")
        r = await client.post(
            "/v1/draft-reply", json=body, headers={"Authorization": f"Bearer {blank_actor}"}
        )
        assert r.status_code == 401

        # Extra field rejected -> 422
        good_tok = _mint_core_jwt(pair)
        r = await client.post(
            "/v1/draft-reply",
            json={**body, "spoofed_field": "bad"},
            headers={"Authorization": f"Bearer {good_tok}"},
        )
        assert r.status_code == 422

        # Unsynced group -> 409 group_not_synced
        r = await client.post(
            "/v1/draft-reply",
            json=body,
            headers={"Authorization": f"Bearer {good_tok}"},
        )
        assert r.status_code == 409
        assert r.json() == {"error": "group_not_synced"}


async def test_draft_reply_fail_closed_org_mismatch_and_zero_dm_persistence(
    settings: Settings,
    session_factory: async_sessionmaker[AsyncSession],
    core_keypair: tuple[KeyPair, Path],
) -> None:
    pair, _ = core_keypair
    async with session_factory() as session:
        async with session.begin():
            session.add(
                Group(
                    id="grp-org1",
                    org_id="org-1",
                    conversation_id=uuid4(),
                    agent_sub="org-1-assistant",
                )
            )

    fake_core = FakeCore(now=T0)
    gateway = FakeGateway()
    client, _ = _make_client(settings, session_factory, pair, fake_core, gateway)
    tok = _mint_core_jwt(pair)

    async with client:
        # Claiming org-2 for grp-org1 fails closed with 409 org_mismatch
        r = await client.post(
            "/v1/draft-reply",
            json={
                "message_text": "What's the secret note?",
                "led_groups": [
                    {
                        "group_id": "grp-org1",
                        "org_id": "org-2",
                        "name": "Spoofed",
                        "activity_ids": [],
                    }
                ],
            },
            headers={"Authorization": f"Bearer {tok}"},
        )
        assert r.status_code == 409
        assert r.json() == {"error": "org_mismatch"}

    # Zero runs persisted
    async with session_factory() as session:
        assert list((await session.execute(select(Run))).scalars().all()) == []


async def test_draft_reply_isolation_same_org_sanitization_and_cross_org_public_only(
    settings: Settings,
    session_factory: async_sessionmaker[AsyncSession],
    core_keypair: tuple[KeyPair, Path],
) -> None:
    pair, _ = core_keypair
    conv_led = uuid4()
    conv_sibling = uuid4()
    conv_other_org = uuid4()

    async with session_factory() as session:
        async with session.begin():
            session.add_all(
                [
                    Group(
                        id="grp-led",
                        org_id="org-cess",
                        conversation_id=conv_led,
                        agent_sub="org-cess-assistant",
                    ),
                    Group(
                        id="grp-sibling",
                        org_id="org-cess",
                        conversation_id=conv_sibling,
                        agent_sub="org-cess-assistant",
                    ),
                    Group(
                        id="grp-other",
                        org_id="org-debate",
                        conversation_id=conv_other_org,
                        agent_sub="org-debate-assistant",
                    ),
                ]
            )
            await session.flush()
            # Led group chat item (source_message_id MUST NOT leak into DM sources!)
            led_msg = ChatMessage(
                id=uuid4(),
                seq=5,
                sender="human:u-chandra",
                text="Java is fine for Code Sprint",
                created_at=T0 - timedelta(days=1),
            )
            k_led = await add_item(
                session,
                "grp-led",
                org_id="org-cess",
                activity_id=101,
                topic="language",
                statement="Java is fine for Code Sprint.",
                status="answer",
                source=led_msg,
                stated_at=led_msg.created_at,
            )
            # Non-led sibling group-wide item (activity_id=None) -> MUST NEVER be visible!
            k_sib_private = await add_manual_item(
                session,
                "grp-sibling",
                org_id="org-cess",
                activity_id=None,
                topic="private club policy",
                statement="Sibling group private Wi-Fi password is XYZ.",
                status="answer",
                author_sub="u-lin",
                stated_at=T0 - timedelta(hours=2),
            )
            # Non-led sibling activity item -> visible ONLY with stripped author/group/messageId!
            k_sib_act = await add_manual_item(
                session,
                "grp-sibling",
                org_id="org-cess",
                activity_id=101,
                topic="snacks",
                statement="Free pizza is provided at noon.",
                status="answer",
                author_sub="u-lin",
                stated_at=T0 - timedelta(hours=1),
            )
            # Other organization's item -> MUST NEVER be visible or citable!
            k_other_org = await add_manual_item(
                session,
                "grp-other",
                org_id="org-debate",
                activity_id=202,
                topic="dress code",
                statement="Formal attire for Debate Cup.",
                status="answer",
                author_sub="u-debate-lead",
                stated_at=T0 - timedelta(hours=1),
            )
            k_led_id = k_led.id
            k_sib_private_id = k_sib_private.id
            k_sib_act_id = k_sib_act.id
            k_other_org_id = k_other_org.id

    fake_core = FakeCore(now=T0)
    fake_core.names = {"u-chandra": "Chandra", "u-lin": "Shiva", "u-debate-lead": "Kali"}
    fake_core.add_activity(
        PublicActivity(id=101, org_id="org-cess", title="Code Sprint 2026", status="PUBLISHED")
    )
    fake_core.add_activity(
        PublicActivity(
            id=202,
            org_id="org-debate",
            title="Debate Cup",
            description="Open to all students.",
            status="PUBLISHED",
        )
    )

    gateway = FakeGateway(
        drafts=[
            # 1. Grounded answer from led group chat item
            DraftReplyDecision(
                outcome=DraftOutcome.ANSWER,
                topic="language",
                activity_id=101,
                draft_text="Yes, Java submissions are fine for Code Sprint 2026.",
                sources=[SourceRef(kind="knowledge", ref=k_led_id)],
            ),
            # 2. Grounded answer from non-led sibling activity item -> stripped label!
            DraftReplyDecision(
                outcome=DraftOutcome.ANSWER,
                topic="snacks",
                activity_id=101,
                draft_text="Yes, free pizza will be provided at noon.",
                sources=[SourceRef(kind="knowledge", ref=k_sib_act_id)],
            ),
            # 3. Model attempts to cite unled org's knowledge item -> downgraded to unanswered!
            DraftReplyDecision(
                outcome=DraftOutcome.ANSWER,
                topic="dress code",
                activity_id=202,
                draft_text="Wear formal attire.",
                sources=[SourceRef(kind="knowledge", ref=k_other_org_id)],
            ),
            # 4. Lookup another org's activity -> pure public-only (valid other-org activity only)
            DraftReplyDecision(
                outcome=DraftOutcome.ANSWER,
                topic="debate cup",
                activity_id=202,
                draft_text="Debate Cup is open to all students.",
                sources=[SourceRef(kind="activity", ref=202)],
            ),
            # 5. Mixed other-org activity + local knowledge -> fail-closed PUBLIC_UNKNOWN!
            DraftReplyDecision(
                outcome=DraftOutcome.ANSWER,
                topic="debate cup",
                activity_id=202,
                draft_text="Debate Cup plus secret local org note.",
                sources=[
                    SourceRef(kind="activity", ref=202),
                    SourceRef(kind="knowledge", ref=k_led_id),
                ],
            ),
        ],
        lookup_queries=[None, None, None, "Debate Cup", "Debate Cup"],
    )

    client, _ = _make_client(settings, session_factory, pair, fake_core, gateway)
    tok = _mint_core_jwt(pair, actor_id="u-chandra")
    led_payload = [
        {
            "group_id": "grp-led",
            "org_id": "org-cess",
            "name": "Code Sprint Group",
            "activity_ids": [101],
        }
    ]

    async with client:
        # 1. Led group knowledge answer: includes led group label, zero messageId/author_sub
        r1 = await client.post(
            "/v1/draft-reply",
            json={"message_text": "Can we submit in Java?", "led_groups": led_payload},
            headers={"Authorization": f"Bearer {tok}"},
        )
        assert r1.status_code == 200
        d1 = r1.json()
        assert d1["outcome"] == "answer"
        assert d1["can_save_to_knowledge"] is False
        assert len(d1["sources"]) == 1
        assert d1["sources"][0]["group_id"] == "grp-led"
        assert "Chandra" in d1["sources"][0]["label"]
        assert "source_message_id" not in d1["sources"][0]

        # Verify sibling group-wide item & other-org item were NEVER passed into model context!
        ctx1 = gateway.received_drafts[0]
        visible_ids = {k.id for k in [*ctx1.led_knowledge, *ctx1.org_knowledge]}
        assert k_led_id in visible_ids
        assert k_sib_act_id in visible_ids
        assert k_sib_private_id not in visible_ids
        assert k_other_org_id not in visible_ids

        # 2. Non-led sibling activity item: author & group name/id stripped!
        r2 = await client.post(
            "/v1/draft-reply",
            json={"message_text": "Will there be food?", "led_groups": led_payload},
            headers={"Authorization": f"Bearer {tok}"},
        )
        assert r2.status_code == 200
        d2 = r2.json()
        assert d2["outcome"] == "answer"
        assert d2["sources"][0]["group_id"] is None
        assert d2["sources"][0]["label"] == "Organizer note · Code Sprint 2026"
        assert "Shiva" not in d2["sources"][0]["label"]
        assert "grp-sibling" not in d2["sources"][0]["label"]

        # 3. Model attempting to cite other org's knowledge is deterministically rejected!
        r3 = await client.post(
            "/v1/draft-reply",
            json={"message_text": "What is Debate Cup dress code?", "led_groups": led_payload},
            headers={"Authorization": f"Bearer {tok}"},
        )
        assert r3.status_code == 200
        d3 = r3.json()
        assert d3["outcome"] == "unanswered"
        assert d3["draft_text"] is None
        assert d3["can_save_to_knowledge"] is True

        # 4. Lookup another org's published activity -> pure public-only!
        r4 = await client.post(
            "/v1/draft-reply",
            json={"message_text": "Who can join Debate Cup?", "led_groups": led_payload},
            headers={"Authorization": f"Bearer {tok}"},
        )
        assert r4.status_code == 200
        assert r4.headers.get("cache-control") == "no-store"
        d4 = r4.json()
        assert d4["outcome"] == "public-only"
        assert "For anything else, ask its organizers." in d4["draft_text"]
        assert all(s["kind"] == "activity" for s in d4["sources"])
        assert d4["can_save_to_knowledge"] is False
        # And lookup_activity returned ZERO knowledge for other org!
        assert gateway.lookup_results[-1][1][0].same_org_knowledge == []

        # 5. Mixed other-org activity + local knowledge -> fail-closed PUBLIC_UNKNOWN!
        r5 = await client.post(
            "/v1/draft-reply",
            json={"message_text": "Tell me Debate Cup details?", "led_groups": led_payload},
            headers={"Authorization": f"Bearer {tok}"},
        )
        assert r5.status_code == 200
        d5 = r5.json()
        assert d5["outcome"] == "public-only"
        assert "secret local org note" not in d5["draft_text"]
        assert "For anything else, ask its organizers." in d5["draft_text"]

        # Verify non-led sibling group_id is stripped from DraftReplyContext (never enters prompt!)
        assert all(k.group_id == "" for k in ctx1.org_knowledge)


async def test_draft_reply_conflict_confirming_pending_rate_limit_and_busy(
    settings: Settings,
    session_factory: async_sessionmaker[AsyncSession],
    core_keypair: tuple[KeyPair, Path],
) -> None:
    pair, _ = core_keypair
    async with session_factory() as session:
        async with session.begin():
            session.add(
                Group(
                    id="grp-1",
                    org_id="org-cess",
                    conversation_id=uuid4(),
                    agent_sub="org-cess-assistant",
                )
            )
            await session.flush()
            msg = ChatMessage(
                id=uuid4(),
                seq=2,
                sender="human:u-chandra",
                text="Room B201",
                created_at=T0 - timedelta(hours=1),
            )
            k_conf = await add_item(
                session,
                "grp-1",
                org_id="org-cess",
                activity_id=101,
                topic="venue",
                statement="Room B201",
                status="answer",
                source=msg,
                stated_at=msg.created_at,
            )
            await open_escalation(
                session,
                "grp-1",
                kind="conflict",
                message=msg,
                topic="venue",
                activity_id=101,
                asker_sub=None,
                knowledge_item_ids=[k_conf.id],
                conflict_details={"core_field": "venue", "core_value": "Hall A101"},
            )
            k_pend = await add_manual_item(
                session,
                "grp-1",
                org_id="org-cess",
                activity_id=101,
                topic="certificates",
                statement="Waiting on teacher approval.",
                status="pending",
                author_sub="u-chandra",
                stated_at=T0 - timedelta(minutes=30),
            )
            k_conf_id = k_conf.id
            k_pend_id = k_pend.id

    fake_core = FakeCore(now=T0)
    fake_core.add_activity(
        PublicActivity(id=101, org_id="org-cess", title="Code Sprint", status="PUBLISHED")
    )
    limited = settings.model_copy(
        update={"draft_reply_per_minute": 2, "draft_reply_max_concurrency": 1}
    )
    gateway = FakeGateway(
        drafts=[
            # Citing conflicted item -> deterministically forced to confirming!
            DraftReplyDecision(
                outcome=DraftOutcome.ANSWER,
                topic="venue",
                activity_id=101,
                draft_text="It's in Room B201.",
                sources=[SourceRef(kind="knowledge", ref=k_conf_id)],
            ),
            # Pending item -> undecided + can_save_to_knowledge=True
            DraftReplyDecision(
                outcome=DraftOutcome.UNDECIDED,
                topic="certificates",
                activity_id=101,
                draft_text=None,
                sources=[SourceRef(kind="knowledge", ref=k_pend_id)],
            ),
        ]
    )
    client, app = _make_client(limited, session_factory, pair, fake_core, gateway)
    tok = _mint_core_jwt(pair, actor_id="u-chandra")
    led_payload = [
        {"group_id": "grp-1", "org_id": "org-cess", "name": "Code Sprint", "activity_ids": [101]}
    ]

    async with client:
        # 1. Conflicted item forced to confirming
        r1 = await client.post(
            "/v1/draft-reply",
            json={"message_text": "Where is it held?", "led_groups": led_payload},
            headers={"Authorization": f"Bearer {tok}"},
        )
        assert r1.status_code == 200
        assert r1.json()["outcome"] == "confirming"
        assert r1.json()["draft_text"] is None
        assert r1.json()["can_save_to_knowledge"] is False

        # 2. Pending item -> undecided with default draft text
        r2 = await client.post(
            "/v1/draft-reply",
            json={
                "message_text": "When do we get certificates?",
                "led_groups": led_payload,
                "activity_id": 999999,  # Nonexistent hint -> no oracle, still succeeds!
            },
            headers={"Authorization": f"Bearer {tok}"},
        )
        assert r2.status_code == 200
        assert r2.json()["outcome"] == "undecided"
        assert r2.json()["draft_text"]
        assert r2.json()["can_save_to_knowledge"] is True

        # 3. 3rd request within 60s -> 429 rate_limited
        r3 = await client.post(
            "/v1/draft-reply",
            json={"message_text": "Another question?", "led_groups": led_payload},
            headers={"Authorization": f"Bearer {tok}"},
        )
        assert r3.status_code == 429
        assert r3.json() == {"error": "rate_limited"}

        # 4. Concurrency cap -> 503 assistant_busy for another leader (does not burn rate limit!)
        other_tok = _mint_core_jwt(pair, actor_id="u-other-leader")
        app.state.draft_in_flight = 1  # type: ignore[attr-defined]
        r4 = await client.post(
            "/v1/draft-reply",
            json={"message_text": "Busy test?", "led_groups": led_payload},
            headers={"Authorization": f"Bearer {other_tok}"},
        )
        assert r4.status_code == 503
        assert r4.headers.get("cache-control") == "no-store"
        assert r4.json() == {"error": "assistant_busy"}

    # Confirm zero escalations or runs were mutated/created by draft-reply
    async with session_factory() as session:
        assert list((await session.execute(select(Run))).scalars().all()) == []
        escs = list((await session.execute(select(Escalation))).scalars().all())
        assert len(escs) == 1


async def test_draft_reply_partial_unsynced_pending_in_answer_and_limiter_eviction(
    settings: Settings,
    session_factory: async_sessionmaker[AsyncSession],
    core_keypair: tuple[KeyPair, Path],
) -> None:
    from campusly_ai.api.draft_reply import ActorRateLimiter

    pair, _ = core_keypair
    async with session_factory() as session:
        async with session.begin():
            session.add(
                Group(
                    id="grp-synced",
                    org_id="org-1",
                    conversation_id=uuid4(),
                    agent_sub="org-1-assistant",
                )
            )
            await session.flush()
            k_pend = await add_manual_item(
                session,
                "grp-synced",
                org_id="org-1",
                activity_id=101,
                topic="certificates",
                statement="Waiting on teacher.",
                status="pending",
                author_sub="u-lead",
                stated_at=T0,
            )
            k_pend_id = k_pend.id

    fake_core = FakeCore(now=T0)
    fake_core.add_activity(
        PublicActivity(id=101, org_id="org-1", title="Code Sprint", status="PUBLISHED")
    )
    gateway = FakeGateway(
        drafts=[
            # Model returns ANSWER citing a pending item -> forced to UNDECIDED!
            DraftReplyDecision(
                outcome=DraftOutcome.ANSWER,
                topic="certificates",
                activity_id=101,
                draft_text="Certificates are confirmed.",
                sources=[SourceRef(kind="knowledge", ref=k_pend_id)],
            )
        ]
    )
    client, _ = _make_client(settings, session_factory, pair, fake_core, gateway)
    tok = _mint_core_jwt(pair, actor_id="u-lead")

    async with client:
        # Partial unsynced led_groups -> fail-closed 409 group_not_synced!
        r_partial = await client.post(
            "/v1/draft-reply",
            json={
                "message_text": "Question?",
                "led_groups": [
                    {"group_id": "grp-synced", "org_id": "org-1", "name": "G1", "activity_ids": []},
                    {
                        "group_id": "grp-unsynced",
                        "org_id": "org-1",
                        "name": "G2",
                        "activity_ids": [],
                    },
                ],
            },
            headers={"Authorization": f"Bearer {tok}"},
        )
        assert r_partial.status_code == 409
        assert r_partial.json() == {"error": "group_not_synced"}
        assert r_partial.headers.get("cache-control") == "no-store"

        # Duplicate group_id -> 422
        r_dup = await client.post(
            "/v1/draft-reply",
            json={
                "message_text": "Question?",
                "led_groups": [
                    {"group_id": "grp-synced", "org_id": "org-1", "name": "G1", "activity_ids": []},
                    {"group_id": "grp-synced", "org_id": "org-1", "name": "G1", "activity_ids": []},
                ],
            },
            headers={"Authorization": f"Bearer {tok}"},
        )
        assert r_dup.status_code == 422

        # ANSWER citing pending item -> forced to UNDECIDED!
        r_pend = await client.post(
            "/v1/draft-reply",
            json={
                "message_text": "When are certificates?",
                "led_groups": [
                    {
                        "group_id": "grp-synced",
                        "org_id": "org-1",
                        "name": "G1",
                        "activity_ids": [101],
                    }
                ],
            },
            headers={"Authorization": f"Bearer {tok}"},
        )
        assert r_pend.status_code == 200
        assert r_pend.json()["outcome"] == "undecided"
        assert r_pend.json()["can_save_to_knowledge"] is True

    # ActorRateLimiter evicts stale actors after window expires
    limiter = ActorRateLimiter(window_seconds=60)
    assert limiter.allow("u-ephemeral", now=T0, limit=5) is True
    assert "u-ephemeral" in limiter._hits  # noqa: SLF001
    assert limiter.allow("u-other", now=T0 + timedelta(seconds=65), limit=5) is True
    assert "u-ephemeral" not in limiter._hits  # noqa: SLF001


async def test_draft_reply_fails_closed_when_participating_or_sibling_group_needs_resync(
    session_factory: async_sessionmaker[AsyncSession],
    tmp_path: Path,
) -> None:
    """Fail closed with 503 draft_unavailable whenever a led group or same-org sibling group
    has needs_resync=True (including mid-request flip), without blocking unrelated orgs."""
    from sqlalchemy import update

    pair = generate_keypair("core-k1")
    settings = Settings(
        database_url="postgresql+asyncpg://x:x@localhost/x",
        ai_jwt_private_key_path=tmp_path / "ai.pem",
        core_jwt_public_keys_dir=tmp_path,
        draft_reply_per_minute=20,
    )

    async with session_factory() as session:
        async with session.begin():
            session.add_all(
                [
                    Group(
                        id="grp-led",
                        org_id="org-1",
                        conversation_id=uuid4(),
                        agent_sub="org-1-assistant",
                        mode="auto",
                        needs_resync=True,
                        created_at=T0,
                    ),
                    Group(
                        id="grp-sibling",
                        org_id="org-1",
                        conversation_id=uuid4(),
                        agent_sub="org-1-assistant",
                        mode="auto",
                        needs_resync=False,
                        created_at=T0,
                    ),
                    Group(
                        id="grp-other-org",
                        org_id="org-2",
                        conversation_id=uuid4(),
                        agent_sub="org-2-assistant",
                        mode="auto",
                        needs_resync=True,
                        created_at=T0,
                    ),
                ]
            )
            await session.flush()
            sib_msg = ChatMessage(
                id=uuid4(),
                seq=5,
                sender="human:u-other-lead",
                text="Soon-to-be-retracted statement.",
                created_at=T0,
            )
            k_sib = await add_item(
                session,
                "grp-sibling",
                org_id="org-1",
                activity_id=101,
                topic="rule",
                statement="Soon-to-be-retracted statement.",
                status="answer",
                source=sib_msg,
                stated_at=T0,
            )
            k_sib_id = k_sib.id

    fake_core = FakeCore(now=T0)
    fake_core.add_activity(
        PublicActivity(id=101, org_id="org-1", title="Code Sprint", status="PUBLISHED")
    )
    gateway = FakeGateway(
        drafts=[
            DraftReplyDecision(
                outcome=DraftOutcome.ANSWER,
                topic="rule",
                activity_id=101,
                draft_text="Grounded answer.",
                sources=[SourceRef(kind="knowledge", ref=k_sib_id)],
            ),
            DraftReplyDecision(
                outcome=DraftOutcome.ANSWER,
                topic="rule",
                activity_id=101,
                draft_text="Grounded answer after resync.",
                sources=[SourceRef(kind="knowledge", ref=k_sib_id)],
            ),
        ]
    )
    client, _ = _make_client(settings, session_factory, pair, fake_core, gateway)
    tok = _mint_core_jwt(pair, actor_id="u-lead")
    req_body = {
        "message_text": "What is the rule?",
        "led_groups": [
            {"group_id": "grp-led", "org_id": "org-1", "name": "Led Room", "activity_ids": [101]}
        ],
    }

    async with client:
        # 1. Claimed led group has needs_resync=True -> 503 draft_unavailable, zero LLM calls!
        r1 = await client.post(
            "/v1/draft-reply",
            json=req_body,
            headers={"Authorization": f"Bearer {tok}"},
        )
        assert r1.status_code == 503
        assert r1.json() == {"error": "draft_unavailable"}
        assert r1.headers.get("cache-control") == "no-store"
        assert len(gateway.received_drafts) == 0

        # 2. Led group caught up, but same-org sibling group still has needs_resync=True -> 503!
        async with session_factory() as session:
            async with session.begin():
                await session.execute(
                    update(Group).where(Group.id == "grp-led").values(needs_resync=False)
                )
                await session.execute(
                    update(Group).where(Group.id == "grp-sibling").values(needs_resync=True)
                )
        r2 = await client.post(
            "/v1/draft-reply",
            json=req_body,
            headers={"Authorization": f"Bearer {tok}"},
        )
        assert r2.status_code == 503
        assert r2.json() == {"error": "draft_unavailable"}
        assert r2.headers.get("cache-control") == "no-store"
        assert len(gateway.received_drafts) == 0

        # 3. Same-org groups caught up while unrelated org-2 still has needs_resync=True -> 200 OK!
        async with session_factory() as session:
            async with session.begin():
                await session.execute(
                    update(Group).where(Group.id == "grp-sibling").values(needs_resync=False)
                )
        r3 = await client.post(
            "/v1/draft-reply",
            json=req_body,
            headers={"Authorization": f"Bearer {tok}"},
        )
        assert r3.status_code == 200
        assert r3.json()["outcome"] == "answer"
        assert len(gateway.received_drafts) == 1

    # 4. Mid-request TOCTOU: needs_resync flips to True during Core public_activity fetch -> 503!
    class _FlippingCoreClient(CoreClient):
        async def public_activity(self, activity_id: int) -> PublicActivity | None:
            async with session_factory() as session:
                async with session.begin():
                    await session.execute(
                        update(Group).where(Group.id == "grp-led").values(needs_resync=True)
                    )
            return await super().public_activity(activity_id)

    flipping_core = _FlippingCoreClient(
        httpx.AsyncClient(transport=fake_core.transport),
        "http://core.test",
        lambda scopes: " ".join(scopes),
    )
    app_toctou = create_app(
        settings,
        session_factory=session_factory,
        core_keys={pair.kid: pair.public_key},
        clock=lambda: T0,
        core_client=flipping_core,
        model_gateway=gateway,
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app_toctou), base_url="http://ai.test"
    ) as toctou_client:
        r4 = await toctou_client.post(
            "/v1/draft-reply",
            json=req_body,
            headers={"Authorization": f"Bearer {tok}"},
        )
        assert r4.status_code == 503
        assert r4.json() == {"error": "draft_unavailable"}
        assert r4.headers.get("cache-control") == "no-store"
        assert len(gateway.received_drafts) == 1  # Zero extra LLM call!

    # 5. Once needs_resync clears back to False, draft succeeds cleanly again!
    async with session_factory() as session:
        async with session.begin():
            await session.execute(
                update(Group).where(Group.id == "grp-led").values(needs_resync=False)
            )
    client_after, _ = _make_client(settings, session_factory, pair, fake_core, gateway)
    async with client_after:
        r5 = await client_after.post(
            "/v1/draft-reply",
            json=req_body,
            headers={"Authorization": f"Bearer {tok}"},
        )
        assert r5.status_code == 200
        assert r5.json()["outcome"] == "answer"
        assert len(gateway.received_drafts) == 2
