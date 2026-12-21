"""Tests for frozen Schema v6 (F8) MessagingClient and FakeMessaging."""

from __future__ import annotations

from uuid import uuid4

import httpx
import pytest

from campusly_ai.messaging.client import (
    MessagingClient,
    MessagingConflict,
    MessagingCursorExpired,
    MessagingLeaseLost,
    MessagingNotQuarantined,
    MessagingRetryable,
    MessagingScopeDenied,
    MessagingUnavailable,
)
from campusly_ai.messaging.models import (
    EVENT_MESSAGE_CREATED,
    EVENT_MESSAGE_REDACTED,
    AckItem,
    Principal,
    validate_metadata,
)
from tests.fakes.messaging import FakeMessaging


def _client(fake: FakeMessaging, token: str = "agent:bot-1") -> MessagingClient:
    async def get_tok() -> str:
        return token

    return MessagingClient(
        httpx.AsyncClient(transport=fake.transport),
        "http://messaging.test",
        get_tok,
    )


async def test_history_and_send_with_reply_to_seq_mentions_metadata() -> None:
    fake = FakeMessaging()
    conv = uuid4()
    fake.add_group(conv, {"human:u1", "agent:bot-1"})
    q = fake.post(conv, "human:u1", "Do we need a laptop?")
    client = _client(fake, "agent:bot-1")

    meta = {
        "v": 1,
        "outcome": "answer",
        "headline": "Answer",
        "body": "Yes, bring a laptop with Python 3.",
        "sources": [{"label": "From the activity page", "activityId": 42}],
        "suggestions": [],
    }
    sent = await client.send(
        conv,
        client_key="q-1",
        text="Yes, bring a laptop with Python 3.",
        reply_to_seq=q.seq,
        mentions=[Principal(kind="human", sub="u1")],
        metadata=meta,
    )
    assert sent.reply_to_seq == q.seq
    assert sent.mentions == ["human:u1"]
    assert sent.metadata == meta

    # Idempotent replay with same client_key returns same message
    replay = await client.send(
        conv,
        client_key="q-1",
        text="Yes, bring a laptop with Python 3.",
        reply_to_seq=q.seq,
        mentions=[Principal(kind="human", sub="u1")],
        metadata=meta,
    )
    assert replay.id == sent.id

    # Changed text under same client_key -> 409 key_conflict
    with pytest.raises(MessagingConflict):
        await client.send(conv, client_key="q-1", text="Changed text")

    hist = await client.history(conv, after=0, limit=50)
    assert hist.last_seq == 2
    assert [m.seq for m in hist.messages] == [1, 2]


async def test_redacted_tombstone_and_validation_guards() -> None:
    fake = FakeMessaging()
    conv = uuid4()
    fake.add_group(conv, {"human:u1", "agent:bot-1"})
    m = fake.post(conv, "human:u1", "Temporary text")
    tomb = fake.redact(conv, m.seq)
    assert tomb.is_redacted and tomb.text is None and tomb.reply_to_seq is None

    client = _client(fake, "agent:bot-1")
    with pytest.raises(ValueError, match="8192"):
        await client.send(conv, client_key="k1", text="x" * 8193)
    with pytest.raises(ValueError, match="client_key"):
        await client.send(conv, client_key="bad key", text="hi")
    with pytest.raises(ValueError, match="floats"):
        validate_metadata({"score": 0.95})
    with pytest.raises(ValueError, match="mutually exclusive"):
        await client.history(conv, after=0, before=2)


async def test_non_member_unavailable_and_503_retryable() -> None:
    fake = FakeMessaging()
    conv = uuid4()
    fake.add_group(conv, {"human:u1"})
    client = _client(fake, "agent:outsider")
    with pytest.raises(MessagingUnavailable):
        await client.history(conv, after=0)

    fake.fail_next(503)
    with pytest.raises(MessagingRetryable):
        await client.history(conv, after=0)


