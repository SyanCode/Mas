"""Adding a server found on the network without copying a join token: a code to compare, one click to accept.

A (the main server) and B (the server found) agree on a key over the plain private network, and a person makes
sure nobody sits in between by comparing six digits:

1. A sends the hash of its public key and nonce (it can no longer change them);
2. B answers its own public key;
3. A reveals its key and nonce. Both derive the same code from everything exchanged, and show it.

Someone relaying the two halves has to choose their keys before seeing the honest ones: one chance in a million
per attempt that the codes match, and every attempt is a request a person must accept on B. Once accepted, B makes
a join token and seals it with the agreed key (X25519, HKDF): the token never crosses the network in clear, and
from there everything works as with a token pasted by hand.
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import re
import secrets
import threading
import time

from cryptography.fernet import Fernet, InvalidToken
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey, X25519PublicKey
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from mas.cluster import Cluster, ClusterError, validate_address

log = logging.getLogger(__name__)

TTL = 600          # seconds a request waits for a person
MAX_WAITING = 5    # requests waiting at once on a server
HEX64 = re.compile(r"^[0-9a-f]{64}$")


def commitment(pub: str, nonce: str) -> str:
    return hashlib.sha256(f"mas-pair-1|{pub}|{nonce}".encode()).hexdigest()


def _transcript(pub_a: str, pub_b: str, nonce: str) -> bytes:
    return hashlib.sha256(f"mas-pair-2|{pub_a}|{pub_b}|{nonce}".encode()).digest()


def code_of(pub_a: str, pub_b: str, nonce: str) -> str:
    digits = int.from_bytes(hashlib.sha256(b"code" + _transcript(pub_a, pub_b, nonce)).digest()[:8], "big") % 1_000_000
    return f"{digits:06d}"


def _box(private: X25519PrivateKey, peer: str, pub_a: str, pub_b: str, nonce: str) -> Fernet:
    try:
        shared = private.exchange(X25519PublicKey.from_public_bytes(bytes.fromhex(peer)))
    except ValueError:  # a low-order point
        raise ClusterError("invalid public key") from None
    key = HKDF(hashes.SHA256(), 32, _transcript(pub_a, pub_b, nonce), b"mas-pair-token").derive(shared)
    return Fernet(base64.urlsafe_b64encode(key))


def _new_key() -> tuple[X25519PrivateKey, str]:
    key = X25519PrivateKey.generate()
    return key, key.public_key().public_bytes_raw().hex()


class Pairing:
    def __init__(self, cluster: Cluster) -> None:
        self.cluster, self.db = cluster, cluster.db
        self.joins: dict[str, dict] = {}  # requests this server sent (lost with a restart: asked again)
        self.lock = threading.Lock()
        self.poll_every = 2.0
        self.on_joined = None  # (server id, options) -> notes, set by the API

    # -- B: the server that was found -------------------------------------------------------------------

    def _clean(self) -> None:
        self.db.delete_pairings_before(time.time() - TTL)

    def open(self, name: str, commit: str, client: str, local: str | None) -> dict:
        if not self.cluster.config.cluster_discoverable:
            raise ClusterError("this server does not accept requests (sudo mas cluster show)")
        if not HEX64.fullmatch(commit):
            raise ClusterError("invalid request")
        with self.lock:
            self._clean()
            rows = self.db.list_pairings()
            for row in rows:  # one request per address: asking again replaces it
                if row["client"] == client and row["state"] in ("new", "waiting"):
                    self.db.delete_pairing(row["id"])
            if sum(1 for r in rows if r["client"] != client and r["state"] in ("new", "waiting")) >= MAX_WAITING:
                raise ClusterError("too many requests are waiting on this server")
            key, pub = _new_key()
            rid = secrets.token_hex(16)
            clean = "".join(c for c in name if c.isprintable()).strip()[:60] or client
            self.db.add_pairing(rid, name=clean, client=client, local=local, commitment=commit,
                                secret=key.private_bytes_raw().hex(), created=time.time())
        return {"id": rid, "pub": pub, "name": self.cluster.name()}

    def reveal(self, rid: str, pub: str, nonce: str) -> None:
        """The second message: must match the hash received first; the code is shown from here on."""
        self._clean()
        row = self.db.get_pairing(rid)
        if row is None or row["state"] != "new":
            raise ClusterError("unknown or expired request")
        if not HEX64.fullmatch(pub) or not HEX64.fullmatch(nonce) \
                or not secrets.compare_digest(commitment(pub, nonce), row["commitment"]):
            self.db.delete_pairing(rid)
            raise ClusterError("this request was altered on the way")
        own = X25519PrivateKey.from_private_bytes(bytes.fromhex(row["secret"])).public_key().public_bytes_raw().hex()
        self.db.update_pairing(rid, "new", state="waiting", pub=pub, nonce=nonce, code=code_of(pub, own, nonce))
        self.db.audit("cluster", "pair-request", True, detail=f"{row['name']} ({row['client']})")

    def result(self, rid: str) -> dict:
        self._clean()
        row = self.db.get_pairing(rid)
        if row is None:
            return {"state": "expired"}
        return {"state": row["state"], **({"sealed": row["result"]} if row["state"] == "accepted" else {})}

    def requests(self) -> list[dict]:
        self._clean()
        return [{"id": r["id"], "name": r["name"], "address": r["client"], "code": r["code"],
                 "expires_in": max(0, round(r["created"] + TTL - time.time()))}
                for r in self.db.list_pairings() if r["state"] == "waiting"]

    def accept(self, rid: str, actor: str) -> dict:
        """A person compared the codes: that server may drive this one."""
        self._clean()
        row = self.db.get_pairing(rid)
        if row is None or row["state"] != "waiting":
            raise ClusterError("unknown or expired request")
        former = self.cluster.superseded() is not None
        if self.db.list_cluster_servers() and not former:
            raise ClusterError("this server already drives others: remove them from its Servers page first")
        if not self.db.update_pairing(rid, "waiting", state="accepting"):  # two clicks: one token
            raise ClusterError("unknown or expired request")
        try:
            if self.cluster.address() is None:
                self.cluster.configure(None, validate_address(row["local"] or ""))
            key = X25519PrivateKey.from_private_bytes(bytes.fromhex(row["secret"]))
            own = key.public_key().public_bytes_raw().hex()
            box = _box(key, row["pub"], row["pub"], own, row["nonce"])
        except (ClusterError, ValueError) as exc:
            self.db.delete_pairing(rid)
            raise ClusterError(str(exc)) from None
        if former:
            self.cluster.forget_servers()
        token = self.cluster.create_token(row["name"])
        self.db.update_pairing(rid, "accepting", state="accepted", secret="",
                               result=box.encrypt(json.dumps({"token": token}).encode()).decode())
        self.db.audit(actor, "pair-accept", True, detail=f"{row['name']} ({row['client']})")
        notes = self.cluster.allow_from(row["client"])
        return {"name": row["name"], "address": row["client"], "notes": notes}

    def refuse(self, rid: str, actor: str) -> None:
        row = self.db.get_pairing(rid)
        if row is not None and row["state"] in ("new", "waiting") \
                and self.db.update_pairing(rid, row["state"], state="refused", secret=""):
            self.db.audit(actor, "pair-refuse", True, detail=f"{row['name']} ({row['client']})")

    # -- A: the server that adds another one ------------------------------------------------------------

    def _post(self, url: str, body: dict | None, method: str = "POST") -> dict:
        data = None if body is None else json.dumps(body).encode()
        headers = {"Accept": "application/json", **({"Content-Type": "application/json"} if data else {})}
        try:
            status, payload = self.cluster.opener(method, url, headers, data, 8)
        except (OSError, ValueError) as exc:
            raise ClusterError(f"no answer from that server ({getattr(exc, 'reason', exc)}). If it has a firewall, "
                               "run on it: sudo mas cluster open") from None
        if status >= 400 or not isinstance(payload, dict):
            detail = payload.get("detail") if isinstance(payload, dict) else None
            raise ClusterError(str(detail)[:300] if isinstance(detail, str) else f"that server answered HTTP {status}")
        return payload

    def ask(self, address: str, port: int, options: dict, actor: str) -> dict:
        """Send a request to a server; returns the code to compare. The answer is waited for in the background."""
        address = validate_address(address)
        if self.cluster.address_known(address):
            raise ClusterError("this server is already in the cluster")
        host = f"[{address}]" if ":" in address else address
        base = f"http://{host}:{port}"
        key, pub = _new_key()
        nonce = secrets.token_hex(32)
        opened = self._post(f"{base}/api/cluster/pair", {"name": self.cluster.name(), "commit": commitment(pub, nonce)})
        rid, peer = opened.get("id"), opened.get("pub")
        if not isinstance(rid, str) or not re.fullmatch(r"[0-9a-f]{32}", rid) \
                or not isinstance(peer, str) or not HEX64.fullmatch(peer):
            raise ClusterError("that server sent an answer Mas does not understand")
        box = _box(key, peer, pub, peer, nonce)
        self._post(f"{base}/api/cluster/pair/{rid}", {"pub": pub, "nonce": nonce})
        name = opened["name"] if isinstance(opened.get("name"), str) else address
        join = {"id": secrets.token_hex(8), "name": "".join(c for c in name if c.isprintable())[:60] or address,
                "address": address, "code": code_of(pub, peer, nonce), "state": "waiting", "error": None, "notes": [],
                "server_id": None, "at": time.time()}
        with self.lock:
            now = time.time()
            self.joins = {k: v for k, v in self.joins.items() if now - v["at"] < 2 * TTL and v["address"] != address}
            self.joins[join["id"]] = join
        threading.Thread(target=self._wait, args=(join, base, rid, box, options, actor), daemon=True,
                         name="mas-pair").start()
        return dict(join)

    def _wait(self, join: dict, base: str, rid: str, box: Fernet, options: dict, actor: str) -> None:
        deadline = time.monotonic() + TTL
        try:
            while time.monotonic() < deadline and self.joins.get(join["id"]) is join:
                time.sleep(self.poll_every)
                try:
                    got = self._post(f"{base}/api/cluster/pair/{rid}", None, "GET")
                except ClusterError:
                    continue  # it may be restarting; the deadline decides
                if got.get("state") in ("refused", "expired"):
                    join["state"] = got["state"]
                    return
                if got.get("state") == "accepted":
                    self._finish(join, base, box, got.get("sealed"), options, actor)
                    return
            join["state"] = "expired"
        except ClusterError as exc:
            join.update(state="failed", error=str(exc))
        except Exception:  # noqa: BLE001 - shown on the page instead of a request that waits forever
            log.exception("pairing failed")
            join.update(state="failed", error="unexpected error: see the logs of Mas")

    def _finish(self, join: dict, base: str, box: Fernet, sealed, options: dict, actor: str) -> None:
        try:
            token = json.loads(box.decrypt(str(sealed).encode()))["token"]
        except (InvalidToken, ValueError, KeyError, TypeError):
            raise ClusterError("the answer does not open: someone may be altering this network") from None
        join["state"] = "joining"
        added = self.cluster.add_server(base, token)
        self.db.audit(actor, "cluster-join", True, detail=f"{added['name']} ({base}), code compared")
        notes = self.on_joined(added["id"], options) if self.on_joined else []
        join.update(state="joined", server_id=added["id"], notes=notes)
