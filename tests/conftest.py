"""Shared pytest fixtures for Campusly AI Engine tests."""

from __future__ import annotations

import os
from collections.abc import AsyncIterator
from pathlib import Path
from uuid import uuid4

import pytest
import pytest_asyncio
from alembic import command
from alembic.config import Config
from pydantic import SecretStr
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from campusly_ai.db.models import Group
from campusly_ai.db.session import make_engine, make_session_factory
from campusly_ai.settings import Settings
from tests.keys import KeyPair, generate_keypair, write_keypair

DEFAULT_TEST_DB_URL = (
    "postgresql+asyncpg://campusly_ai:campusly_ai@127.0.0.1:55432/campusly_ai_test"
)


@pytest.fixture(scope="session")
def db_url() -> str:
    return os.environ.get("CAMPUSLY_AI_TEST_DATABASE_URL", DEFAULT_TEST_DB_URL)


@pytest.fixture(scope="session")
def core_keypair(tmp_path_factory: pytest.TempPathFactory) -> tuple[KeyPair, Path]:
    pub_dir = tmp_path_factory.mktemp("core_pub_keys")
    pair = generate_keypair("core-k1")
    write_keypair(pub_dir, pair)
    return pair, pub_dir


@pytest.fixture(scope="session")
def ai_keypair(tmp_path_factory: pytest.TempPathFactory) -> tuple[KeyPair, Path]:
    key_dir = tmp_path_factory.mktemp("ai_keys")
    pair = generate_keypair("ai-k1")
    _, priv_path = write_keypair(key_dir, pair)
    return pair, priv_path


@pytest.fixture
def settings(
    db_url: str,
    core_keypair: tuple[KeyPair, Path],
    ai_keypair: tuple[KeyPair, Path],
) -> Settings:
    _, core_pub_dir = core_keypair
    ai_pair, ai_priv_path = ai_keypair
    return Settings(
        database_url=db_url,
        core_base_url="http://core.test",
        messaging_base_url="http://messaging.test",
        core_jwt_issuer="campusly-core",
        core_jwt_public_keys_dir=core_pub_dir,
        ai_jwt_private_key_path=ai_priv_path,
        ai_jwt_kid=ai_pair.kid,
        ai_jwt_issuer="campusly-ai",
        llm_base_url="http://llm.test/v1",
        llm_api_key=SecretStr("test-api-key"),
        llm_model="deepseek-v4.1-flash",
    )


@pytest.fixture(scope="session")
def _migrated_db(db_url: str) -> str:
    root = Path(__file__).resolve().parent.parent
    cfg = Config(str(root / "alembic.ini"))
    cfg.set_main_option("script_location", str(root / "migrations"))
    cfg.set_main_option("sqlalchemy.url", db_url)
    command.upgrade(cfg, "head")
    return db_url


@pytest_asyncio.fixture
async def session_factory(
    _migrated_db: str,
) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    engine = make_engine(_migrated_db)
    factory = make_session_factory(engine)
    async with factory() as session:
        async with session.begin():
            await session.execute(
                text(
                    "TRUNCATE TABLE proposal_revisions, proposals, escalations, knowledge_items, "
                    "runs, processed_events, personal_dms, groups RESTART IDENTITY CASCADE"
                )
            )
    try:
        yield factory
    finally:
        await engine.dispose()


@pytest_asyncio.fixture
async def sample_group(session_factory: async_sessionmaker[AsyncSession]) -> Group:
    group = Group(
        id="grp-1",
        org_id="org-cess",
        conversation_id=uuid4(),
        agent_sub="org-cess-assistant",
        agent_joined_seq=0,
        cursor_seq=0,
        mode="auto",
    )
    async with session_factory() as session:
        async with session.begin():
            session.add(group)
    return group
