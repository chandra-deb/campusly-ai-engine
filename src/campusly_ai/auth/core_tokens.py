"""Core -> AI Ed25519 JWT verification."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import jwt
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from jwt.exceptions import PyJWTError

CORE_TO_AI_AUDIENCE = "campusly-ai-v1"
MAX_TOKEN_LIFETIME_SECONDS = 600
CLOCK_SKEW_LEEWAY_SECONDS = 5


class InvalidCoreToken(Exception):
    """Raised when a Core -> AI JWT fails signature, header, claim, or lifetime checks."""


@dataclass(frozen=True)
class CoreClaims:
    """Verified claims from a Core -> AI token."""

    actor_id: str | None
    scopes: frozenset[str]


def load_core_keys(directory: Path) -> dict[str, Ed25519PublicKey]:
    """Load `<kid>.pem` Ed25519 public keys from `directory`."""
    if not directory.exists():
        return {}
    keys: dict[str, Ed25519PublicKey] = {}
    for path in sorted(directory.glob("*.pem")):
        raw = path.read_bytes()
        try:
            loaded = serialization.load_pem_public_key(raw)
        except ValueError:
            continue
        if isinstance(loaded, Ed25519PublicKey):
            keys[path.stem] = loaded
    return keys


def _as_int_timestamp(value: Any, field: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise InvalidCoreToken(f"claim {field!r} must be an integer")
    return value


def verify_core_token(
    token: str,
    *,
    keys: Mapping[str, Ed25519PublicKey],
    issuer: str,
    now: datetime | None = None,
) -> CoreClaims:
    """Verify an EdDSA Core -> AI JWT and return its verified claims."""
    if not token:
        raise InvalidCoreToken("missing token")

    try:
        header = jwt.get_unverified_header(token)
    except PyJWTError as exc:
        raise InvalidCoreToken("malformed token header") from exc

    if header.get("alg") != "EdDSA":
        raise InvalidCoreToken("unsupported algorithm")

    kid = header.get("kid")
    if not isinstance(kid, str) or kid not in keys:
        raise InvalidCoreToken("unknown key id")

    public_key = keys[kid]
    try:
        payload = jwt.decode(
            token,
            key=public_key,
            algorithms=["EdDSA"],
            audience=CORE_TO_AI_AUDIENCE,
            issuer=issuer,
            options={
                "require": ["exp", "iat", "iss", "aud"],
                "verify_exp": False,
                "verify_iat": False,
                "verify_nbf": False,
            },
        )
    except PyJWTError as exc:
        raise InvalidCoreToken("token verification failed") from exc

    iat = _as_int_timestamp(payload.get("iat"), "iat")
    exp = _as_int_timestamp(payload.get("exp"), "exp")
    if exp <= iat or (exp - iat) > MAX_TOKEN_LIFETIME_SECONDS:
        raise InvalidCoreToken("token lifetime out of bounds")

    current = now if now is not None else datetime.now(UTC)
    now_ts = int(current.timestamp())
    if iat > now_ts + CLOCK_SKEW_LEEWAY_SECONDS:
        raise InvalidCoreToken("token issued in the future")
    if exp + CLOCK_SKEW_LEEWAY_SECONDS < now_ts:
        raise InvalidCoreToken("token expired")

    raw_scope = payload.get("scope", "")
    if not isinstance(raw_scope, str):
        raise InvalidCoreToken("invalid scope claim")
    scopes = frozenset(part for part in raw_scope.split(" ") if part)

    raw_actor = payload.get("actor_id")
    if raw_actor is not None and not isinstance(raw_actor, str):
        raise InvalidCoreToken("invalid actor_id claim")

    return CoreClaims(actor_id=raw_actor, scopes=scopes)
