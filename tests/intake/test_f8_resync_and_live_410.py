"""Tests for F8 410 cursor_expired recovery invariants and real campusly-messaging E2E."""

from __future__ import annotations

import asyncio
import base64
import json
import os
import shutil
import socket
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID, uuid4

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from sqlalchemy import select, text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from campusly_ai.auth.dev_messaging_tokens import DevMessagingTokenMinter
from campusly_ai.core.client import CoreClient
from campusly_ai.core.credentials import AgentTokenCache, dev_minter_provider
from campusly_ai.core.models import GroupContext, Leader, PublicActivity
from campusly_ai.db.models import Group, Run
from campusly_ai.deps import Deps
from campusly_ai.intake.f8_consumer import F8Consumer
from campusly_ai.knowledge.store import active_items, add_item
from campusly_ai.messaging.client import MessagingClient
from campusly_ai.settings import Settings
from tests.fakes.core import FakeCore
from tests.fakes.messaging import FakeMessaging
from tests.fakes.model import FakeGateway
from tests.keys import generate_keypair

T0 = datetime(2026, 12, 22, 15, 0, 0, tzinfo=UTC)


def _locate_messaging_repo() -> Path | None:
    env_path = os.environ.get("CAMPUSLY_MESSAGING_REPO")
    candidates: list[Path] = []
    if env_path:
        candidates.append(Path(env_path))
    parent = Path(__file__).resolve().parents[3]
    candidates.extend([parent / "campusly-messaging-engine", parent / "campusly-messaging"])
    for candidate in candidates:
        if (candidate / "cmd" / "messaging").exists():
            return candidate
    return None


def _make_deps(
    settings: Settings,
    session_factory: async_sessionmaker[AsyncSession],
    fake_core: FakeCore,
    fake_msg: FakeMessaging,
) -> Deps:
    core = CoreClient(
        httpx.AsyncClient(transport=fake_core.transport),
        "http://core.test",
        lambda scopes: " ".join(scopes),
    )
    tokens = AgentTokenCache(core.agent_credential)
    return Deps(
        settings=settings,
        session_factory=session_factory,
        core=core,
        tokens=tokens,
        http=httpx.AsyncClient(transport=fake_msg.transport),
        gateway=FakeGateway(),
        clock=lambda: fake_msg.now,
    )


