"""API routes of the resources of the apps: limits, sleep, autoscale, advice, and the wake-up of nginx."""

from __future__ import annotations

import asyncio
import threading
from collections.abc import Callable

from fastapi import Depends, FastAPI, HTTPException
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field

from mas import templates
from mas.db import Database
from mas.deploy import Deployer, DeployError, app_instances
from mas.resources import ResourceError, Resources, dumps, validate_resources


class AutoscaleBody(BaseModel):
    min: int = Field(ge=1, le=16)
    max: int = Field(ge=1, le=16)


class AutoBody(BaseModel):
    enabled: bool
    shrink: bool | None = None  # also lower limits far too wide and cap heavy containers


class ContainerMemoryBody(BaseModel):
    memory_mb: int = Field(ge=64, le=65536)


class ResourcesBody(BaseModel):
    memory_mb: int | None = Field(default=None, ge=0, le=65536)
    sleep_after_min: int | None = Field(default=None, ge=0, le=10080)
    autoscale: AutoscaleBody | None = None


def register(app: FastAPI, *, db: Database, current_session: Callable, deployer: Deployer,
             resources: Resources, containers: Callable[[], list[dict]] = lambda: []) -> None:
    usage_containers = containers
    from pathlib import PurePosixPath

    from mas.diskusage import DiskUsage

    def labels() -> dict:
        apps_dir = deployer.config.apps_dir.rstrip("/")
        stacks = str(PurePosixPath(apps_dir).parent / "stacks")
        out = {apps_dir: "Sites deployed by Mas (their releases)", stacks: "Ready-made services of Mas (their data)",
               str(PurePosixPath(apps_dir).parent): "Mas: sites and services"}
        for a in db.list_apps():
            if a.get("mode") == "stack":
                out[f"{stacks}/{a['id']}"] = ("Service {id}: its data", {"id": a["id"]})
            elif a.get("mode") == "managed":
                out[f"{apps_dir}/{a['id']}"] = ("Site {id}: its last {n} releases (each deploy removes older ones)",
                                                {"id": a["id"], "n": deployer.config.keep_releases})
        return out

    def deeper() -> list[str]:
        apps_dir = deployer.config.apps_dir.rstrip("/")
        return [apps_dir, str(PurePosixPath(apps_dir).parent / "stacks")]

    disk = DiskUsage(deployer.host, labels, deeper)
    app.state.disk_usage = disk

    @app.get("/api/disk/usage")
    async def disk_usage(refresh: bool = False, s=Depends(current_session)) -> dict:
        if refresh and (s.token_id is not None or s.role != "admin"):  # du reads the whole disk: an admin starts it
            raise HTTPException(403, "an administrator measures the disk from the dashboard")
        try:
            return await asyncio.to_thread(disk.get, refresh) or {"tree": None}
        except RuntimeError as exc:
            raise HTTPException(409 if "already" in str(exc) else 502, str(exc)) from None

    def find(app_id: str) -> dict:
        target = db.get_app(app_id)
        if target is None:
            raise HTTPException(404, "unknown app")
        return target

    @app.get("/api/resources/auto")
    def get_auto(_=Depends(current_session)) -> dict:
        return {"enabled": resources.auto_enabled(), "shrink": resources.shrink_enabled()}

    @app.put("/api/resources/auto")
    def put_auto(body: AutoBody, s=Depends(current_session)) -> dict:
        """Economy mode: the safe advice (memory limits, sleep of quiet apps) applied by itself every two hours;
        with ``shrink``, also the limits far too wide lowered and the heavy containers capped."""
        resources.set_auto(body.enabled, body.shrink)
        db.set_setting("resources_auto_at", None)  # the first look happens at the next minute
        detail = ("on" if body.enabled else "off") + ("" if body.shrink is None else f", shrink {'on' if body.shrink else 'off'}")
        db.audit(s.username, "resources-auto", True, detail=detail)
        return {"enabled": body.enabled, "shrink": resources.shrink_enabled()}

    @app.put("/api/containers/{name}/memory")
    def container_memory(name: str, body: ContainerMemoryBody, s=Depends(current_session)) -> dict:
        """A memory limit on a running Docker container (docker update: at once, no restart)."""
        known = {c["name"] for c in usage_containers()}
        if name not in known:
            raise HTTPException(404, "no running container with that name")
        try:
            ok = resources.limit_container(name, body.memory_mb)
        except ResourceError as exc:
            raise HTTPException(400, str(exc)) from None
        db.audit(s.username, "container-memory", ok, service_id=f"docker-{name}", detail=f"{body.memory_mb} MB")
        if not ok:
            raise HTTPException(502, "docker update failed (see the journal of Mas)")
        return {"ok": True, "name": name, "memory_mb": body.memory_mb}

    @app.get("/api/apps/{app_id}/resources")
    async def get_resources(app_id: str, _=Depends(current_session)) -> dict:
        target = find(app_id)
        status = resources.status(target)
        status["memory_now_mb"] = await asyncio.to_thread(resources.memory_mb, target)
        status["advice"] = await asyncio.to_thread(resources.advice, target)
        return status

    @app.put("/api/apps/{app_id}/resources")
    def put_resources(app_id: str, body: ResourcesBody, s=Depends(current_session)) -> dict:
        target = find(app_id)
        try:
            value = validate_resources(body.memory_mb, body.sleep_after_min,
                                       body.autoscale.model_dump() if body.autoscale else None)
        except ResourceError as exc:
            raise HTTPException(400, str(exc)) from None
        db.update_app(app_id, resources=dumps(value))
        db.audit(s.username, "app-resources", True, service_id=app_id, detail=dumps(value) or "none")

        def apply() -> None:  # units and nginx site of the live release, then the instance count
            try:
                deployer.apply_resources(app_id, resources._log(app_id))
                auto = value.get("autoscale")
                current = len(app_instances(db.get_app(app_id)))
                if auto and not auto["min"] <= current <= auto["max"]:
                    deployer.scale(app_id, max(auto["min"], min(auto["max"], current)), resources._log(app_id))
            except DeployError as exc:
                db.audit("resources", "app-resources", False, service_id=app_id, detail=str(exc)[:500])

        threading.Thread(target=apply, daemon=True, name=f"mas-resources-{app_id}").start()
        return resources.status(db.get_app(app_id))

    # nginx found no backend for an app that sleeps: start it and answer a page that refreshes until it is up
    @app.api_route("/api/wake/{app_id}", methods=["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
                   include_in_schema=False)
    async def wake(app_id: str) -> HTMLResponse:
        woke = await asyncio.to_thread(resources.wake, app_id)
        page = templates.status_page("waking" if woke else "deploying")
        return HTMLResponse(page, status_code=503, headers={"Retry-After": "2", "Cache-Control": "no-store"})
