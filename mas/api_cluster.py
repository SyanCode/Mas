"""API routes of the cluster: the Servers page (administrators) and the calls between servers (join token)."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable

from fastapi import Depends, FastAPI, HTTPException, Query, Request
from pydantic import BaseModel, Field

from mas import __version__
from mas.balance import Balancer
from mas.cluster import PRIMARY_SETTING, Cluster, ClusterError, validate_address
from mas.clustermaint import ClusterMaintenance
from mas.clusterseal import SealMiddleware
from mas.db import Database
from mas.deploy import DeployError, Deployer, validate_app, validate_commands
from mas.envcrypt import ENV_KEY_RE
from mas.helpers import Helpers
from mas.lan import LAN_FLAG, Finder
from mas.pairing import Pairing
from mas.takeover import Takeover
from mas.vip import VirtualIp
from mas.webupdate import Updater, UpdateError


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


class SearchBody(BaseModel):
    address: str | None = Field(default=None, max_length=64)


class JoinBody(BaseModel):
    address: str = Field(max_length=64)
    port: int = Field(default=7070, ge=1, le=65535)
    spread: bool = True
    takeover: bool = False


class PairBody(BaseModel):
    name: str = Field(max_length=60)
    commit: str = Field(max_length=64)


class RevealBody(BaseModel):
    pub: str = Field(max_length=64)
    nonce: str = Field(max_length=64)


class AutoBody(BaseModel):
    auto: bool


class BalanceBody(BaseModel):
    apps: list[str] | None = Field(default=None, max_length=200)  # None: every app that can
    copies: int = Field(default=1, ge=1, le=5)


class HelpersBody(BaseModel):
    enabled: bool


class OneAppBody(BaseModel):
    app: str = Field(max_length=60)


class VipBody(BaseModel):
    address: str | None = Field(default=None, max_length=64)


class RatioBody(BaseModel):
    percent: int = Field(ge=1, le=100)


class PlanBody(BaseModel):
    servers: list[int] = Field(max_length=50)


class StartBody(PlanBody):
    force: bool = False


class OneServerBody(BaseModel):
    server: int


class HandoverBody(BaseModel):
    token: str = Field(min_length=10, max_length=200)
    name: str = Field(max_length=60)
    address: str = Field(max_length=64)
    port: int = Field(ge=1, le=65535)


class CopySpec(BaseModel):
    name: str = Field(max_length=100)
    repo: str = Field(max_length=200)
    branch: str = Field(max_length=200)
    type: str = Field(max_length=20)
    build_command: str | None = Field(default=None, max_length=1000)
    start_command: str | None = Field(default=None, max_length=1000)
    root_dir: str | None = Field(default="", max_length=200)
    env: dict[str, str] = Field(default_factory=dict)
    memory_mb: int | None = Field(default=None, ge=64, le=65536)  # its limit there (None: left as it is)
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
    app.add_middleware(SealMiddleware, lookup=cluster.signing_hash, store=db.seen_before)
    vip = VirtualIp(cluster)
    takeover = Takeover(cluster, vip)
    upkeep = ClusterMaintenance(cluster, takeover.handover)
    finder, pairing = Finder(cluster), Pairing(cluster)
    balancer = Balancer(cluster)
    helpers = Helpers(cluster)
    updater = Updater(cluster.host, cluster.config, db)
    app.state.vip, app.state.takeover, app.state.upkeep = vip, takeover, upkeep
    app.state.finder, app.state.pairing = finder, pairing
    app.state.balancer, app.state.helpers = balancer, helpers

    def joined(server_id: int, options: dict) -> list[str]:
        """The choices made when adding the server, applied once it is in."""
        cluster.set_standby(server_id, bool(options.get("takeover")))
        if options.get("takeover"):
            cluster.set_auto_takeover(True)
        return cluster.spread_all(server_id) if options.get("spread") else []

    pairing.on_joined = joined

    def call(fn, *args):
        try:
            return fn(*args)
        except ClusterError as exc:
            raise HTTPException(400, str(exc)) from None

    def peer(request: Request) -> dict:
        """Another Mas holding a join token of this server."""
        sealed = request.headers.get("x-mas-peer")  # only mas.clusterseal sets it, after checking the signature
        if cluster.is_former_token(sealed):  # the primary this server replaced is back: told so, and nothing else
            raise HTTPException(401, {"superseded_by": cluster.name()})
        found = cluster.check_sealed(sealed)  # a join token sent in clear (Mas before sealed calls) is refused
        if found is None:
            raise HTTPException(401, "invalid cluster token")
        try:
            cluster.accept_primary(request.headers.get("x-mas-primary"))
        except ClusterError as exc:
            raise HTTPException(409, str(exc)) from None
        return found

    app.state.peer = peer  # for the routes of other files the main server calls (mas.api_builds)

    if current_session is not None:  # an agent has no dashboard: only the calls of the primary server
        # -- the Servers page ---------------------------------------------------------

        @app.get("/api/cluster")
        async def overview(s=Depends(current_session)) -> dict:
            def read() -> dict:
                shown = cluster.overview(s.role == "admin" and s.token_id is None)
                driver = cluster.driven_by()
                ready = takeover.status() if driver or cluster.stored_state() else cluster.takeover_ready()
                return {**shown, "driven_by": driver, "superseded": cluster.superseded(),
                        "takeover": {"auto": cluster.auto_takeover(), **ready}, "vip": vip.status(),
                        "min_servers": upkeep.min_ratio()}
            return await asyncio.to_thread(read)

        # -- servers of the network that are not in the cluster yet ------------------

        def found_here() -> dict:
            return {"discoverable": cluster.config.cluster_discoverable, "found": finder.available(),
                    "requests": pairing.requests(), "joins": sorted(pairing.joins.values(), key=lambda j: -j["at"]),
                    "searched_at": round(finder.at) or None, "driven_by": cluster.driven_by(),
                    "superseded": cluster.superseded()}

        @app.get("/api/cluster/discovery")
        async def discovery(_=Depends(current_session)) -> dict:
            return await asyncio.to_thread(found_here)

        @app.post("/api/cluster/discovery")
        async def search(body: SearchBody, _=Depends(current_session)) -> dict:
            address = call(validate_address, body.address) if (body.address or "").strip() else None

            def look() -> dict:
                hits = finder.look(deep=True, address=address)
                if address and not any(h["address"] == address for h in hits):
                    raise ClusterError(f"no Mas answers at {address}. On that server, run: sudo mas cluster open")
                return found_here()
            return await asyncio.to_thread(call, look)

        @app.post("/api/cluster/joins")
        async def ask_to_join(body: JoinBody, s=Depends(current_session)) -> dict:
            join = await asyncio.to_thread(call, pairing.ask, body.address, body.port,
                                           {"spread": body.spread, "takeover": body.takeover}, s.username)
            db.audit(s.username, "pair-ask", True, detail=f"{join['name']} ({join['address']})")
            return join

        @app.get("/api/cluster/joins/{join_id}")
        def join_state(join_id: str, _=Depends(current_session)) -> dict:
            found = pairing.joins.get(join_id)
            if found is None:
                raise HTTPException(404, "unknown request")
            return found

        @app.post("/api/cluster/requests/{request_id}/accept")
        async def accept_request(request_id: str, s=Depends(current_session)) -> dict:
            return await asyncio.to_thread(call, pairing.accept, request_id, s.username)

        @app.delete("/api/cluster/requests/{request_id}")
        def refuse_request(request_id: str, s=Depends(current_session)) -> dict:
            pairing.refuse(request_id, s.username)
            return {"ok": True}

        # -- a server that goes down, on its own or for maintenance ------------------

        @app.put("/api/cluster/takeover")
        def set_takeover(body: AutoBody, s=Depends(current_session)) -> dict:
            cluster.set_auto_takeover(body.auto)
            db.audit(s.username, "cluster-auto-takeover", True, detail=str(body.auto))
            return {"auto": body.auto}

        @app.put("/api/cluster/vip")
        async def set_vip(body: VipBody, s=Depends(current_session)) -> dict:
            status = await asyncio.to_thread(call, vip.set, (body.address or "").strip() or None)
            db.audit(s.username, "cluster-vip", True, detail=body.address or "none")
            return {"vip": status}

        # The same address for API tokens (MCP), with less power: the first choice only. Changing or removing it cuts
        # every site whose port forwards point at it, so that stays with a person (PUT /api/cluster/vip).

        @app.get("/api/floating-address")
        async def floating_address(suggest: bool = False, _=Depends(current_session)) -> dict:
            def read() -> dict:
                status = vip.status()
                return {"vip": status, "server": vip.network(), "ports_on_own_address_only": vip.own_ports(),
                        "suggested": vip.suggest() if suggest and status is None else None}
            return await asyncio.to_thread(call, read)

        @app.post("/api/floating-address")
        async def first_floating_address(body: VipBody, s=Depends(current_session)) -> dict:
            wanted, current = (body.address or "").strip(), vip.address()
            if not wanted:
                raise HTTPException(422, "address is required")
            if current and current != wanted:
                raise HTTPException(409, f"the floating address is already {current}: changing it would cut what points "
                                         "at it, so a person does it (Servers page, or sudo mas cluster vip)")
            if cluster.driven_by() or cluster.superseded():
                raise HTTPException(409, "another server leads this cluster: set the address there")
            status = await asyncio.to_thread(call, vip.set, wanted)
            db.audit(s.username, "cluster-vip", True, detail=wanted)
            return {"vip": status, "server": await asyncio.to_thread(vip.network),
                    "ports_on_own_address_only": await asyncio.to_thread(vip.own_ports)}

        @app.put("/api/cluster/min-servers")
        def set_min_servers(body: RatioBody, s=Depends(current_session)) -> dict:
            call(upkeep.set_min_ratio, body.percent, s.username)
            return {"percent": upkeep.min_ratio()}

        @app.get("/api/cluster/what-if")
        async def what_if(_=Depends(current_session)) -> dict:
            return {"servers": await asyncio.to_thread(call, upkeep.what_if)}

        @app.post("/api/cluster/maintenance/plan")
        async def plan_maintenance(body: PlanBody, _=Depends(current_session)) -> dict:
            return await asyncio.to_thread(call, upkeep.plan, body.servers)

        @app.post("/api/cluster/maintenance/start")
        async def start_maintenance(body: StartBody, s=Depends(current_session)) -> dict:
            done = await asyncio.to_thread(call, upkeep.start, body.servers, body.force, s.username)
            successor = done.get("successor")
            return {"notes": [*(done.get("warnings") or []), *(done.get("notes") or [])],
                    "handed_to": successor["name"] if successor else None}

        @app.post("/api/cluster/maintenance/end")
        async def end_maintenance(body: OneServerBody, s=Depends(current_session)) -> dict:
            done = await asyncio.to_thread(call, upkeep.end, body.server, s.username)
            return {"notes": done["notes"]}

        @app.post("/api/cluster/handover")
        async def hand_over(body: OneServerBody, s=Depends(current_session)) -> dict:
            target = db.get_cluster_server(body.server)
            if target is None:
                raise HTTPException(404, "unknown server")
            done = await asyncio.to_thread(call, takeover.handover, body.server, s.username)
            return {"notes": done.get("notes") or [], "handed_to": target["name"]}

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

        # Spreading the apps, open to API tokens (MCP) with less power than the route below: only the apps the rules of
        # mas.balance find safe, only on servers a person joined, and no variables to a server that may not take over.

        @app.get("/api/balance")
        async def balance_plan(copies: int = Query(default=1, ge=1, le=5), _=Depends(current_session)) -> dict:
            return await asyncio.to_thread(call, balancer.plan, copies)

        @app.post("/api/balance")
        async def balance(body: BalanceBody, s=Depends(current_session)) -> dict:
            return await asyncio.to_thread(call, balancer.apply, body.apps, body.copies, s.username)

        @app.post("/api/balance/stop")
        async def balance_stop(body: OneAppBody, s=Depends(current_session)) -> dict:
            return await asyncio.to_thread(call, balancer.stop, body.app, s.username)

        # The helper an app declares in its mas.json (mas.helpers): open to API tokens, since it only goes to servers a
        # person joined and never receives the variables of the app.

        def with_helpers(app_id: str) -> dict:
            target = db.get_app(app_id)
            if target is None or target["mode"] != "managed" or target.get("replica_of"):
                raise HTTPException(404, "unknown app")
            return target

        @app.get("/api/apps/{app_id}/helpers")
        def app_helpers(app_id: str, _=Depends(current_session)) -> dict:
            return helpers.status(with_helpers(app_id))

        @app.put("/api/apps/{app_id}/helpers")
        def turn_helpers(app_id: str, body: HelpersBody, s=Depends(current_session)) -> dict:
            return helpers.turn(with_helpers(app_id), body.enabled, s.username)

        @app.put("/api/apps/{app_id}/cluster")
        async def app_servers(app_id: str, body: AppServersBody, deploy: bool = True, s=Depends(current_session)) -> dict:
            target = db.get_app(app_id)
            if target is None:
                raise HTTPException(404, "unknown app")
            notes = await asyncio.to_thread(call, cluster.set_app_servers, target, body.servers)
            db.audit(s.username, "app-cluster", True, detail=f"{app_id}: servers {body.servers or 'none'}")
            rid = deployer.enqueue(app_id, "manual", s.username) if deploy else None
            return {"notes": notes, "release_id": rid}

    # -- another Mas asking to drive this one (mas.pairing) -----------------------------
    # Only through the private door (mas.lan), never through nginx: the internet cannot ask.

    def private_door(request: Request) -> str:
        if not request.scope.get(LAN_FLAG):
            raise HTTPException(404, "not found")
        return request.client.host if request.client else ""

    @app.post("/api/cluster/pair")
    def pair_open(body: PairBody, request: Request, client: str = Depends(private_door)) -> dict:
        local = (request.scope.get("server") or (None,))[0]
        return call(pairing.open, body.name, body.commit, client, local)

    @app.post("/api/cluster/pair/{request_id}")
    def pair_reveal(request_id: str, body: RevealBody, _: str = Depends(private_door)) -> dict:
        call(pairing.reveal, request_id, body.pub, body.nonce)
        return {"ok": True}

    @app.get("/api/cluster/pair/{request_id}")
    def pair_result(request_id: str, _: str = Depends(private_door)) -> dict:
        return pairing.result(request_id)

    # -- calls from the Mas that drives this server -------------------------------------

    @app.post("/api/cluster/takeover")
    async def take_the_lead(body: HandoverBody, who=Depends(peer)) -> dict:
        """The primary hands its role over (a maintenance): its administrator asked for it there."""
        return await asyncio.to_thread(call, takeover.accept_handover, body.model_dump())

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

    @app.post("/api/cluster/update")
    def update_here(_=Depends(peer)) -> dict:
        """The primary updates the whole cluster: this server runs its own ``mas self-update``, from the official
        repository. Nothing in the call says what to install."""
        actor = f"primary server {db.get_setting(PRIMARY_SETTING) or ''}".strip()
        try:
            started = updater.start(actor)
        except UpdateError as exc:
            db.audit(actor, "mas-update", False, detail=str(exc)[:500])
            raise HTTPException(409, str(exc)) from None
        db.audit(actor, "mas-update", True, detail=f"from {__version__}")
        return started

    @app.get("/api/cluster/update")
    def update_progress_here(_=Depends(peer)) -> dict:
        return updater.progress()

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
