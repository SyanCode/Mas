"""SQLite storage: admin account, sessions, service metadata and the audit log."""

from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
from collections.abc import Iterator
from contextlib import closing, contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY,
    username TEXT UNIQUE NOT NULL,
    password_hash TEXT NOT NULL,
    totp_secret TEXT,
    totp_pending TEXT,
    totp_last_step INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS recovery_codes (
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    code_hash TEXT NOT NULL,
    PRIMARY KEY (user_id, code_hash)
);
CREATE TABLE IF NOT EXISTS passkeys (
    id INTEGER PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    credential_id TEXT UNIQUE NOT NULL,
    public_key BLOB NOT NULL,
    sign_count INTEGER NOT NULL DEFAULT 0,
    rp_id TEXT NOT NULL,
    name TEXT NOT NULL,
    created_at TEXT NOT NULL,
    last_used TEXT
);
CREATE TABLE IF NOT EXISTS sessions (
    token_hash TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    csrf TEXT NOT NULL,
    created_at REAL NOT NULL,
    expires_at REAL NOT NULL,
    last_seen REAL NOT NULL,
    ip TEXT
);
CREATE TABLE IF NOT EXISTS service_meta (
    service_id TEXT PRIMARY KEY,
    type_override TEXT,
    display_name TEXT,
    notes TEXT,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS audit_log (
    id INTEGER PRIMARY KEY,
    at TEXT NOT NULL,
    actor TEXT NOT NULL,
    service_id TEXT,
    action TEXT NOT NULL,
    command TEXT,
    ok INTEGER NOT NULL,
    detail TEXT
);
CREATE INDEX IF NOT EXISTS audit_service ON audit_log(service_id, id);
CREATE TABLE IF NOT EXISTS apps (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    repo TEXT NOT NULL,
    branch TEXT NOT NULL,
    installation_id INTEGER,
    domain TEXT,
    type TEXT NOT NULL,
    port INTEGER,
    mode TEXT NOT NULL DEFAULT 'managed',      -- managed | adopted | stack (mas.stacks)
    service_id TEXT,                           -- adopted: detected service id
    path TEXT,                                 -- adopted: existing project folder
    root_dir TEXT NOT NULL DEFAULT '',         -- static/php: served sub-folder
    build_command TEXT,
    start_command TEXT,
    env TEXT,                                  -- encrypted (mas.envcrypt)
    auto_deploy INTEGER NOT NULL DEFAULT 1,
    environment TEXT NOT NULL DEFAULT 'production',  -- previews later
    current_release INTEGER,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS releases (
    id INTEGER PRIMARY KEY,
    app_id TEXT NOT NULL REFERENCES apps(id) ON DELETE CASCADE,
    sha TEXT,
    message TEXT,
    author TEXT,
    trigger TEXT NOT NULL,                     -- push | manual | rollback | create
    actor TEXT,
    status TEXT NOT NULL,                      -- queued building live failed superseded
    path TEXT,
    log_path TEXT,
    error TEXT,
    created_at TEXT NOT NULL,
    finished_at TEXT
);
CREATE INDEX IF NOT EXISTS releases_app ON releases(app_id, id);
CREATE TABLE IF NOT EXISTS supabase (
    id TEXT PRIMARY KEY,
    status TEXT NOT NULL,                      -- installing | running | stopped | failed
    domain TEXT,
    dir TEXT NOT NULL,
    ports TEXT,                                -- JSON {kong_http, kong_https, postgres, pooler}
    secrets TEXT,                              -- encrypted (mas.envcrypt)
    ref TEXT,                                  -- commit of the official docker/ folder
    error TEXT,
    last_backup TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS app_access (       -- CMS: which editor may edit which app
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    app_id TEXT NOT NULL REFERENCES apps(id) ON DELETE CASCADE,
    created_at TEXT NOT NULL,
    PRIMARY KEY (user_id, app_id)
);
CREATE TABLE IF NOT EXISTS invites (            -- one-time sign-up links for CMS editors
    id INTEGER PRIMARY KEY,
    token_hash TEXT UNIQUE NOT NULL,            -- SHA-256 of the token in the link
    apps TEXT NOT NULL DEFAULT '[]',            -- JSON: sites the new account gets
    note TEXT,
    created_by TEXT NOT NULL,
    created_at TEXT NOT NULL,
    expires_at REAL NOT NULL,
    used_at TEXT,
    used_by TEXT
);
CREATE TABLE IF NOT EXISTS cluster_tokens (  -- join tokens: another Mas uses one to drive this server
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    token_hash TEXT NOT NULL UNIQUE,
    created_at TEXT NOT NULL,
    last_used TEXT
);
CREATE TABLE IF NOT EXISTS cluster_pairings ( -- another Mas asking to drive this server (mas.pairing), ten minutes
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    client TEXT NOT NULL,                      -- the address that asked
    local TEXT,                                -- the address of this server it reached
    commitment TEXT NOT NULL,                  -- SHA-256 of its public key and nonce, sent first
    secret TEXT NOT NULL,                      -- this server's one-time private key
    pub TEXT, nonce TEXT, code TEXT,
    state TEXT NOT NULL DEFAULT 'new',         -- new | waiting | accepting | accepted | refused
    result TEXT,                               -- the join token, sealed with the agreed key
    created REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS api_tokens (      -- personal API tokens: scripts and agents (MCP) acting as a user
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    token_hash TEXT NOT NULL UNIQUE,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    scope TEXT NOT NULL DEFAULT 'read',        -- read | write | create (write + new apps)
    created_at TEXT NOT NULL,
    expires_at REAL,                           -- NULL: never
    last_used TEXT
);
CREATE TABLE IF NOT EXISTS cluster_servers ( -- the other Mas servers this one drives
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    url TEXT NOT NULL UNIQUE,                  -- https://mas.other.example (its dashboard)
    token TEXT NOT NULL,                       -- its join token, encrypted (mas.envcrypt)
    address TEXT,                              -- private address its app copies listen on
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS site_stats (      -- daily totals read from nginx access logs (no IP kept)
    app_id TEXT NOT NULL,
    day TEXT NOT NULL,                         -- YYYY-MM-DD, server time
    requests INTEGER NOT NULL,                 -- every request, bots and files included
    pageviews INTEGER NOT NULL,                -- pages seen by people (no bot, no image / script)
    visitors INTEGER NOT NULL,                 -- distinct visitors of the day (hashed in memory only)
    pages TEXT,                                -- JSON {path: views} of the day, 50 most viewed
    updated_at TEXT NOT NULL,
    PRIMARY KEY (app_id, day)
);
CREATE TABLE IF NOT EXISTS cms_schedule (    -- entries waiting for their publication date (CMS drafts)
    app_id TEXT NOT NULL,
    cid TEXT NOT NULL,
    slug TEXT NOT NULL,
    publish_at TEXT NOT NULL,                  -- UTC, YYYY-MM-DDTHH:MM
    PRIMARY KEY (app_id, cid, slug)
);
CREATE TABLE IF NOT EXISTS site_goals (      -- conversions: clicks on named goals, per day
    app_id TEXT NOT NULL,
    day TEXT NOT NULL,
    goal TEXT NOT NULL,                        -- "_any" = every goal together
    hits INTEGER NOT NULL,
    visitors INTEGER NOT NULL,                 -- distinct visitors who reached the goal that day
    PRIMARY KEY (app_id, day, goal)
);
CREATE TABLE IF NOT EXISTS goal_visitors (   -- who reached a goal today and yesterday (hashes), to count them once
    app_id TEXT NOT NULL,
    day TEXT NOT NULL,
    goal TEXT NOT NULL,
    hash BLOB NOT NULL,
    PRIMARY KEY (app_id, day, goal, hash)
);
CREATE TABLE IF NOT EXISTS consent_stats (   -- cookie banner decisions per day (no identifier)
    app_id TEXT NOT NULL,
    day TEXT NOT NULL,
    decision TEXT NOT NULL,                    -- accept | reject | custom
    n INTEGER NOT NULL,
    PRIMARY KEY (app_id, day, decision)
);
CREATE TABLE IF NOT EXISTS compliance_audits (  -- automatic GDPR / consent audits of the published site
    id INTEGER PRIMARY KEY,
    app_id TEXT NOT NULL,
    release_id INTEGER,                        -- the release that was audited (NULL: scheduled)
    at TEXT NOT NULL,
    score INTEGER NOT NULL,
    verdict TEXT NOT NULL,                     -- ok | attention | blocking
    trigger TEXT NOT NULL,                     -- release | weekly | manual | first
    result TEXT NOT NULL                       -- JSON: findings, counts, pages
);
CREATE INDEX IF NOT EXISTS compliance_app ON compliance_audits(app_id, id);
CREATE TABLE IF NOT EXISTS consent_log (     -- proof of each cookie choice: a random id the visitor holds, no address
    id INTEGER PRIMARY KEY,
    app_id TEXT NOT NULL,
    at TEXT NOT NULL,
    consent_id TEXT NOT NULL,
    decision TEXT NOT NULL,
    categories TEXT,                           -- JSON {analytics: true, ...}
    banner TEXT                                -- version of the banner text the visitor saw
);
CREATE INDEX IF NOT EXISTS consent_log_app ON consent_log(app_id, id);
CREATE INDEX IF NOT EXISTS consent_log_at ON consent_log(app_id, at);
CREATE TABLE IF NOT EXISTS consent_versions ( -- what each banner version said (to read a proof later)
    app_id TEXT NOT NULL,
    version TEXT NOT NULL,
    config TEXT NOT NULL,
    first_seen TEXT NOT NULL,
    PRIMARY KEY (app_id, version)
);
CREATE TABLE IF NOT EXISTS uptime_checks (   -- one answer of the site per check
    app_id TEXT NOT NULL,
    at TEXT NOT NULL,
    ok INTEGER NOT NULL,
    status INTEGER NOT NULL,                   -- HTTP status, 0 when nothing answered
    ms INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS uptime_app ON uptime_checks(app_id, at);
CREATE TABLE IF NOT EXISTS uptime_incidents (
    id INTEGER PRIMARY KEY,
    app_id TEXT NOT NULL,
    started TEXT NOT NULL,
    ended TEXT,
    reason TEXT
);
CREATE TABLE IF NOT EXISTS cms_commits (     -- every commit made by the CMS, to show and undo it
    id INTEGER PRIMARY KEY,
    app_id TEXT NOT NULL,
    sha TEXT NOT NULL,
    at TEXT NOT NULL,
    actor TEXT NOT NULL,
    scope TEXT NOT NULL,                       -- cms(articles), cms(media), revert…
    summary TEXT NOT NULL,
    reverted_by TEXT                           -- sha of the commit that undid it
);
CREATE INDEX IF NOT EXISTS cms_commits_app ON cms_commits(app_id, id);
CREATE TABLE IF NOT EXISTS site_visitors (   -- visitors of today and yesterday (hashes): counted once per day
    app_id TEXT NOT NULL,
    day TEXT NOT NULL,
    hash BLOB NOT NULL,
    PRIMARY KEY (app_id, day, hash)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS advisor_suggestions (  -- improvement proposals written by the Claude advisor
    id INTEGER PRIMARY KEY,
    fingerprint TEXT NOT NULL UNIQUE,          -- same proposal twice: kept once (and not shown again once dismissed)
    created_at REAL NOT NULL,
    severity TEXT NOT NULL,                    -- info | warning | critical
    title TEXT NOT NULL,
    detail TEXT NOT NULL,
    target TEXT NOT NULL DEFAULT '',           -- the service or app it is about
    status TEXT NOT NULL DEFAULT 'new'         -- new | working | done | failed | dismissed
);
CREATE TABLE IF NOT EXISTS ai_accounts (      -- Claude / Codex / compatible accounts, tried in the order of priority
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    provider TEXT NOT NULL,                    -- anthropic | openai | openai_compat
    secret TEXT NOT NULL,                      -- the key or token, encrypted (mas.envcrypt)
    model TEXT NOT NULL,
    base_url TEXT NOT NULL DEFAULT '',
    priority INTEGER NOT NULL,                 -- 1 = tried first
    enabled INTEGER NOT NULL DEFAULT 1,
    cooldown_until REAL,                       -- at its limit until then
    last_error TEXT,
    last_used REAL,
    uses INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS robot_runs (        -- the robot: a goal given to Claude, what it did, what it asks
    id INTEGER PRIMARY KEY,
    goal TEXT NOT NULL,
    app_id TEXT NOT NULL DEFAULT '',
    autonomy TEXT NOT NULL,                    -- ask | auto
    status TEXT NOT NULL,                      -- running | waiting | done | failed | stopped
    steps TEXT NOT NULL DEFAULT '[]',          -- JSON list of {at, kind, text}
    pending TEXT,                              -- JSON of the change waiting for approval
    summary TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL,
    finished_at REAL
);
CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS folders (         -- the user's folders of apps and services, nested
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    parent_id INTEGER REFERENCES folders(id) ON DELETE CASCADE,
    color TEXT,                                -- one of FOLDER_COLORS
    position INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS folder_items (    -- an app or a detected service is in one folder at most
    kind TEXT NOT NULL,                        -- app | service
    item_id TEXT NOT NULL,
    folder_id INTEGER NOT NULL REFERENCES folders(id) ON DELETE CASCADE,
    PRIMARY KEY (kind, item_id)
);
CREATE TABLE IF NOT EXISTS shares (          -- hosted files with a download link (mas.shares)
    id TEXT PRIMARY KEY,                       -- 128 random bits, the secret part of the link
    name TEXT NOT NULL,
    size INTEGER NOT NULL,
    password_hash TEXT,                        -- argon2, NULL = no password
    expires_at REAL,
    max_downloads INTEGER,
    downloads INTEGER NOT NULL DEFAULT 0,
    last_download REAL,
    ready INTEGER NOT NULL DEFAULT 0,          -- 1 once the file is fully received
    created_at REAL NOT NULL,
    created_by TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS seen_once (       -- signed calls and webhook deliveries already used (anti-replay)
    key TEXT PRIMARY KEY,
    until REAL NOT NULL                       -- forgotten after this time (each kind keeps its own duration)
);
CREATE TABLE IF NOT EXISTS projects (        -- several apps (repositories) deployed together (mas.projects)
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    manifest TEXT NOT NULL,                    -- JSON, the content of mas.project.json
    source TEXT,                               -- JSON {repo, branch, installation_id}: where the file lives
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS builds (          -- GitHub Actions jobs run on the servers of Mas (mas.builds)
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    repo TEXT NOT NULL,
    installation_id INTEGER NOT NULL,
    job_id INTEGER NOT NULL,                   -- GitHub's, and run_id too
    run_id INTEGER,
    name TEXT,
    workflow TEXT,
    branch TEXT,
    sha TEXT,
    url TEXT,
    labels TEXT NOT NULL,                      -- JSON, the runs-on of the job
    status TEXT NOT NULL,                      -- queued | starting | running | success | failure | cancelled | error
    note TEXT,                                 -- why it waits, or what went wrong
    server INTEGER,                            -- cluster_servers.id, 0 for this one
    runner TEXT,                               -- container and runner name
    runner_id INTEGER,
    result TEXT,                               -- the conclusion GitHub announced, before the container ended
    attempts INTEGER NOT NULL DEFAULT 0,
    next_at REAL NOT NULL DEFAULT 0,
    log TEXT,                                  -- the runner's own, not the steps'
    created_at REAL NOT NULL,
    launched_at REAL,
    started_at REAL,
    finished_at REAL
);
CREATE INDEX IF NOT EXISTS builds_job ON builds (job_id);
"""

USER_COLS = ("id, username, password_hash, totp_secret, totp_pending, totp_last_step, created_at, role, "
             "display_name, nickname, bio, avatar_v, avatar_type IS NOT NULL AS has_avatar")  # not the picture itself

MIGRATIONS = [
    ("api_tokens", "apps TEXT"),  # JSON list of app ids the token is limited to; NULL: every app
    ("api_tokens", "ips TEXT"),  # JSON list of networks the token may be used from; NULL: anywhere
    ("sessions", "agent TEXT"),
    ("api_tokens", "last_ip TEXT"),  # the address of the latest use: a token used from somewhere unexpected shows  # the browser's User-Agent at sign-in, shown in the list of signed-in devices
    ("apps", "source TEXT"),  # where the code is: NULL / "github" (the GitHub App) or "gitlab" (mas.gitlab)
    ("robot_runs", "usage TEXT"),  # JSON {input, cache_write, cache_read, output, calls}: tokens of the run
    ("site_stats", "countries TEXT"),
    ("site_stats", "sources TEXT"),
    ("site_stats", "devices TEXT"),
    ("supabase", "components TEXT"),  # JSON list of enabled optional components
    ("supabase", "studio_access TEXT"),  # JSON list of IPs / networks allowed to open Studio (besides the LAN)
    ("users", "role TEXT NOT NULL DEFAULT 'admin'"),  # admin | editor (CMS only)
    ("apps", "extra_ports TEXT"),  # load balancing: JSON ports of instances 2..N on this server
    ("apps", "backends TEXT"),     # load balancing: JSON ["host:port"] of servers outside Mas
    ("apps", "stack TEXT"),        # mode "stack": JSON {template, options, ports} (mas.stacks)
    ("apps", "aliases TEXT"),      # JSON ["www.example.com"]: more names served like the domain
    ("apps", "replaces TEXT"),     # JSON {service_id, files}: nginx files handed over on the first deploy
    ("apps", "cluster TEXT"),      # JSON [server id]: servers of the cluster running a copy of the app
    ("apps", "cluster_backends TEXT"),  # JSON ["10.0.0.2:7101"]: those copies, after the last deploy
    ("apps", "bind TEXT"),         # address the app listens on (copy of an app of another server)
    ("apps", "replica_of TEXT"),   # copy driven by another Mas: its name
    ("apps", "resources TEXT"),    # JSON {memory_mb, sleep_after_min, autoscale: {min, max}} (mas.resources)
    ("apps", "project TEXT"),      # id of the project (mas.projects) the app belongs to
    ("invites", "role TEXT NOT NULL DEFAULT 'editor'"),
    ("app_access", "perms TEXT"),   # JSON list of SITE_PERMS; NULL: what the role gives (ROLE_PERMS)
    ("invites", "access TEXT"),     # JSON {app_id: [perm]}: permissions per site chosen for this invitation
    ("advisor_suggestions", "run_id INTEGER"),          # autopilot: the robot run that applies it
    ("advisor_suggestions", "attempts INTEGER NOT NULL DEFAULT 0"),
    ("advisor_suggestions", "result TEXT"),             # the robot's report, or why it failed
    ("advisor_suggestions", "started_at REAL"),
    ("advisor_suggestions", "finished_at REAL"),
    ("users", "display_name TEXT"),   # profile: full name
    ("users", "nickname TEXT"),
    ("users", "bio TEXT"),
    ("users", "avatar BLOB"),         # profile picture (mas.profile), never in a list query
    ("users", "avatar_type TEXT"),
    ("users", "avatar_v INTEGER NOT NULL DEFAULT 0"),
    ("apps", "pending TEXT"),
    ("apps", "pending_env TEXT"),  # JSON names of the variables a human must fill before the first build      # frozen app: JSON {sha, message, author, commits, at} of the pushes not built
]
ROLES = ("admin", "editor", "author", "viewer")  # author: writes drafts, an editor or an administrator publishes
EDITOR_ROLES = ("editor", "author")
VIEWER_ROLE = "viewer"  # the whole dashboard, read only: no change, no secret
MANAGED_ROLES = EDITOR_ROLES + (VIEWER_ROLE,)
# What an account may do on one site of the CMS. "publish" needs "content"; an author never publishes.
SITE_PERMS = ("content", "publish", "stats", "seo", "privacy")
ROLE_PERMS = {"editor": SITE_PERMS, "author": ("content", "stats", "seo", "privacy")}  # accounts an administrator creates from the dashboard
API_TOKEN_SCOPES = ("read", "write", "create")  # create: write + new apps (allowed repositories)
FOLDER_COLORS = ("zinc", "red", "orange", "amber", "emerald", "teal", "sky", "indigo", "violet", "pink")
FOLDER_KINDS = ("app", "service")

GOAL_VISITORS_PER_DAY = 50_000  # distinct visitors counted per site, goal and day
# Visitors of a hosted site choose their user agent, referrer and utm_source: what one day keeps is capped.
SITE_VISITORS_PER_DAY = 200_000  # visitor hashes kept per site and day (beyond, new ones are counted, not kept)
TOP_TRAITS = 200                 # sources, countries, devices kept per day; the rest is summed under "other"


def _top(counts: dict[str, int], n: int = TOP_TRAITS) -> dict[str, int]:
    if len(counts) <= n:
        return counts
    ranked = sorted(((k, v) for k, v in counts.items() if k != "other"), key=lambda kv: -kv[1])
    kept = dict(ranked[:n - 1])
    kept["other"] = sum(counts.values()) - sum(kept.values())
    return kept

APP_FIELDS = {"name", "repo", "branch", "installation_id", "domain", "type", "port", "mode", "service_id",
              "path", "root_dir", "build_command", "start_command", "env", "auto_deploy", "environment",
              "current_release", "extra_ports", "backends", "stack", "aliases", "replaces", "cluster",
              "cluster_backends", "bind", "replica_of", "resources", "project", "pending", "pending_env",
              "source"}
BUILD_FIELDS = {"job_id", "run_id", "name", "workflow", "branch", "sha", "url", "labels", "status", "note", "server",
                "runner", "runner_id", "result", "attempts", "next_at", "log", "launched_at", "started_at",
                "finished_at"}
RELEASE_FIELDS = {"sha", "message", "author", "status", "path", "log_path", "error", "finished_at"}


def _yesterday(day: str) -> str:
    return (datetime.fromisoformat(day) - timedelta(days=1)).date().isoformat()


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class Database:
    def __init__(self, path: str | Path) -> None:
        self.path = str(path)
        self.audit_sink = None  # called with each audit line (mas.auditsyslog)
        self._local = threading.local()  # one connection per thread, see tx()
        parent = Path(self.path).parent
        parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        with self.tx() as conn:
            conn.executescript(SCHEMA)
            for table, column in MIGRATIONS:  # columns added after the first release
                try:
                    conn.execute(f"ALTER TABLE {table} ADD COLUMN {column}")
                except sqlite3.OperationalError:
                    pass  # already there
        try:
            os.chmod(self.path, 0o600)
        except OSError:
            pass

    @contextmanager
    def tx(self) -> Iterator[sqlite3.Connection]:
        """One transaction on this thread's connection, kept open between calls: opening SQLite (the file, the
        schema) cost more than most queries, and the background loop makes hundreds a minute. A ``tx`` inside
        another one joins it: committed (or rolled back) once, by the outermost."""
        local = self._local
        conn = getattr(local, "conn", None)
        if conn is None:
            conn = sqlite3.connect(self.path, timeout=10, check_same_thread=True)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA foreign_keys = ON")
            conn.execute("PRAGMA cache_size = -512")  # 512 KB per connection: the database of Mas is small
            local.conn = conn
        depth = getattr(local, "depth", 0)
        local.depth = depth + 1
        try:
            if depth:
                yield conn
            else:
                with conn:
                    yield conn
        except sqlite3.DatabaseError:
            if not depth:  # a broken connection is not reused
                local.conn = None
                conn.close()
            raise
        finally:
            local.depth = depth

    def close(self) -> None:
        """Close this thread's connection (the others close with their threads)."""
        conn = getattr(self._local, "conn", None)
        if conn is not None:
            self._local.conn = None
            conn.close()

    # -- users -----------------------------------------------------------

    def get_user(self, username: str) -> sqlite3.Row | None:
        with self.tx() as c:
            return c.execute(f"SELECT {USER_COLS} FROM users WHERE username = ?", (username,)).fetchone()

    def get_user_by_id(self, user_id: int) -> sqlite3.Row | None:
        with self.tx() as c:
            return c.execute(f"SELECT {USER_COLS} FROM users WHERE id = ?", (user_id,)).fetchone()

    def list_users(self) -> list[sqlite3.Row]:
        with self.tx() as c:
            return c.execute(f"SELECT {USER_COLS} FROM users ORDER BY id").fetchall()

    def update_profile(self, user_id: int, **fields: Any) -> None:
        if not fields or not set(fields) <= {"display_name", "nickname", "bio"}:
            raise ValueError(f"invalid profile fields: {set(fields)}")
        cols = ", ".join(f"{k} = ?" for k in fields)
        with self.tx() as c:
            c.execute(f"UPDATE users SET {cols} WHERE id = ?", (*fields.values(), user_id))

    def set_avatar(self, user_id: int, data: bytes | None, kind: str | None) -> None:
        """Replace (or with ``None`` remove) the picture; the version changes so browsers fetch it again."""
        with self.tx() as c:
            c.execute("UPDATE users SET avatar = ?, avatar_type = ?, avatar_v = avatar_v + 1 WHERE id = ?",
                      (data, kind, user_id))

    def get_avatar(self, user_id: int) -> tuple[bytes, str] | None:
        with self.tx() as c:
            row = c.execute("SELECT avatar, avatar_type FROM users WHERE id = ?", (user_id,)).fetchone()
        return (bytes(row["avatar"]), row["avatar_type"]) if row and row["avatar"] else None

    def create_user(self, username: str, password_hash: str, role: str = "admin") -> int:
        if role not in ROLES:
            raise ValueError(f"invalid role {role}")
        with self.tx() as c:
            cur = c.execute(
                "INSERT INTO users (username, password_hash, role, created_at) VALUES (?, ?, ?, ?)",
                (username, password_hash, role, _now()),
            )
            return int(cur.lastrowid)

    def rename_user(self, username: str, new: str) -> bool:
        with self.tx() as c:
            return c.execute("UPDATE users SET username = ? WHERE username = ?", (new, username)).rowcount > 0

    def delete_user(self, username: str) -> bool:
        user = self.get_user(username)
        return self.delete_user_by_id(user["id"]) if user else False

    def update_user(self, user_id: int, **fields: Any) -> None:
        allowed = {"password_hash", "totp_secret", "totp_pending", "totp_last_step"}
        if not fields or not set(fields) <= allowed:
            raise ValueError(f"invalid user fields: {set(fields) - allowed}")
        cols = ", ".join(f"{k} = ?" for k in fields)
        with self.tx() as c:
            c.execute(f"UPDATE users SET {cols} WHERE id = ?", (*fields.values(), user_id))
            if "totp_secret" in fields and fields["totp_secret"] is None:
                c.execute("DELETE FROM recovery_codes WHERE user_id = ?", (user_id,))  # 2FA off: no codes left

    def replace_recovery_codes(self, user_id: int, hashes: list[str]) -> None:
        with self.tx() as c:
            c.execute("DELETE FROM recovery_codes WHERE user_id = ?", (user_id,))
            c.executemany("INSERT INTO recovery_codes (user_id, code_hash) VALUES (?, ?)",
                          [(user_id, h) for h in hashes])

    def consume_recovery_code(self, user_id: int, code_hash: str) -> bool:
        """Spend a recovery code; False if it is unknown or already spent."""
        with self.tx() as c:
            return c.execute("DELETE FROM recovery_codes WHERE user_id = ? AND code_hash = ?",
                             (user_id, code_hash)).rowcount == 1

    # -- passkeys --

    def add_passkey(self, user_id: int, credential_id: str, public_key: bytes, sign_count: int, rp_id: str,
                    name: str) -> int:
        with self.tx() as c:
            return c.execute("INSERT INTO passkeys (user_id, credential_id, public_key, sign_count, rp_id, name, "
                             "created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                             (user_id, credential_id, public_key, sign_count, rp_id, name, _now())).lastrowid

    def list_passkeys(self, user_id: int) -> list[dict]:
        with self.tx() as c:
            return [dict(r) for r in c.execute(
                "SELECT id, credential_id, name, rp_id, created_at, last_used FROM passkeys WHERE user_id = ? "
                "ORDER BY id", (user_id,))]

    def get_passkey(self, credential_id: str) -> dict | None:
        with self.tx() as c:
            row = c.execute("SELECT * FROM passkeys WHERE credential_id = ?", (credential_id,)).fetchone()
        return dict(row) if row else None

    def use_passkey(self, passkey_id: int, old_count: int, new_count: int) -> bool:
        """Record a sign-in; False when another one with the same counter got there first (a replay race)."""
        with self.tx() as c:
            return c.execute("UPDATE passkeys SET sign_count = ?, last_used = ? WHERE id = ? AND sign_count = ?",
                             (new_count, _now(), passkey_id, old_count)).rowcount == 1

    def delete_passkey(self, user_id: int, passkey_id: int) -> bool:
        with self.tx() as c:
            return c.execute("DELETE FROM passkeys WHERE id = ? AND user_id = ?", (passkey_id, user_id)).rowcount > 0

    def delete_user_passkeys(self, user_id: int) -> int:
        with self.tx() as c:
            return c.execute("DELETE FROM passkeys WHERE user_id = ?", (user_id,)).rowcount

    def count_recovery_codes(self, user_id: int) -> int:
        with self.tx() as c:
            return c.execute("SELECT COUNT(*) FROM recovery_codes WHERE user_id = ?", (user_id,)).fetchone()[0]

    def bump_totp_step(self, user_id: int, step: int) -> bool:
        """Record the last accepted TOTP step; False if it was already used (replay)."""
        with self.tx() as c:
            cur = c.execute(
                "UPDATE users SET totp_last_step = ? WHERE id = ? AND totp_last_step < ?",
                (step, user_id, step),
            )
            return cur.rowcount == 1

    # -- sessions --------------------------------------------------------

    def create_session(self, token_hash: str, user_id: int, csrf: str, ttl: float, ip: str | None,
                       agent: str | None = None) -> None:
        now = time.time()
        with self.tx() as c:
            c.execute("DELETE FROM sessions WHERE expires_at < ?", (now,))
            c.execute(
                "INSERT INTO sessions (token_hash, user_id, csrf, created_at, expires_at, last_seen, ip, agent) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (token_hash, user_id, csrf, now, now + ttl, now, ip, (agent or "")[:300] or None),
            )

    def get_session(self, token_hash: str) -> sqlite3.Row | None:
        with self.tx() as c:
            return c.execute(
                "SELECT s.*, u.username, u.role, u.totp_secret IS NOT NULL AS totp_enabled "
                "FROM sessions s JOIN users u ON u.id = s.user_id WHERE token_hash = ?",
                (token_hash,),
            ).fetchone()

    def touch_session(self, token_hash: str, expires_at: float) -> None:
        with self.tx() as c:
            c.execute("UPDATE sessions SET last_seen = ?, expires_at = ? WHERE token_hash = ?",
                      (time.time(), expires_at, token_hash))

    def delete_session(self, token_hash: str) -> None:
        with self.tx() as c:
            c.execute("DELETE FROM sessions WHERE token_hash = ?", (token_hash,))

    def list_user_sessions(self, user_id: int) -> list[dict]:
        with self.tx() as c:
            return [dict(r) for r in c.execute(
                "SELECT token_hash, created_at, last_seen, expires_at, ip, agent FROM sessions "
                "WHERE user_id = ? AND expires_at >= ? ORDER BY last_seen DESC", (user_id, time.time()))]

    def delete_user_session(self, user_id: int, token_hash: str) -> bool:
        with self.tx() as c:
            return c.execute("DELETE FROM sessions WHERE user_id = ? AND token_hash = ?",
                             (user_id, token_hash)).rowcount > 0

    def delete_user_sessions(self, user_id: int, keep: str | None = None) -> None:
        with self.tx() as c:
            c.execute("DELETE FROM sessions WHERE user_id = ? AND token_hash IS NOT ?", (user_id, keep))

    # -- CMS access ------------------------------------------------------

    @staticmethod
    def clean_perms(perms) -> list[str] | None:
        """Known permissions in a fixed order (publish brings content); None stays None (role default)."""
        if perms is None:
            return None
        got = set(perms)
        if "publish" in got:
            got.add("content")
        return [p for p in SITE_PERMS if p in got]

    @staticmethod
    def effective_perms(role: str, perms: list[str] | None) -> list[str]:
        if role == "admin":
            return list(SITE_PERMS)
        base = list(ROLE_PERMS.get(role, ())) if perms is None else perms
        return [p for p in base if p in ROLE_PERMS.get(role, ())]  # an author cannot publish, whatever was stored

    def user_apps(self, user_id: int) -> list[str]:
        with self.tx() as c:
            return [r[0] for r in c.execute("SELECT app_id FROM app_access WHERE user_id = ? ORDER BY app_id",
                                            (user_id,))]

    def user_access(self, user_id: int) -> dict[str, list[str]]:
        """{app_id: effective permissions} of one account."""
        with self.tx() as c:
            user = c.execute("SELECT role FROM users WHERE id = ?", (user_id,)).fetchone()
            rows = c.execute("SELECT app_id, perms FROM app_access WHERE user_id = ? ORDER BY app_id",
                             (user_id,)).fetchall()
        role = user["role"] if user else ""
        return {r["app_id"]: self.effective_perms(role, None if r["perms"] is None else json.loads(r["perms"]))
                for r in rows}

    def app_editors(self, app_id: str) -> list[int]:
        with self.tx() as c:
            return [r[0] for r in c.execute("SELECT user_id FROM app_access WHERE app_id = ?", (app_id,))]

    def set_user_apps(self, user_id: int, app_ids: list[str]) -> None:
        """Sites of an account; a site it already had keeps its permissions, a new one gets the role's."""
        with self.tx() as c:
            keep = {r["app_id"]: r["perms"] for r in c.execute(
                "SELECT app_id, perms FROM app_access WHERE user_id = ?", (user_id,))}
            c.execute("DELETE FROM app_access WHERE user_id = ?", (user_id,))
            c.executemany("INSERT INTO app_access (user_id, app_id, created_at, perms) VALUES (?, ?, ?, ?)",
                          [(user_id, a, _now(), keep.get(a)) for a in set(app_ids)])

    def set_user_access(self, user_id: int, access: dict[str, list[str] | None]) -> None:
        """Sites of an account with the permissions on each (None: the role's); a site with none is removed."""
        with self.tx() as c:
            c.execute("DELETE FROM app_access WHERE user_id = ?", (user_id,))
            rows = []
            for app_id, perms in access.items():
                perms = self.clean_perms(perms)
                if perms == []:
                    continue
                rows.append((user_id, app_id, _now(), None if perms is None else json.dumps(perms)))
            c.executemany("INSERT INTO app_access (user_id, app_id, created_at, perms) VALUES (?, ?, ?, ?)", rows)

    def set_app_editors(self, app_id: str, user_ids: list[int]) -> None:
        """Who may open one site; those who already could keep their permissions."""
        with self.tx() as c:
            wanted = set(user_ids)
            had = {r[0] for r in c.execute("SELECT user_id FROM app_access WHERE app_id = ?", (app_id,))}
            for u in had - wanted:
                c.execute("DELETE FROM app_access WHERE app_id = ? AND user_id = ?", (app_id, u))
            c.executemany("INSERT INTO app_access (user_id, app_id, created_at) VALUES (?, ?, ?)",
                          [(u, app_id, _now()) for u in wanted - had])

    def site_perms(self, user_id: int, role: str, app_id: str) -> list[str] | None:
        """What this account may do on this site, None when it cannot open it at all."""
        if role == "admin":
            return list(SITE_PERMS)
        with self.tx() as c:
            row = c.execute("SELECT perms FROM app_access WHERE user_id = ? AND app_id = ?",
                            (user_id, app_id)).fetchone()
        if row is None:
            return None
        return self.effective_perms(role, None if row["perms"] is None else json.loads(row["perms"]))

    def can_edit(self, user_id: int, role: str, app_id: str) -> bool:
        return self.site_perms(user_id, role, app_id) is not None

    def set_user_role(self, user_id: int, role: str) -> None:
        if role not in MANAGED_ROLES:
            raise ValueError(f"invalid role {role}")
        with self.tx() as c:
            c.execute("UPDATE users SET role = ? WHERE id = ? AND role != 'admin'", (role, user_id))

    def delete_user_by_id(self, user_id: int) -> bool:
        with self.tx() as c:
            # what is keyed by the id outside the foreign keys: a later account given the same id starts clean
            c.execute("DELETE FROM settings WHERE key = ?", (f"signin:known:{user_id}",))
            return c.execute("DELETE FROM users WHERE id = ?", (user_id,)).rowcount > 0

    def delete_user_api_tokens(self, user_id: int) -> int:
        with self.tx() as c:
            return c.execute("DELETE FROM api_tokens WHERE user_id = ?", (user_id,)).rowcount

    # -- invites -----------------------------------------------------------

    def create_invite(self, token_hash: str, apps: list[str], note: str | None, created_by: str,
                      expires_at: float, role: str = "editor", access: dict[str, list[str]] | None = None) -> int:
        if role not in EDITOR_ROLES:
            raise ValueError(f"invalid role {role}")
        if access is not None:
            access = {a: self.clean_perms(p) for a, p in access.items()}
            access = {a: p for a, p in access.items() if p}
            apps = list(access)
        with self.tx() as c:
            cur = c.execute("INSERT INTO invites (token_hash, apps, note, created_by, created_at, expires_at, role, "
                            "access) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                            (token_hash, json.dumps(apps), note, created_by, _now(), expires_at, role,
                             None if access is None else json.dumps(access)))
            return int(cur.lastrowid)

    @staticmethod
    def _invite(row) -> dict:
        d = dict(row)
        d["apps"] = json.loads(d["apps"])
        d["access"] = json.loads(d["access"]) if d.get("access") else None
        return d

    def pending_invites(self) -> list[dict]:
        with self.tx() as c:
            rows = c.execute("SELECT * FROM invites WHERE used_at IS NULL AND expires_at > ? ORDER BY id DESC",
                             (time.time(),)).fetchall()
        return [self._invite(r) for r in rows]

    def valid_invite(self, token_hash: str) -> dict | None:
        with self.tx() as c:
            row = c.execute("SELECT * FROM invites WHERE token_hash = ? AND used_at IS NULL AND expires_at > ?",
                            (token_hash, time.time())).fetchone()
        return self._invite(row) if row else None

    def consume_invite(self, token_hash: str, username: str) -> dict | None:
        """Mark the invite used, once: None if it was already used, revoked or expired."""
        invite = self.valid_invite(token_hash)
        if invite is None:
            return None
        with self.tx() as c:
            done = c.execute("UPDATE invites SET used_at = ?, used_by = ? WHERE id = ? AND used_at IS NULL",
                             (_now(), username, invite["id"])).rowcount
        return invite if done else None

    def release_invite(self, invite_id: int) -> None:
        """Usable again: the account it was used for could not be created."""
        with self.tx() as c:
            c.execute("UPDATE invites SET used_at = NULL, used_by = NULL WHERE id = ?", (invite_id,))

    def delete_invite(self, invite_id: int) -> bool:
        with self.tx() as c:
            return c.execute("DELETE FROM invites WHERE id = ? AND used_at IS NULL", (invite_id,)).rowcount > 0

    # -- service metadata ------------------------------------------------

    def all_meta(self) -> dict[str, sqlite3.Row]:
        with self.tx() as c:
            return {r["service_id"]: r for r in c.execute("SELECT * FROM service_meta")}

    def set_meta(self, service_id: str, **fields: str | None) -> None:
        allowed = {"type_override", "display_name", "notes"}
        if not set(fields) <= allowed:
            raise ValueError(f"invalid meta fields: {set(fields) - allowed}")
        with self.tx() as c:
            c.execute("INSERT OR IGNORE INTO service_meta (service_id, updated_at) VALUES (?, ?)",
                      (service_id, _now()))
            for key, value in fields.items():
                c.execute(f"UPDATE service_meta SET {key} = ?, updated_at = ? WHERE service_id = ?",
                          (value, _now(), service_id))

    # -- audit log -------------------------------------------------------

    def audit(self, actor: str, action: str, ok: bool, service_id: str | None = None,
              command: list[str] | str | None = None, detail: str | None = None) -> None:
        if isinstance(command, list):
            command = json.dumps(command)
        with self.tx() as c:
            c.execute(
                "INSERT INTO audit_log (at, actor, service_id, action, command, ok, detail) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (_now(), actor, service_id, action, command, int(ok), (detail or "")[:4000]),
            )
        if self.audit_sink is not None:  # a copy in the system log (mas.auditsyslog), never at the cost of the action
            try:
                self.audit_sink(actor, action, ok, service_id, command, detail)
            except Exception:  # noqa: BLE001
                pass

    def prune_audit(self, before: str, batch: int = 5000) -> int:
        """Lines of the audit log older than ``before`` (ISO date) removed, a batch at a time so that the database is
        never held long. Returns how many went."""
        total = 0
        while True:
            with self.tx() as c:
                n = c.execute("DELETE FROM audit_log WHERE id IN (SELECT id FROM audit_log WHERE at < ? ORDER BY id "
                              "LIMIT ?)", (before, batch)).rowcount
            total += n
            if n < batch:
                return total

    # -- API tokens ------------------------------------------------------

    def create_api_token(self, name: str, token_hash: str, user_id: int, scope: str,
                         expires_at: float | None = None, apps: list[str] | None = None,
                         ips: list[str] | None = None) -> int:
        if scope not in API_TOKEN_SCOPES:
            raise ValueError(f"invalid scope {scope}")
        with self.tx() as c:
            return int(c.execute(
                "INSERT INTO api_tokens (name, token_hash, user_id, scope, created_at, expires_at, apps, ips) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)", (name, token_hash, user_id, scope, _now(), expires_at,
                                                    json.dumps(sorted(set(apps))) if apps else None,
                                                    json.dumps(ips) if ips else None)).lastrowid)

    def use_api_token(self, token_hash: str, ip: str | None = None) -> sqlite3.Row | None:
        """The token with its user, or None if unknown or expired. Records the use."""
        with self.tx() as c:
            row = c.execute(
                "SELECT t.*, u.username, u.role, u.totp_secret IS NOT NULL AS totp_enabled "
                "FROM api_tokens t JOIN users u ON u.id = t.user_id WHERE t.token_hash = ?",
                (token_hash,)).fetchone()
            if row is None or (row["expires_at"] is not None and row["expires_at"] < time.time()):
                return None
            c.execute("UPDATE api_tokens SET last_used = ?, last_ip = COALESCE(?, last_ip) WHERE id = ?",
                      (_now(), ip, row["id"]))
            return row

    def list_api_tokens(self) -> list[dict]:
        with self.tx() as c:
            return [dict(r) for r in c.execute(
                "SELECT t.id, t.name, t.scope, t.created_at, t.expires_at, t.last_used, t.last_ip, t.apps, t.ips, u.username "
                "FROM api_tokens t JOIN users u ON u.id = t.user_id ORDER BY t.id")]

    def delete_api_token(self, token_id: int) -> bool:
        with self.tx() as c:
            return c.execute("DELETE FROM api_tokens WHERE id = ?", (token_id,)).rowcount > 0

    # -- supabase --------------------------------------------------------

    def get_supabase(self, instance_id: str = "supabase") -> dict | None:
        with self.tx() as c:
            row = c.execute("SELECT * FROM supabase WHERE id = ?", (instance_id,)).fetchone()
        return dict(row) if row else None

    def save_supabase(self, instance_id: str, **fields: Any) -> None:
        allowed = {"status", "domain", "dir", "ports", "secrets", "ref", "error", "last_backup", "components",
                   "studio_access"}
        if not set(fields) <= allowed:
            raise ValueError(f"invalid supabase fields: {set(fields) - allowed}")
        with self.tx() as c:
            c.execute("INSERT OR IGNORE INTO supabase (id, status, dir, created_at, updated_at) VALUES (?, ?, ?, ?, ?)",
                      (instance_id, fields.get("status", "installing"), fields.get("dir", ""), _now(), _now()))
            for key, value in fields.items():
                c.execute(f"UPDATE supabase SET {key} = ?, updated_at = ? WHERE id = ?", (value, _now(), instance_id))

    def delete_supabase(self, instance_id: str = "supabase") -> None:
        with self.tx() as c:
            c.execute("DELETE FROM supabase WHERE id = ?", (instance_id,))

    # -- settings (key/value; secrets are stored encrypted by the caller) --

    # -- cluster ---------------------------------------------------------------

    def create_cluster_token(self, name: str, token_hash: str) -> int:
        with self.tx() as c:
            return c.execute("INSERT INTO cluster_tokens (name, token_hash, created_at) VALUES (?, ?, ?)",
                             (name, token_hash, _now())).lastrowid

    def use_cluster_token(self, token_hash: str) -> dict | None:
        with self.tx() as c:
            row = c.execute("SELECT * FROM cluster_tokens WHERE token_hash = ?", (token_hash,)).fetchone()
            if row:
                c.execute("UPDATE cluster_tokens SET last_used = ? WHERE id = ?", (_now(), row["id"]))
            return dict(row) if row else None

    def cluster_token_hash(self, prefix: str) -> str | None:
        """The hash of the join token whose hash starts with ``prefix`` (a sealed call names it so)."""
        if not prefix or any(ch not in "0123456789abcdef" for ch in prefix):
            return None
        with self.tx() as c:
            rows = c.execute("SELECT token_hash FROM cluster_tokens WHERE substr(token_hash, 1, ?) = ?",
                             (len(prefix), prefix)).fetchall()
        return rows[0][0] if len(rows) == 1 else None

    def cluster_token_hashes(self) -> list[str]:
        with self.tx() as c:
            return [r[0] for r in c.execute("SELECT token_hash FROM cluster_tokens")]

    def add_pairing(self, pairing_id: str, **fields: Any) -> None:
        with self.tx() as c:
            c.execute("INSERT INTO cluster_pairings (id, name, client, local, commitment, secret, created) "
                      "VALUES (?, ?, ?, ?, ?, ?, ?)",
                      (pairing_id, *(fields[k] for k in ("name", "client", "local", "commitment", "secret", "created"))))

    def get_pairing(self, pairing_id: str) -> dict | None:
        with self.tx() as c:
            row = c.execute("SELECT * FROM cluster_pairings WHERE id = ?", (pairing_id,)).fetchone()
            return dict(row) if row else None

    def list_pairings(self) -> list[dict]:
        with self.tx() as c:
            return [dict(r) for r in c.execute("SELECT * FROM cluster_pairings ORDER BY created")]

    def update_pairing(self, pairing_id: str, expected: str, **fields: Any) -> bool:
        """Change a request only if it is still in the state ``expected`` (the dashboard and the CLI may race)."""
        if not fields or not set(fields) <= {"state", "pub", "nonce", "code", "result", "secret"}:
            raise ValueError("invalid pairing fields")
        with self.tx() as c:
            return c.execute(f"UPDATE cluster_pairings SET {', '.join(f'{k} = ?' for k in fields)} "
                             "WHERE id = ? AND state = ?", (*fields.values(), pairing_id, expected)).rowcount == 1

    def delete_pairing(self, pairing_id: str) -> None:
        with self.tx() as c:
            c.execute("DELETE FROM cluster_pairings WHERE id = ?", (pairing_id,))

    def delete_pairings_before(self, moment: float) -> None:
        with self.tx() as c:
            c.execute("DELETE FROM cluster_pairings WHERE created < ?", (moment,))

    def list_cluster_tokens(self) -> list[dict]:
        with self.tx() as c:
            return [dict(r) for r in c.execute("SELECT id, name, created_at, last_used FROM cluster_tokens ORDER BY id")]

    def delete_cluster_token(self, token_id: int) -> None:
        with self.tx() as c:
            c.execute("DELETE FROM cluster_tokens WHERE id = ?", (token_id,))

    def add_cluster_server(self, name: str, url: str, token: str, address: str | None) -> int:
        with self.tx() as c:
            return c.execute("INSERT INTO cluster_servers (name, url, token, address, created_at) VALUES (?, ?, ?, ?, ?)",
                             (name, url, token, address, _now())).lastrowid

    def update_cluster_server(self, server_id: int, **fields: Any) -> None:
        if not fields or not set(fields) <= {"name", "address", "token"}:
            raise ValueError("invalid server fields")
        with self.tx() as c:
            c.execute(f"UPDATE cluster_servers SET {', '.join(f'{k} = ?' for k in fields)} WHERE id = ?",
                      (*fields.values(), server_id))

    def list_cluster_servers(self) -> list[dict]:
        with self.tx() as c:
            return [dict(r) for r in c.execute("SELECT * FROM cluster_servers ORDER BY id")]

    def get_cluster_server(self, server_id: int) -> dict | None:
        with self.tx() as c:
            row = c.execute("SELECT * FROM cluster_servers WHERE id = ?", (server_id,)).fetchone()
            return dict(row) if row else None

    def delete_cluster_server(self, server_id: int) -> None:
        with self.tx() as c:
            c.execute("DELETE FROM cluster_servers WHERE id = ?", (server_id,))

    def save_site_stats(self, app_id: str, days: list[dict]) -> None:
        with self.tx() as c:
            for d in days:
                c.execute("INSERT INTO site_stats (app_id, day, requests, pageviews, visitors, pages, countries, "
                          "sources, devices, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                          "ON CONFLICT(app_id, day) DO UPDATE SET "
                          "requests = excluded.requests, pageviews = excluded.pageviews, "
                          "visitors = excluded.visitors, pages = excluded.pages, countries = excluded.countries, "
                          "sources = excluded.sources, devices = excluded.devices, updated_at = excluded.updated_at",
                          (app_id, d["day"], d["requests"], d["pageviews"], d["visitors"], json.dumps(d["pages"]),
                           json.dumps(_top(d.get("countries") or {})), json.dumps(_top(d.get("sources") or {})),
                           json.dumps(_top(d.get("devices") or {})), _now()))

    def add_site_counts(self, app_id: str, day: str, requests: int, pageviews: int, hashes: set[bytes],
                        pages: dict[str, int], keep_pages: int, traits: dict[bytes, dict] | None = None) -> None:
        """Add the lines read since the last time to the totals of ``day`` (visitors counted once).

        ``traits`` maps a visitor hash to its country, source, device and browser; they are counted for the
        visitors not seen before only."""
        with self.tx() as c:
            known = {r[0] for r in c.execute("SELECT hash FROM site_visitors WHERE app_id = ? AND day = ?",
                                             (app_id, day))}
            fresh = [h for h in hashes if h not in known]
            room = max(0, SITE_VISITORS_PER_DAY - len(known))
            c.executemany("INSERT OR IGNORE INTO site_visitors (app_id, day, hash) VALUES (?, ?, ?)",
                          [(app_id, day, h) for h in fresh[:room]])
            new_visitors = len(fresh)  # past the cap they are counted, no longer remembered
            row = c.execute("SELECT requests, pageviews, visitors, pages, countries, sources, devices FROM site_stats "
                            "WHERE app_id = ? AND day = ?", (app_id, day)).fetchone()
            countries = dict(json.loads(row["countries"] or "{}")) if row else {}
            sources = dict(json.loads(row["sources"] or "{}")) if row else {}
            devices = dict(json.loads(row["devices"] or "{}")) if row else {}
            for h, t in (traits or {}).items():
                if h in known:
                    continue
                for store, key in ((countries, t.get("country")), (sources, t.get("source")),
                                   (devices, f"device:{t['device']}" if t.get("device") else None),
                                   (devices, f"browser:{t['browser']}" if t.get("browser") else None)):
                    if key:
                        store[key] = store.get(key, 0) + 1
            merged = dict(json.loads(row["pages"] or "{}")) if row else {}
            for path, n in pages.items():
                merged[path] = merged.get(path, 0) + n
            top = dict(sorted(merged.items(), key=lambda kv: -kv[1])[:keep_pages])
            c.execute("INSERT INTO site_stats (app_id, day, requests, pageviews, visitors, pages, countries, sources, "
                      "devices, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT(app_id, day) DO UPDATE SET "
                      "requests = requests + excluded.requests, pageviews = pageviews + excluded.pageviews, "
                      "visitors = visitors + excluded.visitors, pages = excluded.pages, countries = excluded.countries, "
                      "sources = excluded.sources, devices = excluded.devices, updated_at = excluded.updated_at",
                      (app_id, day, requests, pageviews, new_visitors, json.dumps(top), json.dumps(_top(countries)),
                       json.dumps(_top(sources)), json.dumps(_top(devices)), _now()))

    def keep_site_visitors(self, app_id: str, since: str, hashes_by_day: dict[str, set[bytes]] | None = None) -> None:
        """Forget the visitors of days before ``since``; optionally replace those of recent days."""
        with self.tx() as c:
            c.execute("DELETE FROM site_visitors WHERE app_id = ? AND day < ?", (app_id, since))
            for day, hashes in (hashes_by_day or {}).items():
                c.execute("DELETE FROM site_visitors WHERE app_id = ? AND day = ?", (app_id, day))
                c.executemany("INSERT OR IGNORE INTO site_visitors (app_id, day, hash) VALUES (?, ?, ?)",
                              [(app_id, day, h) for h in list(hashes)[:SITE_VISITORS_PER_DAY]])

    def add_goal(self, app_id: str, day: str, goal: str, who: bytes, max_goals: int) -> bool:
        """Count a goal for a visitor (hits always, visitors once per day), plus the "_any" total."""
        with self.tx() as c:
            known = {r[0] for r in c.execute("SELECT goal FROM site_goals WHERE app_id = ? AND day = ? AND goal != '_any'",
                                             (app_id, day))}
            if goal not in known and len(known) >= max_goals:
                return False
            for name in (goal, "_any"):
                row = c.execute("SELECT visitors FROM site_goals WHERE app_id = ? AND day = ? AND goal = ?",
                                (app_id, day, name)).fetchone()
                new = 0
                # Past the cap, a made-up visitor (a new User-Agent each time) only counts as a hit: the table of
                # visitors of a day stays bounded whatever a script sends.
                if row is None or row[0] < GOAL_VISITORS_PER_DAY:
                    before = c.total_changes
                    c.execute("INSERT OR IGNORE INTO goal_visitors (app_id, day, goal, hash) VALUES (?, ?, ?, ?)",
                              (app_id, day, name, who))
                    new = c.total_changes - before
                c.execute("INSERT INTO site_goals (app_id, day, goal, hits, visitors) VALUES (?, ?, ?, 1, ?) "
                          "ON CONFLICT(app_id, day, goal) DO UPDATE SET hits = hits + 1, visitors = visitors + ?",
                          (app_id, day, name, new, new))
            c.execute("DELETE FROM goal_visitors WHERE app_id = ? AND day < ?", (app_id, _yesterday(day)))
        return True

    def add_consent(self, app_id: str, day: str, decision: str) -> None:
        with self.tx() as c:
            c.execute("INSERT INTO consent_stats (app_id, day, decision, n) VALUES (?, ?, ?, 1) "
                      "ON CONFLICT(app_id, day, decision) DO UPDATE SET n = n + 1", (app_id, day, decision))

    def add_consent_log(self, app_id: str, consent_id: str, decision: str, categories: str, banner: str,
                        keep_months: int, max_per_day: int = 0) -> bool:
        """Keep one proof; False past ``max_per_day`` proofs for the site today (a script cannot drown the real ones)."""
        now = datetime.now(timezone.utc)
        cutoff = (now - timedelta(days=30 * keep_months)).isoformat(timespec="seconds")
        with self.tx() as c:
            if max_per_day:
                today = now.date().isoformat()
                n = c.execute("SELECT COUNT(*) FROM consent_log WHERE app_id = ? AND at >= ?", (app_id, today)).fetchone()[0]
                if n >= max_per_day:
                    return False
            c.execute("INSERT INTO consent_log (app_id, at, consent_id, decision, categories, banner) VALUES (?, ?, ?, ?, ?, ?)",
                      (app_id, _now(), consent_id, decision, categories, banner))
            c.execute("DELETE FROM consent_log WHERE app_id = ? AND at < ?", (app_id, cutoff))
        return True

    def consent_log(self, app_id: str, limit: int = 100) -> list[dict]:
        with self.tx() as c:
            return [dict(r) for r in c.execute("SELECT * FROM consent_log WHERE app_id = ? ORDER BY id DESC LIMIT ?",
                                               (app_id, limit))]

    def consent_log_count(self, app_id: str) -> int:
        with self.tx() as c:
            return int(c.execute("SELECT COUNT(*) FROM consent_log WHERE app_id = ?", (app_id,)).fetchone()[0])

    def save_consent_version(self, app_id: str, version: str, config: str) -> None:
        with self.tx() as c:
            c.execute("INSERT OR IGNORE INTO consent_versions (app_id, version, config, first_seen) VALUES (?, ?, ?, ?)",
                      (app_id, version, config, _now()))

    def consent_versions(self, app_id: str) -> list[dict]:
        with self.tx() as c:
            return [dict(r) for r in c.execute("SELECT * FROM consent_versions WHERE app_id = ? ORDER BY first_seen DESC",
                                               (app_id,))]

    def consent_stats(self, app_id: str, since: str) -> list[dict]:
        with self.tx() as c:
            return [dict(r) for r in c.execute("SELECT decision, SUM(n) AS n FROM consent_stats "
                                               "WHERE app_id = ? AND day >= ? GROUP BY decision", (app_id, since))]

    def save_compliance(self, app_id: str, release_id: int | None, score: int, verdict: str, trigger: str,
                        result: str) -> None:
        with self.tx() as c:
            c.execute("INSERT INTO compliance_audits (app_id, release_id, at, score, verdict, trigger, result) "
                      "VALUES (?, ?, ?, ?, ?, ?, ?)", (app_id, release_id, _now(), score, verdict, trigger, result))
            c.execute("DELETE FROM compliance_audits WHERE app_id = ? AND id NOT IN "
                      "(SELECT id FROM compliance_audits WHERE app_id = ? ORDER BY id DESC LIMIT 50)", (app_id, app_id))

    def latest_compliance(self, app_id: str) -> dict | None:
        with self.tx() as c:
            row = c.execute("SELECT * FROM compliance_audits WHERE app_id = ? ORDER BY id DESC LIMIT 1",
                            (app_id,)).fetchone()
        return dict(row) if row else None

    def compliance_history(self, app_id: str, limit: int = 20) -> list[dict]:
        with self.tx() as c:
            rows = c.execute("SELECT id, at, score, verdict, release_id, trigger FROM compliance_audits "
                             "WHERE app_id = ? ORDER BY id DESC LIMIT ?", (app_id, limit)).fetchall()
        return [dict(r) for r in rows]

    def add_uptime_check(self, app_id: str, at: str, ok: bool, status: int, ms: int) -> None:
        with self.tx() as c:
            c.execute("INSERT INTO uptime_checks (app_id, at, ok, status, ms) VALUES (?, ?, ?, ?, ?)",
                      (app_id, at, int(ok), status, ms))

    def last_uptime(self, app_id: str) -> str | None:
        with self.tx() as c:
            row = c.execute("SELECT MAX(at) FROM uptime_checks WHERE app_id = ?", (app_id,)).fetchone()
        return row[0]

    def recent_uptime(self, app_id: str, n: int) -> list[dict]:
        """The last ``n`` checks, oldest first."""
        with self.tx() as c:
            rows = c.execute("SELECT * FROM uptime_checks WHERE app_id = ? ORDER BY at DESC LIMIT ?", (app_id, n)).fetchall()
        return [dict(r) | {"ok": bool(r["ok"])} for r in reversed(rows)]

    def uptime_since(self, app_id: str, since: str) -> list[dict]:
        with self.tx() as c:
            rows = c.execute("SELECT at, ok, status, ms FROM uptime_checks WHERE app_id = ? AND at >= ? ORDER BY at",
                             (app_id, since)).fetchall()
        return [dict(r) | {"ok": bool(r["ok"])} for r in rows]

    def prune_uptime(self, before: str) -> None:
        with self.tx() as c:
            c.execute("DELETE FROM uptime_checks WHERE at < ?", (before,))
            c.execute("DELETE FROM uptime_incidents WHERE ended IS NOT NULL AND ended < ?", (before,))

    def open_incident(self, app_id: str) -> dict | None:
        with self.tx() as c:
            row = c.execute("SELECT * FROM uptime_incidents WHERE app_id = ? AND ended IS NULL", (app_id,)).fetchone()
        return dict(row) if row else None

    def open_incident_row(self, app_id: str, started: str, reason: str) -> None:
        with self.tx() as c:
            c.execute("INSERT INTO uptime_incidents (app_id, started, reason) VALUES (?, ?, ?)", (app_id, started, reason))

    def close_incident(self, incident_id: int, ended: str) -> None:
        with self.tx() as c:
            c.execute("UPDATE uptime_incidents SET ended = ? WHERE id = ?", (ended, incident_id))

    def incidents(self, app_id: str, since: str) -> list[dict]:
        with self.tx() as c:
            return [dict(r) for r in c.execute("SELECT * FROM uptime_incidents WHERE app_id = ? AND (ended IS NULL OR ended >= ?) "
                                               "ORDER BY started DESC", (app_id, since))]

    def add_cms_commit(self, app_id: str, sha: str, actor: str, scope: str, summary: str) -> int:
        with self.tx() as c:
            cur = c.execute("INSERT INTO cms_commits (app_id, sha, at, actor, scope, summary) VALUES (?, ?, ?, ?, ?, ?)",
                            (app_id, sha, _now(), actor, scope, summary[:300]))
            return int(cur.lastrowid)

    def cms_commits(self, app_id: str, limit: int = 50) -> list[dict]:
        with self.tx() as c:
            return [dict(r) for r in c.execute("SELECT * FROM cms_commits WHERE app_id = ? ORDER BY id DESC LIMIT ?",
                                               (app_id, limit))]

    def get_cms_commit(self, app_id: str, change_id: int) -> dict | None:
        with self.tx() as c:
            row = c.execute("SELECT * FROM cms_commits WHERE app_id = ? AND id = ?", (app_id, change_id)).fetchone()
        return dict(row) if row else None

    def mark_reverted(self, change_id: int, sha: str) -> None:
        with self.tx() as c:
            c.execute("UPDATE cms_commits SET reverted_by = ? WHERE id = ?", (sha, change_id))

    def site_goals(self, app_id: str, since: str) -> list[dict]:
        with self.tx() as c:
            return [dict(r) for r in c.execute("SELECT * FROM site_goals WHERE app_id = ? AND day >= ? ORDER BY day",
                                               (app_id, since))]

    def site_stats(self, app_id: str, since: str) -> list[dict]:
        with self.tx() as c:
            return [dict(r) for r in c.execute("SELECT * FROM site_stats WHERE app_id = ? AND day >= ? ORDER BY day",
                                               (app_id, since))]

    # -- AI accounts ------------------------------------------------------

    def list_ai_accounts(self) -> list[dict]:
        with self.tx() as c:
            return [dict(r) for r in c.execute("SELECT * FROM ai_accounts ORDER BY priority, id")]

    def add_ai_account(self, name: str, provider: str, secret: str, model: str, base_url: str) -> dict:
        with self.tx() as c:
            top = c.execute("SELECT COALESCE(MAX(priority), 0) FROM ai_accounts").fetchone()[0]
            new_id = c.execute("INSERT INTO ai_accounts (name, provider, secret, model, base_url, priority, created_at) "
                               "VALUES (?, ?, ?, ?, ?, ?, ?)", (name, provider, secret, model, base_url, top + 1, time.time())).lastrowid
            return dict(c.execute("SELECT * FROM ai_accounts WHERE id = ?", (new_id,)).fetchone())

    def update_ai_account(self, account_id: int, used: float | None = None, **fields: Any) -> dict | None:
        cols = {"name", "model", "enabled", "secret", "cooldown_until", "last_error"}
        if not set(fields) <= cols:
            raise ValueError(f"invalid account fields: {set(fields) - cols}")
        with self.tx() as c:
            if fields:
                c.execute(f"UPDATE ai_accounts SET {', '.join(f'{k} = ?' for k in fields)} WHERE id = ?",
                          (*fields.values(), account_id))
            if used is not None:
                c.execute("UPDATE ai_accounts SET last_used = ?, uses = uses + 1 WHERE id = ?", (used, account_id))
            row = c.execute("SELECT * FROM ai_accounts WHERE id = ?", (account_id,)).fetchone()
        return dict(row) if row else None

    def move_ai_account(self, account_id: int, direction: int) -> bool:
        """Swap with the neighbour above (-1) or below (+1); priorities are renumbered 1..n."""
        with self.tx() as c:
            ids = [r[0] for r in c.execute("SELECT id FROM ai_accounts ORDER BY priority, id")]
            if account_id not in ids:
                return False
            i, j = ids.index(account_id), ids.index(account_id) + direction
            if 0 <= j < len(ids):
                ids[i], ids[j] = ids[j], ids[i]
            for n, aid in enumerate(ids, 1):
                c.execute("UPDATE ai_accounts SET priority = ? WHERE id = ?", (n, aid))
        return True

    def delete_ai_account(self, account_id: int) -> bool:
        with self.tx() as c:
            return c.execute("DELETE FROM ai_accounts WHERE id = ?", (account_id,)).rowcount > 0

    # -- robot runs --------------------------------------------------------

    def create_robot_run(self, goal: str, app_id: str, autonomy: str) -> int:
        with self.tx() as c:
            return int(c.execute("INSERT INTO robot_runs (goal, app_id, autonomy, status, created_at) VALUES (?, ?, ?, 'running', ?)",
                                 (goal, app_id, autonomy, time.time())).lastrowid)

    def get_robot_run(self, run_id: int) -> dict | None:
        with self.tx() as c:
            row = c.execute("SELECT * FROM robot_runs WHERE id = ?", (run_id,)).fetchone()
        return self._run(row) if row else None

    def list_robot_runs(self, limit: int = 20) -> list[dict]:
        with self.tx() as c:
            rows = c.execute("SELECT * FROM robot_runs ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        return [self._run(r, brief=True) for r in rows]

    @staticmethod
    def _run(row, brief: bool = False) -> dict:
        d = dict(row)
        d["steps"] = json.loads(d["steps"] or "[]")
        d["pending"] = json.loads(d["pending"]) if d["pending"] else None
        d["usage"] = json.loads(d["usage"]) if d.get("usage") else None
        if brief:
            d["steps"] = len(d["steps"])
        return d

    def robot_usage(self, since: float) -> dict:
        """Tokens of every robot run started since ``since`` (the same keys as one run's usage)."""
        from mas.ai import USAGE_KEYS
        with self.tx() as c:
            rows = c.execute("SELECT usage FROM robot_runs WHERE created_at >= ? AND usage IS NOT NULL", (since,)).fetchall()
        total = {k: 0 for k in (*USAGE_KEYS, "calls")}
        for (raw,) in rows:
            for k, v in (json.loads(raw) or {}).items():
                if k in total:
                    total[k] += int(v or 0)
        total["runs"] = len(rows)
        return total

    def update_robot_run(self, run_id: int, **fields: Any) -> None:
        cols = {"status", "steps", "pending", "summary", "finished_at", "usage"}
        if not set(fields) <= cols:
            raise ValueError(f"invalid run fields: {set(fields) - cols}")
        values = [json.dumps(v) if k in ("steps", "pending", "usage") and v is not None else v for k, v in fields.items()]
        with self.tx() as c:
            c.execute(f"UPDATE robot_runs SET {', '.join(f'{k} = ?' for k in fields)} WHERE id = ?", (*values, run_id))

    # -- builds: GitHub Actions jobs run here ----------------------------

    def create_build(self, repo: str, installation_id: int, job_id: int, **fields: Any) -> int:
        if not set(fields) <= BUILD_FIELDS:
            raise ValueError(f"invalid build fields: {set(fields) - BUILD_FIELDS}")
        row = {"repo": repo, "installation_id": installation_id, "job_id": job_id, "labels": "[]", "status": "queued",
               "created_at": time.time(), **fields}
        with self.tx() as c:
            return int(c.execute(f"INSERT INTO builds ({', '.join(row)}) VALUES ({', '.join('?' * len(row))})",
                                 tuple(row.values())).lastrowid)

    def update_build(self, build_id: int, **fields: Any) -> None:
        if not fields or not set(fields) <= BUILD_FIELDS:
            raise ValueError(f"invalid build fields: {set(fields) - BUILD_FIELDS}")
        with self.tx() as c:
            c.execute(f"UPDATE builds SET {', '.join(f'{k} = ?' for k in fields)} WHERE id = ?",
                      (*fields.values(), build_id))

    def get_build(self, build_id: int) -> dict | None:
        with self.tx() as c:
            row = c.execute("SELECT * FROM builds WHERE id = ?", (build_id,)).fetchone()
        return dict(row) if row else None

    def find_build(self, job_id: int | None = None, runner: str | None = None) -> dict | None:
        """The latest build of a GitHub job, or the one a runner was made for."""
        column, value = ("runner", runner) if runner is not None else ("job_id", job_id)
        with self.tx() as c:
            row = c.execute(f"SELECT * FROM builds WHERE {column} = ? ORDER BY id DESC LIMIT 1", (value,)).fetchone()
        return dict(row) if row else None

    def list_builds(self, limit: int = 50, statuses: tuple[str, ...] = ()) -> list[dict]:
        where = f"WHERE status IN ({', '.join('?' * len(statuses))})" if statuses else ""
        with self.tx() as c:
            rows = c.execute(f"SELECT * FROM builds {where} ORDER BY id DESC LIMIT ?", (*statuses, limit)).fetchall()
        return [dict(r) for r in rows]

    def prune_builds(self, keep: int) -> None:
        with self.tx() as c:
            c.execute("DELETE FROM builds WHERE finished_at IS NOT NULL AND id NOT IN "
                      "(SELECT id FROM builds ORDER BY id DESC LIMIT ?)", (keep,))

    # -- advisor suggestions ---------------------------------------------

    def add_suggestion(self, fingerprint: str, severity: str, title: str, detail: str, target: str) -> bool:
        """False when this very proposal is already known (open, done or dismissed)."""
        with self.tx() as c:
            cur = c.execute("INSERT OR IGNORE INTO advisor_suggestions (fingerprint, created_at, severity, title, detail, "
                            "target) VALUES (?, ?, ?, ?, ?, ?)",
                            (fingerprint, time.time(), severity, title, detail, target))
        return cur.rowcount > 0

    def list_suggestions(self, status: str | None = None) -> list[dict]:
        with self.tx() as c:
            rows = c.execute("SELECT * FROM advisor_suggestions" + (" WHERE status = ?" if status else "") +
                             " ORDER BY created_at DESC, id DESC LIMIT 200", (status,) if status else ()).fetchall()
        return [dict(r) for r in rows]

    def update_suggestion(self, suggestion_id: int, **fields: Any) -> None:
        allowed = {"status", "run_id", "attempts", "result", "started_at", "finished_at"}
        if not fields or not set(fields) <= allowed:
            raise ValueError(f"invalid suggestion fields: {set(fields) - allowed}")
        with self.tx() as c:
            c.execute(f"UPDATE advisor_suggestions SET {', '.join(f'{k} = ?' for k in fields)} WHERE id = ?",
                      (*fields.values(), suggestion_id))

    def set_suggestion_status(self, suggestion_id: int, status: str) -> bool:
        with self.tx() as c:
            return c.execute("UPDATE advisor_suggestions SET status = ? WHERE id = ?", (status, suggestion_id)).rowcount > 0

    def get_setting(self, key: str) -> str | None:
        with self.tx() as c:
            row = c.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
        return row["value"] if row else None

    def seen_before(self, keys: list[str], ttl: float) -> bool:
        """True if one of ``keys`` was recorded in the last ``ttl`` seconds; else they all are, now. Kept in the
        database so that a captured call cannot be replayed just after a restart."""
        now = time.time()
        with self.tx() as c:
            c.execute("DELETE FROM seen_once WHERE until < ?", (now,))
            if any(c.execute("SELECT 1 FROM seen_once WHERE key = ?", (k,)).fetchone() for k in keys):
                return True
            c.executemany("INSERT OR REPLACE INTO seen_once (key, until) VALUES (?, ?)", [(k, now + ttl) for k in keys])
        return False

    def set_setting(self, key: str, value: str | None) -> None:
        with self.tx() as c:
            if value is None:
                c.execute("DELETE FROM settings WHERE key = ?", (key,))
            else:
                c.execute("INSERT INTO settings (key, value, updated_at) VALUES (?, ?, ?) "
                          "ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
                          (key, value, _now()))

    # -- apps & releases (phase 3) ----------------------------------------

    def create_app(self, app_id: str, **fields: Any) -> None:
        if not set(fields) <= APP_FIELDS:
            raise ValueError(f"invalid app fields: {set(fields) - APP_FIELDS}")
        cols = ["id", "created_at", "updated_at", *fields]
        with self.tx() as c:
            c.execute(f"INSERT INTO apps ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})",
                      (app_id, _now(), _now(), *fields.values()))

    def get_app(self, app_id: str) -> dict | None:
        with self.tx() as c:
            row = c.execute("SELECT * FROM apps WHERE id = ?", (app_id,)).fetchone()
        return dict(row) if row else None

    def list_apps(self) -> list[dict]:
        with self.tx() as c:
            return [dict(r) for r in c.execute("SELECT * FROM apps ORDER BY id")]

    def apps_for_push(self, repo: str, branch: str, frozen: bool = False, source: str = "github") -> list[dict]:
        """Apps following ``repo``@``branch`` on ``source`` (github or gitlab): those deploying on push, or
        (``frozen``) every one of them."""
        with self.tx() as c:
            rows = c.execute(
                "SELECT * FROM apps WHERE lower(repo) = lower(?) AND branch = ? AND coalesce(source, 'github') = ?"
                + ("" if frozen else " AND auto_deploy = 1"), (repo, branch, source)).fetchall()
        return [dict(r) for r in rows]

    def update_app(self, app_id: str, **fields: Any) -> None:
        if not fields or not set(fields) <= APP_FIELDS:
            raise ValueError(f"invalid app fields: {set(fields) - APP_FIELDS}")
        cols = ", ".join(f"{k} = ?" for k in fields)
        with self.tx() as c:
            c.execute(f"UPDATE apps SET {cols}, updated_at = ? WHERE id = ?", (*fields.values(), _now(), app_id))

    def delete_app(self, app_id: str) -> None:
        with self.tx() as c:
            c.execute("DELETE FROM apps WHERE id = ?", (app_id,))
            c.execute("DELETE FROM site_stats WHERE app_id = ?", (app_id,))
            c.execute("DELETE FROM site_visitors WHERE app_id = ?", (app_id,))
            c.execute("DELETE FROM site_goals WHERE app_id = ?", (app_id,))
            c.execute("DELETE FROM consent_stats WHERE app_id = ?", (app_id,))
            c.execute("DELETE FROM cms_commits WHERE app_id = ?", (app_id,))
            c.execute("DELETE FROM uptime_checks WHERE app_id = ?", (app_id,))
            c.execute("DELETE FROM uptime_incidents WHERE app_id = ?", (app_id,))
            c.execute("DELETE FROM consent_log WHERE app_id = ?", (app_id,))
            c.execute("DELETE FROM consent_versions WHERE app_id = ?", (app_id,))
            c.execute("DELETE FROM compliance_audits WHERE app_id = ?", (app_id,))
            c.execute("DELETE FROM settings WHERE key = ?", (f"cookies:{app_id}",))
            c.execute("DELETE FROM settings WHERE key = ?", (f"deps:app:{app_id}",))
            c.execute("DELETE FROM settings WHERE key IN (?, ?, ?)", (f"jobs:{app_id}", f"jobs:runs:{app_id}",
                                                                       f"persist:{app_id}"))
            c.executemany("DELETE FROM settings WHERE key = ?", [(f"seo_{k}:{app_id}",) for k in
                                                                 ("site", "data", "ping", "hashes", "tried", "audit")])
            c.execute("DELETE FROM goal_visitors WHERE app_id = ?", (app_id,))
            c.execute("DELETE FROM folder_items WHERE kind = 'app' AND item_id = ?", (app_id,))

    def create_release(self, app_id: str, trigger: str, actor: str | None, sha: str | None = None,
                       status: str = "queued") -> int:
        with self.tx() as c:
            cur = c.execute(
                "INSERT INTO releases (app_id, sha, trigger, actor, status, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                (app_id, sha, trigger, actor, status, _now()))
            return int(cur.lastrowid)

    def update_release(self, release_id: int, **fields: Any) -> None:
        if not fields or not set(fields) <= RELEASE_FIELDS:
            raise ValueError(f"invalid release fields: {set(fields) - RELEASE_FIELDS}")
        cols = ", ".join(f"{k} = ?" for k in fields)
        with self.tx() as c:
            c.execute(f"UPDATE releases SET {cols} WHERE id = ?", (*fields.values(), release_id))

    def get_release(self, release_id: int) -> dict | None:
        with self.tx() as c:
            row = c.execute("SELECT * FROM releases WHERE id = ?", (release_id,)).fetchone()
        return dict(row) if row else None

    def list_releases(self, app_id: str, limit: int = 50) -> list[dict]:
        with self.tx() as c:
            rows = c.execute("SELECT * FROM releases WHERE app_id = ? ORDER BY id DESC LIMIT ?",
                             (app_id, limit)).fetchall()
        return [dict(r) for r in rows]

    # -- folders -------------------------------------------------------------

    def list_folders(self) -> list[dict]:
        with self.tx() as c:
            return [dict(r) for r in c.execute("SELECT * FROM folders ORDER BY position, lower(name), id")]

    def get_folder(self, folder_id: int) -> dict | None:
        with self.tx() as c:
            row = c.execute("SELECT * FROM folders WHERE id = ?", (folder_id,)).fetchone()
        return dict(row) if row else None

    def create_folder(self, name: str, parent_id: int | None, color: str | None) -> int:
        with self.tx() as c:
            position = c.execute("SELECT COALESCE(MAX(position), -1) + 1 FROM folders WHERE parent_id IS ?",
                                 (parent_id,)).fetchone()[0]
            return int(c.execute("INSERT INTO folders (name, parent_id, color, position, created_at) "
                                 "VALUES (?, ?, ?, ?, ?)", (name, parent_id, color, position, _now())).lastrowid)

    def update_folder(self, folder_id: int, **fields: Any) -> None:
        if not fields or not set(fields) <= {"name", "parent_id", "color", "position"}:
            raise ValueError(f"invalid folder fields: {set(fields)}")
        with self.tx() as c:
            c.execute(f"UPDATE folders SET {', '.join(f'{k} = ?' for k in fields)} WHERE id = ?",
                      (*fields.values(), folder_id))

    def delete_folder(self, folder_id: int) -> None:
        """Remove a folder: what it holds (sub-folders, apps, services) moves to its parent."""
        with self.tx() as c:
            row = c.execute("SELECT parent_id FROM folders WHERE id = ?", (folder_id,)).fetchone()
            if row is None:
                return
            parent = row["parent_id"]
            c.execute("UPDATE folders SET parent_id = ? WHERE parent_id = ?", (parent, folder_id))
            if parent is None:
                c.execute("DELETE FROM folder_items WHERE folder_id = ?", (folder_id,))
            else:
                c.execute("UPDATE folder_items SET folder_id = ? WHERE folder_id = ?", (parent, folder_id))
            c.execute("DELETE FROM folders WHERE id = ?", (folder_id,))

    def folder_items(self) -> list[dict]:
        with self.tx() as c:
            return [dict(r) for r in c.execute("SELECT * FROM folder_items ORDER BY kind, item_id")]

    def set_folder_item(self, kind: str, item_id: str, folder_id: int | None) -> None:
        if kind not in FOLDER_KINDS:
            raise ValueError(f"invalid kind {kind}")
        with self.tx() as c:
            if folder_id is None:
                c.execute("DELETE FROM folder_items WHERE kind = ? AND item_id = ?", (kind, item_id))
            else:
                c.execute("INSERT INTO folder_items (kind, item_id, folder_id) VALUES (?, ?, ?) "
                          "ON CONFLICT(kind, item_id) DO UPDATE SET folder_id = excluded.folder_id",
                          (kind, item_id, folder_id))

    # -- projects ------------------------------------------------------------

    def list_projects(self) -> list[dict]:
        with self.tx() as c:
            return [dict(r) for r in c.execute("SELECT * FROM projects ORDER BY lower(name), id")]

    def get_project(self, project_id: str) -> dict | None:
        with self.tx() as c:
            row = c.execute("SELECT * FROM projects WHERE id = ?", (project_id,)).fetchone()
        return dict(row) if row else None

    def save_project(self, project_id: str, name: str, manifest: str, source: str | None) -> None:
        with self.tx() as c:
            c.execute("INSERT INTO projects (id, name, manifest, source, created_at, updated_at) "
                      "VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(id) DO UPDATE SET name = excluded.name, "
                      "manifest = excluded.manifest, source = excluded.source, updated_at = excluded.updated_at",
                      (project_id, name, manifest, source, _now(), _now()))

    def delete_project(self, project_id: str) -> None:
        with self.tx() as c:
            c.execute("UPDATE apps SET project = NULL WHERE project = ?", (project_id,))
            c.execute("DELETE FROM projects WHERE id = ?", (project_id,))

    # -- CMS schedule and activity ---------------------------------------

    def cms_schedule_set(self, app_id: str, cid: str, slug: str, publish_at: str | None) -> None:
        with self.tx() as c:
            if publish_at is None:
                c.execute("DELETE FROM cms_schedule WHERE app_id = ? AND cid = ? AND slug = ?", (app_id, cid, slug))
            else:
                c.execute("INSERT INTO cms_schedule (app_id, cid, slug, publish_at) VALUES (?, ?, ?, ?) "
                          "ON CONFLICT(app_id, cid, slug) DO UPDATE SET publish_at = excluded.publish_at",
                          (app_id, cid, slug, publish_at))

    def cms_schedule_due(self, now: str) -> list[dict]:
        with self.tx() as c:
            return [dict(r) for r in c.execute(
                "SELECT * FROM cms_schedule WHERE publish_at <= ? ORDER BY publish_at", (now,))]

    def cms_scheduled(self, app_ids: list[str] | None = None) -> list[dict]:
        with self.tx() as c:
            rows = [dict(r) for r in c.execute("SELECT * FROM cms_schedule ORDER BY publish_at")]
        return rows if app_ids is None else [r for r in rows if r["app_id"] in app_ids]

    def cms_activity(self, app_ids: list[str] | None, limit: int = 100) -> list[dict]:
        """CMS changes (saves, deletions, publications), newest first; ``app_ids`` None: every site."""
        sql = "SELECT * FROM audit_log WHERE (action LIKE 'cms-%' OR action LIKE 'editor-%')"
        args: list = []
        if app_ids is not None:
            if not app_ids:
                return []
            sql += f" AND service_id IN ({','.join('?' * len(app_ids))})"
            args += app_ids
        with self.tx() as c:
            rows = c.execute(sql + " ORDER BY id DESC LIMIT ?", (*args, limit)).fetchall()
        return [dict(r) | {"ok": bool(r["ok"])} for r in rows]

    def history(self, service_id: str | None = None, limit: int = 100) -> list[dict]:
        sql, args = "SELECT * FROM audit_log", []
        if service_id is not None:
            sql, args = sql + " WHERE service_id = ?", [service_id]
        with self.tx() as c:
            rows = c.execute(sql + " ORDER BY id DESC LIMIT ?", (*args, limit)).fetchall()
        return [dict(r) | {"ok": bool(r["ok"])} for r in rows]
