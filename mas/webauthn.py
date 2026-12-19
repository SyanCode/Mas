"""Passkeys (WebAuthn): sign in with the device's lock (fingerprint, face, PIN) instead of a password and a code.

Only what Mas needs, on top of ``cryptography``: no attestation is asked for (``"none"``), the device must check its
user (the UV flag: a passkey is then two factors on its own), ES256, EdDSA and RS256 keys. A challenge is used once,
for one purpose, within five minutes.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
import struct
import threading
import time
from dataclasses import dataclass

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec, ed25519, padding, rsa

CHALLENGE_TTL = 300
MAX_CHALLENGES = 10_000
ALGORITHMS = (-7, -8, -257)  # ES256, EdDSA, RS256: what every passkey provider offers
FLAG_UP, FLAG_UV, FLAG_AT = 0x01, 0x04, 0x40


class WebAuthnError(Exception):
    pass


def b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def unb64url(text: str) -> bytes:
    if not isinstance(text, str) or len(text) > 100_000:
        raise WebAuthnError("malformed value")
    try:
        return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))
    except (ValueError, TypeError) as exc:
        raise WebAuthnError("malformed value") from exc


# -- CBOR, the subset authenticators send -------------------------------------------------------------------------

def cbor_decode(data: bytes, pos: int = 0, depth: int = 0) -> tuple[object, int]:
    if depth > 8:
        raise WebAuthnError("CBOR nested too deep")
    try:
        head = data[pos]
    except IndexError:
        raise WebAuthnError("CBOR truncated") from None
    major, info = head >> 5, head & 0x1F
    pos += 1
    if info < 24:
        arg = info
    elif info in (24, 25, 26, 27):
        size = 1 << (info - 24)
        if pos + size > len(data):
            raise WebAuthnError("CBOR truncated")
        arg = int.from_bytes(data[pos:pos + size], "big")
        pos += size
    else:
        raise WebAuthnError("CBOR item not supported")
    if major == 0:
        return arg, pos
    if major == 1:
        return -1 - arg, pos
    if major in (2, 3):
        if pos + arg > len(data):
            raise WebAuthnError("CBOR truncated")
        raw = data[pos:pos + arg]
        pos += arg
        if major == 2:
            return bytes(raw), pos
        try:
            return raw.decode("utf-8"), pos
        except UnicodeDecodeError:
            raise WebAuthnError("CBOR text is not UTF-8") from None
    if major == 4:
        if arg > 64:
            raise WebAuthnError("CBOR array too long")
        out = []
        for _ in range(arg):
            item, pos = cbor_decode(data, pos, depth + 1)
            out.append(item)
        return out, pos
    if major == 5:
        if arg > 64:
            raise WebAuthnError("CBOR map too long")
        result: dict = {}
        for _ in range(arg):
            key, pos = cbor_decode(data, pos, depth + 1)
            if isinstance(key, (list, dict)):
                raise WebAuthnError("CBOR key not supported")
            result[key], pos = cbor_decode(data, pos, depth + 1)
        return result, pos
    if major == 7 and info in (20, 21, 22):
        return {20: False, 21: True, 22: None}[info], pos
    raise WebAuthnError("CBOR item not supported")


# -- challenges ----------------------------------------------------------------------------------------------------

@dataclass
class Pending:
    purpose: str  # "register" or "login"
    user_id: int | None
    rp_id: str
    origin: str
    expires: float


class Challenges:
    """Challenges handed out and not used yet: each one works once, for what it was made for."""

    def __init__(self) -> None:
        self._items: dict[str, Pending] = {}
        self._lock = threading.Lock()

    def new(self, purpose: str, user_id: int | None, rp_id: str, origin: str) -> str:
        challenge = b64url(secrets.token_bytes(32))
        now = time.monotonic()
        with self._lock:
            for key in [k for k, p in self._items.items() if p.expires < now]:
                del self._items[key]
            if len(self._items) >= MAX_CHALLENGES:  # a flood: the oldest ones go
                for key in sorted(self._items, key=lambda k: self._items[k].expires)[:MAX_CHALLENGES // 2]:
                    del self._items[key]
            self._items[challenge] = Pending(purpose, user_id, rp_id, origin, now + CHALLENGE_TTL)
        return challenge

    def take(self, challenge: str, purpose: str) -> Pending:
        with self._lock:
            found = self._items.pop(challenge, None) if isinstance(challenge, str) else None
        if found is None or found.purpose != purpose or found.expires < time.monotonic():
            raise WebAuthnError("this request expired, try again")
        return found


# -- what the browser sends ----------------------------------------------------------------------------------------

def _client_data(raw: bytes, kind: str, challenge: str, origin: str) -> None:
    try:
        data = json.loads(raw)
    except ValueError:
        raise WebAuthnError("malformed client data") from None
    if not isinstance(data, dict) or data.get("type") != kind:
        raise WebAuthnError("wrong kind of answer")
    if not hmac.compare_digest(str(data.get("challenge", "")), challenge):
        raise WebAuthnError("this answer is for another request")
    if data.get("origin") != origin:
        raise WebAuthnError(f"this answer comes from another site ({str(data.get('origin'))[:80]})")
    if data.get("crossOrigin") is True:
        raise WebAuthnError("asked from inside another site's page")


@dataclass
class AuthData:
    rp_id_hash: bytes
    flags: int
    sign_count: int
    credential_id: bytes | None = None
    public_key: dict | None = None
    public_key_raw: bytes | None = None


def parse_auth_data(raw: bytes) -> AuthData:
    if len(raw) < 37:
        raise WebAuthnError("authenticator data too short")
    rp_hash, flags, count = raw[:32], raw[32], struct.unpack(">I", raw[33:37])[0]
    out = AuthData(rp_hash, flags, count)
    if flags & FLAG_AT:
        if len(raw) < 55:
            raise WebAuthnError("authenticator data too short")
        length = struct.unpack(">H", raw[53:55])[0]
        if length > 1023 or len(raw) < 55 + length:
            raise WebAuthnError("credential id too long")
        out.credential_id = raw[55:55 + length]
        key, end = cbor_decode(raw, 55 + length)
        if not isinstance(key, dict):
            raise WebAuthnError("malformed public key")
        out.public_key, out.public_key_raw = key, raw[55 + length:end]
    return out


def _check_flags(auth: AuthData, rp_id: str) -> None:
    if not hmac.compare_digest(auth.rp_id_hash, hashlib.sha256(rp_id.encode()).digest()):
        raise WebAuthnError("this passkey belongs to another site")
    if not auth.flags & FLAG_UP:
        raise WebAuthnError("the device did not ask for your presence")
    if not auth.flags & FLAG_UV:
        raise WebAuthnError("the device did not check it was you (fingerprint, face or PIN): use one that does")


def load_key(cose: dict):
    alg, kty = cose.get(3), cose.get(1)
    if alg == -7 and kty == 2 and cose.get(-1) == 1:
        x, y = cose.get(-2), cose.get(-3)
        if not (isinstance(x, bytes) and isinstance(y, bytes) and len(x) == len(y) == 32):
            raise WebAuthnError("malformed public key")
        return alg, ec.EllipticCurvePublicNumbers(int.from_bytes(x, "big"), int.from_bytes(y, "big"),
                                                  ec.SECP256R1()).public_key()
    if alg == -8 and kty == 1 and cose.get(-1) == 6:
        x = cose.get(-2)
        if not (isinstance(x, bytes) and len(x) == 32):
            raise WebAuthnError("malformed public key")
        return alg, ed25519.Ed25519PublicKey.from_public_bytes(x)
    if alg == -257 and kty == 3:
        n, e = cose.get(-1), cose.get(-2)
        if not (isinstance(n, bytes) and isinstance(e, bytes) and 256 <= len(n) <= 512):
            raise WebAuthnError("malformed public key")
        return alg, rsa.RSAPublicNumbers(int.from_bytes(e, "big"), int.from_bytes(n, "big")).public_key()
    raise WebAuthnError("this kind of key is not supported")


def _verify(cose: dict, signature: bytes, signed: bytes) -> None:
    alg, key = load_key(cose)
    try:
        if alg == -7:
            key.verify(signature, signed, ec.ECDSA(hashes.SHA256()))
        elif alg == -8:
            key.verify(signature, signed)
        else:
            key.verify(signature, signed, padding.PKCS1v15(), hashes.SHA256())
    except (InvalidSignature, ValueError):
        raise WebAuthnError("the signature does not match this passkey") from None


@dataclass
class NewCredential:
    credential_id: str  # base64url
    public_key: bytes  # the COSE key as the device sent it
    sign_count: int


def verify_registration(response: dict, pending: Pending, challenge: str) -> NewCredential:
    """``response``: the JSON of navigator.credentials.create() (clientDataJSON, attestationObject in base64url)."""
    _client_data(unb64url(response.get("clientDataJSON", "")), "webauthn.create", challenge, pending.origin)
    attestation, _ = cbor_decode(unb64url(response.get("attestationObject", "")))
    if not isinstance(attestation, dict) or not isinstance(attestation.get("authData"), bytes):
        raise WebAuthnError("malformed attestation")
    auth = parse_auth_data(attestation["authData"])
    _check_flags(auth, pending.rp_id)
    if auth.credential_id is None or auth.public_key is None:
        raise WebAuthnError("no credential in the answer")
    load_key(auth.public_key)  # a key Mas can use later, or refused now
    return NewCredential(b64url(auth.credential_id), auth.public_key_raw, auth.sign_count)


def verify_assertion(response: dict, pending: Pending, challenge: str, public_key: bytes, stored_count: int) -> int:
    """``response``: the JSON of navigator.credentials.get(). Returns the new signature counter."""
    client_raw = unb64url(response.get("clientDataJSON", ""))
    _client_data(client_raw, "webauthn.get", challenge, pending.origin)
    auth_raw = unb64url(response.get("authenticatorData", ""))
    auth = parse_auth_data(auth_raw)
    _check_flags(auth, pending.rp_id)
    cose, _ = cbor_decode(public_key)
    if not isinstance(cose, dict):
        raise WebAuthnError("stored key unreadable")
    _verify(cose, unb64url(response.get("signature", "")), auth_raw + hashlib.sha256(client_raw).digest())
    if auth.sign_count and stored_count and auth.sign_count <= stored_count:
        # a counter that goes back: two copies of the same key exist (a cloned security key)
        raise WebAuthnError("this passkey's counter went back: it may have been copied, remove it and add it again")
    return auth.sign_count


def user_handle(user_id: int) -> str:
    return b64url(f"mas:{user_id}".encode())
