"""API routes for phase 3 (GitHub, apps, releases) and the health checks.

Registered by ``mas.api.create_app``. The webhook is the only unauthenticated
route besides login/health: its HMAC signature is verified before anything
else is read.
"""

from __future__ import annotations

from typing import Literal

import asyncio
import hashlib
import threading
import json
import os
import logging
import secrets
import time
from collections.abc import Callable
from pathlib import Path

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import PlainTextResponse, StreamingResponse
from pydantic import BaseModel, Field

from mas import redact
from mas.appdb import AppDbError
from mas.config import Config, save_section
from mas.db import Database
from mas.previews import Previews
from mas.deploy import (
    BRANCH_RE, MAX_INSTANCES, PROXY_TYPES, REPO_RE, DeployError, Deployer, allocate_port, app_backends,
    app_instances, replacement_plan, suggest_start_command, used_ports, validate_app, validate_backends,
    validate_commands, pending_env, PendingEnvError, PERSIST_SETTING, check_persistent, app_paths,
)
from mas.dns import server_ips
from mas.domains import aliases_for, check_app, names_in_use
from mas.envcrypt import EnvError, decrypt_env, encrypt_env, load_fernet, parse_env
from mas.envdetect import ENV_EXAMPLE_FILES, detect_env
from mas.github import GitHubApp, GitHubError, convert_manifest, repo_from_remote, verify_signature
from mas.health import run_checks
from mas.healthfix import ACTIONS, FixError, HealthFixer
from mas.host import Host
from mas.stacks import masked_options
from mas.webhook_guard import WebhookGuard
from mas.models import ServiceType
from mas.state import Scanner

log = logging.getLogger(__name__)

FINAL_STATUSES = {"live", "failed", "superseded"}
HEALTH_TTL = 300


class ManifestBody(BaseModel):
    org: str | None = Field(default=None, max_length=100)


class ManifestComplete(BaseModel):
    code: str = Field(max_length=200)
    state: str = Field(max_length=200)


class CreateApp(BaseModel):
    id: str = Field(max_length=24)
    repo: str = Field(max_length=200)
    branch: str = Field(max_length=200)
    installation_id: int = 0
    source: Literal["github", "gitlab"] = "github"
    domain: str | None = Field(default=None, max_length=253)
    type: ServiceType
    env: str = Field(default="", max_length=65536)
    required_env: list[str] = Field(default_factory=list, max_length=500)  # keys detected as mandatory
    build_command: str | None = Field(default=None, max_length=1000)
    start_command: str | None = Field(default=None, max_length=1000)
    root_dir: str = Field(default="", max_length=200)
    auto_deploy: bool = True
    supabase: bool = False  # connect it to the Supabase of this server before its first build
    supabase_seed: bool = False
    replace_service: str | None = Field(default=None, max_length=200)  # a detected site the app takes over


class HealthFix(BaseModel):
    action: str = Field(max_length=40)
    target: str = Field(max_length=253)


class AdoptService(BaseModel):
    service_id: str = Field(max_length=200)
    id: str | None = Field(default=None, max_length=24)
    branch: str | None = Field(default=None, max_length=200)


class PatchApp(BaseModel):
    branch: str | None = Field(default=None, max_length=200)
    type: ServiceType | None = None
    domain: str | None = Field(default=None, max_length=253)
    build_command: str | None = Field(default=None, max_length=1000)
    start_command: str | None = Field(default=None, max_length=1000)
    root_dir: str | None = Field(default=None, max_length=200)
    auto_deploy: bool | None = None


class ScalingBody(BaseModel):
    instances: int = Field(ge=1, le=MAX_INSTANCES)
    backends: list[str] = Field(default_factory=list, max_length=MAX_INSTANCES)


class EnvBody(BaseModel):
    text: str = Field(max_length=65536)


class RollbackBody(BaseModel):
    release_id: int


class FreezeBody(BaseModel):
    frozen: bool


class FreezeAppsBody(BaseModel):
    app_ids: list[str] = Field(max_length=500)
    frozen: bool


FREEZE_SETTING = "deploy_freeze"  # "1": no push deploys anything, every app keeps its commits waiting


def deploys_frozen(db: Database) -> bool:
    return db.get_setting(FREEZE_SETTING) == "1"


def taken_by(db: Database, app_id: str, names: list[str | None]) -> None:
    """Refuse names another app of Mas already answers to: found here, not at its first deploy after a build (and
    never two apps waiting for the same name, the first deployed taking the other's visitors)."""
    used = names_in_use(db, except_app=app_id)
    clash = [f"{n} (app {used[n]})" for n in dict.fromkeys(filter(None, names)) if n in used]
    if clash:
        raise DeployError(f"already the domain of another app: {', '.join(clash)}")


def register_managed_app(host: Host, config: Config, db: Database, *, app_id: str, repo: str, branch: str,
                         installation_id: int | None, domain: str | None, app_type: ServiceType, env: str = "",
                         build_command: str | None = None, start_command: str | None = None, root_dir: str = "",
                         auto_deploy: bool = True, aliases: list[str] | None = None, replaces: str | None = None,
                         project: str | None = None, source: str = "github") -> None:
    """Validate and record an app Mas builds from GitHub (DeployError / EnvError when refused)."""
    root_dir = root_dir.strip("/")
    if source not in ("github", "gitlab"):
        raise DeployError("the code is on github or gitlab")
    validate_app(app_id, repo, branch, domain, app_type.value)
    if source == "gitlab":
        from mas.gitlab import GitLabError, check_repo
        try:
            repo = check_repo(repo)
        except GitLabError as exc:
            raise DeployError(str(exc)) from None
    validate_commands(build_command, start_command, root_dir)
    variables = parse_env(env)
    if db.get_app(app_id):
        raise DeployError(f"app {app_id} already exists")
    if app_type == ServiceType.PYTHON and not (start_command or "").strip():
        raise DeployError("python apps need a start command")
    if aliases is None:  # a root domain also answers to its www
        aliases = aliases_for(db, app_id, domain)
    taken_by(db, app_id, [domain, *aliases])
    port = allocate_port(host, config, db) if app_type in PROXY_TYPES else None
    token = encrypt_env(load_fernet(host, config.secret_key_path), variables) if variables else None
    db.create_app(app_id, name=app_id, repo=repo, branch=branch, installation_id=installation_id, domain=domain,
                  type=app_type.value, port=port, mode="managed", root_dir=root_dir,
                  build_command=(build_command or "").strip() or None,
                  start_command=(start_command or "").strip() or None,
                  env=token, auto_deploy=int(auto_deploy),
                  aliases=json.dumps(aliases) if aliases else None, replaces=replaces, project=project,
                  source=None if source == "github" else source)


