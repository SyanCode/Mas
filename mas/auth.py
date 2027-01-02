"""Authentication: argon2 passwords, TOTP second factor, sessions, rate limiting."""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import json
import re
import secrets
import threading
import time
from collections import deque
from dataclasses import dataclass

import pyotp
from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerifyMismatchError

from mas.db import Database

MIN_PASSWORD_LENGTH = 10
USERNAME_RE = re.compile(r"^[a-z][a-z0-9_.-]{1,31}$")
TOTP_ISSUER = "Mas"
TOTP_PERIOD = 30

_hasher = PasswordHasher()
# Verified when the username does not exist, so timing does not reveal it.
_DUMMY_HASH = _hasher.hash(secrets.token_hex(16))


class AuthError(Exception):
    """``code`` is one of: invalid, otp_required, otp_invalid."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


# -- passwords ---------------------------------------------------------------


def hash_password(password: str) -> str:
    return _hasher.hash(password)


def verify_password(password_hash: str, password: str) -> bool:
    try:
        return _hasher.verify(password_hash, password)
    except (VerifyMismatchError, InvalidHashError):
        return False


def check_password_strength(password: str) -> str | None:
    if len(password) < MIN_PASSWORD_LENGTH:
        return f"password must be at least {MIN_PASSWORD_LENGTH} characters"
    return None


# -- TOTP ----------------------------------------------------------------------


def new_totp_secret() -> str:
    return pyotp.random_base32()


def provisioning_uri(secret: str, username: str) -> str:
    return pyotp.TOTP(secret).provisioning_uri(name=username, issuer_name=TOTP_ISSUER)


def qr_svg(uri: str) -> str:
    import segno  # only when 2FA is set up: no need to keep it in memory
    return segno.make(uri, error="m").svg_inline(scale=5, border=2)


def qr_terminal(uri: str) -> None:
    import segno
    segno.make(uri, error="m").terminal(compact=True)


def match_totp(secret: str, code: str, now: float | None = None) -> int | None:
    """Return the matching time step (±1 step of clock drift), or None."""
    code = re.sub(r"\s", "", code or "")
    if not re.fullmatch(r"\d{6}", code):
        return None
    totp = pyotp.TOTP(secret)
    step = int((now or time.time()) // TOTP_PERIOD)
    for candidate in (step, step - 1, step + 1):
        if hmac.compare_digest(totp.at(candidate * TOTP_PERIOD), code):
            return candidate
    return None


RECOVERY_CODE_COUNT = 10
_RECOVERY_ALPHABET = "abcdefghjkmnpqrstuvwxyz23456789"  # no look-alikes (i l o 0 1)


def new_recovery_codes() -> list[str]:
    """Ten single-use codes like ``k3x9m-p7qfa``, shown once."""
    pick = lambda: "".join(secrets.choice(_RECOVERY_ALPHABET) for _ in range(5))  # noqa: E731
    return [f"{pick()}-{pick()}" for _ in range(RECOVERY_CODE_COUNT)]


def _recovery_hash(code: str) -> str:
    return hashlib.sha256(re.sub(r"[\s-]", "", code).lower().encode()).hexdigest()


def store_recovery_codes(db: Database, user_id: int) -> list[str]:
    """Replace the user's recovery codes with a fresh set; returns them in clear, once."""
    codes = new_recovery_codes()
    db.replace_recovery_codes(user_id, [_recovery_hash(c) for c in codes])
    return codes


def verify_totp(db: Database, user, code: str) -> bool:
    """Check a code for an enrolled user: the app's 6 digits or a recovery code.
    Each code works once (replay protection)."""
    step = match_totp(user["totp_secret"], code)
    if step is not None:
        return db.bump_totp_step(user["id"], step)
    if re.fullmatch(r"[a-z0-9]{5}-?[a-z0-9]{5}", (code or "").strip().lower()):
        return db.consume_recovery_code(user["id"], _recovery_hash(code.strip()))
    return False


# -- login ---------------------------------------------------------------------


def authenticate(db: Database, username: str, password: str, otp: str | None):
    user = db.get_user(username)
    if user is None:
        verify_password(_DUMMY_HASH, password)
        raise AuthError("invalid")
    if not verify_password(user["password_hash"], password):
        raise AuthError("invalid")
    if user["totp_secret"]:
        if not otp:
            raise AuthError("otp_required")
        if not verify_totp(db, user, otp):
            raise AuthError("otp_invalid")
    if _hasher.check_needs_rehash(user["password_hash"]):
        db.update_user(user["id"], password_hash=hash_password(password))
    return user


# -- sessions ------------------------------------------------------------------


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


