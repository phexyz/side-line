import base64

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ed25519, rsa

from app.server.kalshi_auth import KalshiSigner, canonical_path, signer_from_env, signing_message, verify


def pem(key) -> bytes:
    return key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                             serialization.NoEncryption())


# RFC 8032 section 7.1, TEST 1 (empty message)
RFC_SK = "9d61b19deffd5a60ba844af492ec2cc44449c5697b326919703bac031cae7f60"
RFC_SIG = ("e5564300c360ac729086e2cc806e828a84877f1eb8e5d974d873e065"
           "224901555fb8821590a33bacc61e39701cf9b46bd25bf5f0595bbe24655141438e7a100b")


def test_ed25519_known_answer_rfc8032():
    k = ed25519.Ed25519PrivateKey.from_private_bytes(bytes.fromhex(RFC_SK))
    s = KalshiSigner("key-id", pem(k))
    assert s.key_type == "ed25519"
    assert s.sign(b"").hex() == RFC_SIG


def test_signing_message_format():
    assert signing_message("1700000000123", "post", "/trade-api/v2/portfolio/events/orders") == \
        b"1700000000123POST/trade-api/v2/portfolio/events/orders"
    # query string and trailing slash are never signed
    assert canonical_path("/trade-api/v2/portfolio/fills?order_id=abc") == "/trade-api/v2/portfolio/fills"
    assert canonical_path("/trade-api/v2/markets/") == "/trade-api/v2/markets"
    assert canonical_path("https://api.elections.kalshi.com/trade-api/ws/v2?x=1") == "/trade-api/ws/v2"


def test_ed25519_headers_deterministic_and_verify():
    k = ed25519.Ed25519PrivateKey.generate()
    s = KalshiSigner("abc-123", pem(k))
    h1 = s.headers("POST", "/trade-api/v2/portfolio/events/orders", ts_ms=1700000000000)
    h2 = s.headers("POST", "/trade-api/v2/portfolio/events/orders?ignored=1", ts_ms=1700000000000)
    assert h1 == h2
    assert h1["KALSHI-ACCESS-KEY"] == "abc-123"
    assert h1["KALSHI-ACCESS-TIMESTAMP"] == "1700000000000"
    raw = base64.b64decode(h1["KALSHI-ACCESS-SIGNATURE"])
    k.public_key().verify(raw, b"1700000000000POST/trade-api/v2/portfolio/events/orders")
    assert verify(s.public_key(), "1700000000000", "POST", "/trade-api/v2/portfolio/events/orders",
                  h1["KALSHI-ACCESS-SIGNATURE"])
    assert not verify(s.public_key(), "1700000000001", "POST", "/trade-api/v2/portfolio/events/orders",
                      h1["KALSHI-ACCESS-SIGNATURE"])


def test_rsa_pss_round_trip():
    k = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    s = KalshiSigner("rsa-key", pem(k))
    assert s.key_type == "rsa"
    h = s.headers("GET", "/trade-api/ws/v2", ts_ms=1712345678901)
    assert verify(s.public_key(), "1712345678901", "GET", "/trade-api/ws/v2", h["KALSHI-ACCESS-SIGNATURE"])
    assert not verify(s.public_key(), "1712345678901", "POST", "/trade-api/ws/v2", h["KALSHI-ACCESS-SIGNATURE"])
    # PSS is randomized: two signatures differ but both verify
    h2 = s.headers("GET", "/trade-api/ws/v2", ts_ms=1712345678901)
    assert h2["KALSHI-ACCESS-SIGNATURE"] != h["KALSHI-ACCESS-SIGNATURE"]


def test_rejects_non_kalshi_key_types():
    from cryptography.hazmat.primitives.asymmetric import ec
    with pytest.raises(ValueError):
        KalshiSigner("x", pem(ec.generate_private_key(ec.SECP256R1())))


def test_signer_from_env(tmp_path, monkeypatch):
    for v in ("KALSHI_KEY_ID", "KALSHI_API_KEY_ID", "KALSHI_PRIVATE_KEY_PATH"):
        monkeypatch.delenv(v, raising=False)
    assert signer_from_env() is None                      # no keys -> paper
    p = tmp_path / "k.pem"
    p.write_bytes(pem(ed25519.Ed25519PrivateKey.generate()))
    monkeypatch.setenv("KALSHI_KEY_ID", "kid")
    monkeypatch.setenv("KALSHI_PRIVATE_KEY_PATH", str(p))
    s = signer_from_env()
    assert s.key_id == "kid" and "kid" in repr(s) and "PRIVATE" not in repr(s)
