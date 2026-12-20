"""Passkeys: added with the password (and the code), then sign in alone; a copy, a replay or another site fails."""

from __future__ import annotations

import hashlib
import json
import struct

import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, ed25519
from fastapi.testclient import TestClient

from mas import auth, webauthn
from mas.api import create_app
from mas.config import Config
from mas.db import Database
from mas.host import FixtureHost

PASSWORD = "correct horse battery"
ORIGIN = "http://dash.example.com"


def cbor(value) -> bytes:
    def head(major: int, n: int) -> bytes:
        if n < 24:
            return bytes([major << 5 | n])
        for info, size in ((24, 1), (25, 2), (26, 4), (27, 8)):
            if n < 1 << (8 * size):
                return bytes([major << 5 | info]) + n.to_bytes(size, "big")
        raise ValueError
    if isinstance(value, bool):
        return bytes([0xF5 if value else 0xF4])
    if isinstance(value, int):
        return head(0, value) if value >= 0 else head(1, -1 - value)
    if isinstance(value, bytes):
        return head(2, len(value)) + value
    if isinstance(value, str):
        return head(3, len(value.encode())) + value.encode()
    if isinstance(value, list):
        return head(4, len(value)) + b"".join(cbor(v) for v in value)
    if isinstance(value, dict):
        return head(5, len(value)) + b"".join(cbor(k) + cbor(v) for k, v in value.items())
    raise TypeError(value)


class Authenticator:
    """A passkey provider in software: what a phone or a security key does."""

    def __init__(self, kind: str = "es256", rp_id: str = "dash.example.com", uv: bool = True):
        self.kind, self.rp_id, self.uv = kind, rp_id, uv
        self.key = ec.generate_private_key(ec.SECP256R1()) if kind == "es256" else ed25519.Ed25519PrivateKey.generate()
        self.cred_id = hashlib.sha256(repr(id(self)).encode()).digest()[:16]
        self.count = 0
        self.user_handle = None

    def cose(self) -> bytes:
        pub = self.key.public_key()
        if self.kind == "es256":
            n = pub.public_numbers()
            return cbor({1: 2, 3: -7, -1: 1, -2: n.x.to_bytes(32, "big"), -3: n.y.to_bytes(32, "big")})
        raw = pub.public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
        return cbor({1: 1, 3: -8, -1: 6, -2: raw})

    def auth_data(self, attested: bool) -> bytes:
        flags = 0x01 | (0x04 if self.uv else 0) | (0x40 if attested else 0)
        out = hashlib.sha256(self.rp_id.encode()).digest() + bytes([flags]) + struct.pack(">I", self.count)
        if attested:
            out += b"\0" * 16 + struct.pack(">H", len(self.cred_id)) + self.cred_id + self.cose()
        return out

    def create(self, options: dict, origin: str = ORIGIN) -> dict:
        self.user_handle = options["user"]["id"]
        client = json.dumps({"type": "webauthn.create", "challenge": options["challenge"], "origin": origin}).encode()
        att = cbor({"fmt": "none", "attStmt": {}, "authData": self.auth_data(True)})
        return {"clientDataJSON": webauthn.b64url(client), "attestationObject": webauthn.b64url(att)}

    def get(self, options: dict, origin: str = ORIGIN) -> dict:
        self.count += 1
        client = json.dumps({"type": "webauthn.get", "challenge": options["challenge"], "origin": origin}).encode()
        data = self.auth_data(False)
        signed = data + hashlib.sha256(client).digest()
        sig = self.key.sign(signed, ec.ECDSA(hashes.SHA256())) if self.kind == "es256" else self.key.sign(signed)
        return {"id": webauthn.b64url(self.cred_id), "response": {
            "clientDataJSON": webauthn.b64url(client), "authenticatorData": webauthn.b64url(data),
            "signature": webauthn.b64url(sig), "userHandle": self.user_handle}}


@pytest.fixture
def env(tmp_path):
    import server
    db = Database(tmp_path / "m.db")
    db.create_user("admin", auth.hash_password(PASSWORD))
    app = create_app(FixtureHost(server.build(tmp_path / "srv")), Config(cookie_secure=False), db, background=False)
    client = TestClient(app, base_url="http://dash.example.com")
    csrf = client.post("/api/login", json={"username": "admin", "password": PASSWORD}).json()["csrf"]
    client.headers["x-csrf-token"] = csrf
    return client, db


def add(client, device: Authenticator, name="Phone", password=PASSWORD):
    r = client.post("/api/account/passkeys/options", json={"password": password})
    if r.status_code != 200:
        return r
    options = r.json()
    assert options["authenticatorSelection"]["userVerification"] == "required"
    return client.post("/api/account/passkeys", json={"challenge": options["challenge"], "name": name,
                                                      "response": device.create(options)})