def app_payload(app: dict, db: Database, s=None) -> dict:
    """An app for the dashboard. Without the session of an administrator (``s``), the environment of a ready-made
    service shows its names only: read-only accounts and API tokens never read its values."""
    data = {k: v for k, v in app.items() if k != "env"}
    data["auto_deploy"] = bool(app["auto_deploy"])
    data["pending"] = json.loads(app["pending"]) if app.get("pending") else None
    data["pending_env"] = pending_env(app)  # names only: variables a human must fill before the first build
    data["has_env"] = bool(app["env"])
    data["instances"] = len(app_instances(app)) or 1
    data["instance_ports"] = [p for _, p in app_instances(app)]
    data["backends"] = app_backends(app)
    data["aliases"] = json.loads(app.get("aliases") or "[]")
    data["cluster"] = json.loads(app.get("cluster") or "[]")
    data["cluster_backends"] = json.loads(app.get("cluster_backends") or "[]")
    data["replaces"] = json.loads(app["replaces"]) if app.get("replaces") else None
    data.pop("extra_ports", None)
    data["stack"] = json.loads(app["stack"]) if app.get("stack") else None  # template and options, no secret
    if data["stack"] and (s is None or s.role != "admin" or s.token_id):
        data["stack"]["options"] = masked_options(data["stack"].get("options") or {})
    data["source"] = app.get("source") or "github"
    host_url = (db.get_setting("gitlab:url") or "") if data["source"] == "gitlab" else "https://github.com"
    data["repo_url"] = f"{host_url}/{app['repo']}" if host_url and app.get("repo") else None
    releases = db.list_releases(app["id"], 1)
    data["last_release"] = releases[0] if releases else None
    data["current"] = db.get_release(app["current_release"]) if app["current_release"] else None
    try:  # watched after its deploy: rolled back on its own if it crashes (Deployer.watch_tick)
        w = (json.loads(db.get_setting("deploy:watch") or "{}") or {}).get(app["id"])
    except ValueError:
        w = None
    data["watch_until"] = w["until"] if w and w.get("release") == app["current_release"] else None
    return data