@dataclass
class NewSession:
    token: str
    csrf: str


def create_session(db: Database, user_id: int, ttl_seconds: float, ip: str | None,
                   agent: str | None = None) -> NewSession:
    token, csrf = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
    db.create_session(hash_token(token), user_id, csrf, ttl_seconds, ip, agent)
    return NewSession(token, csrf)


# -- API tokens ----------------------------------------------------------------

API_TOKEN_PREFIX = "mas_pat_"
# Routes an API token never reaches, whatever its scope: accounts, credentials and secrets.
# A leaked token (or an agent fed a malicious log line) must not lock the owner out or read secrets.
API_TOKEN_FORBIDDEN = (
    "/api/account/", "/api/users", "/api/invites", "/api/logout", "/api/signup",
    "/api/cluster/tokens", "/api/github/manifest", "/api/supabase/credentials", "/api/dns/providers",
    "/api/tokens", "/api/mcp", "/api/host-alerts", "/api/self-backup", "/api/update", "/api/advisor", "/api/ai", "/api/robot",
    "/api/shares", "/api/dependencies/settings", "/api/resources/auto",
    "/api/gitlab",  # the GitLab token and settings; its webhook carries no API token anyway
    "/api/front",
    # Joining a server sends it every secret (app variables, GitHub App key, password hashes and 2FA secrets):
    # a token must never choose where they go.
    "/api/cluster/servers", "/api/cluster/self",
    # ... nor accept a server that asks to drive this one, move the load or the main role, or read the pairing codes
    "/api/cluster/discovery", "/api/cluster/joins", "/api/cluster/requests", "/api/cluster/pair",
    "/api/cluster/takeover", "/api/cluster/handover", "/api/cluster/maintenance", "/api/cluster/vip",
    "/api/cluster/min-servers",
    "/api/notify",  # SMTP server and its password
    "/api/dns/settings",  # the server's public addresses: every new DNS record would point there
    "/api/dns/wildcard",  # certbot as root and records written at the registrar for a whole domain
    "/api/supabase/studio-access",  # who reaches Supabase Studio, the admin console of every site's data
    "/api/audit-syslog",  # turning off the copy of the audit log is a server setting, chosen by a person
    "/api/deploy-watch",  # turning off the automatic rollback is a server setting, chosen by a person
    "/api/seo/engines", "/api/seo/external",  # Google and Bing accounts; addresses Mas then asks every day
    "/api/builds/settings", "/api/builds/repos", "/api/builds/cache",  # whose code runs on the servers (mas.builds)
    "/api/cluster/builds",  # asked by the primary (signed call)
    "/api/cluster/update",  # asked by the primary (signed call)
    "/api/cluster/fix",  # a fix asked by the primary (signed call, mas.clusterseal): never an API token
)
API_TOKEN_FORBIDDEN_RE = re.compile(
    r"^/api/apps/[^/]+/(env|cluster|cms/editors)$"  # variables; servers an app is copied to; who edits a site
    r"|^/api/apps/[^/]+/jobs/"  # running a scheduled job: a command with the app's variables, chosen by a person
    # connecting an app writes the Supabase service key and superuser password into its variables (an app whose
    # code the token's holder controls would print them); an import runs a dump as superuser from any address
    r"|^/api/apps/[^/]+/(supabase|database/import|database/mode|database/service-key|database/service-key/rotate)$"
    r"|^/api/seo/sites/[^/]+/(connect|boost)$"  # writes at the registrar and into the person's Google / Bing accounts
    r"|^/api/cms/sites/[^/]+/(notify|backups/upload|backups/[^/]+/restore)"  # webhook / mail targets, restores
)


def new_api_token() -> str:
    return API_TOKEN_PREFIX + secrets.token_urlsafe(32)


def api_token_allowed(path: str) -> bool:
    return not path.startswith(API_TOKEN_FORBIDDEN) and not API_TOKEN_FORBIDDEN_RE.match(path)


# -- rate limiting -------------------------------------------------------------


def limit_key(key: str) -> str:
    """The key a limiter counts under: an IPv6 address stands for its /64, which one machine (one attacker) usually
    holds whole; counting each address apart would give it billions of fresh allowances."""
    parts = []
    for part in key.split("|"):
        try:
            ip = ipaddress.ip_address(part)
        except ValueError:
            parts.append(part)
            continue
        if ip.version == 6 and ip.ipv4_mapped is None:
            part = str(ipaddress.ip_network(f"{ip}/64", strict=False))
        parts.append(part)
    return "|".join(parts)


