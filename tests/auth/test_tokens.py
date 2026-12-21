"""Tests for Core -> AI, AI -> Core, and dev Messaging Ed25519 tokens."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import jwt
import pytest

from campusly_ai.auth.ai_tokens import AI_TO_CORE_AUDIENCE, sign_ai_token
from campusly_ai.auth.core_tokens import (
    CORE_TO_AI_AUDIENCE,
    InvalidCoreToken,
    verify_core_token,
)
from campusly_ai.auth.dev_messaging_tokens import DevMessagingTokenMinter
from tests.keys import KeyPair, generate_keypair

T0 = datetime(2026, 12, 22, 12, 0, 0, tzinfo=UTC)


def _mint_core_token(
    pair: KeyPair,
    *,
    issuer: str = "campusly-core",
    audience: str = CORE_TO_AI_AUDIENCE,
    iat: int | None = None,
    exp: int | None = None,
    scope: str = "groups:write",
    actor_id: str | None = "u-admin",
    kid: str | None = None,
) -> str:
    base_iat = iat if iat is not None else int(T0.timestamp())
    base_exp = exp if exp is not None else base_iat + 300
    payload: dict[str, object] = {
        "iss": issuer,
        "aud": audience,
        "iat": base_iat,
        "exp": base_exp,
        "scope": scope,
    }
    if actor_id is not None:
        payload["actor_id"] = actor_id
    return jwt.encode(
        payload,
        pair.private_key,
        algorithm="EdDSA",
        headers={"kid": kid or pair.kid},
    )


def test_valid_core_token() -> None:
    pair = generate_keypair("k1")
    token = _mint_core_token(pair, scope="groups:write groups:read")
    claims = verify_core_token(token, keys={"k1": pair.public_key}, issuer="campusly-core", now=T0)
    assert claims.actor_id == "u-admin"
    assert claims.scopes == frozenset({"groups:write", "groups:read"})


def test_wrong_audience_rejected() -> None:
    pair = generate_keypair("k1")
    token = _mint_core_token(pair, audience="campusly-messaging-v1")
    with pytest.raises(InvalidCoreToken):
        verify_core_token(token, keys={"k1": pair.public_key}, issuer="campusly-core", now=T0)


def test_expired_token_rejected_after_leeway() -> None:
    pair = generate_keypair("k1")
    iat = int(T0.timestamp()) - 300
    token = _mint_core_token(pair, iat=iat, exp=iat + 290)
    with pytest.raises(InvalidCoreToken):
        verify_core_token(token, keys={"k1": pair.public_key}, issuer="campusly-core", now=T0)


def test_lifetime_over_600s_rejected() -> None:
    pair = generate_keypair("k1")
    iat = int(T0.timestamp())
    token = _mint_core_token(pair, iat=iat, exp=iat + 601)
    with pytest.raises(InvalidCoreToken):
        verify_core_token(token, keys={"k1": pair.public_key}, issuer="campusly-core", now=T0)


def test_hs256_rejected() -> None:
    pair = generate_keypair("k1")
    token = jwt.encode(
        {
            "iss": "campusly-core",
            "aud": CORE_TO_AI_AUDIENCE,
            "iat": int(T0.timestamp()),
            "exp": int(T0.timestamp()) + 120,
            "scope": "groups:write",
        },
        "shared-secret-value-at-least-32-bytes-long",
        algorithm="HS256",
        headers={"kid": "k1"},
    )
    with pytest.raises(InvalidCoreToken):
        verify_core_token(token, keys={"k1": pair.public_key}, issuer="campusly-core", now=T0)


def test_unknown_kid_rejected() -> None:
    pair = generate_keypair("k1")
    token = _mint_core_token(pair, kid="unknown-kid")
    with pytest.raises(InvalidCoreToken):
        verify_core_token(token, keys={"k1": pair.public_key}, issuer="campusly-core", now=T0)


def test_ai_token_claims() -> None:
    pair = generate_keypair("ai-k1")
    token = sign_ai_token(
        private_key=pair.private_key,
        kid=pair.kid,
        issuer="campusly-ai",
        scopes=["groups:read"],
        now=T0,
    )
    header = jwt.get_unverified_header(token)
    decoded = jwt.decode(
        token,
        pair.public_key,
        algorithms=["EdDSA"],
        audience=AI_TO_CORE_AUDIENCE,
        issuer="campusly-ai",
        options={"verify_exp": False, "verify_iat": False},
    )
    assert header["kid"] == "ai-k1"
    assert decoded["aud"] == AI_TO_CORE_AUDIENCE
    assert decoded["exp"] - decoded["iat"] == 300
    assert decoded["scope"] == "groups:read"


def test_dev_messaging_agent_token_claims() -> None:
    pair = generate_keypair("local-cams-k1")
    minter = DevMessagingTokenMinter(
        private_key=pair.private_key,
        kid=pair.kid,
        app_id="campusly",
        issuer="campusly-core-local",
    )
    token, expires_at = minter.mint_agent_token("org-cess-assistant", now=T0)
    header = jwt.get_unverified_header(token)
    decoded = jwt.decode(
        token,
        pair.public_key,
        algorithms=["EdDSA"],
        audience="campusly-messaging-v1",
        issuer="campusly-core-local",
        options={"verify_exp": False, "verify_iat": False},
    )
    assert header["typ"] == "messaging+jwt"
    assert header["kid"] == "local-cams-k1"
    assert decoded["kind"] == "agent"
    assert decoded["sub"] == "org-cess-assistant"
    assert decoded["app"] == "campusly"
    assert "events:consume" in decoded["scope"].split()
    assert expires_at == T0 + timedelta(seconds=300)
