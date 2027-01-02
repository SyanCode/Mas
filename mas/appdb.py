"""Apps and the Supabase of this server: what a repository needs, connecting it, migrations, imports.

Mas reads the repository to adapt to the app instead of asking:

- a Supabase client library (supabase-js, @supabase/ssr, supabase-py…) says the app wants Supabase;
- the variable names of its example env files (``.env.example``…) say where the code reads the URL and
  the keys, so Mas fills those names (``VITE_SUPABASE_URL``, ``PUBLIC_SUPABASE_ANON_KEY``…) next to the
  usual ones. A secret (service_role key, Postgres URL) never goes to a name the browser can read;
- ``supabase/migrations/*.sql`` and ``supabase/seed.sql``, the layout of the Supabase CLI, describe the
  database the app needs. On every deploy of a connected app, the new migrations run before the build,
  in file name order, each in one transaction, and are recorded in
  ``supabase_migrations.schema_migrations`` as the Supabase CLI does. A failing migration stops the
  deploy: the site stays on its current version.

A dev database (a supabase.com project) can be copied in: its ``public`` schema, with or without the
rows, through ``pg_dump`` piped into the local Postgres. Its connection string is used once, passed in
the environment (its password never on a command line) and never stored. There is one Supabase per server: every
connected app shares its database.
"""

from __future__ import annotations

import json
import logging
import os
import re
import secrets
import stat
import threading
import time
from collections.abc import Callable
from pathlib import PurePosixPath
from urllib.parse import urlsplit, urlunsplit

from mas.config import Config
from mas.db import Database
from mas.deploy import DeployError, ReleaseLog
from mas.envcrypt import decrypt_env, encrypt_env, load_fernet
from mas.github import GitHubApp, GitHubError
from mas.host import Host
from mas.supabase import DB_CONTAINER, JWT_TTL, SupabaseError, SupabaseManager, jwt_hs256

log = logging.getLogger(__name__)

ENV_EXAMPLES = (".env.example", ".env.local.example", ".env.sample", ".env.template", ".env.dist",
                ".env.development.example", ".env.local.sample", "example.env")
DEP_FILES = ("package.json", "requirements.txt", "pyproject.toml", "Pipfile", "composer.json")
LIBRARY_RE = re.compile(r'"@supabase/(supabase-js|ssr|auth-helpers-[a-z]+|auth-ui-react)"|"@nuxtjs/supabase"'
                        r'|^\s*supabase\b|["\']supabase[>=<~"\' ]|supabase-community/', re.M)
ENV_LINE_RE = re.compile(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=", re.M)
# Which value a variable name asks for; the first match wins (service before anon).
ROLES = (
    ("service_role_key", re.compile(r"SERVICE_ROLE|SUPABASE_SERVICE_KEY$|SUPABASE_SECRET(_KEY)?$")),
    ("anon_key", re.compile(r"SUPABASE_(ANON|PUBLISHABLE)(_KEY)?$|SUPABASE_(PUBLIC_)?KEY$")),
    ("url", re.compile(r"SUPABASE_(API_)?URL$")),
    ("database_url", re.compile(r"^(DATABASE_URL|DIRECT_URL|POSTGRES_(PRISMA_)?URL|POSTGRES_URL_NON_POOLING"
                                r"|SUPABASE_DB_URL|DB_URL)$")),
)
STANDARD = {"SUPABASE_URL": "url", "NEXT_PUBLIC_SUPABASE_URL": "url", "SUPABASE_ANON_KEY": "anon_key",
            "NEXT_PUBLIC_SUPABASE_ANON_KEY": "anon_key", "SUPABASE_SERVICE_ROLE_KEY": "service_role_key",
            "DATABASE_URL": "database_url"}
# The Supabase of this server is shared by every site: its service_role key and Postgres URL reach every site's
# tables. They go only to a site whose code reads them (a name found in its repository), never by default.
# Frameworks that only give the browser variables with a prefix.
PREFIXES = {"vite": "VITE_", "astro": "PUBLIC_", "@sveltejs/kit": "PUBLIC_", "expo": "EXPO_PUBLIC_"}
PUBLIC_PREFIXES = ("NEXT_PUBLIC_", "VITE_", "PUBLIC_", "EXPO_PUBLIC_", "NUXT_PUBLIC_", "REACT_APP_", "GATSBY_")
SECRET_ROLES = {"service_role_key", "database_url"}
MIGRATION_RE = re.compile(r"^(\d+)_([A-Za-z0-9_.-]+)\.sql$")
SOURCE_URL_RE = re.compile(r"^postgres(ql)?://[^\s'\"`$\\]+$")
TABLE_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_$]{0,62}$")
QUEUE_KEY = "supabase_connect_queue"
TABLE_OWNERS = "supabase:tables"  # the same setting as mas.cms: JSON {table: app id}
# Objects of the dev database a "replace" import drops first (tables are dropped on their own).
OTHER_OBJECTS_SQL = ("select 'view ' || viewname from pg_views where schemaname = 'public' "
                     "union all select 'materialized view ' || matviewname from pg_matviews "
                     "where schemaname = 'public' "
                     "union all select 'sequence ' || sequencename from pg_sequences where schemaname = 'public' "
                     "union all select 'type ' || t.typname from pg_type t join pg_namespace n "
                     "on n.oid = t.typnamespace where n.nspname = 'public' and t.typtype in ('e', 'd') "
                     "union all select case p.prokind when 'p' then 'procedure ' else 'function ' end || p.proname "
                     "from pg_proc p join pg_namespace n on n.oid = p.pronamespace where n.nspname = 'public' "
                     "and p.prokind in ('f', 'p')")
