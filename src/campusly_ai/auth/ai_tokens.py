"""AI -> Core Ed25519 JWT signing helpers."""

from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime
from pathlib import Path
from uuid import uuid4

import jwt
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

AI_TO_CORE_AUDIENCE = "campusly-core-ai-tools-v1"
MAX_AI_TOKEN_TTL_SECONDS = 300


def load_ed25519_private_key(path: Path) -> Ed25519PrivateKey:
    """Load an unencrypted PEM Ed25519 private key from disk."""
    raw = path.read_bytes()
    loaded = serialization.load_pem_private_key(raw, password=None)
    if not isinstance(loaded, Ed25519PrivateKey):
        raise ValueError(f"Key at {path} is not an Ed25519 private key")
    return loaded


def sign_ai_token(
    *,
    private_key: Ed25519PrivateKey,
    kid: str,
    issuer: str,
    scopes: Iterable[str],
    now: datetime,
    ttl_seconds: int = MAX_AI_TOKEN_TTL_SECONDS,
) -> str:
    """Sign a short-lived EdDSA JWT for AI -> Core tool calls."""
    if ttl_seconds <= 0 or ttl_seconds > MAX_AI_TOKEN_TTL_SECONDS:
        raise ValueError(f"ttl_seconds must be in 1..{MAX_AI_TOKEN_TTL_SECONDS}")
    ordered_scopes: list[str] = []
    seen: set[str] = set()
    for scope in scopes:
        if not scope or any(ch.isspace() for ch in scope):
            raise ValueError("invalid scope token")
        if scope not in seen:
            seen.add(scope)
            ordered_scopes.append(scope)
    if not ordered_scopes:
        raise ValueError("at least one scope is required")

    iat = int(now.timestamp())
    payload = {
        "iss": issuer,
        "aud": AI_TO_CORE_AUDIENCE,
        "iat": iat,
        "exp": iat + ttl_seconds,
        "jti": str(uuid4()),
        "scope": " ".join(ordered_scopes),
    }
    return jwt.encode(
        payload,
        private_key,
        algorithm="EdDSA",
        headers={"kid": kid, "typ": "JWT"},
    )