async def test_f8_subscription_lifecycle_and_agent_only_scope() -> None:
    fake = FakeMessaging()
    conv1, conv2 = uuid4(), uuid4()
    fake.add_group(conv1, {"human:u1", "agent:org-cess"})
    fake.add_group(conv2, {"human:u2", "agent:org-cess"})

    # Non-agent token always gets 403 scope_denied even with events:consume
    human_client = _client(fake, "human:u1|events:consume history")
    with pytest.raises(MessagingScopeDenied):
        await human_client.create_subscription()

    service_client = _client(fake, "service:core|events:consume")
    with pytest.raises(MessagingScopeDenied):
        await service_client.create_subscription()

    agent = _client(fake, "agent:org-cess")
    sub, created = await agent.create_subscription(start_mode="head")
    assert created is True
    assert sub.principal == "agent:org-cess"

    # Idempotent replay returns 200 (created=False) with same id
    sub_replay, created2 = await agent.create_subscription(start_mode="head")
    assert created2 is False and sub_replay.id == sub.id

    # Mismatched config -> 409 key_conflict
    with pytest.raises(MessagingConflict):
        await agent.create_subscription(start_mode="join_floor")

    subs = await agent.list_subscriptions()
    assert len(subs) == 1 and subs[0].id == sub.id

    # Post 2 messages in conv1 and 1 in conv2 -> strict per-conversation FIFO leases 1 per room!
    m1 = fake.post(conv1, "human:u1", "First in room 1?")
    m2 = fake.post(conv1, "human:u1", "Second in room 1?")
    m3 = fake.post(conv2, "human:u2", "First in room 2?")

    leased = await agent.lease(sub.id, limit=10)
    assert len(leased.deliveries) == 2
    assert {(d.conversation_id, d.seq) for d in leased.deliveries} == {
        (conv1, m1.seq),
        (conv2, m3.seq),
    }

    # Extend lease on first delivery, then ack both
    d1 = leased.deliveries[0]
    ext = await agent.extend(sub.id, event_id=d1.event_id, lease_token=d1.lease_token)
    assert ext.event_id == d1.event_id

    ack_resp = await agent.ack(
        sub.id,
        [AckItem(event_id=d.event_id, lease_token=d.lease_token) for d in leased.deliveries],
    )
    assert all(r.status == "acked" for r in ack_resp.results)

    # Idempotent ack replay returns already_acked
    ack_replay = await agent.ack(
        sub.id, [AckItem(event_id=d1.event_id, lease_token=d1.lease_token)]
    )
    assert ack_replay.results[0].status == "already_acked"

    # Now m2 unlocks in conv1!
    leased2 = await agent.lease(sub.id, limit=10)
    assert len(leased2.deliveries) == 1
    assert leased2.deliveries[0].message is not None
    assert leased2.deliveries[0].message.id == m2.id
    assert leased2.deliveries[0].event_type == EVENT_MESSAGE_CREATED

    # Nack quarantine -> list quarantine -> requeue -> lease again
    d2 = leased2.deliveries[0]
    nack = await agent.nack(
        sub.id,
        event_id=d2.event_id,
        lease_token=d2.lease_token,
        action="quarantine",
        error_code="bad_payload",
    )
    assert nack.state == "quarantined"

    # Stale lease token -> 409 lease_lost
    with pytest.raises(MessagingLeaseLost):
        await agent.extend(sub.id, event_id=d2.event_id, lease_token=d2.lease_token)

    qpage = await agent.list_quarantine(sub.id)
    assert len(qpage.items) == 1 and qpage.items[0].event_id == d2.event_id

    await agent.requeue(sub.id, d2.event_id)
    with pytest.raises(MessagingNotQuarantined):
        await agent.requeue(sub.id, d2.event_id)

    leased3 = await agent.lease(sub.id, limit=10)
    assert len(leased3.deliveries) == 1 and leased3.deliveries[0].attempt_count == 1
    d3 = leased3.deliveries[0]
    await agent.ack(sub.id, [AckItem(event_id=d3.event_id, lease_token=d3.lease_token)])

    # Redact m2 -> live tombstone hydrated on message.redacted.v1
    fake.redact(conv1, m2.seq)
    leased_red = await agent.lease(sub.id, limit=10)
    assert len(leased_red.deliveries) == 1
    assert leased_red.deliveries[0].event_type == EVENT_MESSAGE_REDACTED
    assert leased_red.deliveries[0].message is not None
    assert leased_red.deliveries[0].message.is_redacted

    # Cursor expiration (410) still allows ack of in-flight lease, then explicit reset
    fake.post(conv1, "human:u1", "Trigger event for trim")
    fake.trim_events(999)
    with pytest.raises(MessagingCursorExpired):
        await agent.lease(sub.id, limit=10)

    # In-flight ack still succeeds while cursor expired!
    ack_expired = await agent.ack(
        sub.id,
        [
            AckItem(
                event_id=leased_red.deliveries[0].event_id,
                lease_token=leased_red.deliveries[0].lease_token,
            )
        ],
    )
    assert ack_expired.results[0].status == "acked"

    info = await agent.get_subscription(sub.id)
    assert info.cursor_expired is True

    reset = await agent.reset_subscription(sub.id, start_mode="head")
    assert reset.cursor_expired is False

    await agent.delete_subscription(sub.id)
    assert await agent.list_subscriptions() == []