MIGRATIONS_TABLE = ("create schema if not exists supabase_migrations; create table if not exists "
                    "supabase_migrations.schema_migrations (version text primary key, statements text[], name text);")

# Each site connected to the shared Supabase gets its own login role ("own" mode): its migrations, seed and imports
# run as that role and its DATABASE_URL uses it, so it owns its tables and cannot read, change or drop another
# site's. "owner" mode (sites connected before, or migrations that need storage policies or the realtime
# publication) runs them as postgres, which reaches every site.
ADMIN_ROLE = "supabase_admin"
MODES = ("own", "owner")


def role_name(app_id: str) -> str:
    return "mas_" + app_id.replace("-", "_")


KEY_ROLE_RE = re.compile(r"^mas_[a-z0-9_]{1,40}_k[0-9a-f]{8}$")


def role_sql(role: str, password: str, legacy_key: bool = False) -> str:
    """The site's login role. ``legacy_key``: a site whose service key, made by an older Mas, names this role
    itself; PostgREST keeps switching to it while the role exists already. A role created now never gets that
    grant: a site's service key names a key role of its own (key_role_sql), which can be revoked."""
    assert re.fullmatch(r"mas_[a-z0-9_]{1,40}", role) and re.fullmatch(r"[0-9a-f]{32,64}", password)
    attrs = "login noinherit nosuperuser nobypassrls nocreaterole nocreatedb noreplication"
    authenticator = (f"if exists (select from pg_roles where rolname = 'authenticator') then "
                     f"grant {role} to authenticator; end if;" if legacy_key else
                     f"if exists (select from pg_roles where rolname = 'authenticator') then "
                     f"revoke {role} from authenticator; end if;")
    # The image logs DDL (log_statement = ddl): the password must not reach the server log.
    return f"""set log_statement = 'none';
do $$ begin
  if not exists (select from pg_roles where rolname = '{role}') then
    create role {role} {attrs} password '{password}';
  else
    alter role {role} {attrs} password '{password}';
    {authenticator}
  end if;
end $$;
grant {role} to postgres;
grant usage, create on schema public to {role};
do $$ declare s text; begin
  foreach s in array array['auth', 'storage', 'extensions'] loop
    if exists (select from pg_namespace where nspname = s) then
      execute format('grant usage on schema %I to {role}', s);
    end if;
  end loop;
  if to_regclass('auth.users') is not null then grant references, trigger on auth.users to {role}; end if;
end $$;
{MIGRATIONS_TABLE}
grant usage on schema supabase_migrations to {role};
grant select, insert on supabase_migrations.schema_migrations to {role};
alter default privileges for role {role} in schema public grant all on tables to anon, authenticated, service_role;
alter default privileges for role {role} in schema public grant all on sequences to anon, authenticated, service_role;
alter default privileges for role {role} in schema public grant all on functions to anon, authenticated, service_role;
"""


def key_role_sql(role: str, key: str, old: str | None) -> str:
    """The role a site's service key names: no login, a member of the site's role (its tables, past their RLS
    as their owner), the only one PostgREST may switch to for this site. ``old``, the previous key's role, is
    dropped: every key naming it stops working."""
    assert re.fullmatch(r"mas_[a-z0-9_]{1,40}", role) and KEY_ROLE_RE.fullmatch(key)
    assert old is None or KEY_ROLE_RE.fullmatch(old)
    drop = (f"if exists (select from pg_roles where rolname = '{old}') then drop owned by {old}; drop role {old}; "
            "end if;" if old else "")
    return f"""do $$ begin
  if not exists (select from pg_roles where rolname = '{key}') then
    create role {key} nologin inherit nosuperuser nobypassrls nocreaterole nocreatedb noreplication;
  end if;
  grant {role} to {key};
  if exists (select from pg_roles where rolname = 'authenticator') then
    grant {key} to authenticator;
    revoke {role} from authenticator;
  end if;
  {drop}
end $$;
"""


def with_user(url: str, user: str, password: str) -> str:
    parts = urlsplit(url)
    return urlunsplit(parts._replace(netloc=f"{user}:{password}@{parts.hostname}:{parts.port}"))


class AppDbError(Exception):
    pass


def role_of(name: str) -> str | None:
    return next((role for role, pattern in ROLES if pattern.search(name)), None)


def env_names(text: str) -> list[str]:
    return list(dict.fromkeys(ENV_LINE_RE.findall(text)))


def migrations_in(paths: list[str], folder: str) -> list[dict]:
    """Supabase CLI migrations (``<version>_<name>.sql``) directly in ``folder``, in order."""
    out = []
    for path in paths:
        p = PurePosixPath(path)
        m = MIGRATION_RE.fullmatch(p.name)
        if str(p.parent) == folder and m:
            out.append({"version": m.group(1), "name": m.group(2), "file": p.name})
    return sorted(out, key=lambda m: (m["version"], m["file"]))


