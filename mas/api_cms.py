"""API routes of the CMS: editor accounts, per-app access, and the editing endpoints."""

from __future__ import annotations

import asyncio
import json
import re
import secrets
import time
from collections.abc import Callable
from datetime import datetime

from fastapi import Depends, FastAPI, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from mas import auth, cms_backup, siterules as siterules_mod, preview as preview_mod, cookies as cookies_mod, legal as legal_mod, seo as seo_mod
from mas.cms import MAX_UPLOAD_KB, CmsConflict, CmsError, CmsForbidden, CmsManager
from mas.db import EDITOR_ROLES, MANAGED_ROLES, SITE_PERMS, Database
from mas.geo import ATTRIBUTION, GeoError
from mas.notify import EVENTS, NotifyError
from mas.sitestats import SiteStats


# What an automatic audit cannot see: kept as a short checklist for a human (ids are translated by the UI).
MANUAL_CHECKS = ["register", "processors", "retention", "rights", "breach", "dpo"]


class NewUser(BaseModel):
    username: str = Field(max_length=32)
    role: str = Field(default="editor", max_length=10)  # editor | author


class RoleBody(BaseModel):
    role: str = Field(max_length=10)


class AppIds(BaseModel):
    apps: list[str] = Field(max_length=500)


class AccessBody(BaseModel):
    access: dict[str, list[str]] = Field(max_length=500)  # {app_id: permissions}; [] removes the site


class UserIds(BaseModel):
    user_ids: list[int] = Field(max_length=500)


class InviteBody(BaseModel):
    role: str = Field(default="editor", max_length=10)
    apps: list[str] = Field(default_factory=list, max_length=500)
    note: str = Field(default="", max_length=100)  # who it is for, shown in the list
    access: dict[str, list[str]] | None = Field(default=None, max_length=500)  # permissions per site, else role's
    days: int = Field(default=7, ge=1, le=30)


class OptimizeBody(BaseModel):
    fixes: list[str] = Field(default_factory=lambda: list(siterules_mod.FIXES), max_length=4)


class PreviewBody(BaseModel):
    days: int = Field(default=7, ge=1, le=30)


class RestoreBody(BaseModel):
    data: bool = True
    content: bool = True


class AutoBody(BaseModel):
    on: bool


class Paths(BaseModel):
    files: list[str] = Field(max_length=50)


class SchemaBody(BaseModel):
    schema_: dict = Field(alias="schema")


class SaveBody(BaseModel):
    values: dict
    sha: str | None = Field(default=None, max_length=64)  # blob sha the editor started from
    note: str = Field(default="", max_length=200)
    status: str | None = Field(default=None, max_length=20)  # collections with drafts
    publish_at: str | None = Field(default=None, max_length=20)  # UTC, YYYY-MM-DDTHH:MM


class StatusBody(BaseModel):
    status: str = Field(max_length=20)
    publish_at: str | None = Field(default=None, max_length=20)


class MediaRef(BaseModel):
    value: str = Field(max_length=500)


class RepoRef(BaseModel):
    full_name: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9-]*/[A-Za-z0-9_.-]*[A-Za-z0-9_-][A-Za-z0-9_.-]*$",
                           max_length=200)
    installation_id: int
    default_branch: str = Field(min_length=1, max_length=255)


class ReposBody(BaseModel):
    repos: list[RepoRef] = Field(max_length=50)


class NewEntryBody(BaseModel):
    values: dict
    slug: str | None = Field(default=None, max_length=80)  # address wanted, otherwise from the title
    note: str = Field(default="", max_length=200)
    status: str | None = Field(default=None, max_length=20)
    publish_at: str | None = Field(default=None, max_length=20)