def sign_in(app, device: Authenticator, origin: str = ORIGIN, base="http://dash.example.com"):
    visitor = TestClient(app, base_url=base)
    options = visitor.post("/api/login/passkey/options").json()
    return visitor, visitor.post("/api/login/passkey", json={"challenge": options["challenge"],
                                                              **device.get(options, origin)})


@pytest.mark.parametrize("kind", ["es256", "eddsa"])
def test_a_passkey_added_with_the_password_signs_in_alone(env, kind):
    client, db = env
    phone = Authenticator(kind)
    r = add(client, phone)
    assert r.status_code == 200, r.text
    assert [p["name"] for p in client.get("/api/account/passkeys").json()] == ["Phone"]
    visitor, r = sign_in(client.app, phone)
    assert r.status_code == 200, r.text
    assert r.json()["username"] == "admin" and visitor.get("/api/session").status_code == 200
    assert client.get("/api/account/passkeys").json()[0]["last_used"]


def test_adding_one_costs_the_password(env):
    client, _ = env
    assert add(client, Authenticator(), password="wrong").status_code == 403
    assert client.get("/api/account/passkeys").json() == []


def test_a_device_that_does_not_check_its_user_is_refused(env):
    client, _ = env
    r = add(client, Authenticator(uv=False))
    assert r.status_code == 400 and "fingerprint" in r.json()["detail"]


def test_another_site_a_replay_or_a_copy_cannot_sign_in(env):
    client, db = env
    phone = Authenticator()
    assert add(client, phone).status_code == 200
    # a phishing page: the browser writes its own origin in what the device signs
    _, r = sign_in(client.app, phone, origin="https://dash-example.evil")
    assert r.status_code == 401 and "another site" in r.json()["detail"]
    # the same answer twice: the challenge is gone after the first
    visitor = TestClient(client.app, base_url="http://dash.example.com")
    options = visitor.post("/api/login/passkey/options").json()
    answer = {"challenge": options["challenge"], **phone.get(options)}
    assert visitor.post("/api/login/passkey", json=answer).status_code == 200
    assert visitor.post("/api/login/passkey", json=answer).status_code == 401
    # a cloned key whose counter is behind
    phone.count = 0
    _, r = sign_in(client.app, phone)
    assert r.status_code == 401 and "copied" in r.json()["detail"]
    # a challenge made for adding a passkey does not sign in
    options = client.post("/api/account/passkeys/options", json={"password": PASSWORD}).json()
    phone.count = 99
    r = TestClient(client.app, base_url="http://dash.example.com").post(
        "/api/login/passkey", json={"challenge": options["challenge"], **phone.get(options)})
    assert r.status_code == 401


def test_a_passkey_of_another_name_of_the_server_is_not_used(env):
    client, _ = env
    phone = Authenticator()
    assert add(client, phone).status_code == 200
    phone.rp_id = "other.example.com"
    _, r = sign_in(client.app, phone, origin="http://other.example.com", base="http://other.example.com")
    assert r.status_code == 401


def test_removing_one_costs_the_password_and_a_password_change_removes_them(env):
    client, db = env
    phone, key = Authenticator(), Authenticator("eddsa")
    assert add(client, phone).status_code == 200 and add(client, key, "Key").status_code == 200
    first = client.get("/api/account/passkeys").json()[0]["id"]
    assert client.post(f"/api/account/passkeys/{first}/delete", json={"password": "nope"}).status_code == 403
    assert client.post(f"/api/account/passkeys/{first}/delete", json={"password": PASSWORD}).status_code == 200
    _, r = sign_in(client.app, phone)
    assert r.status_code == 401
    r = client.post("/api/account/password", json={"current": PASSWORD, "new": "another long passphrase 42"})
    assert r.status_code == 200 and r.json()["passkeys_removed"] == 1
    assert db.list_passkeys(1) == []


def test_an_ip_address_cannot_hold_passkeys(env):
    client, _ = env
    r = TestClient(client.app, base_url="http://192.0.2.10").post("/api/login/passkey/options")
    assert r.status_code == 400


def test_an_api_token_never_reaches_them():
    assert not auth.api_token_allowed("/api/account/passkeys")
    assert not auth.api_token_allowed("/api/account/passkeys/options")


def test_cbor_refuses_what_it_cannot_read():
    for bad in (b"", b"\x5f", b"\x9f", b"\xbf", b"\x58\x10", b"\x81" * 20 + b"\x00"):
        with pytest.raises(webauthn.WebAuthnError):
            webauthn.cbor_decode(bad)


def test_asking_for_sign_in_challenges_is_counted(env):
    """A flood of them pushed out the challenge of whoever was signing in, and those of a passkey being added."""
    client, db = env
    visitor = TestClient(client.app, base_url="http://dash.example.com")
    codes = [visitor.post("/api/login/passkey/options").status_code for _ in range(31)]
    assert codes[:30] == [200] * 30 and codes[30] == 429
    phone = Authenticator("es256")
    assert add(client, phone).status_code == 200  # adding one is counted apart