def detect(files: dict[str, str], paths: list[str], root: str = "") -> dict:
    """What a repository needs from Supabase. ``files``: text of the files Mas read, ``paths``: every file."""
    base = f"{root.strip('/')}/" if root.strip("/") else ""

    def first(names: tuple[str, ...]) -> list[tuple[str, str]]:
        found = []
        for name in names:
            for candidate in dict.fromkeys((base + name, name)):
                if candidate in files:
                    found.append((candidate, files[candidate]))
                    break
        return found

    evidence: list[str] = []
    deps = ""
    for path, text in first(DEP_FILES):
        deps += text
        if LIBRARY_RE.search(text):
            evidence.append(f"Supabase library in {path}")
    variables: dict[str, str] = {}
    for path, text in first(ENV_EXAMPLES):
        names = [n for n in env_names(text) if role_of(n)]
        variables.update({n: role_of(n) for n in names})
        if any(role_of(n) in ("url", "anon_key", "service_role_key") for n in names):
            evidence.append(f"Supabase variables in {path}")
    folder = next((f for f in dict.fromkeys((base + "supabase", "supabase"))
                   if any(p.startswith(f + "/") for p in paths)), None)
    migrations = migrations_in(paths, f"{folder}/migrations") if folder else []
    if folder and (migrations or f"{folder}/config.toml" in paths):
        evidence.append(f"{folder}/ ({len(migrations)} migration(s))")
    prefixes = sorted({prefix for dep, prefix in PREFIXES.items() if f'"{dep}"' in deps})
    return {"uses_supabase": bool(evidence), "evidence": evidence, "variables": variables, "prefixes": prefixes,
            "folder": folder, "migrations": migrations,
            "seed": bool(folder and f"{folder}/seed.sql" in paths)}


def connection_variables(found: dict, creds: dict[str, str]) -> tuple[dict[str, str], list[str]]:
    """(variables to set, names refused): the usual names, the framework ones and the ones the code reads."""
    wanted = {k: r for k, r in STANDARD.items() if r not in SECRET_ROLES}
    for prefix in found.get("prefixes", []):
        wanted.update({f"{prefix}SUPABASE_URL": "url", f"{prefix}SUPABASE_ANON_KEY": "anon_key"})
    wanted.update(found.get("variables", {}))
    out, refused = {}, []
    for name, role in wanted.items():
        if role in SECRET_ROLES and name.startswith(PUBLIC_PREFIXES):
            refused.append(name)  # the browser would get a key that bypasses every rule
        elif role in creds:
            out[name] = creds[role]
    return out, refused


def source_host(url: str) -> str:
    return urlsplit(url).hostname or "?"


