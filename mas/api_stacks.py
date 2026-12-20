"""API routes of the ready-made services (mail server, Minecraft…): catalog, creation, controls."""

from __future__ import annotations

import asyncio
import re
from collections.abc import Callable

from fastapi import Depends, FastAPI, HTTPException
from pydantic import BaseModel, Field

from mas import addons
from mas.db import Database
from mas.stack_backups import STACK_ID_RE, BackupError, StackBackups
from mas.stacks import TEMPLATES, StackError, StackManager, masked_options


class CreateStack(BaseModel):
    template: str = Field(max_length=40)
    id: str = Field(max_length=24)
    domain: str | None = Field(default=None, max_length=253)
    options: dict = Field(default_factory=dict)
    ports: dict[str, int] = Field(default_factory=dict)


class UpdateStack(BaseModel):
    options: dict = Field(default_factory=dict)
    ports: dict[str, int] = Field(default_factory=dict)
    domain: str | None = Field(default=None, max_length=253)  # move the service to another address
    replace_service: str | None = Field(default=None, max_length=200)  # a detected site it takes over


class ActionBody(BaseModel):
    values: dict = Field(default_factory=dict)



# Actions that hand over mail or a connection of Mas: forwarding an address elsewhere (password-reset mails),
# importing mailboxes from another server, connecting a GitLab as the one Mas uses, creating a mailbox (its password
# reads hostmaster@ or admin@: certificate validation, password resets). A person does them.
PERSON_ACTIONS = {"add-alias", "import-poste", "connect", "add-mailbox",
                  "add-file",  # a .jar runs in the Minecraft server, next to its RCON password
                  "register"}  # a GitLab Runner registered with a glrt- token of any GitLab project
# A GitLab Runner holds the Docker socket of this server (root here) and runs the CI jobs of whoever owns the project it
# is registered to: a person puts one on this server, never an API token.
# SXN Mail is built from source at a version given here, and gets every mailbox and the certificate's key.
PERSON_TEMPLATES = {"gitlab-runner", "sxnmail"}

