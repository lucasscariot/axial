"""server.trust_iap_user: only IAP's signed header (ES256) identifies a viewer."""

import json
import time

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from fastapi.testclient import TestClient
from google.auth import jwt
from google.auth.crypt import es

from axial import iap as iap_mod
from axial.app import create_app
from axial.config import ConfigError, load_config
from axial.iap import IAP_CERTS_URL, IAP_ISSUER, IapError, IapVerifier

from .conftest import FakeWarehouse

AUD = "/projects/123456789/locations/europe-west2/services/ops-dashboards"
FILTERS = {"start_date": "2026-11-01", "end_date": "2026-11-08"}


class Key:
    """A locally generated ES256 key pair standing in for one of IAP's signing keys."""

    def __init__(self, kid):
        self.kid = kid
        self.private = ec.generate_private_key(ec.SECP256R1())
        self.pem = self.private.public_key().public_bytes(
            serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo).decode()
        private_pem = self.private.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                                 serialization.NoEncryption())
        self.signer = es.EsSigner.from_string(private_pem, key_id=kid)

    def sign(self, email="accounts.google.com:alice@example.com", *, aud=AUD, iss=IAP_ISSUER,
             iat=None, exp=None, header=None, kid=None):
        now = int(time.time())
        payload = {"aud": aud, "iss": iss, "iat": now if iat is None else iat,
                   "exp": now + 600 if exp is None else exp, "sub": "accounts.google.com:1"}
        if email is not None:
            payload["email"] = email
        return jwt.encode(self.signer, payload, header=header, key_id=kid or self.kid).decode()


class KeyServer:
    """Stands in for https://www.gstatic.com/iap/verify/public_key and counts its fetches."""

    def __init__(self, *keys):
        self.keys = list(keys)
        self.fetches = 0

    def __call__(self, url, method="GET", **kwargs):
        assert url == IAP_CERTS_URL and method == "GET"
        self.fetches += 1
        body = json.dumps({k.kid: k.pem for k in self.keys}).encode()
        return type("Response", (), {"status": 200, "data": body, "headers": {}})()


@pytest.fixture
def key():
    return Key("kid-1")


@pytest.fixture
def keys(key):
    return KeyServer(key)


@pytest.fixture
def verifier(keys):
    return IapVerifier(AUD, fetch=keys)


@pytest.fixture
def iap_app(cfg, store, verifier):
    cfg.trust_iap_user, cfg.iap_audience = True, AUD
    wh = FakeWarehouse()
    with TestClient(create_app(cfg, mode="live", warehouse=wh, store=store, iap=verifier)) as c:
        yield c


def post(client, headers):
    return client.post("/api/datasets", headers=headers,
                       json={"dashboard_id": "booking_ops", "query_id": "bookings_daily", "filters": FILTERS})


def test_a_signed_assertion_records_its_email(iap_app, store, key):
    # the unsigned email header is ignored: only the signed claim counts
    r = post(iap_app, {"X-Goog-IAP-JWT-Assertion": key.sign("accounts.google.com:Alice@Example.com"),
                       "X-Goog-Authenticated-User-Email": "accounts.google.com:mallory@example.com"})
    assert r.status_code == 200, r.text
    assert store.get_request(r.json()["request_id"])["user_email"] == "alice@example.com"


def test_keys_are_fetched_once_and_reused(iap_app, keys, key):
    for _ in range(3):
        assert post(iap_app, {"X-Goog-IAP-JWT-Assertion": key.sign()}).status_code == 200
    assert iap_app.get("/api/meta", headers={"X-Goog-IAP-JWT-Assertion": key.sign()}).status_code == 200
    assert keys.fetches == 1


def forged(key):
    other = Key(key.kid)  # same key id, different private key
    now = int(time.time())
    return {
        "missing": None,
        "spoofed email header only": None,
        "garbage": "not.a.jwt",
        "wrong audience": key.sign(aud="/projects/123456789/locations/europe-west2/services/other"),
        "wrong issuer": key.sign(iss="https://accounts.google.com"),
        "expired": key.sign(iat=now - 1200, exp=now - 600),
        "issued in the future": key.sign(iat=now + 600, exp=now + 1200),
        "signed by another key": other.sign(),
        "unknown key id": Key("kid-2").sign(),
        "no email": key.sign(email=None),
        "bad email": key.sign(email="accounts.google.com:not-an-email"),
        "alg none": key.sign(header={"alg": "none"}).rsplit(".", 1)[0] + ".",
        "alg RS256": key.sign(header={"alg": "RS256"}),
        "too long": "a" * 10000,
    }


