"""Ed25519 key pair helpers for automated tests."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)


@dataclass(frozen=True)
class KeyPair:
    """Generated Ed25519 key pair with PEM encodings."""

    kid: str
    private_key: Ed25519PrivateKey
    public_key: Ed25519PublicKey
    private_pem: bytes
    public_pem: bytes


def generate_keypair(kid: str = "test-k1") -> KeyPair:
    """Generate a fresh Ed25519 key pair."""
    private_key = Ed25519PrivateKey.generate()
    public_key = private_key.public_key()
    private_pem = private_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )
    public_pem = public_key.public_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PublicFormat.SubjectPublicKeyInfo,
    )
    return KeyPair(
        kid=kid,
        private_key=private_key,
        public_key=public_key,
        private_pem=private_pem,
        public_pem=public_pem,
    )


def write_keypair(directory: Path, pair: KeyPair) -> tuple[Path, Path]:
    """Write `<kid>.pem` (public) and `<kid>-private.pem` (private) into directory."""
    directory.mkdir(parents=True, exist_ok=True)
    pub_path = directory / f"{pair.kid}.pem"
    priv_path = directory / f"{pair.kid}-private.pem"
    pub_path.write_bytes(pair.public_pem)
    priv_path.write_bytes(pair.private_pem)
    return pub_path, priv_path
