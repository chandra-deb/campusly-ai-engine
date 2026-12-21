"""End-to-end F8 durable consumption question loop test across two same-org groups."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

import httpx
import jwt
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from campusly_ai.agents import copy as assistant_copy
from campusly_ai.agents.decisions import (
    AnswerDecision,
    KnowledgeChange,
    KnowledgeDecision,
    Outcome,
    SourceRef,
)
from campusly_ai.api.app import create_app
from campusly_ai.auth.core_tokens import CORE_TO_AI_AUDIENCE
from campusly_ai.core.client import CoreClient
from campusly_ai.core.credentials import AgentTokenCache
from campusly_ai.core.models import GroupContext, Leader, PublicActivity
from campusly_ai.deps import Deps
from campusly_ai.intake.f8_consumer import F8Consumer
from campusly_ai.settings import Settings
from campusly_ai.worker import tick
from tests.fakes.core import FakeCore
from tests.fakes.messaging import FakeMessaging
from tests.fakes.model import FakeGateway
from tests.keys import KeyPair

T0 = datetime(2026, 12, 22, 10, 0, 0, tzinfo=UTC)


def _core_jwt(pair: KeyPair) -> str:
    iat = int(T0.timestamp())
    return jwt.encode(
        {
            "iss": "campusly-core",
            "aud": CORE_TO_AI_AUDIENCE,
            "iat": iat,
            "exp": iat + 300,
            "scope": "groups:write",
        },
        pair.private_key,
        algorithm="EdDSA",
        headers={"kid": pair.kid},
    )


async def test_question_loop_end_to_end_on_f8(
    settings: Settings,
    session_factory: async_sessionmaker[AsyncSession],
    core_keypair: tuple[KeyPair, Path],
) -> None:
    pair, _ = core_keypair
    fake_core = FakeCore(now=T0)
    fake_msg = FakeMessaging(now=T0)

    conv_sprint = uuid4()
    conv_cess = uuid4()
    agent_sub = "org-cess-assistant"

    # Multi-room agent principal joined to both CESS groups
    fake_msg.add_group(conv_sprint, {"human:u1", "human:chandra", f"agent:{agent_sub}"})
    fake_msg.add_group(conv_cess, {"human:u2", "human:chandra", f"agent:{agent_sub}"})

    # Register both groups via Core -> AI API
    app = create_app(settings, session_factory=session_factory, clock=lambda: T0)
    headers = {"Authorization": f"Bearer {_core_jwt(pair)}"}
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://api.test") as api:
        r1 = await api.put(
            "/v1/groups/grp-code-sprint",
            json={
                "org_id": "org-cess",
                "conversation_id": str(conv_sprint),
                "agent_sub": agent_sub,
                "agent_joined_seq": 0,
                "mode": "auto",
            },
            headers=headers,
        )
        r2 = await api.put(
            "/v1/groups/grp-cess-members",
            json={
                "org_id": "org-cess",
                "conversation_id": str(conv_cess),
                "agent_sub": agent_sub,
                "agent_joined_seq": 0,
                "mode": "auto",
            },
            headers=headers,
        )
    assert r1.status_code == 204 and r2.status_code == 204

    fake_core.add_group(
        GroupContext(
            group_id="grp-code-sprint",
            org_id="org-cess",
            conversation_id=conv_sprint,
            leaders=[Leader(sub="chandra", name="Chandra")],
            activity_ids=[101],
        )
    )
    fake_core.add_group(
        GroupContext(
            group_id="grp-cess-members",
            org_id="org-cess",
            conversation_id=conv_cess,
            leaders=[Leader(sub="chandra", name="Chandra")],
            activity_ids=[101],
        )
    )
    fake_core.add_activity(
        PublicActivity(
            id=101,
            org_id="org-cess",
            title="Code Sprint 2026",
            description="Bring a laptop with Python 3.",
            status="PUBLISHED",
        )
    )
    fake_core.names.update({"u1": "Aisha", "u2": "Rohan"})

    gw = FakeGateway(
        answers=[
            AnswerDecision(
                outcome=Outcome.ANSWER,
                topic="laptop",
                activity_id=101,
                reply_text="Yes — bring a laptop with Python 3 installed.",
                sources=[SourceRef(kind="activity", ref=101)],
            ),
            AnswerDecision(outcome=Outcome.PERSONAL_STATUS, topic="registration"),
            AnswerDecision(outcome=Outcome.PASSED_ON, topic="java", activity_id=101),
            AnswerDecision(
                outcome=Outcome.ANSWER,
                topic="java",
                activity_id=101,
                reply_text="Java is fine for Code Sprint.",
                sources=[SourceRef(kind="knowledge", ref=1)],
            ),
        ],
        knowledge=[
            KnowledgeDecision(
                changes=[
                    KnowledgeChange(
                        action="add",
                        topic="java",
                        statement="Java is fine",
                        status="answer",
                        activity_id=101,
                    )
                ]
            )
        ],
    )

    core_client = CoreClient(
        httpx.AsyncClient(transport=fake_core.transport),
        "http://core.test",
        lambda scopes: " ".join(scopes),
    )
    deps = Deps(
        settings=settings.model_copy(update={"intake_transport": "f8"}),
        session_factory=session_factory,
        core=core_client,
        tokens=AgentTokenCache(core_client.agent_credential),
        http=httpx.AsyncClient(transport=fake_msg.transport),
        gateway=gw,
        clock=lambda: fake_msg.now,
    )
    consumer = F8Consumer()
    # Initialize F8 subscription at head before student messages arrive
    await consumer.ensure_subscription(agent_sub, deps)

    # 1. Student asks "do we need a laptop?" -> ANSWER with activity metadata
    q1 = fake_msg.post(conv_sprint, "human:u1", "do we need a laptop?")
    await tick(deps, now=fake_msg.now, f8_consumer=consumer)
    fake_msg.advance_time(2)
    await tick(deps, now=fake_msg.now, f8_consumer=consumer)

    sprint_msgs = fake_msg.messages(conv_sprint)
    assert len(sprint_msgs) == 2
    assert sprint_msgs[1].reply_to_seq == q1.seq
    assert sprint_msgs[1].metadata is not None
    assert sprint_msgs[1].metadata["outcome"] == "answer"

    # 2. Student asks "am I registered?" -> PERSONAL_STATUS
    q2 = fake_msg.post(conv_sprint, "human:u1", "am I registered?")
    await tick(deps, now=fake_msg.now, f8_consumer=consumer)
    fake_msg.advance_time(5)
    await tick(deps, now=fake_msg.now, f8_consumer=consumer)

    sprint_msgs = fake_msg.messages(conv_sprint)
    assert sprint_msgs[-1].reply_to_seq == q2.seq
    assert sprint_msgs[-1].text == assistant_copy.PERSONAL_STATUS
    assert sprint_msgs[-1].metadata is not None
    assert sprint_msgs[-1].metadata["outcome"] == "personal-status"

    # 3. Student asks "can we submit in Java?" -> PASSED_ON + 1 notification
    q3 = fake_msg.post(conv_sprint, "human:u1", "can we submit in Java?")
    await tick(deps, now=fake_msg.now, f8_consumer=consumer)
    fake_msg.advance_time(2)
    await tick(deps, now=fake_msg.now, f8_consumer=consumer)

    assert len(fake_core.notifications) == 1
    assert fake_msg.messages(conv_sprint)[-1].text == assistant_copy.PASSED_ON

    # 4. Leader replies "Java is fine" -> escalation closes silently, knowledge remembered
    fake_msg.post(conv_sprint, "human:chandra", "Java is fine", reply_to_seq=q3.seq)
    count_before_leader = len(fake_msg.messages(conv_sprint))
    await tick(deps, now=fake_msg.now, f8_consumer=consumer)
    # Zero closed-loop assistant reply posted!
    assert len(fake_msg.messages(conv_sprint)) == count_before_leader

    # 5. Sibling group in same org asks about Code Sprint -> answered from org knowledge!
    q4 = fake_msg.post(conv_cess, "human:u2", "is Java allowed for Code Sprint?")
    await tick(deps, now=fake_msg.now, f8_consumer=consumer)
    fake_msg.advance_time(2)
    await tick(deps, now=fake_msg.now, f8_consumer=consumer)

    cess_msgs = fake_msg.messages(conv_cess)
    assert len(cess_msgs) == 2
    assert cess_msgs[1].reply_to_seq == q4.seq
    assert cess_msgs[1].text == "Java is fine for Code Sprint."
    assert cess_msgs[1].metadata is not None
    assert cess_msgs[1].metadata["outcome"] == "answer"
    # Same-org cross-group source citation NEVER leaks foreign room's messageId!
    assert "messageId" not in cess_msgs[1].metadata["sources"][0]
    assert "Chandra" in cess_msgs[1].metadata["sources"][0]["label"]
    assert len(fake_core.notifications) == 1