class AppDatabases:
    def __init__(self, host: Host, config: Config, db: Database, supabase: SupabaseManager, deployer,
                 github: Callable[[], GitHubApp | None]) -> None:
        self.host, self.config, self.db = host, config, db
        self.supabase, self.deployer, self.github = supabase, deployer, github
        self._lock = threading.Lock()
        deployer.before_build.append(self.migrate_release)
        if hasattr(deployer, "on_removed"):
            deployer.on_removed.append(self.forget)
        supabase.on_installed.append(self._connect_queued)

    # -- state ---------------------------------------------------------------------

    def _fernet(self):
        return load_fernet(self.host, self.config.secret_key_path)

    def _app(self, app_id: str) -> dict:
        app = self.db.get_app(app_id)
        if app is None:
            raise AppDbError(f"unknown app {app_id}")
        return app

    def _running(self) -> dict | None:
        inst = self.supabase.get()
        return inst if inst and inst["status"] == "running" and inst["secrets"] else None

    def credentials(self, app_id: str | None = None) -> dict[str, str]:
        if self._running() is None:
            raise SupabaseError("Supabase is not running on this server")
        c = self.supabase.credentials()
        url, service = c["database_url"], c["service_role_key"]
        if app_id is not None and self.mode(app_id) == "own":
            role, password = self.ensure_role(app_id)
            url = with_user(url, role, password)
            if self.service_scope(app_id) == "site":
                service = self.site_key(self.key_role(app_id, role))
        return {"url": c["api_url"], "anon_key": c["anon_key"], "service_role_key": service, "database_url": url}

    def service_scope(self, app_id: str) -> str:
        """"site": the service key of a site with its own role names that role (its tables only, past RLS);
        "all": Supabase's service_role (every table, GoTrue and Storage administration)."""
        if self.mode(app_id) != "own":
            return "all"
        return "all" if self.db.get_setting(f"supabase_service_scope:{app_id}") == "all" else "site"

    def site_key(self, role: str) -> str:
        inst = self._running()
        if inst is None:
            raise SupabaseError("Supabase is not running on this server")
        now = int(time.time())
        return jwt_hs256({"iss": "supabase", "iat": now, "exp": now + JWT_TTL, "role": role},
                         self.supabase.secrets(inst)["JWT_SECRET"])

    def key_role(self, app_id: str, role: str, rotate: bool = False) -> str:
        """The role this site's service key names, made once (and again on ``rotate``, which drops the old one)."""
        old = self.db.get_setting(f"supabase_key_role:{app_id}")
        old = old if old and KEY_ROLE_RE.fullmatch(old) and old.startswith(role + "_k") else None
        if old and not rotate:
            return old
        key = f"{role}_k{secrets.token_hex(4)}"
        self.supabase.run_sql_file(key_role_sql(role, key, old), role=ADMIN_ROLE)
        self.db.set_setting(f"supabase_key_role:{app_id}", key)
        return key

    def rotate_service_key(self, app_id: str, actor: str) -> dict:
        """A new service key for the site; every earlier one (a leaked .env, a former collaborator's copy) stops
        working at once. The site gets the new one with its variables and a redeploy."""
        app = self._app(app_id)
        if self.service_scope(app_id) != "site":
            raise AppDbError("this site uses Supabase's service_role key: limit it to the site first (a key of "
                             "the whole Supabase is changed by changing the JWT secret)")
        if self._running() is None:
            raise SupabaseError("Supabase is not running on this server")
        role = self.ensure_role(app_id)[0]
        self.key_role(app_id, role, rotate=True)
        self.db.audit(actor, "supabase-service-key-rotate", True, service_id=app_id)
        connected = None
        if app["mode"] == "managed" and self.connection(app) == "local":
            connected = self.connect(app_id, actor)  # the variables follow, then a redeploy
        return {"rotated": True, "connected": connected}

    def set_service_scope(self, app_id: str, scope: str, actor: str) -> dict:
        app = self._app(app_id)
        if scope not in ("site", "all"):
            raise AppDbError(f"unknown scope {scope}")
        if scope == "site" and self.mode(app_id) != "own":
            raise AppDbError("a key limited to the site needs the site's own database role first")
        self.db.set_setting(f"supabase_service_scope:{app_id}", scope)
        self.db.audit(actor, "supabase-service-key", True, service_id=app_id, detail=scope)
        connected = None
        if app["mode"] == "managed" and self.connection(app) == "local":
            connected = self.connect(app_id, actor)  # the variables follow, then a redeploy
        return {"scope": scope, "connected": connected}

    # -- one role per site ---------------------------------------------------------

    def mode(self, app_id: str) -> str:
        return "own" if self.db.get_setting(f"supabase_db_mode:{app_id}") == "own" else "owner"

    def ensure_role(self, app_id: str) -> tuple[str, str]:
        """The site's login role, created or repaired (attributes, grants, password); (name, password)."""
        role, fernet = role_name(app_id), self._fernet()
        stored = self.db.get_setting(f"supabase_role:{app_id}")
        try:
            password = fernet.decrypt(stored.encode()).decode() if stored else ""
        except Exception:  # noqa: BLE001 - a key changed: a new password
            password = ""
        if not re.fullmatch(r"[0-9a-f]{32,64}", password):
            password = secrets.token_hex(24)
        # through a file, not psql's command line, which every local user can read with ps
        legacy = not self.db.get_setting(f"supabase_key_role:{app_id}")
        self.supabase.run_sql_file(role_sql(role, password, legacy_key=legacy), role=ADMIN_ROLE)
        self.db.set_setting(f"supabase_role:{app_id}", fernet.encrypt(password.encode()).decode())
        return role, password

    def forget(self, app_id: str) -> str | None:
        """A deleted site: its role can no longer log in (its tables and data stay, now owned by postgres)."""
        had = self.db.get_setting(f"supabase_role:{app_id}")
        key_role = self.db.get_setting(f"supabase_key_role:{app_id}")
        key_role = key_role if key_role and KEY_ROLE_RE.fullmatch(key_role) else None
        for key in (f"supabase_role:{app_id}", f"supabase_db_mode:{app_id}", f"supabase_seed:{app_id}",
                    f"supabase_service_scope:{app_id}", f"supabase_key_role:{app_id}"):
            self.db.set_setting(key, None)
        owners = self._owners()
        if any(v == app_id for v in owners.values()):  # never handed to a later app given the same id
            self.db.set_setting(TABLE_OWNERS, json.dumps({t: v for t, v in owners.items() if v != app_id},
                                                         sort_keys=True))
        if not had or self._running() is None:
            return None
        role = role_name(app_id)
        if key_role:  # the site's service key stops working, even if a later app gets the same id
            self.supabase.run_sql(f"do $$ begin if exists (select from pg_roles where rolname = '{key_role}') then "
                                  f"drop owned by {key_role}; drop role {key_role}; end if; end $$;", role=ADMIN_ROLE)
        self.supabase.run_sql(f"do $$ begin if exists (select from pg_roles where rolname = '{role}') then "
                              f"reassign owned by {role} to postgres; drop owned by {role}; drop role {role}; "
                              "end if; end $$;", role=ADMIN_ROLE)
        return f"removed the database role {role} (its tables are kept)"

    def set_mode(self, app_id: str, mode: str, actor: str) -> dict:
        """Switch a site between its own role and the owner; its tables recorded here move to the new owner."""
        app = self._app(app_id)
        if mode not in MODES:
            raise AppDbError(f"unknown mode {mode}")
        if self._running() is None:
            raise SupabaseError("Supabase is not running on this server")
        tables = sorted(t for t, owner in self._owners().items() if owner == app_id and TABLE_RE.fullmatch(t))
        target = self.ensure_role(app_id)[0] if mode == "own" else "postgres"
        moved = 0
        if tables:
            existing = set(self.supabase.run_sql(
                "select tablename from pg_tables where schemaname = 'public';", rows=True).split())
            todo = [t for t in tables if t in existing]
            if todo:
                self.supabase.run_sql(" ".join(f'alter table public."{t}" owner to {target};' for t in todo),
                                      role=ADMIN_ROLE)
                moved = len(todo)
        self.db.set_setting(f"supabase_db_mode:{app_id}", mode)
        self.db.audit(actor, "supabase-db-mode", True, service_id=app_id, detail=f"{mode}, {moved} table(s)")
        result: dict = {"mode": mode, "tables": moved, "connected": None}
        if app["mode"] == "managed" and self.connection(app) == "local":
            result["connected"] = self.connect(app_id, actor)  # DATABASE_URL follows, then a redeploy
        return result

    def connection(self, app: dict) -> str | None:
        """'local' (the Supabase of this server), 'external' (another project) or None."""
        env = decrypt_env(self._fernet(), app["env"])
        urls = {v.rstrip("/") for k, v in env.items() if role_of(k) == "url" and v}
        if not urls:
            return None
        inst = self.supabase.get()
        if inst and inst["secrets"] and self.supabase.ports(inst) and self.supabase.api_url(inst).rstrip("/") in urls:
            return "local"
        return "external"

    def scan(self, app: dict) -> dict:
        """Read the repository at the head of the deployed branch."""
        root = (app["root_dir"] or "").strip("/")
        gh = self.github()
        if gh is None or not app["repo"] or not app["installation_id"]:
            return detect({}, [], root)
        names = {n for name in DEP_FILES + ENV_EXAMPLES for n in (name, f"{root}/{name}" if root else name)}
        try:
            head = gh.head(app["installation_id"], app["repo"], app["branch"])
            paths = [f["path"] for f in gh.tree(app["installation_id"], app["repo"], head)]
            files = {}
            for path in [p for p in paths if p in names][:12]:
                raw, _ = gh.read_file(app["installation_id"], app["repo"], path, head)
                if raw is not None:
                    files[path] = raw[:200_000].decode("utf-8", "replace")
        except GitHubError as exc:
            log.info("repository scan of %s failed: %s", app["id"], exc)
            return {**detect({}, [], root), "error": str(exc)}
        return detect(files, paths, root)

    def applied(self) -> set[str]:
        out = self.supabase.run_sql(f"{MIGRATIONS_TABLE} select version from supabase_migrations.schema_migrations;",
                                    rows=True)
        return {line.strip() for line in out.splitlines() if line.strip()}

    def info(self, app_id: str) -> dict:
        app = self._app(app_id)
        inst = self.supabase.get()
        found = self.scan(app)
        connected = self.connection(app)
        applied: set[str] | None = None
        if connected == "local" and found["migrations"] and self._running():
            try:
                applied = self.applied()
            except SupabaseError:
                applied = None
        others = [a["id"] for a in self.db.list_apps() if a["id"] != app_id and a["mode"] == "managed"
                  and self.connection(a) == "local"]
        env = decrypt_env(self._fernet(), app["env"])
        return {
            "instance": inst["status"] if inst else None,
            "connected": connected,
            "variables": sorted(k for k in env if role_of(k) or k in STANDARD),
            "found": {k: found[k] for k in ("uses_supabase", "evidence", "variables", "folder", "seed")},
            "scan_error": found.get("error"),
            "migrations": [{**m, "applied": None if applied is None else m["version"] in applied}
                           for m in found["migrations"]],
            "seed_pending": self.db.get_setting(f"supabase_seed:{app_id}") == "1",
            "queued": app_id in self._queue(),
            "shared_with": others,
            "db_mode": self.mode(app_id),
            "db_role": role_name(app_id),
            "service_scope": self.service_scope(app_id),
            "managed": app["mode"] == "managed",
        }

    # -- connecting ----------------------------------------------------------------

    def connect(self, app_id: str, actor: str, seed: bool = False, deploy: bool = True) -> dict:
        app = self._app(app_id)
        if app["mode"] != "managed":
            raise AppDbError("adopted services manage their own environment: copy the credentials instead")
        if self.db.get_setting(f"supabase_db_mode:{app_id}") is None:
            # sites connected before keep the owner: their tables belong to postgres
            self.db.set_setting(f"supabase_db_mode:{app_id}", "owner" if self.connection(app) == "local" else "own")
        found = self.scan(app)
        variables, refused = connection_variables(found, self.credentials(app_id))
        fernet = self._fernet()
        env = decrypt_env(fernet, app["env"]) | variables
        self.db.update_app(app_id, env=encrypt_env(fernet, env))
        if seed and found["seed"]:
            self.db.set_setting(f"supabase_seed:{app_id}", "1")
        self.db.audit(actor, "supabase-connect", True, service_id=app_id, detail=", ".join(sorted(variables)))
        release_id = self.deployer.enqueue(app_id, "manual", actor) if deploy else None
        return {"variables": sorted(variables), "refused": refused, "release_id": release_id,
                "migrations": len(found["migrations"]),
                "secrets": sorted(n for n in variables if role_of(n) in SECRET_ROLES or STANDARD.get(n) in SECRET_ROLES)}

    def _queue(self) -> list[str]:
        try:
            return json.loads(self.db.get_setting(QUEUE_KEY) or "[]")
        except ValueError:
            return []

    def queue(self, app_ids: list[str], seed: bool = False) -> None:
        """Connect these apps once the Supabase being installed is running."""
        for app_id in app_ids:
            if self._app(app_id)["mode"] != "managed":
                raise AppDbError(f"{app_id} is adopted: it manages its own environment")
            if seed:
                self.db.set_setting(f"supabase_seed:{app_id}", "1")
        self.db.set_setting(QUEUE_KEY, json.dumps(list(dict.fromkeys(self._queue() + app_ids))))

    def _connect_queued(self, rlog: ReleaseLog) -> None:
        queued, failed = self._queue(), []
        self.db.set_setting(QUEUE_KEY, None)
        for app_id in queued:
            try:
                result = self.connect(app_id, "mas", seed=self.db.get_setting(f"supabase_seed:{app_id}") == "1")
                rlog.line(f"connected {app_id}: {', '.join(result['variables'])}")
            except (AppDbError, SupabaseError) as exc:
                rlog.line(f"warning: could not connect {app_id}: {exc}")
                failed.append(app_id)
        if failed:
            self.db.set_setting(QUEUE_KEY, json.dumps(failed))

    # -- migrations (deploy hook) --------------------------------------------------------

    def _repo_sql(self, rel: str, path: str, limit: int) -> str:
        """A SQL file of the release, read by root: a regular file inside the release, never through a link (a
        migration linked to /etc/mas/secret.key would print the key in the psql error) nor a FIFO (the deploy
        would wait forever, holding the deploy lock)."""
        top = os.path.realpath(self.host.real(rel))
        try:
            fd = os.open(self.host.real(path), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except OSError:
            raise DeployError(f"{PurePosixPath(path).name}: cannot be read (a link is refused)") from None
        try:
            proc = f"/proc/self/fd/{fd}"
            where = os.path.realpath(proc if os.path.exists(proc) else self.host.real(path))
            if not stat.S_ISREG(os.fstat(fd).st_mode) or not where.startswith(top + "/"):
                raise DeployError(f"{PurePosixPath(path).name}: not a file of the release, refused")
            data = os.read(fd, limit + 1)
            chunks = [data]
            while data and sum(map(len, chunks)) <= limit:
                data = os.read(fd, limit + 1)
                chunks.append(data)
            raw = b"".join(chunks)
            if len(raw) > limit:
                raise DeployError(f"{PurePosixPath(path).name}: larger than {limit // 1_000_000} MB")
            return raw.decode("utf-8", errors="replace")
        finally:
            os.close(fd)

    def migrate_release(self, app: dict, rel: str, rlog: ReleaseLog) -> None:
        """Apply the pending migrations of the release before it is built (apps connected here only)."""
        if app["mode"] != "managed" or self.connection(app) != "local":
            return
        if app.get("environment") == "preview":
            # A pull request's migrations would change the database shared with production before any review,
            # as the owner (the preview has no role of its own): they run once the branch is merged.
            rlog.line("database migrations are not run for previews: they run when the branch is merged")
            return
        root = (app["root_dir"] or "").strip("/")
        folder = next((f for f in (f"{rel}/{root}/supabase" if root else None, f"{rel}/supabase")
                       if f and self.host.is_dir(f)), None)
        if folder is None:
            return
        names = self.host.listdir(f"{folder}/migrations") if self.host.is_dir(f"{folder}/migrations") else []
        found = migrations_in([f"m/{n}" for n in names], "m")
        seed = self.db.get_setting(f"supabase_seed:{app['id']}") == "1" and self.host.is_file(f"{folder}/seed.sql")
        if not found and not seed:
            return
        rlog.step("Database migrations")
        role = None
        if self.mode(app["id"]) == "own":
            try:
                role = self.ensure_role(app["id"])[0]
            except SupabaseError as exc:
                raise DeployError(f"cannot prepare the database role of this site: {exc}") from None
            rlog.line(f"running as {role}: this site's own role, which reaches only its own tables")
        others = [a["id"] for a in self.db.list_apps() if a["id"] != app["id"] and a["mode"] == "managed"
                  and self.connection(a) == "local"]
        if others and role is None:
            rlog.line(f"warning: these migrations run as the database owner, in the Supabase shared with "
                      f"{', '.join(sorted(others))}: whoever can push to this repository can change their tables")
        with self._lock:
            try:
                done = self.applied()
                pending = [m for m in found if m["version"] not in done]
                for m in pending:
                    sql = self._repo_sql(rel, f"{folder}/migrations/{m['file']}", 20_000_000)
                    rlog.line(f"applying {m['file']}")
                    self.supabase.run_sql_file(
                        (self.supabase.sealed(sql) if sql.strip() else "")
                        + f"insert into supabase_migrations.schema_migrations (version, name) "
                        f"values ('{m['version']}', '{m['name']}');\n", role=role)
                if seed:
                    rlog.line("loading supabase/seed.sql")
                    sql = self._repo_sql(rel, f"{folder}/seed.sql", 50_000_000)
                    if sql.strip():
                        self.supabase.run_sql_file(self.supabase.sealed(sql), role=role)
                    self.db.set_setting(f"supabase_seed:{app['id']}", None)
                if pending or seed:
                    self.supabase.run_sql("notify pgrst, 'reload schema';")
                rlog.line(f"{len(pending)} migration(s) applied, {len(found) - len(pending)} already there")
            except SupabaseError as exc:
                hint = ""
                if re.search(r"transaction commands|cannot (be executed|run) (from a function|inside a transaction)"
                             r"|CONCURRENTLY", str(exc), re.I):
                    hint = (" (each file runs as one statement block: BEGIN/COMMIT, VACUUM and CREATE INDEX "
                            "CONCURRENTLY are not accepted, nor psql's backslash commands)")
                elif role and re.search(r"must be owner|permission denied", str(exc)):
                    hint = (" (this site's migrations run with its own role: storage policies and the realtime "
                            "publication need full rights, set in Database on the app page)")
                raise DeployError(f"migration failed, the site stays on its current version: {exc}{hint}") from None

    # -- importing a dev database --------------------------------------------------------

    def _owners(self) -> dict[str, str]:
        try:
            owners = json.loads(self.db.get_setting(TABLE_OWNERS) or "{}")
        except ValueError:
            return {}
        return {k: v for k, v in owners.items() if isinstance(k, str) and isinstance(v, str)} \
            if isinstance(owners, dict) else {}

    @staticmethod
    def _env(url: str) -> dict[str, str]:
        """Only what the docker client needs (and where its engine is: rootless Docker, a Podman socket), plus
        SRC, the connection string without its password, and PGPASSWORD. psql and pg_dump get "$SRC" on their
        command line, which every local user can read (ps): the password stays in the environment, which only
        root and the process itself can."""
        from urllib.parse import unquote, urlsplit
        keep = {k: v for k, v in os.environ.items() if k in ("DOCKER_HOST", "DOCKER_CONTEXT", "DOCKER_CONFIG")}
        parts = urlsplit(url)
        userinfo, at, hostport = parts.netloc.rpartition("@")
        user, colon, password = userinfo.partition(":")
        src = parts._replace(netloc=f"{user}@{hostport}" if at else hostport).geturl()
        return {"PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"), "HOME": os.environ.get("HOME", "/root"),
                **keep, "SRC": src, **({"PGPASSWORD": unquote(password)} if colon else {})}

    def _psql_source(self, url: str, query: str) -> str:
        lines: list[str] = []
        rc = self.host.stream(["docker", "exec", "-e", "SRC", "-e", "PGPASSWORD", DB_CONTAINER, "sh", "-c", f'psql "$SRC" -Atc "{query}"'],
                              lines.append, env=self._env(url), timeout=60)
        if rc != 0:
            text = " ".join(lines)[-400:].replace(url, "<connection string>")
            raise AppDbError(f"cannot read the dev database: {text or 'no answer'}")
        return "\n".join(lines)

    def import_dev(self, app_id: str, url: str, with_data: bool, replace: bool, actor: str) -> dict:
        """Copy the public schema of a dev database here, then connect the app if it is not yet."""
        app = self._app(app_id)
        url = url.strip()
        if not SOURCE_URL_RE.fullmatch(url):
            raise AppDbError("paste the Postgres connection string of the dev database (postgresql://…)")
        if self._running() is None:
            raise SupabaseError("Supabase is not running on this server")
        tables_sql = "select tablename from pg_tables where schemaname = 'public' order by 1"
        with self._lock:
            source_tables = [t for t in self._psql_source(url, tables_sql).splitlines() if TABLE_RE.fullmatch(t)]
            if not source_tables:
                raise AppDbError("the dev database has no table in its public schema")
            here = set(self.supabase.run_sql(f"{tables_sql};", rows=True).split())
            clash = [t for t in source_tables if t in here]
            owners = self._owners()
            # An adopted app keeps its variables in its own files: Mas cannot tell which database it uses.
            shared = sorted(a["id"] for a in self.db.list_apps() if a["id"] != app_id
                            and (a["mode"] != "managed" or self.connection(a) == "local"))
            # The Supabase is shared: never drop another site's table, nor one nobody is known to own while
            # other sites use this database (their migrations create tables Mas does not record).
            theirs = sorted(f"{t} ({owners.get(t, 'unknown owner')})" for t in clash
                            if owners.get(t, app_id if not shared else None) != app_id)
            if theirs:
                raise AppDbError(f"these tables may belong to another site here: {', '.join(theirs)}. Rename them "
                                 "in the dev database first")
            if clash and not replace:
                raise AppDbError(f"these tables already exist here: {', '.join(clash)}. Tick “replace them” to "
                                 "drop them first")
            drops: list[tuple[str, str]] = []
            if replace:  # what the dump creates besides tables: functions and views are replaced in place
                objects = [(kind, name) for kind, _, name in (line.rpartition(" ") for line in
                                                             self._psql_source(url, OTHER_OBJECTS_SQL).splitlines())
                           if kind in ("view", "materialized view", "sequence", "type", "function", "procedure")
                           and TABLE_RE.fullmatch(name)]
                if shared:  # another site's view or function of the same name would be replaced
                    existing = set(self.supabase.run_sql(f"{OTHER_OBJECTS_SQL};", rows=True).splitlines())
                    taken = sorted(f"{k} {n}" for k, n in objects if f"{k} {n}" in existing)
                    if taken:
                        raise AppDbError(f"the Supabase here is shared with {', '.join(shared)} and already "
                                         f"has {', '.join(taken)}: rename them in the dev database, or import "
                                         "without “replace them”")
                drops = objects
            statements: list[str] = []
            if clash or (replace and drops):
                # No CASCADE: what another site built on these objects makes the import stop, never disappear.
                # A fresh backup first; the drops run in the same transaction as the load below, so an import
                # that fails (source unreachable, dump refused) leaves the tables here as they were.
                self.supabase.backup()
                order = ("materialized view", "view", "table", "sequence", "type")
                named = {kind: [n for k, n in (drops if replace else []) if k == kind] for kind in order}
                named["table"] = clash
                statements = [f"drop {kind} if exists " + ", ".join(f'public."{n}"' for n in named[kind]) + ";"
                              for kind in order if named[kind]]
            # An app not connected yet gets its own role when it is (connect, below): what is imported must belong to that
            # role from the start. Loaded as postgres, the site could neither read nor change its own tables.
            first = (app["mode"] == "managed" and self.db.get_setting(f"supabase_db_mode:{app_id}") is None
                     and self.connection(app) != "local")
            role = self.ensure_role(app_id)[0] if first or self.mode(app_id) == "own" else None
            major = int(self._psql_source(url, "show server_version_num").strip() or "0") // 10000
            # INSERTs, not COPY: the whole dump goes to the server as one EXECUTE (below), where COPY FROM stdin
            # cannot run.
            dump = ('pg_dump "$SRC" --schema=public --no-owner --no-privileges --no-publications '
                    '--no-subscriptions' + (" --inserts --rows-per-insert=500" if with_data else " --schema-only"))
            keep = "grep -v -E '^(CREATE SCHEMA public|COMMENT ON SCHEMA public|ALTER SCHEMA public)'"
            if replace:
                keep += " | sed -E 's/^CREATE (FUNCTION|PROCEDURE|VIEW) /CREATE OR REPLACE \\1 /'"
            # The dump is written by the source database's server: a crafted name or comment can put psql commands
            # in it (CVE-2025-8714), such as \c as supabase_admin. Sealed like the migrations: one dollar-quoted
            # EXECUTE with a random tag, so psql reads a string; the \restrict lines of new pg_dumps are dropped.
            tag = "mas_" + secrets.token_hex(12)
            seal = (f"awk -v t='{tag}' 'index($0, t) {{ exit 3 }} /^\\\\(un)?restrict [A-Za-z0-9]+$/ {{ next }} "
                    "{ print }'")
            login = f"-h 127.0.0.1 -U {role}" if role else "-U postgres"  # the site's own role when it has one
            load = (f"docker exec -i {DB_CONTAINER} psql {login} -d postgres -v ON_ERROR_STOP=1 "
                    "--single-transaction -q")
            if major <= 15:  # the pg_dump of the Supabase image is recent enough
                source = f"docker exec -e SRC -e PGPASSWORD {DB_CONTAINER} sh -c '{dump}'"
            else:  # pg_dump must be at least as new as the server it reads
                source = f"docker run --rm -e SRC -e PGPASSWORD postgres:{major}-alpine sh -c '{dump}'"
            drop = f"echo '{' '.join(statements)}'; " if statements else ""  # names checked by TABLE_RE
            script = (f"{{ {drop}echo 'DO ${tag}_do$ BEGIN EXECUTE ${tag}$'; {source} | {keep} | {seal} || exit 3; "
                      f"echo '${tag}$; END ${tag}_do$;'; }} | {load}")
            lines: list[str] = []
            rc = self.host.stream(["bash", "-o", "pipefail", "-c", script], lines.append, env=self._env(url),
                                  timeout=3600)
            if rc != 0:
                text = "\n".join(lines)[-800:].replace(url, "<connection string>")
                raise AppDbError(f"import failed: {text or 'no output'}")
            self.supabase.run_sql("notify pgrst, 'reload schema';")
            owners = self._owners()
            owners.update({t: app_id for t in source_tables if t not in owners})
            self.db.set_setting(TABLE_OWNERS, json.dumps(owners, sort_keys=True))
            names = ", ".join(f"'{t}'" for t in source_tables)
            open_tables = sorted(self.supabase.run_sql(
                "select c.relname from pg_class c join pg_namespace n on n.oid = c.relnamespace where "
                f"n.nspname = 'public' and c.relkind = 'r' and not c.relrowsecurity and c.relname in ({names});",
                rows=True).split())
        self.db.audit(actor, "supabase-import", True, service_id=app_id,
                      detail=f"{source_host(url)}: {len(source_tables)} table(s){' with data' if with_data else ''}")
        # Without row level security the anon key (public in the browser) reads and writes these tables.
        result: dict = {"tables": source_tables, "replaced": clash, "connected": None, "no_rls": open_tables}
        if self.connection(app) != "local" and app["mode"] == "managed":
            result["connected"] = self.connect(app_id, actor)
        return result