def register(app: FastAPI, *, db: Database, any_session: Callable, current_session: Callable,
             manager: CmsManager, stats: SiteStats | None = None, geo=None, compliance=None, notifier=None, uptime=None,
             rules=None, seo_fetch=None) -> None:

    def call(fn, *args):
        try:
            return fn(*args)
        except CmsConflict as exc:
            raise HTTPException(409, str(exc)) from None
        except CmsForbidden as exc:
            raise HTTPException(403, str(exc)) from None
        except CmsError as exc:
            raise HTTPException(400, str(exc)) from None

    def editor(user_id: int):
        user = db.get_user_by_id(user_id)
        if user is None or user["role"] not in MANAGED_ROLES:
            raise HTTPException(404, "unknown editor")
        return user

    def user_payload(u) -> dict:
        return {"id": u["id"], "username": u["username"], "role": u["role"], "totp_enabled": bool(u["totp_secret"]),
                "created_at": u["created_at"], "apps": db.user_apps(u["id"]) if u["role"] in EDITOR_ROLES else [],
                "access": db.user_access(u["id"]) if u["role"] in EDITOR_ROLES else {},
                "display_name": u["display_name"], "nickname": u["nickname"], "has_avatar": bool(u["has_avatar"]),
                "avatar_v": u["avatar_v"] or 0}

    def new_password() -> str:
        return secrets.token_urlsafe(12)

    # -- people (administrators) -------------------------------------------

    @app.get("/api/users")
    def list_users(_=Depends(current_session)) -> list[dict]:
        return [user_payload(u) for u in db.list_users()]

    @app.post("/api/users")
    def create_editor(body: NewUser, s=Depends(current_session)) -> dict:
        username = body.username.strip().lower()
        if not auth.USERNAME_RE.fullmatch(username):
            raise HTTPException(400, "username: 2-32 chars, lowercase letters, digits, . _ -")
        if db.get_user(username):
            raise HTTPException(409, f"{username} already exists")
        if body.role not in MANAGED_ROLES:
            raise HTTPException(400, "role: editor, author or viewer")
        password = new_password()
        user_id = db.create_user(username, auth.hash_password(password), role=body.role)
        db.audit(s.username, "editor-create", True, detail=f"{username} ({body.role})")
        return {**user_payload(db.get_user_by_id(user_id)), "password": password}

    @app.put("/api/users/{user_id}/role")
    def set_role(user_id: int, body: RoleBody, s=Depends(current_session)) -> dict:
        user = editor(user_id)
        if body.role not in MANAGED_ROLES:
            raise HTTPException(400, "role: editor, author or viewer")
        db.set_user_role(user_id, body.role)
        if user["role"] == "author" and body.role == "editor":  # "let them publish": where they write, they publish
            db.set_user_access(user_id, {a: (p + ["publish"]) if "content" in p else p
                                         for a, p in db.user_access(user_id).items()})
        db.audit(s.username, "editor-role", True, detail=f"{user['username']}: {body.role}")
        return user_payload(db.get_user_by_id(user_id))

    @app.post("/api/users/{user_id}/password")
    def reset_password(user_id: int, s=Depends(current_session)) -> dict:
        user = editor(user_id)
        password = new_password()
        db.update_user(user_id, password_hash=auth.hash_password(password))
        db.delete_user_sessions(user_id)
        db.delete_user_passkeys(user_id)  # a passkey signs in without the password: a reset covers it too
        # A reset often follows a doubt: a token made with the old password must not outlive it (as `mas user passwd`)
        revoked = db.delete_user_api_tokens(user_id)
        db.audit(s.username, "editor-password-reset", True,
                 detail=user["username"] + (f", {revoked} API token(s) revoked" if revoked else ""))
        return {"ok": True, "password": password, "tokens_revoked": revoked}

    @app.post("/api/users/{user_id}/totp/reset")
    def reset_totp(user_id: int, s=Depends(current_session)) -> dict:
        user = editor(user_id)
        db.update_user(user_id, totp_secret=None, totp_pending=None, totp_last_step=0)
        db.delete_user_passkeys(user_id)  # a lost phone may have held a passkey too
        db.delete_user_sessions(user_id)  # signed in again, with the new authenticator
        db.delete_user_api_tokens(user_id)
        db.audit(s.username, "editor-2fa-reset", True, detail=user["username"])
        return {"ok": True}

    @app.delete("/api/users/{user_id}")
    def delete_editor(user_id: int, s=Depends(current_session)) -> dict:
        user = editor(user_id)  # administrators are managed with `mas user`
        db.delete_user_by_id(user_id)
        db.audit(s.username, "editor-delete", True, detail=user["username"])
        return {"ok": True}

    @app.put("/api/users/{user_id}/apps")
    def set_user_apps(user_id: int, body: AppIds, s=Depends(current_session)) -> dict:
        user = editor(user_id)
        unknown = [a for a in body.apps if db.get_app(a) is None]
        if unknown:
            raise HTTPException(400, f"unknown apps: {', '.join(unknown)}")
        db.set_user_apps(user_id, body.apps)
        db.audit(s.username, "editor-access", True, detail=f"{user['username']}: {', '.join(body.apps) or 'none'}")
        return user_payload(db.get_user_by_id(user_id))

    def checked_access(access: dict[str, list[str]]) -> dict[str, list[str]]:
        unknown = [a for a in access if db.get_app(a) is None]
        if unknown:
            raise HTTPException(400, f"unknown apps: {', '.join(unknown)}")
        bad = sorted({p for perms in access.values() for p in perms if p not in SITE_PERMS})
        if bad:
            raise HTTPException(400, f"unknown permissions: {', '.join(bad)} (known: {', '.join(SITE_PERMS)})")
        return {a: db.clean_perms(p) for a, p in access.items()}

    def access_text(access: dict[str, list[str]]) -> str:
        return "; ".join(f"{a} ({', '.join(p) or 'none'})" for a, p in access.items()) or "none"

    @app.put("/api/users/{user_id}/access")
    def set_user_access(user_id: int, body: AccessBody, s=Depends(current_session)) -> dict:
        """The sites of an editor and, on each, what it may do (an empty list removes the site)."""
        user = editor(user_id)
        if user["role"] not in EDITOR_ROLES:
            raise HTTPException(400, "only editor accounts have sites")
        access = checked_access(body.access)
        if user["role"] == "author" and any("publish" in p for p in access.values()):
            db.set_user_role(user_id, "editor")  # publishing somewhere: the per-site list now decides
        db.set_user_access(user_id, access)
        db.audit(s.username, "editor-access", True, detail=f"{user['username']}: {access_text(access)}"[:500])
        return user_payload(db.get_user_by_id(user_id))

    @app.get("/api/invites")
    def list_invites(_=Depends(current_session)) -> list[dict]:
        return [{k: i[k] for k in ("id", "apps", "note", "created_by", "created_at", "expires_at", "role", "access")}
                for i in db.pending_invites()]

    @app.post("/api/invites")
    def create_invite(body: InviteBody, s=Depends(current_session)) -> dict:
        unknown = [a for a in body.apps if db.get_app(a) is None]
        if unknown:
            raise HTTPException(400, f"unknown apps: {', '.join(unknown)}")
        if body.role not in EDITOR_ROLES:
            raise HTTPException(400, "role: editor or author")
        role = body.role
        access = None
        if body.access is not None:  # chosen site by site: the list decides, not the role
            access = {a: p for a, p in checked_access(body.access).items() if p}
            role = "editor"
        token = secrets.token_urlsafe(24)
        expires_at = time.time() + body.days * 86400
        invite_id = db.create_invite(auth.hash_token(token), body.apps, body.note.strip() or None, s.username,
                                     expires_at, role, access)
        what = access_text(access) if access is not None else ", ".join(body.apps) or "no site"
        db.audit(s.username, "invite-create", True, detail=f"#{invite_id} {body.note.strip()} → {what}".strip()[:500])
        # URL fragments stay in the browser and are not sent in HTTP requests,
        # access logs, or Referer headers.
        return {"id": invite_id, "path": f"/signup/#invite={token}", "expires_at": expires_at}

    @app.delete("/api/invites/{invite_id}")
    def revoke_invite(invite_id: int, s=Depends(current_session)) -> dict:
        if not db.delete_invite(invite_id):
            raise HTTPException(404, "unknown or already used invitation")
        db.audit(s.username, "invite-revoke", True, detail=f"#{invite_id}")
        return {"ok": True}

    @app.get("/api/apps/{app_id}/cms")
    async def app_cms(app_id: str, s=Depends(current_session)) -> dict:
        if db.get_app(app_id) is None:
            raise HTTPException(404, f"unknown app {app_id}")
        check = await asyncio.to_thread(manager.check, app_id)
        if s.role != "admin" or s.token_id is not None:
            return {**check, "editors": []}  # the server's accounts are the administrators' to see (as /api/users)
        allowed = set(db.app_editors(app_id))
        editors = [{"id": u["id"], "username": u["username"], "allowed": u["id"] in allowed,
                    "perms": db.site_perms(u["id"], u["role"], app_id) or []}
                   for u in db.list_users() if u["role"] in EDITOR_ROLES]
        return {**check, "editors": editors}

    @app.put("/api/apps/{app_id}/cms/editors")
    def set_app_editors(app_id: str, body: UserIds, s=Depends(current_session)) -> dict:
        if db.get_app(app_id) is None:
            raise HTTPException(404, f"unknown app {app_id}")
        for uid in body.user_ids:
            editor(uid)
        db.set_app_editors(app_id, body.user_ids)
        names = [db.get_user_by_id(u)["username"] for u in body.user_ids]
        db.audit(s.username, "editor-access", True, service_id=app_id, detail=", ".join(names) or "none")
        return {"ok": True}

    @app.get("/api/apps/{app_id}/cms/candidates")
    async def schema_candidates(app_id: str, _=Depends(current_session)) -> dict:
        if db.get_app(app_id) is None:
            raise HTTPException(404, f"unknown app {app_id}")
        return await asyncio.to_thread(call, manager.candidates, app_id)

    @app.post("/api/apps/{app_id}/cms/generate")
    async def schema_generate(app_id: str, body: Paths, _=Depends(current_session)) -> dict:
        if db.get_app(app_id) is None:
            raise HTTPException(404, f"unknown app {app_id}")
        return await asyncio.to_thread(call, manager.generate, app_id, body.files)

    @app.put("/api/apps/{app_id}/cms/schema")
    async def schema_write(app_id: str, body: SchemaBody, s=Depends(current_session)) -> dict:
        if db.get_app(app_id) is None:
            raise HTTPException(404, f"unknown app {app_id}")
        result = await asyncio.to_thread(call, manager.write_schema, app_id, body.schema_, s.username)
        db.audit(s.username, "cms-schema", True, service_id=app_id, detail=result["commit"][:7])
        return result

    @app.post("/api/cms/compatibility")
    async def compatibility(body: ReposBody, _=Depends(current_session)) -> dict:
        """Repositories with a valid mas.cms.json (badge in the repository list)."""
        return await asyncio.to_thread(call, manager.compatibility, [r.model_dump() for r in body.repos])

    @app.post("/api/apps/{app_id}/cms/collections/{cid}/table")
    async def create_table(app_id: str, cid: str, adopt: bool = False, s=Depends(current_session)) -> dict:
        if db.get_app(app_id) is None:
            raise HTTPException(404, f"unknown app {app_id}")
        if adopt and s.token_id is not None:  # opens an existing table to everyone: a person confirms it
            raise HTTPException(403, "linking an existing table is confirmed in the dashboard, not with an API token")
        result = await asyncio.to_thread(call, manager.create_table, app_id, cid, adopt)
        db.audit(s.username, "cms-table", True, service_id=app_id, detail=cid + (" (existing table linked)" if adopt else ""))
        return result

    # -- editing (editors and administrators) ------------------------------

    def site(s, app_id: str, *need: str) -> dict:
        """The app if this account may open it and holds every permission in ``need``."""
        target = db.get_app(app_id)
        perms = db.site_perms(s.user_id, s.role, app_id) if target is not None else None
        if perms is None:
            raise HTTPException(404, "unknown site")  # same answer: no hint that the app exists
        missing = [p for p in need if p not in perms]
        if missing == ["publish"] and "content" in perms:
            raise HTTPException(403, "your account can write drafts only: an editor publishes")
        if missing:
            raise HTTPException(403, f"your access to this site does not include: {', '.join(missing)}")
        return target

    # Every save is a commit and a deployment: a script under an editor's account must not keep the site's builds
    # running back to back. Administrators are not counted (they can redeploy at will anyway).
    commit_limiter = auth.RateLimiter(max_hits=60, window_seconds=600, evict=True)

    def commit_budget(s, app_id: str) -> None:
        if s.role == "admin":
            return
        key = f"{s.user_id}|{app_id}"
        if commit_limiter.blocked(key):
            raise HTTPException(429, "too many saves on this site in a few minutes: wait a little, then save again")
        commit_limiter.hit(key)

    def can(s, app_id: str, perm: str) -> bool:
        return perm in (db.site_perms(s.user_id, s.role, app_id) or [])

    def site_payload(a: dict, s=None) -> dict:
        last = (db.list_releases(a["id"], 1) or [None])[0]
        perms = list(SITE_PERMS) if s is None else db.site_perms(s.user_id, s.role, a["id"]) or []
        return {"id": a["id"], "name": a["name"], "domain": a["domain"], "perms": perms,
                "url": f"https://{a['domain']}" if a["domain"] else None,
                "last_release": {k: last[k] for k in ("id", "status", "trigger", "message", "created_at",
                                                      "finished_at")} if last else None}

    @app.get("/api/cms/sites")
    def sites(s=Depends(any_session)) -> list[dict]:
        apps = db.list_apps() if s.role == "admin" else [a for a in (db.get_app(i) for i in db.user_apps(s.user_id)) if a]
        return [site_payload(a, s) for a in apps if a["repo"] and (a["installation_id"] or a.get("source") == "gitlab")]

    @app.get("/api/cms/sites/{app_id}")
    async def load(app_id: str, s=Depends(any_session)) -> dict:
        target = site(s, app_id, "content")
        content = await asyncio.to_thread(call, manager.load, app_id)
        return {**site_payload(target, s), **content}

    @app.get("/api/cms/sites/{app_id}/stats")
    async def site_stats(app_id: str, days: int = Query(30, ge=7, le=365), s=Depends(any_session)) -> dict:
        """Visits per day, from the nginx access logs of the site (totals only)."""
        target = site(s, app_id, "stats")
        if stats is None or not target["domain"]:
            return {"days": [], "totals": None, "top_pages": [], "countries": [], "geo": False, "since": None,
                    "tracked_since": None}
        report = await asyncio.to_thread(stats.report, target, days)
        return {**report, "attribution": ATTRIBUTION}

    @app.put("/api/cms/sites/{app_id}/goals")
    def goals_config(app_id: str, body: dict, s=Depends(any_session)) -> dict:
        """Pages that count as a goal ("/merci", "/blog/*") and the steps of the funnel."""
        site(s, app_id, "stats", "publish")

        def clean(items, pattern) -> list[str]:
            items = items if isinstance(items, list) else []
            if len(items) > 20 or any(not isinstance(i, str) or not pattern.fullmatch(i) for i in items):
                raise HTTPException(400, "invalid goals")
            return list(dict.fromkeys(items))
        paths = clean(body.get("paths"), re.compile(r"^/[A-Za-z0-9._~%/\-]{0,100}\*?$"))
        funnel = clean(body.get("funnel"), re.compile(r"^(page:/[A-Za-z0-9._~%/\-]{0,100}\*?|[a-z0-9_.:-]{1,40})$"))
        db.set_setting(f"goals:{app_id}", json.dumps({"paths": paths, "funnel": funnel}))
        db.audit(s.username, "cms-goals", True, service_id=app_id, detail=f"{len(paths)} page(s), {len(funnel)} step(s)")
        return {"paths": paths, "funnel": funnel}

    @app.post("/api/cms/geo/install")
    async def geo_install(s=Depends(current_session)) -> dict:
        """Download the country database (visitors map). Administrators only."""
        if geo is None:
            raise HTTPException(404, "countries are not available")
        try:
            result = await asyncio.to_thread(geo.install)
        except GeoError as exc:
            db.audit(s.username, "cms-geo", False, detail=str(exc)[:500])
            raise HTTPException(502, str(exc)) from None
        db.audit(s.username, "cms-geo", True, detail=result["month"])
        return result

    @app.get("/api/cms/sites/{app_id}/status")
    def status(app_id: str, s=Depends(any_session)) -> dict:
        return site_payload(site(s, app_id), s)

    @app.put("/api/cms/sites/{app_id}/pages/{page_id}")
    async def save(app_id: str, page_id: str, body: SaveBody, s=Depends(any_session)) -> dict:
        site(s, app_id, "content", "publish")
        commit_budget(s, app_id)
        try:
            result = await asyncio.to_thread(call, manager.save, app_id, page_id, body.values, body.sha,
                                             s.user_id, s.username, body.note)
        except HTTPException as exc:
            db.audit(s.username, "cms-save", False, service_id=app_id, detail=f"{page_id}: {exc.detail}"[:500])
            raise
        if not result["unchanged"]:
            db.audit(s.username, "cms-save", True, service_id=app_id,
                     detail=f"{page_id} → {result['commit'][:7]}")
        return result

    async def save_entry(s, app_id: str, cid: str, slug: str | None, values: dict, sha: str | None, note: str,
                         new_slug: str | None = None, status: str | None = None,
                         publish_at: str | None = None) -> dict:
        site(s, app_id, "content")
        commit_budget(s, app_id)
        if not can(s, app_id, "publish"):  # drafts only, and only drafts
            if status != "draft":
                raise HTTPException(403, "your account can write drafts only: an editor publishes")
            if slug and (await asyncio.to_thread(call, manager.load_entry, app_id, cid, slug)).get("status") != "draft":
                raise HTTPException(403, "this entry is published: an editor changes it")

            def uploads(value) -> bool:
                if isinstance(value, str):
                    return value.startswith("mas-upload:")
                if isinstance(value, dict):
                    return any(uploads(v) for v in value.values())
                if isinstance(value, list):
                    return any(uploads(v) for v in value)
                return False
            if uploads(values):  # a new image is committed to the live site at once, draft or not
                raise HTTPException(403, "your account can write drafts only: new images go live as soon as they "
                                         "are saved, so an editor adds them (pick one already in the library)")
        what = f"{cid}/{slug or new_slug or 'new'}"
        try:
            result = await asyncio.to_thread(call, manager.save_entry, app_id, cid, slug, values, sha, s.user_id,
                                             s.username, note, new_slug, status, publish_at)
        except HTTPException as exc:
            db.audit(s.username, "cms-save", False, service_id=app_id, detail=f"{what}: {exc.detail}"[:500])
            raise
        if not result["unchanged"]:
            db.audit(s.username, "cms-save", True, service_id=app_id,
                     detail=f"{cid}/{result['slug']} → {(result['commit'] or 'supabase')[:8]}")
        return result

    @app.get("/api/cms/sites/{app_id}/collections/{cid}/entries/{slug}")
    async def load_entry(app_id: str, cid: str, slug: str, s=Depends(any_session)) -> dict:
        site(s, app_id, "content")
        return await asyncio.to_thread(call, manager.load_entry, app_id, cid, slug)

    @app.post("/api/cms/sites/{app_id}/collections/{cid}/entries")
    async def create_entry(app_id: str, cid: str, body: NewEntryBody, s=Depends(any_session)) -> dict:
        return await save_entry(s, app_id, cid, None, body.values, None, body.note, (body.slug or "").strip() or None,
                                 body.status, body.publish_at)

    @app.put("/api/cms/sites/{app_id}/collections/{cid}/entries/{slug}")
    async def update_entry(app_id: str, cid: str, slug: str, body: SaveBody, s=Depends(any_session)) -> dict:
        return await save_entry(s, app_id, cid, slug, body.values, body.sha, body.note, None, body.status,
                                body.publish_at)

    @app.post("/api/cms/sites/{app_id}/collections/{cid}/entries/{slug}/status")
    async def entry_status(app_id: str, cid: str, slug: str, body: StatusBody, s=Depends(any_session)) -> dict:
        """Publish, unpublish or schedule an entry from the list, without opening it."""
        site(s, app_id, "content", "publish")
        commit_budget(s, app_id)
        try:
            result = await asyncio.to_thread(call, manager.set_status, app_id, cid, slug, body.status,
                                             body.publish_at, s.username)
        except HTTPException as exc:
            db.audit(s.username, "cms-status", False, service_id=app_id, detail=f"{cid}/{slug}: {exc.detail}"[:500])
            raise
        db.audit(s.username, "cms-status", True, service_id=app_id,
                 detail=f"{cid}/{slug}: {body.status} → {(result['commit'] or '')[:8]}")
        return result

    # -- back-office: dashboard, activity, media ----------------------------------

    def visible_apps(s) -> list[dict]:
        apps = db.list_apps() if s.role == "admin" else [a for a in (db.get_app(i) for i in db.user_apps(s.user_id)) if a]
        return [a for a in apps if a["repo"] and (a["installation_id"] or a.get("source") == "gitlab")]

    @app.get("/api/cms/dashboard")
    async def dashboard(s=Depends(any_session)) -> dict:
        """One card per site: visits of the last 7 days, last deployment, scheduled entries."""
        apps = visible_apps(s)
        perms = {a["id"]: db.site_perms(s.user_id, s.role, a["id"]) or [] for a in apps}
        scheduled = db.cms_scheduled([a["id"] for a in apps if "content" in perms[a["id"]]])

        def one(a: dict) -> dict:  # each figure only where the account has the matching permission
            p = perms[a["id"]]
            report = stats.report(a, 7) if stats is not None and a["domain"] and "stats" in p else None
            last = compliance.latest(a["id"]) if compliance is not None and "privacy" in p else None
            return {**site_payload(a, s), "visits": report,
                    "scheduled": [r for r in scheduled if r["app_id"] == a["id"]],
                    "compliance": {"score": last["score"], "verdict": last["verdict"], "at": last["at"]} if last else None}
        sites_ = await asyncio.gather(*(asyncio.to_thread(one, a) for a in apps))
        names = {a["id"]: a["name"] for a in apps if "content" in perms[a["id"]]}
        activity = [dict(r) | {"site": names.get(r["service_id"])} for r in db.cms_activity(list(names), 12)]
        totals = {k: sum((x["visits"] or {}).get("totals", {}).get(k, 0) for x in sites_ if x["visits"])
                  for k in ("pageviews", "visitors", "requests")}
        daily: dict[str, dict] = {}
        for x in sites_:
            for d in (x["visits"] or {}).get("days", []):
                row = daily.setdefault(d["day"], {"day": d["day"], "pageviews": 0, "visitors": 0})
                row["pageviews"] += d["pageviews"]
                row["visitors"] += d["visitors"]
        countries: dict[str, int] = {}
        for x in sites_:
            for c in (x["visits"] or {}).get("countries", []):
                countries[c["code"]] = countries.get(c["code"], 0) + c["visitors"]
        return {"sites": sites_, "totals": totals,
                "countries": [{"code": k, "visitors": v} for k, v in sorted(countries.items(), key=lambda kv: -kv[1])], "days": sorted(daily.values(), key=lambda r: r["day"]),
                "scheduled": len(scheduled), "activity": activity,
                "editors": len([u for u in db.list_users() if u["role"] in EDITOR_ROLES]) if s.role == "admin" else None}

    @app.get("/api/cms/activity")
    def activity(app_id: str | None = Query(None, max_length=100), limit: int = Query(100, ge=1, le=500),
                 s=Depends(any_session)) -> list[dict]:
        apps = [a for a in visible_apps(s) if can(s, a["id"], "content")]  # the history tells what changed
        ids = [a["id"] for a in apps if app_id in (None, a["id"])]
        names = {a["id"]: a["name"] for a in apps}
        rows = db.cms_activity(ids, limit)
        if s.role == "admin" and app_id is None:  # accounts and access changes have no site
            rows = sorted(rows + [r for r in db.cms_activity(None, limit) if not r["service_id"]],
                          key=lambda r: -r["id"])[:limit]
        return [{"id": r["id"], "at": r["at"], "actor": r["actor"], "action": r["action"], "ok": r["ok"],
                 "detail": r["detail"], "site": names.get(r["service_id"]), "app_id": r["service_id"]} for r in rows]

    @app.get("/api/cms/sites/{app_id}/cookies")
    def cookies_get(app_id: str, s=Depends(any_session)) -> dict:
        site(s, app_id, "privacy")
        return {"config": cookies_mod.load(db, app_id), "stats": cookies_mod.report(db, app_id),
                "log": [{"at": r["at"], "consent_id": r["consent_id"], "decision": r["decision"],
                         "categories": json.loads(r["categories"] or "{}"), "banner": r["banner"]}
                        for r in db.consent_log(app_id, 20)]}

    @app.get("/api/cms/sites/{app_id}/cookies/log.csv")
    def cookies_log_csv(app_id: str, s=Depends(any_session)) -> Response:
        """The proof of consent, as a file to keep or hand to a regulator."""
        site(s, app_id, "privacy")
        actor = f"{s.viewed_by} (as {s.username})" if getattr(s, "viewed_by", None) else s.username
        db.audit(actor, "cms-consent-export", True, service_id=app_id)
        return Response(cookies_mod.log_csv(db, app_id), media_type="text/csv",
                        headers={"Content-Disposition": f'attachment; filename="consent-log-{app_id}.csv"'})

    @app.get("/api/cms/sites/{app_id}/cookies/versions")
    def cookies_versions(app_id: str, s=Depends(any_session)) -> list[dict]:
        site(s, app_id, "privacy")
        return [{"version": v["version"], "first_seen": v["first_seen"], "config": json.loads(v["config"])}
                for v in db.consent_versions(app_id)]

    @app.put("/api/cms/sites/{app_id}/cookies")
    def cookies_put(app_id: str, body: dict, s=Depends(any_session)) -> dict:
        site(s, app_id, "privacy", "publish")
        try:
            config = cookies_mod.save(db, app_id, body)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None
        db.audit(s.username, "cms-cookies", True, service_id=app_id, detail="on" if config["enabled"] else "off")
        return {"config": config, "stats": cookies_mod.report(db, app_id)}

    @app.get("/api/cms/sites/{app_id}/compliance")
    def compliance_get(app_id: str, s=Depends(any_session)) -> dict:
        target = site(s, app_id, "privacy")
        if compliance is None:
            raise HTTPException(404, "audits are not available")
        return {"latest": compliance.latest(app_id), "history": compliance.history(app_id),
                "domain": target["domain"], "manual": MANUAL_CHECKS, "browser": compliance.browser() is not None}

    @app.post("/api/cms/sites/{app_id}/compliance/run")
    async def compliance_run(app_id: str, s=Depends(any_session)) -> dict:
        target = site(s, app_id, "privacy", "publish")
        if compliance is None or not target["domain"]:
            raise HTTPException(400, "the site needs a domain to be audited")
        last = compliance.latest(app_id)
        if last and time.time() - datetime.fromisoformat(last["at"]).timestamp() < 20:
            return {"latest": last, "history": compliance.history(app_id), "domain": target["domain"],
                    "manual": MANUAL_CHECKS, "browser": compliance.browser() is not None}
        try:
            await asyncio.to_thread(compliance.run, target, None, "manual")
        except RuntimeError as exc:
            raise HTTPException(409, str(exc)) from None
        return {"latest": compliance.latest(app_id), "history": compliance.history(app_id),
                "domain": target["domain"], "manual": MANUAL_CHECKS}

    # -- legal pages generator ----------------------------------------------------------------------

    def legal_payload(app_id: str, lang: str) -> dict:
        audit = compliance.latest(app_id) if compliance is not None else None
        detected = (audit or {}).get("detected") or {"services": [], "cookies": []}
        profile = legal_mod.load(db, app_id)
        target = db.get_app(app_id)
        return {"profile": profile, "detected": detected, "audited": bool(audit), "lang": lang,
                "documents": legal_mod.generate(profile, detected, lang, (target or {}).get("domain") or app_id)}

    @app.get("/api/cms/sites/{app_id}/legal")
    def legal_get(app_id: str, lang: str = Query("fr", max_length=2), s=Depends(any_session)) -> dict:
        site(s, app_id, "privacy")
        return {**legal_payload(app_id, lang), "folder": db.get_setting(f"legal_dir:{app_id}") or "content/legal"}

    @app.put("/api/cms/sites/{app_id}/legal")
    def legal_put(app_id: str, body: dict, lang: str = Query("fr", max_length=2), s=Depends(any_session)) -> dict:
        site(s, app_id, "privacy", "publish")
        try:
            legal_mod.save(db, app_id, body)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None
        db.audit(s.username, "cms-legal", True, service_id=app_id, detail="profile")
        return legal_payload(app_id, lang)

    @app.post("/api/cms/sites/{app_id}/legal/publish")
    async def legal_publish(app_id: str, body: dict, s=Depends(any_session)) -> dict:
        """Write the three pages as Markdown files in a folder of the repository."""
        site(s, app_id, "privacy", "content", "publish")
        lang = str(body.get("lang", "fr"))
        docs = legal_payload(app_id, lang)["documents"]
        files = {d["filename"]: d["markdown"] for d in docs}
        # An administrator picks the folder (and it is remembered); an editor writes only there: any folder would
        # let them add Markdown routes (src/pages…) the schema never gave them.
        saved = db.get_setting(f"legal_dir:{app_id}") or "content/legal"
        folder = str(body.get("folder") or saved).strip().strip("/")
        if folder != saved and s.role != "admin":
            raise HTTPException(403, f"the legal pages go in {saved}: an administrator can choose another folder")
        result = await asyncio.to_thread(call, manager.write_files, app_id, folder, files, s.username, "legal pages")
        if folder != saved:
            db.set_setting(f"legal_dir:{app_id}", folder)
        db.audit(s.username, "cms-legal", True, service_id=app_id, detail=f"published {len(files)} pages")
        return {**result, "files": sorted(files)}

    @app.get("/api/cms/sites/{app_id}/changes")
    def changes(app_id: str, s=Depends(any_session)) -> list[dict]:
        site(s, app_id, "content")
        return manager.changes(app_id)

    @app.post("/api/cms/sites/{app_id}/changes/{change_id}/revert")
    async def revert(app_id: str, change_id: int, s=Depends(any_session)) -> dict:
        """Undo a change with a new commit (the history keeps both)."""
        site(s, app_id, "content", "publish")
        commit_budget(s, app_id)
        try:
            result = await asyncio.to_thread(call, manager.revert, app_id, change_id, s.username, s.role == "admin")
        except HTTPException as exc:
            db.audit(s.username, "cms-revert", False, service_id=app_id, detail=f"#{change_id}: {exc.detail}"[:500])
            raise
        db.audit(s.username, "cms-revert", True, service_id=app_id, detail=f"#{change_id} → {result['commit'][:8]}")
        return result

    @app.get("/api/cms/sites/{app_id}/uptime")
    async def uptime_get(app_id: str, days: int = Query(30, ge=1, le=35), s=Depends(any_session)) -> dict:
        site(s, app_id, "stats")
        return await asyncio.to_thread(uptime.report, app_id, days)

    @app.put("/api/cms/sites/{app_id}/uptime")
    def uptime_put(app_id: str, body: dict, s=Depends(current_session)) -> dict:
        """Switch the public status page (/status/<site>) on or off."""
        site(s, app_id)
        on = bool(body.get("status_page"))
        db.set_setting(f"status_page:{app_id}", "1" if on else None)
        db.audit(s.username, "cms-status-page", True, service_id=app_id, detail="on" if on else "off")
        return {"status_page": on}

    # -- notifications (administrators) -------------------------------------------------------------

    @app.get("/api/notify")
    def notify_get(_=Depends(current_session)) -> dict:
        return {"smtp": notifier.smtp(), "events": list(EVENTS)}

    @app.put("/api/notify/smtp")
    def notify_smtp(body: dict, s=Depends(current_session)) -> dict:
        try:
            result = notifier.set_smtp(body)
        except NotifyError as exc:
            raise HTTPException(400, str(exc)) from None
        db.audit(s.username, "cms-notify-config", True, detail="mail server")
        return result

    @app.get("/api/cms/sites/{app_id}/notify")
    def site_notify_get(app_id: str, s=Depends(current_session)) -> dict:
        site(s, app_id)
        return {**notifier.site(app_id), "events": notifier.site(app_id)["events"], "all_events": list(EVENTS)}

    @app.put("/api/cms/sites/{app_id}/notify")
    def site_notify_put(app_id: str, body: dict, s=Depends(current_session)) -> dict:
        site(s, app_id)
        try:
            result = notifier.set_site(app_id, body)
        except NotifyError as exc:
            raise HTTPException(400, str(exc)) from None
        db.audit(s.username, "cms-notify-config", True, service_id=app_id, detail=", ".join(result["events"]))
        return {**result, "all_events": list(EVENTS)}

    @app.post("/api/cms/sites/{app_id}/notify/test")
    async def site_notify_test(app_id: str, s=Depends(current_session)) -> dict:
        target = site(s, app_id)
        cfg = notifier.site(app_id, reveal=True)
        if not cfg["emails"] and not cfg["webhook"]:
            raise HTTPException(400, "add an e-mail address or a webhook first")
        errors = []
        if cfg["webhook"]:
            try:
                await asyncio.to_thread(notifier.send_webhook, cfg["webhook"], f"{target['name']}: test", "Mas can reach this channel.", "test", app_id)
            except NotifyError as exc:
                errors.append(str(exc))
        if cfg["emails"]:
            try:
                await asyncio.to_thread(notifier.send_email, cfg["emails"], f"[{target['name']}] test", "Mas can send you e-mails.")
            except NotifyError as exc:
                errors.append(str(exc))
        if errors:
            raise HTTPException(502, "; ".join(errors))
        return {"ok": True}

    @app.post("/api/cms/sites/{app_id}/notify/digest")
    async def site_notify_digest(app_id: str, s=Depends(current_session)) -> dict:
        """Send the weekly report now (to check how it looks)."""
        target = site(s, app_id)
        text = await asyncio.to_thread(notifier.digest_text, target)
        cfg = notifier.site(app_id, reveal=True)
        if cfg["emails"]:
            try:
                await asyncio.to_thread(notifier.send_email, cfg["emails"], f"[{target['name']}] Weekly report", text)
            except NotifyError as exc:
                raise HTTPException(502, str(exc)) from None
        return {"text": text, "sent": bool(cfg["emails"])}

    # -- backups (administrators) ---------------------------------------------------------------

    backups_dir = cms_backup.data_dir_of(manager)

    def app_exists(app_id: str) -> dict:
        target = db.get_app(app_id)
        if target is None:
            raise HTTPException(404, "unknown site")
        return target

    @app.get("/api/cms/sites/{app_id}/backups")
    def backups(app_id: str, s=Depends(current_session)) -> dict:
        app_exists(app_id)
        return {"items": cms_backup.listing(backups_dir, app_id), "auto": db.get_setting(f"backup_auto:{app_id}") == "1"}

    @app.post("/api/cms/sites/{app_id}/backups")
    async def backup_create(app_id: str, s=Depends(current_session)) -> dict:
        app_exists(app_id)
        raw = await asyncio.to_thread(call, cms_backup.build, db, manager, app_id, f"by {s.username}")
        name = await asyncio.to_thread(call, cms_backup.save, backups_dir, app_id, raw)
        db.audit(s.username, "cms-backup", True, service_id=app_id, detail=name)
        return {"name": name, "size": len(raw)}

    @app.put("/api/cms/sites/{app_id}/backups/auto")
    def backup_auto(app_id: str, body: AutoBody, s=Depends(current_session)) -> dict:
        app_exists(app_id)
        db.set_setting(f"backup_auto:{app_id}", "1" if body.on else None)
        db.audit(s.username, "cms-backup-auto", True, service_id=app_id, detail="on" if body.on else "off")
        return {"auto": body.on}

    @app.post("/api/cms/sites/{app_id}/backups/upload")
    async def backup_upload(app_id: str, request: Request, s=Depends(current_session)) -> dict:
        """A backup made elsewhere (or downloaded earlier): kept in the list, restored from there."""
        app_exists(app_id)
        data = bytearray()
        async for chunk in request.stream():
            data += chunk
            if len(data) > cms_backup.MAX_TOTAL:
                raise HTTPException(413, "backup larger than 80 MB")
        manifest, _, _ = await asyncio.to_thread(call, cms_backup.read, bytes(data))
        if manifest.get("app_id") != app_id:
            raise HTTPException(400, f"this backup is of another site ({manifest.get('app_id')})")
        name = await asyncio.to_thread(call, cms_backup.save, backups_dir, app_id, bytes(data))
        db.audit(s.username, "cms-backup-upload", True, service_id=app_id, detail=name)
        return {"name": name}

    @app.get("/api/cms/sites/{app_id}/backups/{name}")
    def backup_download(app_id: str, name: str, s=Depends(current_session)) -> FileResponse:
        app_exists(app_id)
        path = call(cms_backup.path_of, backups_dir, app_id, name)
        return FileResponse(path, media_type="application/zip", filename=f"{app_id}-{name}")

    @app.delete("/api/cms/sites/{app_id}/backups/{name}")
    def backup_delete(app_id: str, name: str, s=Depends(current_session)) -> dict:
        app_exists(app_id)
        call(cms_backup.path_of, backups_dir, app_id, name).unlink(missing_ok=True)
        db.audit(s.username, "cms-backup-delete", True, service_id=app_id, detail=name)
        return {"ok": True}

    @app.post("/api/cms/sites/{app_id}/backups/{name}/restore")
    async def backup_restore(app_id: str, name: str, body: RestoreBody, s=Depends(current_session)) -> dict:
        """Put a backup back. The site as it is now is saved first, so a restore can itself be undone."""
        app_exists(app_id)
        if not (body.data or body.content):
            raise HTTPException(400, "choose what to restore")
        path = call(cms_backup.path_of, backups_dir, app_id, name)
        manifest, data, files = await asyncio.to_thread(call, cms_backup.read, path.read_bytes())
        if manifest.get("app_id") != app_id:
            raise HTTPException(400, f"this backup is of another site ({manifest.get('app_id')})")
        files = call(cms_backup.checked_files, files)
        safety = await asyncio.to_thread(call, cms_backup.build, db, manager, app_id, "before a restore")
        kept = await asyncio.to_thread(cms_backup.save, backups_dir, app_id, safety, False, True)
        result: dict = {"safety": kept, "rows": None, "commit": None, "files": 0}
        if body.content and files:
            restored = await asyncio.to_thread(call, manager.restore_files, app_id, files, s.username, name)
            result.update(commit=restored["commit"], files=restored["files"], skipped=restored.get("skipped", []))
        if body.data:
            result["rows"] = await asyncio.to_thread(call, cms_backup.restore_data, db, app_id, data)
            if rules is not None:  # redirects, robots.txt and sitemap come back with the data
                try:
                    await asyncio.to_thread(rules.refresh, app_id)
                except Exception:  # noqa: BLE001 - the data is restored; nginx can be refreshed from the SEO page
                    result["nginx"] = "not refreshed"
        db.audit(s.username, "cms-backup-restore", True, service_id=app_id, detail=f"{name} (safety {kept})")
        return result

    # -- search engines: redirects, robots.txt, sitemap and a look at the live site -------------------

    @app.get("/api/cms/sites/{app_id}/seo")
    async def seo_get(app_id: str, s=Depends(any_session)) -> dict:
        target = site(s, app_id, "seo")
        last = json.loads(db.get_setting(f"seo_audit:{app_id}") or "null")
        state = await asyncio.to_thread(call, rules.state, app_id) if rules else None
        if state is not None and not can(s, app_id, "publish"):
            state = {k: v for k, v in state.items() if k != "redirects"}
        collections = []
        try:
            schema, _ = await asyncio.to_thread(manager.schema, app_id)
            collections = [{"id": c["id"], "label": c["label"]} for c in schema["collections"] if c["storage"] == "git"]
        except CmsError:
            pass
        return {"domain": target["domain"], "rules": state, "audit": last, "collections": collections}

    @app.put("/api/cms/sites/{app_id}/seo/rules")
    async def seo_rules(app_id: str, body: dict, s=Depends(current_session)) -> dict:
        if db.get_app(app_id) is None or rules is None:
            raise HTTPException(404, "unknown site")
        try:
            state = await asyncio.to_thread(call, rules.put, app_id, body)
        except HTTPException as exc:
            db.audit(s.username, "cms-seo-rules", False, service_id=app_id, detail=str(exc.detail)[:500])
            raise
        except Exception as exc:  # nginx refused the file: the previous settings were kept
            db.audit(s.username, "cms-seo-rules", False, service_id=app_id, detail=str(exc)[:500])
            raise HTTPException(400, str(exc)) from None
        db.audit(s.username, "cms-seo-rules", True, service_id=app_id,
                 detail=f"{len(state['redirects'])} redirects, robots {'on' if state['robots']['enabled'] else 'off'}, "
                        f"sitemap {'on' if state['sitemap']['enabled'] else 'off'}")
        return state

    @app.post("/api/cms/sites/{app_id}/seo/optimize")
    async def seo_optimize(app_id: str, body: OptimizeBody, s=Depends(current_session)) -> dict:
        """Do what Mas can about the points of the SEO look: robots.txt and the sitemap, in one step."""
        target = app_exists(app_id)
        if rules is None or not target["domain"]:
            raise HTTPException(400, "give the site a domain first")
        fixes = [f for f in dict.fromkeys(body.fixes) if f in siterules_mod.FIXES]
        if not fixes:
            raise HTTPException(400, "nothing to optimize")
        key = f"seo_audit:{app_id}"
        last = json.loads(db.get_setting(key) or "null")
        if last is None:
            last = await asyncio.to_thread(seo_mod.audit, target["domain"], seo_fetch or seo_mod.http_fetch, target["name"])
            last["at"] = time.time()
            db.set_setting(key, json.dumps(last))
        collections: list[dict] = []
        if "sitemap" in fixes:
            try:
                collections = (await asyncio.to_thread(manager.load, app_id))["collections"]
            except CmsError:
                collections = []
        new = siterules_mod.optimized(rules.get(app_id), fixes, target["domain"], last.get("paths", []), collections)
        try:
            state = await asyncio.to_thread(call, rules.put, app_id, new)
        except HTTPException as exc:
            db.audit(s.username, "cms-seo-optimize", False, service_id=app_id, detail=str(exc.detail)[:500])
            raise
        db.audit(s.username, "cms-seo-optimize", True, service_id=app_id, detail=", ".join(fixes))
        db.set_setting(key, None)  # what it said is out of date: look again
        return {"applied": fixes, "state": state}

    seo_running: set[str] = set()

    @app.post("/api/cms/sites/{app_id}/seo/audit")
    async def seo_audit(app_id: str, s=Depends(any_session)) -> dict:
        target = site(s, app_id, "seo")
        if not target["domain"]:
            raise HTTPException(400, "give the site a domain first")
        key = f"seo_audit:{app_id}"
        last = json.loads(db.get_setting(key) or "null")
        if last and time.time() - last.get("at", 0) < 20:
            return last
        if app_id in seo_running:  # one audit of a site at a time: each one sends dozens of requests to it
            raise HTTPException(409, "an SEO audit of this site is already running")
        seo_running.add(app_id)
        try:
            fetch = seo_fetch or seo_mod.http_fetch
            result = await asyncio.to_thread(seo_mod.audit, target["domain"], fetch, target["name"])
        finally:
            seo_running.discard(app_id)
        result["at"] = time.time()
        db.set_setting(key, json.dumps(result))
        return result

    # -- private preview links ------------------------------------------------------------------

    @app.post("/api/cms/sites/{app_id}/collections/{cid}/entries/{slug}/preview")
    async def preview_link(app_id: str, cid: str, slug: str, body: PreviewBody, s=Depends(any_session)) -> dict:
        """A link that shows this entry, draft included, to someone without an account."""
        site(s, app_id, "content")
        await asyncio.to_thread(call, manager.load_entry, app_id, cid, slug)  # it exists, and the schema knows it
        token, expires = preview_mod.make(db, app_id, cid, slug, body.days, user_id=s.user_id)
        db.audit(s.username, "cms-preview", True, service_id=app_id, detail=f"{cid}/{slug} {body.days} d")
        return {"path": f"/preview/{token}", "expires_at": expires}

    @app.post("/api/cms/sites/{app_id}/preview/revoke")
    def preview_revoke(app_id: str, s=Depends(current_session)) -> dict:
        app_exists(app_id)
        preview_mod.revoke(db, app_id)
        db.audit(s.username, "cms-preview-revoke", True, service_id=app_id)
        return {"ok": True}

    @app.get("/api/cms/sites/{app_id}/search")
    async def search(app_id: str, q: str = Query(max_length=100), s=Depends(any_session)) -> list[dict]:
        """Full-text search in the pages and entries of one site (the command palette)."""
        site(s, app_id, "content")
        return await asyncio.to_thread(call, manager.search, app_id, q)

    @app.get("/api/cms/sites/{app_id}/overview")
    async def overview(app_id: str, s=Depends(any_session)) -> dict:
        if not can(s, site(s, app_id)["id"], "content"):
            return {"pages": [], "collections": []}  # nothing to edit: the menu shows the other pages only
        return await asyncio.to_thread(call, manager.overview, app_id)

    @app.get("/api/cms/sites/{app_id}/media")
    async def media(app_id: str, s=Depends(any_session)) -> dict:
        site(s, app_id, "content")
        return await asyncio.to_thread(call, manager.media, app_id)

    @app.post("/api/cms/sites/{app_id}/media")
    async def media_add(app_id: str, request: Request, folder: str = Query(max_length=300),
                        name: str = Query("image", max_length=200), s=Depends(any_session)) -> dict:
        site(s, app_id, "content", "publish")  # committed to the live branch: a drafts-only author cannot
        limit = MAX_UPLOAD_KB * 1024
        data = bytearray()
        async for chunk in request.stream():
            data += chunk
            if len(data) > limit:
                raise HTTPException(413, f"image larger than {MAX_UPLOAD_KB // 1024} MB")
        result = await asyncio.to_thread(call, manager.add_media, app_id, folder, name, bytes(data), s.username)
        db.audit(s.username, "cms-media", True, service_id=app_id, detail=f"add {result['name']}")
        return result

    @app.post("/api/cms/sites/{app_id}/media/delete")
    async def media_delete(app_id: str, body: MediaRef, s=Depends(any_session)) -> dict:
        site(s, app_id, "content", "publish")
        result = await asyncio.to_thread(call, manager.delete_media, app_id, body.value, s.username)
        db.audit(s.username, "cms-media", True, service_id=app_id, detail=f"delete {body.value.rsplit('/', 1)[-1]}")
        return result

    @app.delete("/api/cms/sites/{app_id}/collections/{cid}/entries/{slug}")
    async def delete_entry(app_id: str, cid: str, slug: str, sha: str = Query(max_length=64),
                           s=Depends(any_session)) -> dict:
        site(s, app_id, "content", "publish")
        commit_budget(s, app_id)
        try:
            result = await asyncio.to_thread(call, manager.delete_entry, app_id, cid, slug, sha, s.username)
        except HTTPException as exc:
            db.audit(s.username, "cms-delete", False, service_id=app_id, detail=f"{cid}/{slug}: {exc.detail}"[:500])
            raise
        db.audit(s.username, "cms-delete", True, service_id=app_id,
                 detail=f"{cid}/{slug} → {(result['commit'] or 'supabase')[:8]}")
        return result

    @app.post("/api/cms/sites/{app_id}/uploads")
    async def upload(app_id: str, request: Request, name: str = Query("image", max_length=200),
                     s=Depends(any_session)) -> dict:
        site(s, app_id, "content")
        limit = MAX_UPLOAD_KB * 1024
        if int(request.headers.get("content-length") or 0) > limit:
            raise HTTPException(413, f"image larger than {MAX_UPLOAD_KB // 1024} MB")
        data = bytearray()
        async for chunk in request.stream():
            data += chunk
            if len(data) > limit:
                raise HTTPException(413, f"image larger than {MAX_UPLOAD_KB // 1024} MB")
        token = await asyncio.to_thread(call, manager.stage_upload, app_id, s.user_id, name, bytes(data))
        return {"value": f"mas-upload:{token}"}

    @app.get("/api/cms/sites/{app_id}/image")
    async def image(app_id: str, src: str = Query(max_length=500), s=Depends(any_session)) -> Response:
        site(s, app_id, "content")
        data, mime = await asyncio.to_thread(call, manager.read_image, app_id, src)
        return Response(data, media_type=mime, headers={"Content-Security-Policy": "default-src 'none'",
                                                            "X-Content-Type-Options": "nosniff"})