async def test_f8_batch_contiguity_nacks_later_messages_in_same_room(
    settings: Settings,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    fake_msg = FakeMessaging(now=T0)
    fake_core = FakeCore(now=T0)
    conv = uuid4()
    agent_sub = "org-cess-assistant"
    fake_msg.add_group(conv, {"human:u1", "human:u2", f"agent:{agent_sub}"})

    async with session_factory() as session:
        async with session.begin():
            session.add(
                Group(id="grp-1", org_id="org-cess", conversation_id=conv, agent_sub=agent_sub)
            )
    fake_core.add_group(
        GroupContext(
            group_id="grp-1",
            org_id="org-cess",
            conversation_id=conv,
            leaders=[],
            activity_ids=[101],
        )
    )
    fake_core.add_activity(
        PublicActivity(id=101, org_id="org-cess", title="Code Sprint", status="PUBLISHED")
    )

    deps = _make_deps(settings, session_factory, fake_core, fake_msg)
    consumer = F8Consumer()
    await consumer.ensure_subscription(agent_sub, deps)

    # Two messages in the same room delivered in one lease batch; first hits Core 503.
    fake_msg.post(conv, "human:u1", "Where is Code Sprint held?")
    fake_msg.post(conv, "human:u2", "Do we need a laptop?")
    fake_core.fail_next(503)

    assert await consumer.consume_all(deps, now=T0) == 0
    async with session_factory() as session:
        grp = (await session.execute(select(Group).where(Group.id == "grp-1"))).scalar_one()
    # Cursor MUST NOT jump to seq=2 while seq=1 failed!
    assert grp.cursor_seq == 0

    # After retry_after_ms elapses, both are processed cleanly in order.
    fake_msg.advance_time(3)
    assert await consumer.consume_all(deps, now=fake_msg.now) == 2
    async with session_factory() as session:
        grp = (await session.execute(select(Group).where(Group.id == "grp-1"))).scalar_one()
        runs = list((await session.execute(select(Run))).scalars().all())
    assert grp.cursor_seq == 2
    assert len(runs) == 2


async def test_f8_same_batch_two_deliveries_contiguity_and_needs_resync_blocks_lease(
    settings: Settings,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Exercise two same-room deliveries in ONE lease batch + needs_resync blocking new leases."""
    from campusly_ai.messaging.models import ChatMessage, LeasedDelivery, LeaseResponse

    fake_msg = FakeMessaging(now=T0)
    fake_core = FakeCore(now=T0)
    conv = uuid4()
    agent_sub = "org-cess-assistant"
    fake_msg.add_group(conv, {"human:u1", "human:u2", f"agent:{agent_sub}"})

    async with session_factory() as session:
        async with session.begin():
            session.add(
                Group(id="grp-1", org_id="org-cess", conversation_id=conv, agent_sub=agent_sub)
            )
    fake_core.add_group(
        GroupContext(
            group_id="grp-1",
            org_id="org-cess",
            conversation_id=conv,
            leaders=[],
            activity_ids=[101],
        )
    )
    fake_core.add_activity(
        PublicActivity(id=101, org_id="org-cess", title="Code Sprint", status="PUBLISHED")
    )

    deps = _make_deps(settings, session_factory, fake_core, fake_msg)
    consumer = F8Consumer()
    await consumer.ensure_subscription(agent_sub, deps)

    # 1. Inject ONE lease response containing TWO deliveries for the SAME room!
    #    Delivery 1 hits Core 503 -> Delivery 2 MUST also be nacked so cursor_seq stays 0!
    ev1, ev2 = uuid4(), uuid4()
    batch_resp = LeaseResponse(
        scan_seq=2,
        ack_seq=0,
        last_event_seq=2,
        has_more=False,
        deliveries=[
            LeasedDelivery(
                event_id=ev1,
                event_seq=1,
                event_type="message.created.v1",
                conversation_id=conv,
                conversation_kind="group",
                seq=1,
                lease_token=uuid4(),
                attempt_count=1,
                leased_until=T0 + timedelta(seconds=30),
                created_at=T0,
                message=ChatMessage(
                    id=uuid4(), seq=1, sender="human:u1", text="Where is it?", created_at=T0
                ),
            ),
            LeasedDelivery(
                event_id=ev2,
                event_seq=2,
                event_type="message.created.v1",
                conversation_id=conv,
                conversation_kind="group",
                seq=2,
                lease_token=uuid4(),
                attempt_count=1,
                leased_until=T0 + timedelta(seconds=30),
                created_at=T0,
                message=ChatMessage(
                    id=uuid4(), seq=2, sender="human:u2", text="Need laptop?", created_at=T0
                ),
            ),
        ],
    )
    nacked_ids: list[UUID] = []
    lease_calls = 0

    orig_lease = MessagingClient.lease
    orig_nack = MessagingClient.nack

    async def _fake_lease(
        self: MessagingClient, sub_id: UUID, *, limit: int = 10, visibility_ms: int = 30000
    ) -> LeaseResponse:
        nonlocal lease_calls
        lease_calls += 1
        return (
            batch_resp
            if lease_calls == 1
            else LeaseResponse(
                scan_seq=2,
                ack_seq=0,
                last_event_seq=2,
                has_more=False,
                deliveries=[],
            )
        )

    async def _fake_nack(
        self: MessagingClient,
        sub_id: UUID,
        *,
        event_id: UUID,
        lease_token: UUID,
        action: str = "retry",
        retry_after_ms: int = 2000,
        error_code: str = "retry",
    ) -> None:
        nacked_ids.append(event_id)

    MessagingClient.lease = _fake_lease  # type: ignore[method-assign]
    MessagingClient.nack = _fake_nack  # type: ignore[method-assign]
    try:
        fake_core.fail_next(503)
        handled = await consumer.consume_all(deps, now=T0)
        assert handled == 0
        assert nacked_ids == [ev1, ev2]

        async with session_factory() as session:
            grp = (await session.execute(select(Group).where(Group.id == "grp-1"))).scalar_one()
        assert grp.cursor_seq == 0

        # 2. Blocking #1 regression: when needs_resync=True and catch-up fails transiently,
        #    consume_agent MUST NOT call client.lease() (preventing cursor_seq skip-ahead!).
        await consumer._set_needs_resync(deps, ["grp-1"], value=True)  # noqa: SLF001
        fake_msg.post(conv, "human:u1", "Missed message during resync?")
        fake_core.fail_next(503)
        calls_before = lease_calls
        await consumer.consume_all(deps, now=T0)
        assert lease_calls == calls_before
        async with session_factory() as session:
            grp = (await session.execute(select(Group).where(Group.id == "grp-1"))).scalar_one()
        assert grp.needs_resync is True
    finally:
        MessagingClient.lease = orig_lease  # type: ignore[method-assign]
        MessagingClient.nack = orig_nack  # type: ignore[method-assign]


async def test_f8_410_strict_abort_tail_gap_ghost_prune_redaction_and_stale_guard(
    settings: Settings,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    fake_msg = FakeMessaging(now=T0)
    fake_core = FakeCore(now=T0)
    conv_live = uuid4()
    conv_ghost = uuid4()
    agent_sub = "org-cess-assistant"
    fake_msg.add_group(conv_live, {"human:u1", "human:u2", "human:chandra", f"agent:{agent_sub}"})
    # conv_ghost is NOT in fake_msg and NOT in fake_core (deleted during >7d outage!)

    async with session_factory() as session:
        async with session.begin():
            session.add_all(
                [
                    Group(
                        id="grp-live",
                        org_id="org-cess",
                        conversation_id=conv_live,
                        agent_sub=agent_sub,
                    ),
                    Group(
                        id="grp-ghost",
                        org_id="org-cess",
                        conversation_id=conv_ghost,
                        agent_sub=agent_sub,
                    ),
                ]
            )
    fake_core.add_group(
        GroupContext(
            group_id="grp-live",
            org_id="org-cess",
            conversation_id=conv_live,
            leaders=[Leader(sub="chandra", name="Chandra")],
            activity_ids=[101],
        )
    )
    fake_core.add_activity(
        PublicActivity(id=101, org_id="org-cess", title="Code Sprint", status="PUBLISHED")
    )

    deps = _make_deps(settings, session_factory, fake_core, fake_msg)
    consumer = F8Consumer()
    await consumer.ensure_subscription(agent_sub, deps)

    # 1. Pre-outage leader fact ingested at seq=1, remembered in knowledge_items.
    pre_msg = fake_msg.post(conv_live, "human:chandra", "Wrong venue Room Z999")
    assert await consumer.consume_all(deps, now=T0) == 1
    async with session_factory() as session:
        async with session.begin():
            await add_item(
                session,
                "grp-live",
                org_id="org-cess",
                activity_id=101,
                topic="venue",
                statement="Room Z999",
                status="answer",
                source=pre_msg,
                stated_at=pre_msg.created_at,
            )

    # 2. Simulate >7d outage:
    #    - Pre-outage leader message seq=1 is recalled
    #    - Stale student question posted 2 hours before recovery (MUST NOT be answered!)
    #    - Leader announcement posted 2 hours before recovery (MUST STILL be extracted!)
    #    - Fresh student question posted 1 minute before recovery (MUST be answered!)
    fake_msg.redact(conv_live, pre_msg.seq)
    fake_msg.post(conv_live, "human:u1", "Old question from hours ago?")
    fake_msg.post(conv_live, "human:chandra", "Certificates will be handed out Friday.")
    fake_msg.advance_time(7200)  # +2 hours
    fake_core.advance_time(7200)
    fake_msg.post(conv_live, "human:u2", "Do we need a laptop for Code Sprint?")
    fake_msg.trim_events(999)

    # Refresh agent token before simulating Core 503 during 410 poll_group recovery!
    await deps.tokens.token(agent_sub, now=fake_msg.now)
    # First 410 attempt fails when Core is temporarily 503 -> MUST abort BEFORE reset_subscription!
    fake_core.fail_next(503)
    await consumer.consume_all(deps, now=fake_msg.now)
    async with session_factory() as session:
        grp = (await session.execute(select(Group).where(Group.id == "grp-live"))).scalar_one()
    assert grp.needs_resync is True

    # Wrap reset_subscription to inject a tail-gap message RIGHT BEFORE reset(head) executes!
    orig_reset = MessagingClient.reset_subscription
    injected_tail_msg_id: list[UUID] = []

    async def _reset_with_tail_race(
        self: MessagingClient, sub_id: UUID, *, start_mode: str = "head"
    ) -> object:
        assert start_mode == "head"
        if not injected_tail_msg_id:
            tail_msg = fake_msg.post(conv_live, "human:u1", "Can we submit in Java?")
            injected_tail_msg_id.append(tail_msg.id)
        return await orig_reset(self, sub_id, start_mode=start_mode)

    monkeypatch_orig = MessagingClient.reset_subscription
    MessagingClient.reset_subscription = _reset_with_tail_race  # type: ignore[method-assign]
    try:
        # Second 410 attempt succeeds: prunes ghost, retracts seq=1, skips stale Q,
        # extracts leader announcement, recovers fresh Q AND tail-gap Q!
        await consumer.consume_all(deps, now=fake_msg.now)
    finally:
        MessagingClient.reset_subscription = monkeypatch_orig  # type: ignore[method-assign]

    async with session_factory() as session:
        # Ghost group pruned!
        assert (
            await session.execute(select(Group).where(Group.id == "grp-ghost"))
        ).scalar_one_or_none() is None
        grp = (await session.execute(select(Group).where(Group.id == "grp-live"))).scalar_one()
        assert grp.needs_resync is False
        # Pre-outage recalled knowledge retracted!
        assert await active_items(session, "grp-live") == []
        runs = list((await session.execute(select(Run).order_by(Run.id.asc()))).scalars().all())

    # Check exact runs:
    # - 1 leader_statement (seq=1 pre-outage)
    # - 1 leader_statement (certificates announcement from 2h ago)
    # - 1 fresh question (u2 laptop)
    # - 1 tail-gap question (u1 Java, posted right before reset(head)!)
    # - ZERO run for the stale 2h-old question!
    q_runs = [r for r in runs if r.kind == "question"]
    l_runs = [r for r in runs if r.kind == "leader_statement"]
    assert len(l_runs) == 2
    assert len(q_runs) == 2
    q_texts = [r.payload["messages"][0]["text"] for r in q_runs]
    assert "Do we need a laptop for Code Sprint?" in q_texts
    assert "Can we submit in Java?" in q_texts
    assert "Old question from hours ago?" not in q_texts
    assert grp.cursor_seq >= 5


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _mint_messaging_token(
    *,
    private_pem: bytes,
    kid: str,
    kind: str,
    sub: str,
    scope: str,
) -> str:
    now = datetime.now(UTC)
    payload = {
        "iss": "campusly-core-local",
        "aud": ["campusly-messaging-v1"],
        "app": "campusly",
        "kind": kind,
        "sub": sub,
        "scope": scope,
        "iat": int(now.timestamp()),
        "exp": int((now + timedelta(seconds=300)).timestamp()),
    }
    return jwt.encode(
        payload,
        private_pem,
        algorithm="EdDSA",
        headers={"kid": kid, "typ": "messaging+jwt"},
    )


def _locate_go_and_messaging() -> tuple[str, Path] | None:
    go_bin = shutil.which("go") or (
        "/home/reefat/.local/bin/go" if Path("/home/reefat/.local/bin/go").exists() else None
    )
    repo = _locate_messaging_repo()
    if go_bin is None or repo is None:
        return None
    return go_bin, repo


async def test_live_real_messaging_schema_v6_410_cursor_expired_e2e(
    settings: Settings,
    session_factory: async_sessionmaker[AsyncSession],
    db_url: str,
    tmp_path: Path,
) -> None:
    """Real unmodified `campusly-messaging` binary E2E for F8 410 cursor_expired recovery."""
    located = await asyncio.to_thread(_locate_go_and_messaging)
    if located is None:
        pytest.skip("go toolchain or sibling campusly-messaging repo unavailable")
    go_bin, messaging_repo = located

    msg_binary = tmp_path / "messaging-bin"
    build = await asyncio.to_thread(
        subprocess.run,
        [go_bin, "build", "-o", str(msg_binary), "./cmd/messaging"],
        cwd=str(messaging_repo),
        capture_output=True,
        text=True,
        check=False,
    )
    assert build.returncode == 0, f"go build failed: {build.stderr}"

    # Create disposable PostgreSQL DB for Messaging on the same local Postgres host.
    parsed = make_url(db_url)
    msg_db_name = f"campusly_msg_e2e_{uuid4().hex[:10]}"
    admin_url = parsed.set(database="postgres")
    msg_dsn = (
        f"postgres://{parsed.username}:{parsed.password}@{parsed.host}:{parsed.port}/"
        f"{msg_db_name}?sslmode=disable"
    )

    # Generate Ed25519 keyring for Messaging API + DevMessagingTokenMinter.
    msg_kp = generate_keypair("e2e-k1")
    raw_pub = msg_kp.public_key.public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    )
    pub_keys_file = tmp_path / "pubkeys.json"
    await asyncio.to_thread(
        pub_keys_file.write_text,
        json.dumps({msg_kp.kid: base64.b64encode(raw_pub).decode("ascii")}),
        encoding="utf-8",
    )

    port = _find_free_port()
    base_url = f"http://127.0.0.1:{port}"
    env = {
        **os.environ,
        "DATABASE_URL": msg_dsn,
        "LISTEN_ADDR": f"127.0.0.1:{port}",
        "APP_ID": "campusly",
        "TOKEN_ISSUER": "campusly-core-local",
        "PUBLIC_KEYS_FILE": str(pub_keys_file),
    }

    admin_engine = create_async_engine(admin_url, isolation_level="AUTOCOMMIT")
    proc: asyncio.subprocess.Process | None = None
    try:
        async with admin_engine.connect() as conn:
            await conn.execute(text(f'CREATE DATABASE "{msg_db_name}"'))

        # Migrate Messaging Schema v6
        mig = await asyncio.to_thread(
            subprocess.run,
            [str(msg_binary), "migrate"],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert mig.returncode == 0, f"messaging migrate failed: {mig.stderr}"

        # Boot real unmodified Messaging API server
        proc = await asyncio.create_subprocess_exec(
            str(msg_binary),
            env=env,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )

        # Wait until /readyz responds 200
        async with httpx.AsyncClient(timeout=2.0, trust_env=False) as probe:
            for _ in range(50):
                if proc.returncode is not None:
                    err_out = (await proc.stderr.read()).decode() if proc.stderr else ""
                    raise AssertionError(
                        f"campusly-messaging exited early ({proc.returncode}): {err_out}"
                    )
                try:
                    r = await probe.get(f"{base_url}/readyz")
                    if r.status_code == 200:
                        break
                except httpx.HTTPError:
                    pass
                await asyncio.sleep(0.05)
            else:
                raise AssertionError("campusly-messaging server failed to become ready")

        svc_provision = _mint_messaging_token(
            private_pem=msg_kp.private_pem,
            kid=msg_kp.kid,
            kind="service",
            sub="cams-core",
            scope="provision",
        )
        chandra_tok = _mint_messaging_token(
            private_pem=msg_kp.private_pem,
            kid=msg_kp.kid,
            kind="human",
            sub="chandra",
            scope="send history",
        )
        student_tok = _mint_messaging_token(
            private_pem=msg_kp.private_pem,
            kid=msg_kp.kid,
            kind="human",
            sub="u1",
            scope="send history",
        )
        agent_sub = "org-cess-assistant"

        async with httpx.AsyncClient(base_url=base_url, timeout=10.0, trust_env=False) as http:
            # Provision real Schema v6 group with human leader, student, and agent
            create_r = await http.post(
                "/v1/conversations",
                headers={"Authorization": f"Bearer {svc_provision}"},
                json={
                    "kind": "group",
                    "visibility": "private",
                    "admission": "managed",
                    "client_key": f"e2e-{uuid4().hex}",
                    "members": [
                        {"kind": "human", "sub": "chandra", "role": "manager"},
                        {"kind": "human", "sub": "u1", "role": "member"},
                        {"kind": "agent", "sub": agent_sub, "role": "member"},
                    ],
                },
            )
            assert create_r.status_code == 200, create_r.text
            conv_id = UUID(create_r.json()["id"])

            async with session_factory() as session:
                async with session.begin():
                    session.add(
                        Group(
                            id="grp-e2e",
                            org_id="org-cess",
                            conversation_id=conv_id,
                            agent_sub=agent_sub,
                            mode="auto",
                        )
                    )

            fake_core = FakeCore(now=datetime.now(UTC))
            fake_core.add_group(
                GroupContext(
                    group_id="grp-e2e",
                    org_id="org-cess",
                    conversation_id=conv_id,
                    leaders=[Leader(sub="chandra", name="Chandra")],
                    activity_ids=[101],
                )
            )
            fake_core.add_activity(
                PublicActivity(
                    id=101, org_id="org-cess", title="Code Sprint 2026", status="PUBLISHED"
                )
            )

            minter = DevMessagingTokenMinter(
                private_key=msg_kp.private_key,
                kid=msg_kp.kid,
                app_id="campusly",
                issuer="campusly-core-local",
            )
            core_client = CoreClient(
                httpx.AsyncClient(transport=fake_core.transport),
                "http://core.test",
                lambda scopes: " ".join(scopes),
            )
            deps = Deps(
                settings=settings.model_copy(update={"messaging_base_url": base_url}),
                session_factory=session_factory,
                core=core_client,
                tokens=AgentTokenCache(dev_minter_provider(minter)),
                http=http,
                gateway=FakeGateway(),
                clock=lambda: datetime.now(UTC),
            )

            consumer = F8Consumer()
            await consumer.ensure_subscription(agent_sub, deps)

            # 1. Leader posts seq=1 -> consumed normally -> stored as active KnowledgeItem
            m1_r = await http.post(
                f"/v1/conversations/{conv_id}/messages",
                headers={"Authorization": f"Bearer {chandra_tok}"},
                json={"client_key": f"m1-{uuid4().hex}", "text": "Wrong room Z999"},
            )
            assert m1_r.status_code == 200, m1_r.text
            m1_data = m1_r.json()
            assert await consumer.consume_all(deps, now=datetime.now(UTC)) >= 1

            async with session_factory() as session:
                async with session.begin():
                    from campusly_ai.messaging.models import ChatMessage

                    await add_item(
                        session,
                        "grp-e2e",
                        org_id="org-cess",
                        activity_id=101,
                        topic="venue",
                        statement="Room Z999",
                        status="answer",
                        source=ChatMessage(
                            id=UUID(m1_data["id"]),
                            seq=int(m1_data["seq"]),
                            sender="human:chandra",
                            text="Wrong room Z999",
                            created_at=datetime.now(UTC),
                        ),
                        stated_at=datetime.now(UTC),
                    )

            # 2. While AI Engine is offline:
            #    - Leader recalls seq=1
            #    - Student asks seq=2
            red_r = await http.post(
                f"/v1/conversations/{conv_id}/messages/{m1_data['seq']}/redact",
                headers={"Authorization": f"Bearer {chandra_tok}"},
                content=b"",
            )
            assert red_r.status_code in (200, 204), red_r.text

            m2_r = await http.post(
                f"/v1/conversations/{conv_id}/messages",
                headers={"Authorization": f"Bearer {student_tok}"},
                json={"client_key": f"m2-{uuid4().hex}", "text": "Where is Code Sprint held?"},
            )
            assert m2_r.status_code == 200, m2_r.text

            # Trigger REAL Messaging retention trim via official `messaging sweep` CLI!
            await asyncio.sleep(0.02)
            sweep = await asyncio.to_thread(
                subprocess.run,
                [str(msg_binary), "sweep"],
                env={**env, "EVENT_RETENTION_TTL": "1ms"},
                capture_output=True,
                text=True,
                check=False,
            )
            assert sweep.returncode == 0, f"messaging sweep failed: {sweep.stderr}"
            sweep_out = json.loads(sweep.stdout)
            assert sweep_out["events_deleted"] >= 1
            assert sweep_out["trim_seq"] >= 1

            # 3. Hook reset_subscription to post seq=3 right inside the (poll_1, reset(head)] gap!
            orig_reset = MessagingClient.reset_subscription
            posted_gap: list[bool] = []

            async def _reset_with_live_gap(
                self: MessagingClient, sub_id: UUID, *, start_mode: str = "head"
            ) -> object:
                if not posted_gap:
                    posted_gap.append(True)
                    gap_r = await http.post(
                        f"/v1/conversations/{conv_id}/messages",
                        headers={"Authorization": f"Bearer {student_tok}"},
                        json={
                            "client_key": f"m3-{uuid4().hex}",
                            "text": "Can we submit in Java?",
                        },
                    )
                    assert gap_r.status_code == 200, gap_r.text
                return await orig_reset(self, sub_id, start_mode=start_mode)

            MessagingClient.reset_subscription = _reset_with_live_gap  # type: ignore[method-assign]
            try:
                # Hits REAL HTTP 410 cursor_expired from unmodified campusly-messaging!
                await consumer.consume_all(deps, now=datetime.now(UTC))
            finally:
                MessagingClient.reset_subscription = orig_reset  # type: ignore[method-assign]

            # 4. Verify pre-outage redaction retracted, both missed & gap questions recovered!
            async with session_factory() as session:
                grp = (
                    await session.execute(select(Group).where(Group.id == "grp-e2e"))
                ).scalar_one()
                assert grp.needs_resync is False
                assert await active_items(session, "grp-e2e") == []
                runs = list((await session.execute(select(Run))).scalars().all())

            q_texts = [
                msg["text"] for r in runs if r.kind == "question" for msg in r.payload["messages"]
            ]
            assert q_texts.count("Where is Code Sprint held?") == 1
            assert q_texts.count("Can we submit in Java?") == 1

            # 5. Post a brand-new message AFTER reset -> resumes live F8 streaming cleanly!
            m4_r = await http.post(
                f"/v1/conversations/{conv_id}/messages",
                headers={"Authorization": f"Bearer {student_tok}"},
                json={"client_key": f"m4-{uuid4().hex}", "text": "Is lunch provided at noon?"},
            )
            assert m4_r.status_code == 200, m4_r.text
            assert await consumer.consume_all(deps, now=datetime.now(UTC)) == 1

            async with session_factory() as session:
                runs_after = list((await session.execute(select(Run))).scalars().all())
            all_q_texts = [
                msg["text"]
                for r in runs_after
                if r.kind == "question"
                for msg in r.payload["messages"]
            ]
            assert all_q_texts.count("Is lunch provided at noon?") == 1
    finally:
        if proc is not None and proc.returncode is None:
            proc.terminate()
            try:
                await asyncio.wait_for(proc.wait(), timeout=5.0)
            except TimeoutError:
                proc.kill()
                await proc.wait()
        async with admin_engine.connect() as conn:
            await conn.execute(
                text(
                    "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                    "WHERE datname = :db AND pid <> pg_backend_pid()"
                ),
                {"db": msg_db_name},
            )
            await conn.execute(text(f'DROP DATABASE IF EXISTS "{msg_db_name}"'))
        await admin_engine.dispose()
