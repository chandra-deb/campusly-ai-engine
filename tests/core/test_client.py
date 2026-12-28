"""Tests for CoreClient, AgentTokenCache (keyed by agent_sub), and FakeCore."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from uuid import uuid4

import httpx
import pytest

from campusly_ai.auth.ai_tokens import sign_ai_token
from campusly_ai.core.client import CoreClient, CoreContractError, CoreUnavailable
from campusly_ai.core.credentials import AgentTokenCache
from campusly_ai.core.models import GroupContext, Leader, PublicActivity, PublicRelatedRole
from tests.fakes.core import FakeCore
from tests.keys import generate_keypair

T0 = datetime(2026, 12, 22, 10, 0, 0, tzinfo=UTC)


def _setup() -> tuple[FakeCore, CoreClient]:
    pair = generate_keypair("ai-k1")
    fake = FakeCore(ai_public_key=pair.public_key, now=T0)

    def sign(scopes: frozenset[str]) -> str:
        return sign_ai_token(
            private_key=pair.private_key,
            kid=pair.kid,
            issuer="campusly-ai",
            scopes=scopes,
            now=fake.now,
        )

    client = CoreClient(httpx.AsyncClient(transport=fake.transport), "http://core.test", sign)
    return fake, client


async def test_core_client_methods_and_narrow_scopes() -> None:
    fake, client = _setup()
    conv = uuid4()
    fake.add_group(
        GroupContext(
            group_id="grp-1",
            org_id="org-cess",
            conversation_id=conv,
            leaders=[Leader(sub="u-chandra", name="Chandra")],
            activity_ids=[101, 102],
        )
    )
    fake.add_activity(
        PublicActivity(
            id=101,
            org_id="org-cess",
            title="Code Sprint 2026",
            description="Bring a laptop with Python 3.",
            status="PUBLISHED",
        )
    )
    fake.add_activity(
        PublicActivity(id=102, org_id="org-cess", title="Draft Activity", status="DRAFT"),
        published=False,
    )
    fake.names["u-student"] = "Radha"

    grp = await client.group_context("grp-1")
    assert grp is not None and grp.org_id == "org-cess"

    pub = await client.public_activity(101)
    assert pub is not None and pub.title == "Code Sprint 2026"
    assert await client.public_activity(102) is None  # unpublished -> None

    found = await client.search_activities("code sprint")
    assert [a.id for a in found] == [101]

    names = await client.user_names(["u-chandra", "u-student", "u-missing"])
    assert names == {"u-chandra": "Chandra", "u-student": "Radha"}

    await client.notify_leaders(
        "grp-1",
        kind="escalation",
        message_id=uuid4(),
        summary="Java allowed?",
        idempotency_key="esc-1",
    )
    assert len(fake.notifications) == 1

    cred = await client.agent_credential("org-cess-assistant")
    assert cred.token == "agent:org-cess-assistant"

    # Each call sent only its single narrow scope!
    assert [scopes for _, scopes in fake.recorded_scopes] == [
        frozenset({"groups:read"}),
        frozenset({"activities:read"}),
        frozenset({"activities:read"}),
        frozenset({"activities:read"}),
        frozenset({"users:names"}),
        frozenset({"leaders:notify"}),
        frozenset({"agents:credential"}),
    ]


async def test_extra_field_triggers_contract_error() -> None:
    fake, client = _setup()
    fake.add_activity(
        PublicActivity(id=201, org_id="org-cess", title="Leaked", status="PUBLISHED"),
        extra_fields={"reviewer_emails": ["secret@example.edu"]},
    )
    with pytest.raises(CoreContractError):
        await client.public_activity(201)


async def test_public_activity_accepts_related_roles_and_forbids_role_extras() -> None:
    fake, client = _setup()
    fake.add_activity(
        PublicActivity(
            id=301,
            org_id="org-cess",
            title="Annual Hackathon",
            status="PUBLISHED",
            parent_activity_id=None,
            role_label="Team Participant",
            related_roles=[
                PublicRelatedRole(
                    id=301,
                    role_label="Team Participant",
                    status="PUBLISHED",
                    entry_mode="REGISTERED",
                    registration_mode="TEAM",
                    max_teams=20,
                    confirmed_team_count=8,
                    has_waitlist=True,
                    eligible_session_ids=[11, 12],
                ),
                PublicRelatedRole(
                    id=302,
                    role_label="Audience",
                    status="PUBLISHED",
                    entry_mode="WALK_IN",
                    registration_mode="INDIVIDUAL",
                    eligible_session_ids=[12],
                ),
            ],
        )
    )
    pub = await client.public_activity(301)
    assert pub is not None
    assert pub.parent_activity_id is None
    assert pub.role_label == "Team Participant"
    assert [r.role_label for r in pub.related_roles] == ["Team Participant", "Audience"]
    assert pub.related_roles[1].entry_mode == "WALK_IN"

    # Backward compatibility: legacy payload without the three new keys still validates cleanly.
    legacy = PublicActivity.model_validate(
        {"id": 303, "org_id": "org-cess", "title": "Legacy Event", "status": "PUBLISHED"}
    )
    assert legacy.parent_activity_id is None
    assert legacy.role_label is None
    assert legacy.related_roles == []

    # Nested extra fields inside related_roles must still fail closed (`extra="forbid"`).
    fake.add_activity(
        PublicActivity(id=304, org_id="org-cess", title="Bad Role", status="PUBLISHED"),
        extra_fields={
            "related_roles": [
                {
                    "id": 304,
                    "role_label": "Participant",
                    "status": "PUBLISHED",
                    "entry_mode": "REGISTERED",
                    "registration_mode": "INDIVIDUAL",
                    "reviewer_emails": ["leak@example.edu"],
                }
            ]
        },
    )
    with pytest.raises(CoreContractError):
        await client.public_activity(304)


async def test_503_is_core_unavailable() -> None:
    fake, client = _setup()
    fake.fail_next(503)
    with pytest.raises(CoreUnavailable):
        await client.group_context("grp-1")


async def test_agent_token_cache_keyed_by_agent_sub_renews_near_expiry() -> None:
    fake, client = _setup()
    cache = AgentTokenCache(client.agent_credential)

    t1 = await cache.token("org-cess", now=T0)
    t2 = await cache.token("org-cess", now=T0 + timedelta(seconds=100))
    assert t1 == t2 == "agent:org-cess"
    # Only 1 credential call so far
    assert len(fake.recorded_scopes) == 1

    # Within 60s of expiry (TTL=300s -> at +250s only 50s remain) -> renews
    await cache.token("org-cess", now=T0 + timedelta(seconds=250))
    assert len(fake.recorded_scopes) == 2

    # Different agent_sub fetches independently
    t_other = await cache.token("org-debate", now=T0 + timedelta(seconds=250))
    assert t_other == "agent:org-debate"
    assert len(fake.recorded_scopes) == 3