def register(
    app: FastAPI,
    *,
    host: Host,
    config: Config,
    db: Database,
    scanner: Scanner,
    current_session: Callable,
    deployer: Deployer,
    github_client: Callable[[], GitHubApp | None],
    reset_github: Callable[[], None],
    appdb=None,
    projects=None,
    client_ip: Callable | None = None,
    hook_guard: WebhookGuard | None = None,
    kept_backups=None,
) -> None:
    manifest_states: dict[str, tuple[int, float]] = {}
    health_cache: dict[str, object] = {}
    previews = Previews(db, deployer, lambda **kw: register_managed_app(host, config, db, **kw), github_client)
    app.state.previews = previews

    def require_github() -> GitHubApp:
        gh = github_client()
        if gh is None:
            raise HTTPException(409, "GitHub App not configured (Settings → GitHub)")
        return gh

    def find_app(app_id: str) -> dict:
        found = db.get_app(app_id)
        if found is None:
            raise HTTPException(404, f"unknown app {app_id}")
        return found

    def gh_call(fn, *args):
        try:
            return fn(*args)
        except GitHubError:
            log.exception("GitHub API call failed")
            raise HTTPException(502, "GitHub API error") from None

    # -- health (phase 2.5) ------------------------------------------------

    platform_cache: dict = {}

    @app.get("/api/platform")
    async def platform_info(_=Depends(current_session)) -> dict:
        """Distribution, init system, container engine, web servers and what works on this machine (read-only)."""
        from mas.platform import detect
        if time.time() - platform_cache.get("at", 0.0) > 300:
            platform_cache.update(at=time.time(), info=(await asyncio.to_thread(detect, host)).as_dict())
        return platform_cache["info"]

    @app.get("/api/health/checks")
    async def health_checks(refresh: bool = False, _=Depends(current_session)) -> dict:
        cached_at = health_cache.get("at", 0.0)
        if refresh or time.time() - float(cached_at) > HEALTH_TTL:
            checks = await asyncio.to_thread(run_checks, host, config, True, server_ips(db, config)[0], db)
            health_cache.update(at=time.time(), checks=[
                {**c.as_dict(), "action": {"id": c.action, **ACTIONS[c.action]} if c.action else None}
                for c in checks])
        return {"checked_at": health_cache["at"], "checks": health_cache["checks"]}

    def redeploy_queued(app_ids: list[str]) -> str:
        queued = []
        for app_id in app_ids:
            try:
                deployer.enqueue(app_id, "manual", "health")
                queued.append(app_id)
            except DeployError as exc:
                queued.append(f"{app_id} (not queued: {exc})")
        return "Deploying again: " + ", ".join(queued) + ". Follow them on each app's page."

    fixer = HealthFixer(host, config, Path(db.path).parent / "backups", redeploy_queued, db)

    @app.post("/api/health/fix")
    async def health_fix(body: HealthFix, s=Depends(current_session)) -> dict:
        """Apply the fix of a reported problem (never a command sent by the browser)."""
        # disk-cleanup also deletes old system logs: an app filling the disk on purpose must not let its token
        # erase the history of what it did
        # firewall-open-ports: a token could publish any free port through a service, open it, remove the service:
        # the rule stays. A person opens the firewall.
        if s.token_id is not None and ((ACTIONS.get(body.action) or {}).get("danger")
                                       or body.action in ("disk-cleanup", "firewall-open-ports")):
            # deleting a certificate, restarting every site, locking root out of SSH or revoking tokens: a person
            # confirms these in the dashboard (an agent can be steered by text it reads in logs or pages)
            raise HTTPException(403, "this fix is applied from the dashboard, never with an API token")
        try:
            result = await asyncio.to_thread(fixer.apply, body.action, body.target)
        except FixError as exc:
            db.audit(s.username, f"fix-{body.action}", False, detail=f"{body.target}: {exc}"[:500])
            raise HTTPException(400, str(exc)) from None
        db.audit(s.username, f"fix-{body.action}", result["ok"], detail=body.target)
        health_cache.clear()  # the next visit checks again
        return result

    # -- GitHub App --------------------------------------------------------

    def public_base(request: Request) -> str:
        proto = request.headers.get("x-forwarded-proto") or request.url.scheme
        return f"{proto}://{request.headers.get('host', '')}"

    @app.get("/api/github/status")
    async def github_status(request: Request, _=Depends(current_session)) -> dict:
        base = public_base(request)
        out = {"configured": config.github_configured, "app_id": config.github_app_id,
               "slug": config.github_app_slug, "webhook_url": f"{base}/api/github/webhook",
               "installations": [], "error": None}
        if config.github_app_slug:
            out["install_url"] = f"https://github.com/apps/{config.github_app_slug}/installations/new"
        gh = github_client()
        if gh is not None:
            try:
                insts = await asyncio.to_thread(gh.installations)
                out["installations"] = [{"id": i["id"], "account": i.get("account", {}).get("login")} for i in insts]
            except GitHubError as exc:
                out["error"] = str(exc)
        return out

    @app.post("/api/github/manifest")
    def github_manifest(body: ManifestBody, request: Request, s=Depends(current_session)) -> dict:
        base = public_base(request)
        if not base.startswith("https://"):
            raise HTTPException(400, "open the dashboard through its public HTTPS domain to create the GitHub App")
        state = secrets.token_urlsafe(24)
        now = time.time()
        for key in [k for k, (_, exp) in manifest_states.items() if exp < now]:
            manifest_states.pop(key, None)
        manifest_states[state] = (s.user_id, now + 3600)
        hostname = request.headers.get("host", "server").split(":")[0]
        manifest = {
            "name": f"Mas {hostname}"[:34],
            "url": base,
            "hook_attributes": {"url": f"{base}/api/github/webhook", "active": True},
            "redirect_url": f"{base}/settings/",
            "public": False,
            # Not "administration" (the runners of mas.builds): it also deletes repositories, so a person adds it
            "default_permissions": {"contents": "write", "metadata": "read", "pull_requests": "read"},
            "default_events": ["push", "pull_request"],
        }
        owner = f"organizations/{body.org}/" if body.org else ""
        return {"action": f"https://github.com/{owner}settings/apps/new?state={state}",
                "manifest": json.dumps(manifest)}

    @app.post("/api/github/manifest/complete")
    async def github_manifest_complete(body: ManifestComplete, s=Depends(current_session)) -> dict:
        entry = manifest_states.pop(body.state, None)
        if entry is None or entry[0] != s.user_id or entry[1] < time.time():
            raise HTTPException(400, "invalid or expired state, start again")
        try:
            data = await asyncio.to_thread(convert_manifest, body.code)
        except GitHubError as exc:
            raise HTTPException(502, str(exc)) from None
        host.write_text(config.github_private_key_path, data["pem"], mode=0o600)
        values = {"app_id": int(data["id"]), "app_slug": data["slug"],
                  "private_key_path": config.github_private_key_path, "webhook_secret": data["webhook_secret"]}
        save_section(host, "github", values)
        config.github_app_id, config.github_app_slug = int(data["id"]), data["slug"]
        config.github_webhook_secret = data["webhook_secret"]
        reset_github()
        db.audit(s.username, "github-app-create", True, detail=f"app {data['slug']} ({data['id']})")
        return {"ok": True, "slug": data["slug"],
                "install_url": f"https://github.com/apps/{data['slug']}/installations/new"}

    @app.get("/api/github/repos")
    async def github_repos(_=Depends(current_session)) -> list[dict]:
        gh = require_github()
        return await asyncio.to_thread(gh_call, gh.repos)

    def check_repo(repo: str, ref: str | None = None) -> None:
        # Both end up in GitHub API paths: no "../", "?" or "&" smuggling.
        if not REPO_RE.fullmatch(repo) or ".." in repo:
            raise HTTPException(400, "invalid repository")
        if ref is not None and not BRANCH_RE.fullmatch(ref):
            raise HTTPException(400, "invalid branch")

    @app.get("/api/github/branches")
    async def github_branches(repo: str, installation_id: int, _=Depends(current_session)) -> list[str]:
        check_repo(repo)
        gh = require_github()
        return await asyncio.to_thread(gh_call, gh.branches, installation_id, repo)

    @app.get("/api/github/detect")
    async def github_detect(repo: str, installation_id: int, ref: str, _=Depends(current_session)) -> dict:
        check_repo(repo, ref)
        gh = require_github()
        detected = await asyncio.to_thread(gh_call, gh.detect_type, installation_id, repo, ref)
        files = {"manage.py"} if detected == ServiceType.PYTHON else set()
        found = {"type": detected.value, "start_command": suggest_start_command(detected, files),
                 "env_file": None, **detect_env(None)}
        # Variables the repository documents: read as text through the API, never executed.
        for name in ENV_EXAMPLE_FILES:
            try:
                content, _ = await asyncio.to_thread(gh.read_file, installation_id, repo, name, ref)
            except GitHubError:
                log.warning("cannot read %s of %s", name, repo)
                break
            if content:
                found.update(env_file=name, **detect_env(content))
                break
        return found


    default_guard = WebhookGuard()

    @app.post("/api/github/webhook")
    async def github_webhook(request: Request) -> dict:
        ip = client_ip(request) if client_ip else (request.client.host if request.client else "")
        signature = request.headers.get("x-hub-signature-256")
        body = await (hook_guard or default_guard).read(request, ip, signature)
        if not verify_signature(config.github_webhook_secret, body, signature):
            (hook_guard or default_guard).failed(ip)
            raise HTTPException(401, "invalid signature")
        # A captured (validly signed) delivery must not be replayable. The delivery id is not signed (GitHub signs
        # the body only), so a replay could drop or change it: the body itself is remembered too.
        delivery = request.headers.get("x-github-delivery", "")
        digest = "body:" + hashlib.sha256(body).hexdigest()
        # Kept in the database for a week, so a restart does not open a window for replays.
        if db.seen_before([f"github-hook:{k}" for k in (digest, delivery) if k], 7 * 86400):
            raise HTTPException(409, "delivery already processed")
        event = request.headers.get("x-github-event", "")
        try:
            payload = json.loads(body)
        except ValueError:
            raise HTTPException(400, "invalid JSON") from None
        if event == "ping":
            return {"ok": True, "pong": True}
        if event == "push":
            ref = payload.get("ref", "")
            sha = payload.get("after", "")
            repo = (payload.get("repository") or {}).get("full_name", "")
            if not ref.startswith("refs/heads/") or payload.get("deleted") or not sha or set(sha) == {"0"}:
                return {"ok": True, "deployed": []}
            branch = ref[len("refs/heads/"):]
            actor = (payload.get("pusher") or {}).get("name") or "github"
            # repository.pushed_at is inside the signed body: a push older than the last one seen for this branch is
            # a replay (after a restart too) or a delivery that came late; deploying it would roll the app back.
            pushed_at = (payload.get("repository") or {}).get("pushed_at")
            if isinstance(pushed_at, (int, float)) and not isinstance(pushed_at, bool):
                key = f"github:pushed_at:{repo}@{branch}"
                try:
                    last = float(db.get_setting(key) or 0)
                except ValueError:
                    last = 0.0
                if pushed_at < last:
                    db.audit(f"github:{actor}", "webhook-push", False,
                             detail=f"{repo}@{branch} {sha[:7]}: older than the last push seen, ignored")
                    return {"ok": True, "deployed": [], "ignored": "older than the last push"}
                db.set_setting(key, str(pushed_at))
            head = payload.get("head_commit") or {}
            commits = payload.get("commits") if isinstance(payload.get("commits"), list) else []
            mirror = getattr(request.app.state, "mirror", None)
            if mirror is not None:  # the GitLab copy follows, in the background
                threading.Thread(target=mirror.on_push, args=(repo,), daemon=True, name="mas-mirror").start()
            return handle_push("github", repo, branch, sha, actor, head, commits, payload)
        if event == "pull_request":
            actor = ((payload.get("pull_request") or {}).get("user") or {}).get("login") or "github"
            return await asyncio.to_thread(previews.handle, payload, actor)
        if event == "workflow_job" and getattr(request.app.state, "builds", None) is not None:
            return await asyncio.to_thread(request.app.state.builds.on_webhook, payload)
        return {"ok": True, "ignored": event}

    def handle_push(source: str, repo: str, branch: str, sha: str, actor: str, head: dict, commits: list,
                    payload: dict) -> dict:
        """A push to ``repo``@``branch`` on GitHub or GitLab: deploy the apps following it (or keep it pending)."""
        deployed, waiting = [], []
        frozen_all = deploys_frozen(db)
        for target in db.apps_for_push(repo, branch, frozen=True, source=source):
            if target["mode"] == "stack":
                continue
            if pending_env(target):  # waits for its variables: the push is built once they are filled
                db.audit(f"{source}:{actor}", "webhook-push", True, service_id=target["id"],
                         detail=f"{target['id']}: not built, waiting for variables")
                continue
            if target["auto_deploy"] and not frozen_all:
                deployer.enqueue(target["id"], "push", f"{source}:{actor}", sha)
                deployed.append(target["id"])
                continue
            # Frozen: nothing is built; the dashboard shows what waits and deploys it on demand.
            before = json.loads(target["pending"]) if target.get("pending") else {}
            message = (head.get("message") or "").splitlines()
            db.update_app(target["id"], pending=json.dumps({
                "sha": sha, "message": message[0][:200] if message else "",
                "author": ((head.get("author") or {}).get("name") or actor)[:100],
                "commits": int(before.get("commits", 0)) + max(len(commits), 1),
                "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}))
            waiting.append(target["id"])
        synced = projects.on_push(repo, branch, payload) if projects is not None and source == "github" else []
        detail = f"{repo}@{branch} {sha[:7]} → {', '.join(deployed) or 'no app'}"
        if waiting:
            detail += f"; frozen: {', '.join(waiting)}"
        if synced:
            detail += f"; project updated: {', '.join(synced)}"
        db.audit(f"{source}:{actor}", "webhook-push", True, detail=detail)
        return {"ok": True, "deployed": deployed, "frozen": waiting}

    app.state.handle_push = handle_push

    # -- apps --------------------------------------------------------------

    @app.get("/api/apps")
    def list_apps(s=Depends(current_session)) -> list[dict]:
        return [app_payload(a, db, s) for a in db.list_apps() if s.apps is None or a["id"] in s.apps]

    def plan_for(service_id: str) -> tuple[str, list[str], list[str]]:
        svc = scanner.get(service_id)
        if svc is None:
            raise HTTPException(404, "unknown service")
        try:
            return replacement_plan(host, svc, db.list_apps())
        except DeployError as exc:
            raise HTTPException(400, str(exc)) from None

    @app.get("/api/services/{service_id}/replacement")
    def replacement(service_id: str, _=Depends(current_session)) -> dict:
        """What an app replacing this site would take over (shown before creating it)."""
        domain, aliases, files = plan_for(service_id)
        svc = scanner.get(service_id)
        return {"domain": domain, "aliases": aliases, "files": files, "repo": repo_from_remote(svc.git_remote),
                "branch": svc.git_branch, "type": svc.type.value, "path": svc.path}

    @app.post("/api/apps")
    async def create_app(body: CreateApp, request: Request, s=Depends(current_session)) -> dict:
        if s.token_id is not None:
            # Tokens create apps through /api/agent/apps: a "create" token, an allowed repository, no variable.
            raise HTTPException(403, "not available with an API token: use /api/agent/apps (MCP create_app)")
        try:
            given = parse_env(body.env)
        except EnvError as exc:
            raise HTTPException(400, str(exc)) from None
        missing = sorted(k for k in set(body.required_env) if not given.get(k, "").strip())
        if missing:
            raise HTTPException(400, f"required variable(s) empty: {', '.join(missing)}")
        domain = (body.domain or "").strip().lower() or None
        aliases: list[str] | None = None
        replaces = None
        if body.replace_service:
            domain, aliases, files = plan_for(body.replace_service)
            replaces = json.dumps({"service_id": body.replace_service, "files": files})
        if db.get_app(body.id):
            raise HTTPException(409, f"app {body.id} already exists")
        try:
            register_managed_app(host, config, db, app_id=body.id, repo=body.repo, branch=body.branch,
                                 installation_id=body.installation_id, domain=domain, app_type=body.type,
                                 env=body.env, build_command=body.build_command, start_command=body.start_command,
                                 root_dir=body.root_dir, auto_deploy=body.auto_deploy, aliases=aliases,
                                 replaces=replaces, source=body.source)
        except (DeployError, EnvError) as exc:
            raise HTTPException(400, str(exc)) from None
        db.audit(s.username, "app-create", True, detail=f"{body.id}: {body.repo}@{body.branch} → {domain}"
                 + (f" (replaces {body.replace_service})" if replaces else ""))
        if body.supabase and appdb is not None:
            inst = appdb.supabase.get()
            try:
                if inst and inst["status"] == "running":
                    await asyncio.to_thread(appdb.connect, body.id, s.username, seed=body.supabase_seed, deploy=False)
                elif inst and inst["status"] == "installing":
                    appdb.queue([body.id], seed=body.supabase_seed)
            except AppDbError as exc:  # the app is created anyway: connect it from its page
                db.audit(s.username, "supabase-connect", False, service_id=body.id, detail=str(exc)[:300])
        hook = None
        if body.source == "gitlab":  # pushes and merge requests reach Mas by themselves
            hook_fn = getattr(request.app.state, "gitlab_hook", None)
            hook = await asyncio.to_thread(hook_fn, db.get_app(body.id)["repo"], public_base(request)) if hook_fn else None
        rid = deployer.enqueue(body.id, "create", s.username)
        return app_payload(db.get_app(body.id), db) | {"release_id": rid, **({"webhook": hook} if hook else {})}

    async def adoption_plan(body: AdoptService) -> dict:
        svc = scanner.get(body.service_id)
        if svc is None:
            raise HTTPException(404, "unknown service")
        repo = repo_from_remote(svc.git_remote)
        if not repo or not svc.path:
            raise HTTPException(400, "this service has no GitHub remote")
        if svc.type == ServiceType.UNKNOWN:
            raise HTTPException(400, "set the service type first (Label → Type)")
        gh = require_github()
        try:
            installation = await asyncio.to_thread(gh.installation_for, repo)
        except GitHubError:
            raise HTTPException(400, f"install the GitHub App on {repo} first") from None
        app_id = body.id or svc.id.split(".")[0][:24].strip("-") or "app"
        branch = body.branch or svc.git_branch or "main"
        try:
            validate_app(app_id, repo, branch, None, svc.type.value)
        except DeployError as exc:
            raise HTTPException(400, str(exc)) from None
        if db.get_app(app_id):
            raise HTTPException(409, f"app {app_id} already exists, choose another id")
        git_root = svc.path
        while git_root not in ("", "/") and not host.exists(f"{git_root}/.git"):
            git_root = str(Path(git_root).parent).replace("\\", "/")
        git_root = git_root if git_root not in ("", "/") else svc.path
        return {"service": svc, "repo": repo, "installation": installation, "app_id": app_id,
                "branch": branch, "path": git_root}

    @app.post("/api/apps/adopt/preview")
    async def preview_adoption(body: AdoptService, _=Depends(current_session)) -> dict:
        plan = await adoption_plan(body)
        svc = plan["service"]
        return {"service_id": svc.id, "app_id": plan["app_id"], "repo": plan["repo"],
                "branch": plan["branch"], "type": svc.type.value, "path": plan["path"],
                "manager": svc.manager.value, "status": svc.status.value, "domains": svc.domains,
                "effects": ["Register this existing checkout with Mas; files are not copied or moved.",
                            "A future deploy or push updates this checkout in place, builds it, and restarts its service.",
                            "Mas refuses deployment while the checkout has uncommitted tracked changes."]}

    @app.post("/api/apps/adopt")
    async def adopt(body: AdoptService, s=Depends(current_session)) -> dict:
        if s.token_id is not None:  # it picks the branch built with the folder owner's rights
            raise HTTPException(403, "adopt a service in the dashboard (not with an API token)")
        plan = await adoption_plan(body)
        svc, repo, installation = plan["service"], plan["repo"], plan["installation"]
        app_id, branch, git_root = plan["app_id"], plan["branch"], plan["path"]
        db.create_app(app_id, name=svc.display_name or svc.name, repo=repo, branch=branch,
                      installation_id=installation, domain=svc.domains[0] if svc.domains else None,
                      type=svc.type.value, port=svc.port, mode="adopted", service_id=svc.id,
                      path=git_root, auto_deploy=1)
        db.audit(s.username, "app-adopt", True, svc.id, detail=f"{app_id}: {repo}@{branch}")
        return app_payload(db.get_app(app_id), db)

    @app.get("/api/apps/{app_id}")
    def get_app(app_id: str, s=Depends(current_session)) -> dict:
        return app_payload(find_app(app_id), db, s) | {"releases": db.list_releases(app_id, 30)}

    # branch: any branch of the repository (a contributor's, a bot's) would run with the production variables.
    # type, root_dir and domain too: a server app turned "static" from its build folder would publish its bundles,
    # where frameworks inline private variables at build time
    TOKEN_LOCKED_FIELDS = {"build_command", "start_command", "repo", "installation_id", "source", "branch",
                           "type", "root_dir", "domain"}

    @app.patch("/api/apps/{app_id}")
    def patch_app(app_id: str, body: PatchApp, s=Depends(current_session)) -> dict:
        current = find_app(app_id)
        if s.token_id is not None and body.model_fields_set & TOKEN_LOCKED_FIELDS:
            # A build or start command runs with the app's variables: from a token it would read them.
            raise HTTPException(403, f"{', '.join(sorted(body.model_fields_set & TOKEN_LOCKED_FIELDS))}: "
                                     "change it in the dashboard (not with an API token)")
        fields = {}
        for key in body.model_fields_set:
            value = getattr(body, key)
            if key == "type":
                if value is None or value == ServiceType.UNKNOWN:
                    raise HTTPException(400, "choose a type")
                if current["mode"] != "managed":
                    raise HTTPException(400, "only the type of an app deployed by Mas can change")
                fields["type"] = value.value
                if value in PROXY_TYPES and not current["port"]:
                    fields["port"] = allocate_port(host, config, db)
                continue
            if isinstance(value, str):
                value = value.strip() or None
            fields[key] = int(value) if key == "auto_deploy" else value
        if "domain" in fields and fields["domain"]:
            fields["domain"] = fields["domain"].lower()
        if "root_dir" in fields:
            fields["root_dir"] = (fields["root_dir"] or "").strip("/")
        merged = current | fields
        try:
            validate_app(app_id, merged["repo"], merged["branch"] or "", merged["domain"], merged["type"])
            validate_commands(merged["build_command"], merged["start_command"], merged["root_dir"])
        except DeployError as exc:
            raise HTTPException(400, str(exc)) from None
        if current["mode"] == "adopted" and "domain" in fields:
            raise HTTPException(400, "the domain of an adopted service is managed by its own nginx vhost")
        if "domain" in fields and fields["domain"] != current["domain"]:
            aliases = aliases_for(db, app_id, fields["domain"], json.loads(current.get("aliases") or "[]"),
                                  old_domain=current["domain"])
            fields["aliases"] = json.dumps(aliases) if aliases else None
        if "domain" in fields:
            try:
                taken_by(db, app_id, [fields["domain"], *json.loads(fields.get("aliases") or "[]")])
            except DeployError as exc:
                raise HTTPException(409, str(exc)) from None
        if fields:
            db.update_app(app_id, **fields)
            db.audit(s.username, "app-edit", True, detail=f"{app_id}: {', '.join(fields)}")
        return app_payload(db.get_app(app_id), db)

    @app.get("/api/apps/{app_id}/domains")
    async def app_domains(app_id: str, _=Depends(current_session)) -> dict:
        """Like Vercel: does each name of the app point to this server, and which records to add."""
        target = find_app(app_id)
        expected = server_ips(db, config)
        checks = await asyncio.to_thread(check_app, target, expected, deployer.resolver)
        return {"ipv4": expected[0], "ipv6": expected[1], "domains": checks}

    @app.get("/api/apps/{app_id}/env")
    def get_env(app_id: str, _=Depends(current_session)) -> dict:
        target = find_app(app_id)
        try:
            env = decrypt_env(load_fernet(host, config.secret_key_path), target["env"])
        except EnvError as exc:
            raise HTTPException(500, str(exc)) from None
        return {"text": "".join(f"{k}={v}\n" for k, v in sorted(env.items()))}

    @app.put("/api/apps/{app_id}/env")
    def put_env(app_id: str, body: EnvBody, s=Depends(current_session)) -> dict:
        find_app(app_id)
        try:
            env = parse_env(body.text)
        except EnvError as exc:
            raise HTTPException(400, str(exc)) from None
        token = encrypt_env(load_fernet(host, config.secret_key_path), env) if env else None
        db.update_app(app_id, env=token)
        db.audit(s.username, "app-env", True, detail=f"{app_id}: {len(env)} variable(s)")
        waiting = pending_env(db.get_app(app_id))
        if not waiting:
            return {"ok": True, "count": len(env)}
        # Created by an agent and waiting for these: once all are filled, the first build starts.
        missing = [k for k in waiting if not env.get(k, "").strip()]
        db.update_app(app_id, pending_env=json.dumps(missing) if missing else None)
        if missing:
            return {"ok": True, "count": len(env), "pending_env": missing}
        return {"ok": True, "count": len(env), "pending_env": [], "release_id": deployer.enqueue(app_id, "create",
                                                                                                s.username)}

    @app.put("/api/apps/{app_id}/scaling")
    def set_scaling(app_id: str, body: ScalingBody, s=Depends(current_session)) -> dict:
        """Load balancing: instances on this server and/or backends outside Mas, then redeploy."""
        current = find_app(app_id)
        if current["mode"] != "managed" or ServiceType(current["type"]) not in PROXY_TYPES or not current["port"]:
            raise HTTPException(400, "load balancing applies to Node.js, Next.js and Python apps deployed by Mas")
        wanted = [b.strip() for b in body.backends if b.strip()]
        if s.token_id is not None and wanted != json.loads(current.get("backends") or "[]"):
            # the domain's visitors (their cookies, their passwords) would go to the server named here
            raise HTTPException(403, "backends: change them in the dashboard (not with an API token)")
        try:
            backends = validate_backends(body.backends)
        except DeployError as exc:
            raise HTTPException(400, str(exc)) from None
        extra = [p for _, p in app_instances(current)][1:body.instances]
        if len(extra) < body.instances - 1:
            used = used_ports(host, db)
            free = [p for p in range(config.port_min, config.port_max + 1) if p not in used]
            if len(free) < body.instances - 1 - len(extra):
                raise HTTPException(409, "not enough free ports")
            extra += free[:body.instances - 1 - len(extra)]
        db.update_app(app_id, extra_ports=json.dumps(extra), backends=json.dumps(backends))
        db.audit(s.username, "app-scaling", True,
                 detail=f"{app_id}: {body.instances} instance(s), backends: {', '.join(backends) or 'none'}")
        rid = deployer.enqueue(app_id, "manual", s.username)
        return app_payload(db.get_app(app_id), db) | {"release_id": rid}

    @app.post("/api/apps/deploy-all")
    def deploy_all(include_frozen: bool = False, s=Depends(current_session)) -> dict:
        """Queue a deployment of every app from GitHub; they run one after the other. Frozen apps stay
        as they are unless ``include_frozen``."""
        queued = [{"app_id": a, "release_id": deployer.enqueue(a, "manual", s.username)}
                  for a in deployer.redeploy_targets(include_frozen)]
        db.audit(s.username, "deploy-all", True,
                 detail=", ".join(q["app_id"] for q in queued) or "nothing to deploy")
        return {"queued": queued}

    # -- freeze: pushes build nothing ------------------------------------------

    @app.get("/api/deploy/freeze")
    def get_freeze(_=Depends(current_session)) -> dict:
        apps = [a for a in db.list_apps() if a["mode"] != "stack"]
        return {"frozen": deploys_frozen(db), "frozen_apps": [a["id"] for a in apps if not a["auto_deploy"]],
                "waiting": [a["id"] for a in apps if a.get("pending")]}

    @app.put("/api/deploy/freeze")
    def set_freeze(body: FreezeBody, s=Depends(current_session)) -> dict:
        """Freeze every app at once: pushes are recorded, nothing builds until it is lifted."""
        db.set_setting(FREEZE_SETTING, "1" if body.frozen else None)
        db.audit(s.username, "deploy-freeze" if body.frozen else "deploy-unfreeze", True, detail="every app")
        return get_freeze()

    @app.post("/api/apps/freeze")
    def freeze_apps(body: FreezeAppsBody, s=Depends(current_session)) -> dict:
        """Freeze or unfreeze several apps (a folder, a project, a selection)."""
        changed = []
        for app_id in dict.fromkeys(body.app_ids):
            target = db.get_app(app_id)
            if target is None or target["mode"] == "stack":
                continue
            if bool(target["auto_deploy"]) == body.frozen:
                db.update_app(app_id, auto_deploy=int(not body.frozen))
                changed.append(app_id)
        if changed:
            db.audit(s.username, "app-freeze" if body.frozen else "app-unfreeze", True, detail=", ".join(changed))
        return {"changed": changed}

    @app.post("/api/apps/{app_id}/deploy")
    def deploy_now(app_id: str, s=Depends(current_session)) -> dict:
        find_app(app_id)
        return {"release_id": deployer.enqueue(app_id, "manual", s.username)}

    @app.get("/api/deploy-watch")
    def deploy_watch_get(_=Depends(current_session)) -> dict:
        return {"enabled": db.get_setting("deploy:watch:off") != "1", "minutes": deployer.WATCH_SECONDS // 60}

    @app.put("/api/deploy-watch")
    def deploy_watch_put(body: dict, s=Depends(current_session)) -> dict:
        on = bool(body.get("enabled", True))
        db.set_setting("deploy:watch:off", None if on else "1")
        if not on:
            db.set_setting("deploy:watch", None)  # the apps watched right now are left alone too
        db.audit(s.username, "deploy-watch", True, detail="on" if on else "off")
        return deploy_watch_get(s)

    @app.post("/api/apps/{app_id}/rollback")
    def rollback(app_id: str, body: RollbackBody, s=Depends(current_session)) -> dict:
        find_app(app_id)
        try:
            rid = deployer.enqueue(app_id, "rollback", s.username, rollback_to=body.release_id)
        except DeployError as exc:
            raise HTTPException(400, str(exc)) from None
        return {"release_id": rid}

    def kept_size(path: str, cap: int = 20_000) -> int | None:
        """Bytes in a kept folder (None past ``cap`` files: too long to count on a page load)."""
        total, seen = 0, 0
        for base, dirs, files in os.walk(host.real(path)):
            for f in files:
                seen += 1
                if seen > cap:
                    return None
                try:
                    total += os.lstat(os.path.join(base, f)).st_size
                except OSError:
                    pass
        return total

    @app.get("/api/apps/{app_id}/persistent")
    def get_persistent(app_id: str, _=Depends(current_session)) -> dict:
        """Folders kept from one release to the next (uploads, a SQLite database), with their size."""
        find_app(app_id)
        base = app_paths(config, app_id).base
        dirs = deployer.persistent_dirs(app_id)
        return {"dirs": [{"path": d, "bytes": kept_size(f"{base}/shared/{d}") if host.is_dir(f"{base}/shared/{d}")
                          else None} for d in dirs]}

    @app.put("/api/apps/{app_id}/persistent")
    def put_persistent(app_id: str, body: dict, s=Depends(current_session)) -> dict:
        current = find_app(app_id)
        if current["mode"] != "managed":
            raise HTTPException(400, "kept folders are for apps Mas deploys")
        if s.token_id is not None:
            raise HTTPException(403, "kept folders are chosen in the dashboard (not with an API token)")
        try:
            dirs = check_persistent(body.get("dirs"))
        except DeployError as exc:
            raise HTTPException(400, str(exc)) from None
        before = deployer.persistent_dirs(app_id)
        db.set_setting(PERSIST_SETTING.format(app_id), json.dumps(dirs) if dirs else None)
        db.audit(s.username, "persistent-dirs", True, service_id=app_id, detail=", ".join(dirs) or "none")
        dropped = [d for d in before if d not in dirs]
        return {**get_persistent(app_id), "dropped": dropped}

    # -- backups of the kept folders (mas.kept_backups) --------------------------------------------------

    def kept_call(fn, *args):
        from mas.stack_backups import BackupError
        try:
            return fn(*args)
        except BackupError as exc:
            raise HTTPException(409 if "already running" in str(exc) else 400, str(exc)) from None

    def kept_app(app_id: str) -> dict:
        current = find_app(app_id)
        if current["mode"] != "managed" or kept_backups is None:
            raise HTTPException(400, "kept folders are for apps Mas deploys")
        return current

    @app.get("/api/apps/{app_id}/persistent/backups")
    def list_kept_backups(app_id: str, _=Depends(current_session)) -> dict:
        kept_app(app_id)
        return {"backups": kept_backups.list(app_id), "job": kept_backups.jobs.get(app_id),
                "folder": str(kept_backups.dir(app_id)), "keep": kept_backups.keep,
                "nightly": kept_backups.eligible(find_app(app_id))}

    @app.post("/api/apps/{app_id}/persistent/backups")
    def kept_backup_now(app_id: str, s=Depends(current_session)) -> dict:
        kept_app(app_id)
        return {"job": kept_call(kept_backups.start, app_id, "backup", s.username)}

    @app.post("/api/apps/{app_id}/persistent/backups/{name}/verify")
    def kept_verify(app_id: str, name: str, s=Depends(current_session)) -> dict:
        kept_app(app_id)
        return {"job": kept_call(kept_backups.start, app_id, "verify", s.username, name)}

    @app.post("/api/apps/{app_id}/persistent/backups/{name}/restore")
    def kept_restore(app_id: str, name: str, s=Depends(current_session)) -> dict:
        kept_app(app_id)
        if s.token_id is not None:
            # replacing the uploads and databases of a live app: only a person decides that
            raise HTTPException(403, "a kept folder is restored from the dashboard (not with an API token)")
        return {"job": kept_call(kept_backups.start, app_id, "restore", s.username, name)}

    @app.get("/api/apps/{app_id}/previews")
    def get_previews(app_id: str, request: Request, _=Depends(current_session)) -> dict:
        find_app(app_id)
        return {**previews.settings(app_id), "previews": previews.of_parent(app_id),
                "your_ip": client_ip(request) if client_ip else None}

    @app.put("/api/apps/{app_id}/previews")
    async def put_previews(app_id: str, body: dict, s=Depends(current_session)) -> dict:
        current = find_app(app_id)
        if current["mode"] != "managed" or current.get("environment") == "preview" or not current.get("domain"):
            raise HTTPException(400, "previews need an app deployed by Mas, with a domain")
        if s.token_id is not None and body.get("env") and not previews.settings(app_id)["env"]:
            # The code of a pull request would get the production variables: only a person decides that.
            raise HTTPException(403, "copying the variables to previews is turned on in the dashboard (not with an API token)")
        try:
            result = await asyncio.to_thread(previews.configure, app_id, body)
        except DeployError as exc:
            raise HTTPException(400, str(exc)) from None
        db.audit(s.username, "previews-config", True, service_id=app_id,
                 detail=("on" if result["enabled"] else "off") + (", with variables" if result["env"] else "")
                 + f", {len(result['allow'])} allowed address(es)")
        return {**result, "previews": previews.of_parent(app_id)}

    @app.delete("/api/apps/{app_id}")
    async def delete_app(app_id: str, purge: bool = False, s=Depends(current_session)) -> dict:
        find_app(app_id)
        if purge and s.token_id is not None:  # the data goes for good: a person decides that
            raise HTTPException(403, "deleting the files and data of an app is done from the dashboard")
        await asyncio.to_thread(previews.remove_all, app_id)  # its previews go with it
        try:
            done = await asyncio.to_thread(deployer.remove_app, app_id, purge)
        except DeployError as exc:
            raise HTTPException(400, str(exc)) from None
        if kept_backups is not None:  # a new app given the same name does not get them; nothing is deleted
            aside = await asyncio.to_thread(kept_backups.retire, app_id)
            if aside:
                done.append(f"backups of the kept folders kept in {aside}")
        db.audit(s.username, "app-delete", True, detail=f"{app_id}: {'; '.join(done) or 'unregistered'}")
        return {"ok": True, "done": done}

    # -- releases & logs -----------------------------------------------------

    def masked(s) -> bool:
        """Read-only accounts and API tokens: a build can print what the release log did not know to be a secret
        (a Bearer token, a connection string): it is hidden from them, as in the output of scheduled jobs."""
        return s.role != "admin" or s.token_id is not None

    def find_release(app_id: str, release_id: int) -> dict:
        rel = db.get_release(release_id)
        if rel is None or rel["app_id"] != app_id:
            raise HTTPException(404, "unknown release")
        return rel

    @app.get("/api/apps/{app_id}/releases/{release_id}/log", response_class=PlainTextResponse)
    def release_log(app_id: str, release_id: int, s=Depends(current_session)) -> str:
        find_release(app_id, release_id)
        path = deployer.log_path(app_id, release_id)
        text = path.read_text(encoding="utf-8", errors="replace") if path.is_file() else ""
        return redact.hide_log(text) if masked(s) else text

    @app.get("/api/apps/{app_id}/releases/{release_id}/stream")
    async def release_stream(app_id: str, release_id: int, s=Depends(current_session)):
        find_release(app_id, release_id)
        path = deployer.log_path(app_id, release_id)
        shown = redact.LineHider() if masked(s) else (lambda line: line)

        async def events():
            pos, partial, last_beat = 0, "", time.monotonic()
            while True:
                chunk = ""
                if path.is_file():
                    with open(path, encoding="utf-8", errors="replace") as fh:
                        fh.seek(pos)
                        chunk = fh.read()
                        pos = fh.tell()
                if chunk:
                    lines = (partial + chunk).split("\n")
                    partial = lines.pop()
                    for line in lines:
                        yield f"data: {shown(line)}\n\n"
                status = (db.get_release(release_id) or {}).get("status", "failed")
                if status in FINAL_STATUSES and not chunk:
                    if partial:
                        yield f"data: {shown(partial)}\n\n"
                    yield f"event: end\ndata: {status}\n\n"
                    return
                if time.monotonic() - last_beat > 15:
                    last_beat = time.monotonic()
                    yield ": ping\n\n"
                await asyncio.sleep(0.5)

        return StreamingResponse(events(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})