def network_key(address: str) -> str:
    """The provider-sized network of an address (IPv4 /24, IPv6 /48): one attacker easily holds many /64s."""
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        return address
    if ip.version == 6 and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    prefix = 24 if ip.version == 4 else 48
    return "net:" + str(ipaddress.ip_network(f"{ip}/{prefix}", strict=False))


class RateLimiter:
    """Sliding window counter, in memory (single process), with bounded key storage."""

    MAX_KEYS = 10_000

    def __init__(self, max_hits: int, window_seconds: float, evict: bool = False) -> None:
        self.max_hits = max_hits
        self.window = window_seconds
        # Full table: closed (refuse every new key: logins) or, with ``evict``, the key seen longest ago makes room
        # (a public counter that a flood of addresses must not turn off for everyone, such as cookie choices).
        self.evict = evict
        self._hits: dict[str, deque[float]] = {}
        self._lock = threading.Lock()

    def _prune(self, key: str, now: float) -> deque[float] | None:
        hits = self._hits.get(key)
        if hits is None:
            return None
        while hits and hits[0] <= now - self.window:
            hits.popleft()
        if not hits:
            self._hits.pop(key, None)
            return None
        return hits

    def _prune_expired(self, now: float) -> None:
        for key in list(self._hits):
            self._prune(key, now)

    def blocked(self, key: str) -> bool:
        key = limit_key(key)
        with self._lock:
            now = time.monotonic()
            hits = self._prune(key, now)
            if hits is None and len(self._hits) >= self.MAX_KEYS:
                self._prune_expired(now)
                # Fail closed under a key-flood rather than allocate without bound (or make room, with evict).
                return len(self._hits) >= self.MAX_KEYS and not self.evict
            return len(hits or ()) >= self.max_hits

    def hit(self, key: str) -> None:
        key = limit_key(key)
        with self._lock:
            now = time.monotonic()
            hits = self._prune(key, now)
            if hits is None:
                if len(self._hits) >= self.MAX_KEYS:
                    self._prune_expired(now)
                if len(self._hits) >= self.MAX_KEYS:
                    if not self.evict:
                        return
                    self._hits.pop(next(iter(self._hits)))  # the key seen longest ago
                hits = self._hits.setdefault(key, deque())
            elif self.evict:
                self._hits[key] = self._hits.pop(key)  # most recently seen last
            hits.append(now)

    def undo(self, key: str) -> None:
        """Take back the last hit: an attempt counted before it was checked turned out right."""
        key = limit_key(key)
        with self._lock:
            hits = self._hits.get(key)
            if hits:
                hits.pop()
                if not hits:
                    self._hits.pop(key, None)

    def reset(self, key: str) -> None:
        key = limit_key(key)
        with self._lock:
            self._hits.pop(key, None)


TOKEN_APP_RE = re.compile(r"^/api/apps/([^/]+)(/.*)?$")


def token_app_allowed(path: str, method: str, apps: list[str]) -> bool:
    """A token limited to some apps: their own routes only, plus who it is and the (filtered) list of apps.
    Everything that reaches the whole server (services, settings, a new app, history) stays out."""
    if path == "/api/session" or (path == "/api/apps" and method in ("GET", "HEAD")):
        return True
    m = TOKEN_APP_RE.match(path)
    # /api/apps/freeze, deploy-all, adopt act on every app: never an app's own routes, whatever it is called
    return bool(m and m.group(1) in apps and m.group(1) not in APP_WIDE_ROUTES)


APP_WIDE_ROUTES = frozenset({"freeze", "deploy-all", "adopt"})


MAX_TOKEN_NETWORKS = 20


def token_networks(values: list[str]) -> list[str]:
    """Addresses or networks (CIDR) a token may be used from, normalized; ValueError names a wrong one."""
    out: list[str] = []
    for v in values:
        v = v.strip()
        if not v:
            continue
        try:
            net = ipaddress.ip_network(v, strict=False)
        except ValueError:
            raise ValueError(f"not an address or a network: {v[:60]}") from None
        text = str(net.network_address) if net.prefixlen == net.max_prefixlen else str(net)
        if text not in out:
            out.append(text)
    if len(out) > MAX_TOKEN_NETWORKS:
        raise ValueError(f"at most {MAX_TOKEN_NETWORKS} addresses or networks")
    return out


def token_ip_allowed(ip: str, stored: str | None) -> bool:
    """True when the token has no address limit or ``ip`` is in one of its networks. Unreadable: refused."""
    if not stored:
        return True
    try:
        nets = [ipaddress.ip_network(n) for n in json.loads(stored)]
        addr = ipaddress.ip_address(ip)
    except (ValueError, TypeError):
        return False
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped:
        addr = addr.ipv4_mapped
    return any(addr.version == n.version and addr in n for n in nets)