def register(app: FastAPI, *, db: Database, current_session: Callable, manager: StackManager,
             backups: StackBackups) -> None:

    def call(fn, *args):
        try:
            return fn(*args)
        except (StackError, BackupError) as exc:
            raise HTTPException(400, str(exc)) from None

    def stack_app(app_id: str) -> dict:
        target = db.get_app(app_id)
        if target is None or target["mode"] != "stack":
            raise HTTPException(404, f"unknown service {app_id}")
        return target

    @app.get("/api/stacks/templates")
    def templates(_=Depends(current_session)) -> list[dict]:
        return [t.public() for t in TEMPLATES.values()]

    @app.post("/api/stacks")
    async def create(body: CreateStack, s=Depends(current_session)) -> dict:
        # The backups of a removed service of the same name stay on disk: a new service (perhaps another image)
        # must not be able to restore them and read the old data. They are kept aside, out of its reach.
        if body.template in PERSON_TEMPLATES and s.token_id is not None:
            raise HTTPException(403, f"{body.template} is created in the dashboard, not with an API token")
        if not STACK_ID_RE.fullmatch(body.id.strip()):  # before anything touches the disk under that name
            raise HTTPException(400, "name: 2-24 characters, lowercase letters, digits and -, starting with a letter")
        if db.get_app(body.id.strip()) is None:
            await asyncio.to_thread(backups.retire, body.id.strip())
        return await asyncio.to_thread(call, manager.create, body.template, body.id.strip(), body.options,
                                       body.ports, body.domain, s.username)

    @app.get("/api/apps/{app_id}/stack")
    async def info(app_id: str, s=Depends(current_session)) -> dict:
        stack_app(app_id)
        data = await asyncio.to_thread(call, manager.info, app_id)
        if s.role != "admin" or s.token_id:  # a read-only account or an API token never reads a password or token
            data["rows"] = [{**r, "value": "", "hidden": True} if r.get("secret") else r for r in data.get("rows", [])]
            data["options"] = masked_options(data.get("options") or {})
        return data

    @app.put("/api/apps/{app_id}/stack")
    async def update(app_id: str, body: UpdateStack, s=Depends(current_session)) -> dict:
        stack_app(app_id)
        return {"release_id": await asyncio.to_thread(call, manager.update, app_id, body.options, body.ports,
                                                      s.username, body.domain, body.replace_service,
                                                      s.role != "admin" or s.token_id is not None)}

    @app.get("/api/apps/{app_id}/stack/logs")
    async def logs(app_id: str, _=Depends(current_session)) -> dict:
        stack_app(app_id)
        return {"text": await asyncio.to_thread(call, manager.logs, app_id)}

    @app.post("/api/apps/{app_id}/stack/actions/{action}")
    async def action(app_id: str, action: str, body: ActionBody, s=Depends(current_session)) -> dict:
        stack_app(app_id)
        if action in PERSON_ACTIONS and s.token_id is not None:
            raise HTTPException(403, f"{action} is done in the dashboard, not with an API token")
        try:
            output = await asyncio.to_thread(call, manager.action, app_id, action, body.values)
        except HTTPException as exc:
            db.audit(s.username, f"stack-{action}", False, service_id=app_id, detail=str(exc.detail)[:300])
            raise
        db.audit(s.username, f"stack-{action}", True, service_id=app_id)
        return {"output": output}

    # -- mods and plugins: search and what is selected ------------------------------------

    def minecraft(app_id: str) -> dict:
        target = stack_app(app_id)
        template, spec = manager.template_of(target)
        if template.id != "minecraft":
            raise HTTPException(404, "not a Minecraft server")
        return spec.get("options", {})

    @app.get("/api/apps/{app_id}/stack/addons/search")
    async def addon_search(app_id: str, q: str = "", source: str = "modrinth", _=Depends(current_session)) -> dict:
        options = minecraft(app_id)
        q = q.strip()
        version = str(options.get("version") or "")
        try:
            if source == "spiget":
                hits = await asyncio.to_thread(addons.search_spiget, q)
            elif source == "modrinth":
                hits = await asyncio.to_thread(addons.search_modrinth, q, options.get("server_type", ""), version)
            else:
                raise HTTPException(400, "unknown source")
        except addons.AddonError as exc:
            raise HTTPException(400, str(exc)) from None
        return {"hits": hits, "server_type": options.get("server_type"), "version": version}

    @app.get("/api/apps/{app_id}/stack/addons")
    async def addon_selected(app_id: str, _=Depends(current_session)) -> dict:
        options = minecraft(app_id)
        words = lambda text: [w for w in re.split(r"[\s,]+", text or "") if w]  # noqa: E731
        return {"server_type": options.get("server_type"), "version": options.get("version") or "LATEST",
                "searchable": addons.supports_search(options.get("server_type", "")),
                "selected": await asyncio.to_thread(addons.describe, words(options.get("modrinth", "")),
                                                    words(options.get("spiget", "")))}

    # -- backups (before /stack/{op}, which would take "backups" for an action) --------

    @app.get("/api/apps/{app_id}/stack/backups")
    def list_backups(app_id: str, _=Depends(current_session)) -> dict:
        stack_app(app_id)
        return {"backups": backups.list(app_id), "job": backups.jobs.get(app_id), "folder": str(backups.dir(app_id)),
                "keep": backups.keep}

    @app.post("/api/apps/{app_id}/stack/backups")
    def backup_now(app_id: str, s=Depends(current_session)) -> dict:
        stack_app(app_id)
        return {"job": call(backups.start, app_id, "backup", s.username)}

    @app.post("/api/apps/{app_id}/stack/backups/{name}/restore")
    def restore(app_id: str, name: str, s=Depends(current_session)) -> dict:
        stack_app(app_id)
        return {"job": call(backups.start, app_id, "restore", s.username, name)}

    @app.post("/api/apps/{app_id}/stack/backups/{name}/verify")
    def verify_backup(app_id: str, name: str, s=Depends(current_session)) -> dict:
        """Read the backup back as a restore would, without touching the service."""
        stack_app(app_id)
        return {"job": call(backups.start, app_id, "verify", s.username, name)}

    @app.post("/api/apps/{app_id}/stack/{op}")
    async def control(app_id: str, op: str, s=Depends(current_session)) -> dict:
        stack_app(app_id)
        output = await asyncio.to_thread(call, manager.control, app_id, op)
        db.audit(s.username, f"stack-{op}", True, service_id=app_id)
        return {"ok": True, "output": output}
