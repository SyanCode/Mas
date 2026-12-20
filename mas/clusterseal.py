"""Sealed calls between Mas servers: the join token never travels, the bodies are encrypted.

The primary reaches an agent over ``http://`` on a private network (VPC, LAN, WireGuard): anyone on that
network would read a bearer token and every secret of the state. Instead, both sides derive two keys from the
token's SHA-256 (the primary holds the token, the driven server keeps only its hash):

- a request carries ``Authorization: MasSeal <kid>.<ts>.<nonce>.<mac>``, an HMAC over the method, path,
  the primary's epoch header, the time, a single-use nonce and the body. A copy replayed later or elsewhere fails;
- request and response bodies are ``{"sealed": "<Fernet token>"}`` (AES-CBC + HMAC); an answer also seals the
  nonce of its request (``"v": 2``), so an older answer cannot be sent back in its place.

A driven server that has received one sealed call for a token refuses that token as a bearer afterwards, and the
primary never falls back for a server that answered sealed once: a downgrade needs a server never reached sealed.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
import threading
import time
from collections import OrderedDict
from collections.abc import Callable

from cryptography.fernet import Fernet, InvalidToken

SCHEME = "MasSeal"
PEER_HEADER = b"x-mas-peer"  # set by the middleware only: the hash of the token that signed the call
SKEW = 300                   # seconds a request may be early or late
KID_LEN = 16
MAX_BODY = 6 * 1024 * 1024  # a sealed state or copy, encrypted


def keys(token_hash: str) -> tuple[bytes, Fernet]:
    """(MAC key, Fernet) of a join token, from its SHA-256 hex."""
    root = bytes.fromhex(token_hash)
    mac = hmac.new(root, b"mas-cluster-mac", hashlib.sha256).digest()
    enc = hmac.new(root, b"mas-cluster-enc", hashlib.sha256).digest()
    return mac, Fernet(base64.urlsafe_b64encode(enc))


def _signed(method: str, path: str, primary: str, ts: str, nonce: str, body: bytes) -> bytes:
    return "\n".join((method.upper(), path, primary, ts, nonce, hashlib.sha256(body).hexdigest())).encode()


def seal_request(token_hash: str, method: str, path: str, primary: str, body: dict | None) -> tuple[str, bytes | None]:
    """(Authorization header, body bytes) for a call signed with the token of ``token_hash``."""
    mac, fernet = keys(token_hash)
    data = None if body is None else json.dumps({"sealed": fernet.encrypt(json.dumps(body).encode()).decode()}).encode()
    ts, nonce = str(int(time.time())), secrets.token_hex(12)
    sig = hmac.new(mac, _signed(method, path, primary, ts, nonce, data or b""), hashlib.sha256).hexdigest()
    return f"{SCHEME} {token_hash[:KID_LEN]}.{ts}.{nonce}.{sig}", data


def nonce_of(authorization: str) -> str:
    """The nonce of a MasSeal Authorization header (the answer must be sealed for it)."""
    parts = authorization.split(".")
    return parts[2] if authorization.startswith(SCHEME + " ") and len(parts) == 4 else ""


def is_sealed(payload) -> bool:
    return isinstance(payload, dict) and isinstance(payload.get("sealed"), str) and (
        set(payload) == {"sealed"} or (set(payload) == {"sealed", "v"} and payload["v"] == 2))


def open_payload(token_hash: str, payload, nonce: str | None = None):
    """A sealed answer opened (anything else is returned as is: an error from a proxy, an older server).

    An answer of version 2 is sealed with the nonce of its request inside: an older answer of the same server,
    recorded on the network and sent back for another request, does not open."""
    if not is_sealed(payload):
        return payload
    try:
        plain = keys(token_hash)[1].decrypt(payload["sealed"].encode())
    except InvalidToken:
        raise ValueError("a sealed answer that does not open with this token") from None
    if payload.get("v") == 2:
        bound, _, plain = plain.partition(b"\n")
        if nonce is not None and not hmac.compare_digest(bound, nonce.encode()):
            raise ValueError("a sealed answer that is not the answer to this request")
    try:
        return json.loads(plain)
    except ValueError:
        raise ValueError("a sealed answer that does not open with this token") from None


class _Nonces:
    """Nonces seen in the last SKEW*2 seconds (bounded)."""

    def __init__(self, size: int = 50_000, store: Callable[[list[str], float], bool] | None = None) -> None:
        self.seen: OrderedDict[str, float] = OrderedDict()
        self.size = size
        self.lock = threading.Lock()
        self.store = store  # Database.seen_before: the nonces outlive a restart (else replayable just after one)

    def fresh(self, nonce: str, now: float) -> bool:
        with self.lock:
            while self.seen and (len(self.seen) >= self.size or next(iter(self.seen.values())) < now - 2 * SKEW):
                self.seen.popitem(last=False)
            if nonce in self.seen:
                return False
            if self.store is not None and self.store([f"cluster-nonce:{nonce}"], 2 * SKEW + 60):
                return False
            self.seen[nonce] = now
            return True


class SealMiddleware:
    """ASGI middleware for the calls under /api/cluster/: checks a MasSeal signature, opens the body, marks the
    request with the token's hash (``x-mas-peer``), and seals the answer. Anything else passes untouched, minus
    a forged ``x-mas-peer``."""

    def __init__(self, app, lookup: Callable[[str], str | None],
                 store: Callable[[list[str], float], bool] | None = None) -> None:
        self.app, self.lookup, self.nonces = app, lookup, _Nonces(store=store)

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        headers = [(k, v) for k, v in scope["headers"] if k != PEER_HEADER]
        scope = {**scope, "headers": headers}
        auth = next((v.decode("latin-1") for k, v in headers if k == b"authorization"), "")
        if not scope["path"].startswith("/api/cluster/") or not auth.startswith(SCHEME + " "):
            return await self.app(scope, receive, send)

        # What can be checked without the body is checked first: a stranger on the network (no known key, a stale
        # time) is refused before Mas reads megabytes for it.
        if self._header(auth) is None:
            return await _answer(send, 401, {"detail": "invalid cluster signature"})
        parts: list[bytes] = []
        size = 0
        while True:
            message = await receive()
            parts.append(message.get("body", b""))
            size += len(parts[-1])
            if size > MAX_BODY:
                return await _answer(send, 413, {"detail": "too large"})
            if not message.get("more_body"):
                break
        body = b"".join(parts)
        token_hash, plain = self._open(scope, headers, auth, body)
        nonce = nonce_of(auth).encode()
        if token_hash is None:
            return await _answer(send, 401, {"detail": "invalid cluster signature"})
        _, fernet = keys(token_hash)
        if plain is None:
            return await _answer(send, 400, {"detail": "invalid sealed body"})
        scope["headers"] = [(k, v) for k, v in headers if k not in (b"authorization", b"content-length")] + [
            (PEER_HEADER, token_hash.encode()), (b"content-length", str(len(plain)).encode())]
        sent = False

        async def replay():
            nonlocal sent
            if sent:
                return {"type": "http.disconnect"}
            sent = True
            return {"type": "http.request", "body": plain, "more_body": False}

        start: dict = {}
        chunks: list[bytes] = []

        async def capture(message):
            if message["type"] == "http.response.start":
                start.update(message)
            elif message["type"] == "http.response.body":
                chunks.append(message.get("body", b""))
                if not message.get("more_body"):
                    sealed = json.dumps({"sealed": fernet.encrypt(nonce + b"\n" + b"".join(chunks)).decode(),
                                         "v": 2}).encode()
                    out = [(k, v) for k, v in start.get("headers", []) if k.lower() not in (b"content-length", b"content-type")]
                    await send({"type": "http.response.start", "status": start.get("status", 200),
                                "headers": out + [(b"content-type", b"application/json"),
                                                  (b"content-length", str(len(sealed)).encode())]})
                    await send({"type": "http.response.body", "body": sealed})

        await self.app(scope, replay, capture)

    def _header(self, auth: str) -> tuple[str, str, str, str, str] | None:
        """(token hash, kid, ts, nonce, sig) of a well-formed, current header with a known key; else None."""
        try:
            kid, ts, nonce, sig = auth[len(SCHEME) + 1:].strip().split(".")
            when = int(ts)
        except ValueError:
            return None
        if len(kid) != KID_LEN or abs(time.time() - when) > SKEW or not 16 <= len(nonce) <= 64:
            return None
        token_hash = self.lookup(kid)
        return None if token_hash is None else (token_hash, kid, ts, nonce, sig)

    def _open(self, scope, headers, auth: str, body: bytes) -> tuple[str | None, bytes | None]:
        found = self._header(auth)
        if found is None:
            return None, None
        token_hash, kid, ts, nonce, sig = found
        now = time.time()
        mac, fernet = keys(token_hash)
        query = scope.get("query_string", b"").decode("latin-1")
        path = scope["path"] + (f"?{query}" if query else "")
        primary = next((v.decode("latin-1") for k, v in headers if k == b"x-mas-primary"), "")
        expected = hmac.new(mac, _signed(scope["method"], path, primary, ts, nonce, body), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(expected, sig) or not self.nonces.fresh(nonce, now):
            return None, None
        if not body:
            return token_hash, b""
        try:
            wrapped = json.loads(body)
            return token_hash, fernet.decrypt(wrapped["sealed"].encode())
        except (ValueError, KeyError, TypeError, InvalidToken):
            return token_hash, None


async def _answer(send, status: int, payload: dict) -> None:
    data = json.dumps(payload).encode()
    await send({"type": "http.response.start", "status": status,
                "headers": [(b"content-type", b"application/json"), (b"content-length", str(len(data)).encode())]})
    await send({"type": "http.response.body", "body": data})
