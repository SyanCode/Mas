"""API routes of the cluster: the Servers page (administrators) and the calls between servers (join token)."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable

from fastapi import Depends, FastAPI, HTTPException, Request
from pydantic import BaseModel, Field

from mas.cluster import PRIMARY_SETTING, Cluster, ClusterError
from mas.clusterseal import SealMiddleware
from mas.db import Database
from mas.deploy import DeployError, Deployer, validate_app, validate_commands
from mas.envcrypt import ENV_KEY_RE


class SelfBody(BaseModel):
    name: str | None = Field(default=None, max_length=60)
    address: str | None = Field(default=None, max_length=64)


class TokenBody(BaseModel):
    name: str = Field(default="cluster", max_length=60)


class ServerBody(BaseModel):
    url: str = Field(max_length=300)
    token: str = Field(min_length=10, max_length=200)


class FixBody(BaseModel):
    action: str = Field(max_length=40)
    target: str = Field(max_length=200)


class StandbyBody(BaseModel):
    standby: bool


class AppServersBody(BaseModel):
    servers: list[int] = Field(default_factory=list, max_length=20)


class CopySpec(BaseModel):
    name: str = Field(max_length=100)
    repo: str = Field(max_length=200)
    branch: str = Field(max_length=200)
    type: str = Field(max_length=20)
    build_command: str | None = Field(default=None, max_length=1000)
    start_command: str | None = Field(default=None, max_length=1000)
    root_dir: str | None = Field(default="", max_length=200)
    env: dict[str, str] = Field(default_factory=dict)
    git_host: str | None = Field(default=None, max_length=300)  # the GitLab the code comes from (None: GitHub)


class CopyBody(BaseModel):
    leader: str = Field(max_length=60)
    spec: CopySpec
    sha: str = Field(pattern=r"^[0-9a-f]{40}$")
    git_token: str = Field(min_length=10, max_length=400)
    message: str | None = Field(default=None, max_length=500)
    author: str | None = Field(default=None, max_length=200)


def register(app: FastAPI, *, db: Database, current_session: Callable | None, cluster: Cluster,
             deployer: Deployer) -> None:
    # Calls from the primary are signed and encrypted (mas.clusterseal): the token never crosses the network.
    app.add_middleware(SealMiddleware, lookup=db.cluster_token_hash, store=db.seen_before)

    def call(fn, *args):
        try:
            return fn(*args)
        except ClusterError as exc:
            raise HTTPException(400, str(exc)) from None

    def peer(request: Request) -> dict:
        """Another Mas holding a join token of this server."""
        sealed = request.headers.get("x-mas-peer")  # only mas.clusterseal sets it, after checking the signature
        found = cluster.check_sealed(sealed)  # a join token sent in clear (Mas before sealed calls) is refused
        if found is None:
            raise HTTPException(401, "invalid cluster token")
        try:
            cluster.accept_primary(request.headers.get("x-mas-primary"))
        except ClusterError as exc:
            raise HTTPException(409, str(exc)) from None
        return found

    if current_session is not None:  # an agent has no dashboard: only the calls of the primary server
        # -- the Servers page ---------------------------------------------------------

        @app.get("/api/cluster")
        async def overview(s=Depends(current_session)) -> dict:
            return await asyncio.to_thread(cluster.overview, s.role == "admin" and s.token_id is None)

        @app.get("/api/cluster/traffic")
        async def traffic(_=Depends(current_session)) -> dict:
            """Requests per app and per backend, for the cluster map (refreshed every few seconds)."""
            return await asyncio.to_thread(cluster.traffic)

        @app.put("/api/cluster/self")
        def configure(body: SelfBody, s=Depends(current_session)) -> dict:
            call(cluster.configure, body.name, body.address)
            db.audit(s.username, "cluster-self", True, detail=f"{cluster.name()} · {cluster.address() or 'no address'}")
            return {"name": cluster.name(), "address": cluster.address()}

        @app.post("/api/cluster/tokens")
        def create_token(body: TokenBody, s=Depends(current_session)) -> dict:
            token = cluster.create_token(body.name)
            db.audit(s.username, "cluster-token", True, detail=body.name)
            return {"token": token}

        @app.delete("/api/cluster/tokens/{token_id}")
        def delete_token(token_id: int, s=Depends(current_session)) -> dict:
            db.delete_cluster_token(token_id)
            db.audit(s.username, "cluster-token-delete", True, detail=str(token_id))
            return {"ok": True}

        @app.post("/api/cluster/servers")
        async def add_server(body: ServerBody, s=Depends(current_session)) -> dict:
            added = await asyncio.to_thread(call, cluster.add_server, body.url, body.token)
            db.audit(s.username, "cluster-join", True, detail=f"{added['name']} ({body.url})")
            return added

        @app.delete("/api/cluster/servers/{server_id}")
        async def remove_server(server_id: int, s=Depends(current_session)) -> dict:
            notes = await asyncio.to_thread(call, cluster.remove_server, server_id)
            db.audit(s.username, "cluster-leave", True, detail="; ".join(notes)[:500] or str(server_id))
            return {"notes": notes}

        @app.post("/api/cluster/servers/{server_id}/fix")
        async def fix_server(server_id: int, body: FixBody, s=Depends(current_session)) -> dict:
            """Apply on another server a fix its health summary offers (never a dangerous one)."""
            result = await asyncio.to_thread(call, cluster.fix_on, server_id, body.action, body.target)
            db.audit(s.username, f"cluster-fix-{body.action}", result["ok"], detail=f"{server_id}: {body.target}"[:500])
            return result

        @app.put("/api/cluster/servers/{server_id}/standby")
        async def standby(server_id: int, body: StandbyBody, s=Depends(current_session)) -> dict:
            """Whether this server receives the state (every secret) to take over if this one is lost."""
            await asyncio.to_thread(call, cluster.set_standby, server_id, body.standby)
            db.audit(s.username, "cluster-standby", True, detail=f"{server_id}: {body.standby}")
            return {"ok": True}

        @app.put("/api/apps/{app_id}/cluster")
        async def app_servers(app_id: str, body: AppServersBody, deploy: bool = True, s=Depends(current_session)) -> dict:
            target = db.get_app(app_id)
            if target is None:
                raise HTTPException(404, "unknown app")
            notes = await asyncio.to_thread(call, cluster.set_app_servers, target, body.servers)
            db.audit(s.username, "app-cluster", True, detail=f"{app_id}: servers {body.servers or 'none'}")
            rid = deployer.enqueue(app_id, "manual", s.username) if deploy else None
            return {"notes": notes, "release_id": rid}

    # -- calls from the Mas that drives this server -------------------------------------

    @app.post("/api/cluster/tokens/rotate")
    def rotate_token(who=Depends(peer)) -> dict:
        """A new join token for the primary (the one it signed this call with stops at its first use)."""
        token = cluster.rotate_token(who)
        db.audit(f"cluster:{who['name']}", "cluster-token-rotate", True, detail=who["name"])
        return {"token": token}

    @app.get("/api/cluster/self")
    def self_info(_=Depends(peer)) -> dict:
        return cluster.info()

    @app.post("/api/cluster/fix")
    async def fix_here(body: FixBody, _=Depends(peer)) -> dict:
        # the name the primary signs its calls with (accept_primary keeps it), as in "primary server web-1"
        actor = f"primary server {db.get_setting(PRIMARY_SETTING) or ''}".strip()
        return await asyncio.to_thread(call, cluster.fix_here, body.action, body.target, actor)

    @app.put("/api/cluster/state")
    async def receive_state(request: Request, _=Depends(peer)) -> dict:
        """What this server needs to become the primary if the current one is lost (kept encrypted)."""
        body = await request.body()
        if len(body) > 5 * 1024 * 1024:
            raise HTTPException(413, "state too large")
        try:
            state = json.loads(body)
        except ValueError:
            raise HTTPException(400, "invalid state") from None
        if not isinstance(state, dict) or not isinstance(state.get("apps"), list):
            raise HTTPException(400, "invalid state")
        try:
            await asyncio.to_thread(cluster.store_state, state)
        except ClusterError as exc:
            raise HTTPException(400, str(exc)) from None
        return {"ok": True}

    @app.put("/api/cluster/copies/{app_id}")
    def put_copy(app_id: str, body: CopyBody, who=Depends(peer)) -> dict:
        try:
            validate_app(app_id, body.spec.repo, body.spec.branch, None, body.spec.type)
            validate_commands(body.spec.build_command, body.spec.start_command, (body.spec.root_dir or "").strip("/"))
            bad = [k for k, v in body.spec.env.items() if not ENV_KEY_RE.fullmatch(k) or "\n" in v or "\r" in v]
            if bad:
                raise DeployError(f"invalid variables: {', '.join(repr(k) for k in bad[:5])}")
        except DeployError as exc:
            raise HTTPException(400, str(exc)) from None
        started = call(cluster.put_copy, app_id, body.model_dump())
        db.audit(f"cluster:{who['name']}", "cluster-copy", True, service_id=app_id,
                 detail=f"{body.spec.repo}@{body.sha[:7]} for {body.leader}")
        return started

    @app.get("/api/cluster/copies/{app_id}/releases/{release_id}")
    def copy_release(app_id: str, release_id: int, _=Depends(peer)) -> dict:
        return call(cluster.copy_release, app_id, release_id)

    @app.delete("/api/cluster/copies/{app_id}")
    def delete_copy(app_id: str, who=Depends(peer)) -> dict:
        done = call(cluster.delete_copy, app_id)
        db.audit(f"cluster:{who['name']}", "cluster-copy-delete", True, service_id=app_id, detail="; ".join(done)[:500])
        return {"done": done}
