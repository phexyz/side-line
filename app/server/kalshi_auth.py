"""Kalshi API request signing (REST and the WebSocket upgrade use the same scheme).

    KALSHI-ACCESS-KEY        key id (uuid)
    KALSHI-ACCESS-TIMESTAMP  unix time in milliseconds, decimal string
    KALSHI-ACCESS-SIGNATURE  base64(sign(timestamp + METHOD + path))

path = full URL path including /trade-api/v2 (or /trade-api/ws/v2), no query string, no trailing
slash; METHOD upper case; the body is NOT signed.
Key types: Ed25519 (plain signature, ~50 us) or RSA (PSS, MGF1-SHA256, salt = digest length, SHA-256).

The private key is read ONLY from the file named by KALSHI_PRIVATE_KEY_PATH at runtime, never
hardcoded, never logged and never sent to the phone.
"""
from __future__ import annotations

import base64
import os
import time
from urllib.parse import urlsplit

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.asymmetric.rsa import RSAPrivateKey

_PSS = padding.PSS(mgf=padding.MGF1(hashes.SHA256()), salt_length=padding.PSS.DIGEST_LENGTH)


def canonical_path(path_or_url: str) -> str:
    """Path that gets signed: strip scheme/host, query, fragment and any trailing slash."""
    p = urlsplit(path_or_url).path if "://" in path_or_url else path_or_url.split("?", 1)[0].split("#", 1)[0]
    if len(p) > 1 and p.endswith("/"):
        p = p.rstrip("/")
    return p


def signing_message(ts_ms: str, method: str, path: str) -> bytes:
    return (ts_ms + method.upper() + canonical_path(path)).encode()


class KalshiSigner:
    def __init__(self, key_id: str, pem_bytes: bytes, password: bytes | None = None):
        if not key_id:
            raise ValueError("empty Kalshi key id")
        self.key_id = key_id
        key = serialization.load_pem_private_key(pem_bytes, password=password)
        if isinstance(key, Ed25519PrivateKey):
            self.key_type = "ed25519"
        elif isinstance(key, RSAPrivateKey):
            self.key_type = "rsa"
        else:
            raise ValueError("Kalshi keys must be Ed25519 or RSA (PKCS8 / traditional PEM)")
        self._key = key

    def sign(self, msg: bytes) -> bytes:
        if self.key_type == "ed25519":
            return self._key.sign(msg)
        return self._key.sign(msg, _PSS, hashes.SHA256())

    def headers(self, method: str, path: str, ts_ms: int | None = None) -> dict[str, str]:
        ts = str(int(time.time() * 1000) if ts_ms is None else int(ts_ms))
        sig = self.sign(signing_message(ts, method, path))
        return {"KALSHI-ACCESS-KEY": self.key_id,
                "KALSHI-ACCESS-TIMESTAMP": ts,
                "KALSHI-ACCESS-SIGNATURE": base64.b64encode(sig).decode()}

    def public_key(self):
        return self._key.public_key()

    def __repr__(self) -> str:          # never print key material
        return f"KalshiSigner(key_id={self.key_id[:8]}..., type={self.key_type})"


def verify(public_key, ts_ms: str, method: str, path: str, signature_b64: str) -> bool:
    """Verify a signature (used by tests / self-check; Kalshi does this server-side)."""
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
    msg = signing_message(ts_ms, method, path)
    sig = base64.b64decode(signature_b64)
    try:
        if isinstance(public_key, Ed25519PublicKey):
            public_key.verify(sig, msg)
        else:
            public_key.verify(sig, msg, _PSS, hashes.SHA256())
        return True
    except InvalidSignature:
        return False


def key_env() -> tuple[str | None, str | None]:
    """(key_id, private_key_path) from the environment. KALSHI_API_KEY_ID is accepted as an alias."""
    kid = os.environ.get("KALSHI_KEY_ID") or os.environ.get("KALSHI_API_KEY_ID")
    return kid, os.environ.get("KALSHI_PRIVATE_KEY_PATH")


def signer_from_env() -> KalshiSigner | None:
    kid, path = key_env()
    if not (kid and path):
        return None
    with open(os.path.expanduser(path), "rb") as f:
        pem = f.read()
    pw = os.environ.get("KALSHI_PRIVATE_KEY_PASSWORD")
    return KalshiSigner(kid, pem, pw.encode() if pw else None)
