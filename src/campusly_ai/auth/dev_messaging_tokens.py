"""Local development Ed25519 `messaging+jwt` agent credential minter.

Used only in local development/testing before Core implements `mint_agent_token`.
Follows the exact frozen Messaging Schema v6 credential contract:
  - Header:  {"alg": "EdDSA", "typ": "messaging+jwt", "kid": kid}
  - Payload: {"iss", "sub", "aud": ["campusly-messaging-v1"], "app", "kind": "agent",
              "scope": "events:consume history send members:read", "iat", "exp", "jti"}
"""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import jwt
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

MESSAGING_AUDIENCE = "campusly-messaging-v1"
MESSAGING_JWT_HEADER_TYPE = "messaging+jwt"
DEFAULT_AGENT_SCOPES = "events:consume history send members:read"
SUB_RE = re.compile(r"^[A-Za-z0-9._-]{1,128}$")


class DevMessagingTokenMinter:
    """Mint short-lived Ed25519 `kind=agent` Messaging JWTs for local development."""

    def __init__(
        self,
        *,
        private_key: Ed25519PrivateKey,
        kid: str,
        app_id: str,
        issuer: str,
        ttl_seconds: int = 300,
        scopes: str = DEFAULT_AGENT_SCOPES,
    ) -> None:
        if ttl_seconds < 60 or ttl_seconds > 600:
            raise ValueError("Messaging token TTL must be in 60..600 seconds")
        self._private_key = private_key
        self._kid = kid
        self._app_id = app_id
        self._issuer = issuer
        self._ttl_seconds = ttl_seconds
        self._scopes = scopes

    def mint_agent_token(
        self,
        agent_sub: str,
        *,
        now: datetime | None = None,
    ) -> tuple[str, datetime]:
        """Mint a `kind=agent` Messaging JWT and return `(token, expires_at)`."""
        if not SUB_RE.fullmatch(agent_sub):
            raise ValueError("invalid agent_sub")
        issued = now if now is not None else datetime.now(UTC)
        iat = int(issued.timestamp())
        exp = iat + self._ttl_seconds
        expires_at = datetime.fromtimestamp(exp, tz=UTC)
        payload = {
            "iss": self._issuer,
            "sub": agent_sub,
            "aud": [MESSAGING_AUDIENCE],
            "app": self._app_id,
            "kind": "agent",
            "scope": self._scopes,
            "iat": iat,
            "exp": exp,
            "jti": str(uuid4()),
        }
        token = jwt.encode(
            payload,
            self._private_key,
            algorithm="EdDSA",
            headers={"kid": self._kid, "typ": MESSAGING_JWT_HEADER_TYPE},
        )
        return token, expires_at

    def mint_service_token(
        self,
        service_sub: str = "cams-core",
        *,
        scopes: str = "provision members:write members:read conversations:delete",
        now: datetime | None = None,
    ) -> tuple[str, datetime]:
        """Mint a `kind=service` Messaging JWT for local dev group/member setup scripts."""
        if not SUB_RE.fullmatch(service_sub):
            raise ValueError("invalid service_sub")
        issued = now if now is not None else datetime.now(UTC)
        iat = int(issued.timestamp())
        exp = iat + min(self._ttl_seconds, 300)
        expires_at = datetime.fromtimestamp(exp, tz=UTC)
        payload = {
            "iss": self._issuer,
            "sub": service_sub,
            "aud": [MESSAGING_AUDIENCE],
            "app": self._app_id,
            "kind": "service",
            "scope": scopes,
            "iat": iat,
            "exp": exp,
            "jti": str(uuid4()),
        }
        token = jwt.encode(
            payload,
            self._private_key,
            algorithm="EdDSA",
            headers={"kid": self._kid, "typ": MESSAGING_JWT_HEADER_TYPE},
        )
        return token, expires_at

    def mint_human_token(
        self,
        user_sub: str,
        *,
        scopes: str = "join send history leave discover invites:write invites:read members:read",
        now: datetime | None = None,
    ) -> tuple[str, datetime]:
        """Mint a `kind=human` Messaging JWT for local dev smoke scripts."""
        if not SUB_RE.fullmatch(user_sub):
            raise ValueError("invalid user_sub")
        issued = now if now is not None else datetime.now(UTC)
        iat = int(issued.timestamp())
        exp = iat + self._ttl_seconds
        expires_at = issued + timedelta(seconds=self._ttl_seconds)
        payload = {
            "iss": self._issuer,
            "sub": user_sub,
            "aud": [MESSAGING_AUDIENCE],
            "app": self._app_id,
            "kind": "human",
            "scope": scopes,
            "iat": iat,
            "exp": exp,
            "jti": str(uuid4()),
        }
        token = jwt.encode(
            payload,
            self._private_key,
            algorithm="EdDSA",
            headers={"kid": self._kid, "typ": MESSAGING_JWT_HEADER_TYPE},
        )
        return token, expires_at