@pytest.mark.parametrize("case", list(forged(Key("x"))))
def test_requests_without_a_valid_assertion_are_refused(iap_app, store, key, case):
    assertion = forged(key)[case]
    headers = {"X-Goog-Authenticated-User-Email": "accounts.google.com:ceo@example.com"}
    if assertion is not None:
        headers["X-Goog-IAP-JWT-Assertion"] = assertion
    r = post(iap_app, headers)
    assert r.status_code == 401
    assert "Identity-Aware Proxy" in r.json()["detail"]
    assert iap_app.get("/", headers=headers).status_code == 401  # pages too, not only the API
    assert store.requests_between(0, 1e12) == []  # nothing ran, so nothing is attributed


def test_health_probe_needs_no_assertion(iap_app):
    # Cloud Run's startup probe reaches the container directly, without IAP
    assert iap_app.get("/api/health").json() == {"status": "ok"}


def test_a_rotated_key_is_picked_up(keys, key, monkeypatch):
    monkeypatch.setattr(iap_mod, "CERTS_MIN_REFRESH_SECONDS", 0.0)
    v = IapVerifier(AUD, fetch=keys)
    assert v.verify(key.sign()) == "alice@example.com"
    new = Key("kid-2")
    keys.keys.append(new)
    assert v.verify(new.sign("accounts.google.com:bob@example.com")) == "bob@example.com"
    assert keys.fetches == 2
    with pytest.raises(IapError):  # still unknown after a refresh
        v.verify(Key("kid-3").sign())


def test_unknown_key_ids_do_not_refetch_on_every_request(verifier, keys, key):
    assert verifier.verify(key.sign())
    for _ in range(3):
        with pytest.raises(IapError):
            verifier.verify(Key("kid-9").sign())
    assert keys.fetches == 1  # the cached keys are younger than CERTS_MIN_REFRESH_SECONDS


def test_trusting_iap_users_needs_an_audience(cfg, store):
    cfg.trust_iap_user = True
    with pytest.raises(ConfigError, match="needs server.iap_audience"):
        create_app(cfg, mode="live", warehouse=FakeWarehouse(), store=store)
    cfg.trust_iap_user = False
    create_app(cfg, mode="live", warehouse=FakeWarehouse(), store=store)  # off: nothing to verify


def test_iap_audience_config(repo):
    for aud in (AUD, "/projects/1/global/backendServices/987", "/projects/1/apps/my-project"):
        assert load_config(repo, environ={"AXIAL_SERVER_IAP_AUDIENCE": aud}).iap_audience == aud
    for bad in ("ops-dashboards", "/projects/abc/apps/x", "/projects/1/global/backendServices/x y"):
        with pytest.raises(ConfigError, match="is not an IAP audience"):
            load_config(repo, environ={"AXIAL_SERVER_IAP_AUDIENCE": bad})
    with pytest.raises(ConfigError, match="contradict"):
        load_config(repo, environ={"AXIAL_SERVER_IAP_AUDIENCE": AUD,
                                   "AXIAL_SERVER_INSECURE_TRUST_UNSIGNED_IAP_HEADER": "true"})
    off = load_config(repo, environ={})
    assert off.iap_audience is None and off.insecure_trust_unsigned_iap_header is False


def test_unsigned_header_mode_is_explicit_and_unverified(cfg, store):
    cfg.trust_iap_user, cfg.insecure_trust_unsigned_iap_header = True, True
    with TestClient(create_app(cfg, mode="live", warehouse=FakeWarehouse(), store=store)) as c:
        r = post(c, {"X-Goog-Authenticated-User-Email": "accounts.google.com:dev@example.com"})
        assert r.status_code == 200
        assert store.get_request(r.json()["request_id"])["user_email"] == "dev@example.com"
        assert post(c, {}).status_code == 200  # no header, no user, no refusal
