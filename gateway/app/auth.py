"""Local-only token issuer.

The recovered client gates its routes on an RS256 JWT it verifies against a
public key in its runtime config. We generate **our own** keypair on first boot
and publish our own public key into the client's config. The vendor's shipped
key material is not used anywhere in this project.

These tokens authorise nothing beyond this gateway. There is no upstream that
accepts them, because this gateway has no upstream except the local model.
"""

from __future__ import annotations

import logging
import time
import uuid
from pathlib import Path

import jwt
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from app.config import settings

log = logging.getLogger(__name__)

_private_pem: bytes | None = None
_public_pem: bytes | None = None


def _keypair() -> tuple[bytes, bytes]:
    """Load the local keypair, generating it once on first boot.

    Idempotent: repeated boots converge on the same key, so tokens issued
    before a restart stay valid and the client's configured public key does
    not drift out from under it.
    """
    global _private_pem, _public_pem
    if _private_pem and _public_pem:
        return _private_pem, _public_pem

    d = Path(settings.keys_dir)
    d.mkdir(parents=True, exist_ok=True)
    priv_path, pub_path = d / "local_rs256.pem", d / "local_rs256.pub.pem"

    if priv_path.exists() and pub_path.exists():
        _private_pem, _public_pem = priv_path.read_bytes(), pub_path.read_bytes()
        return _private_pem, _public_pem

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    _private_pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    _public_pem = key.public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
    )
    priv_path.write_bytes(_private_pem)
    priv_path.chmod(0o600)
    pub_path.write_bytes(_public_pem)
    log.info("generated local RS256 keypair at %s", d)
    return _private_pem, _public_pem


def public_key_b64() -> str:
    """The bare base64 body of the public key, which is the form the client's
    runtime config expects (no PEM header, no line breaks)."""
    _, pub = _keypair()
    body = pub.decode().replace("-----BEGIN PUBLIC KEY-----", "")
    body = body.replace("-----END PUBLIC KEY-----", "")
    return "".join(body.split())


def issue(email: str, name: str = "", roles: list[str] | None = None) -> dict:
    priv, _ = _keypair()
    now = int(time.time())
    claims = {
        "iss": settings.jwt_issuer,
        "sub": str(uuid.uuid5(uuid.NAMESPACE_URL, f"langly-local:{email}")),
        "email": email,
        "email_verified": True,
        "name": name or email.split("@")[0],
        "preferred_username": email,
        "iat": now,
        "exp": now + settings.jwt_ttl_seconds,
        "realm_access": {"roles": roles or []},
    }
    token = jwt.encode(claims, priv, algorithm="RS256")
    return {
        "access_token": token,
        "refresh_token": token,
        "token_type": "Bearer",
        "expires_in": settings.jwt_ttl_seconds,
        "claims": claims,
    }


def verify(token: str) -> dict | None:
    _, pub = _keypair()
    try:
        return jwt.decode(
            token,
            pub,
            algorithms=["RS256"],
            issuer=settings.jwt_issuer,
            options={"verify_aud": False},
        )
    except jwt.PyJWTError as e:
        log.debug("token rejected: %s", e)
        return None
