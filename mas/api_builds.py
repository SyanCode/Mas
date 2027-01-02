"""API routes of the builds (mas.builds): GitHub Actions jobs run on the servers of Mas.

Which repositories may run code here, and with what, is chosen by a person in the dashboard: API tokens read, cancel
and try again, nothing more. The ``/api/cluster/builds`` routes are for the main server only, in signed calls.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable

from fastapi import Depends, FastAPI, HTTPException, Query
from pydantic import BaseModel, Field

from mas.buildhost import BuildError, BuildHost
from mas.builds import Builds, BuildsError
from mas.db import Database


class SettingsBody(BaseModel):
    enabled: bool | None = None
    concurrency: int | None = None
    memory_mb: int | None = None
    cpus: int | None = None
    timeout_min: int | None = None
    cache: bool | None = None
    packages: list[str] | None = Field(default=None, max_length=50)
    skip: list[int] | None = Field(default=None, max_length=200)


class RepoBody(BaseModel):
    repo: str = Field(max_length=140)
    enabled: bool


class PackagesBody(BaseModel):
    packages: list[str] = Field(default_factory=list, max_length=50)


class ClearBody(BaseModel):
    repo: str | None = Field(default=None, max_length=140)


class StartBody(PackagesBody):
    repo: str = Field(max_length=140)
    jit: str = Field(max_length=65536)
    memory_mb: int
    cpus: float
    cache: bool = True


def register_host(app: FastAPI, *, here: BuildHost, peer: Callable) -> None:
    """What the main server asks of this one. Agents have these routes and no other of this file."""
    async def call(fn, *args, **kw):
        try:
            return await asyncio.to_thread(fn, *args, **kw)
        except BuildError as exc:
            raise HTTPException(400, str(exc)) from None

    @app.post("/api/cluster/builds/check")
    async def check(body: PackagesBody, _=Depends(peer)) -> dict:
        return await call(here.check, body.packages)

    @app.post("/api/cluster/builds/prepare")
    async def prepare(body: PackagesBody, _=Depends(peer)) -> dict:
        await call(here.prepare, body.packages)
        return {"ok": True}

    @app.post("/api/cluster/builds/clear")
    async def clear(body: ClearBody, _=Depends(peer)) -> dict:
        return {"removed": await call(here.clear_caches, body.repo)}

    @app.put("/api/cluster/builds/{name}")
    async def start(name: str, body: StartBody, _=Depends(peer)) -> dict:
        await call(here.start, name, **body.model_dump())
        return {"ok": True}

    @app.get("/api/cluster/builds/{name}")
    async def status(name: str, _=Depends(peer)) -> dict:
        return await call(here.status, name)

    @app.delete("/api/cluster/builds/{name}")
    async def stop(name: str, _=Depends(peer)) -> dict:
        await call(here.stop, name)
        return {"ok": True}


def register(app: FastAPI, *, db: Database, current_session: Callable, builds: Builds) -> None:
    async def call(fn, *args):
        try:
            return await asyncio.to_thread(fn, *args)
        except BuildsError as exc:
            raise HTTPException(400, str(exc)) from None

    @app.get("/api/builds")
    async def overview(_=Depends(current_session)) -> dict:
        return await asyncio.to_thread(builds.overview)

    @app.get("/api/builds/history")
    async def history(limit: int = Query(default=50, ge=1, le=200), _=Depends(current_session)) -> list[dict]:
        return await asyncio.to_thread(builds.history, limit)

    @app.get("/api/builds/servers")
    async def servers(_=Depends(current_session)) -> list[dict]:
        found = await asyncio.to_thread(builds.servers)
        return [{k: v for k, v in s.items() if k != "containers"} for s in found]

    @app.get("/api/builds/setup")
    async def setup(fresh: bool = False, _=Depends(current_session)) -> dict:
        return await asyncio.to_thread(builds.setup, fresh)

    @app.get("/api/builds/{build_id}/log")
    def log(build_id: int, _=Depends(current_session)) -> dict:
        row = db.get_build(build_id)
        if row is None:
            raise HTTPException(404, "unknown build")
        return {"log": row["log"] or ""}

    # Code of these repositories then runs on the servers: a person decides (API_TOKEN_FORBIDDEN in mas.auth).

    @app.put("/api/builds/settings")
    async def configure(body: SettingsBody, s=Depends(current_session)) -> dict:
        changes = {k: v for k, v in body.model_dump().items() if v is not None}
        saved = await call(builds.configure, changes)
        db.audit(s.username, "builds-settings", True, detail=", ".join(f"{k}={v}" for k, v in changes.items())[:300])
        return saved

    @app.put("/api/builds/repos")
    async def set_repo(body: RepoBody, s=Depends(current_session)) -> dict:
        known = await call(builds.set_repo, body.repo, body.enabled, s.username)
        db.audit(s.username, "builds-repo", True, detail=f"{body.repo}: {'on' if body.enabled else 'off'}")
        return {"repos": sorted(known, key=str.lower)}

    @app.post("/api/builds/cache/clear")
    async def clear_cache(s=Depends(current_session)) -> dict:
        removed = await call(builds.clear_cache)
        db.audit(s.username, "builds-cache-clear", True, detail=f"{removed} caches")
        return {"removed": removed}

    @app.post("/api/builds/{build_id}/cancel")
    async def cancel(build_id: int, s=Depends(current_session)) -> dict:
        done = await call(builds.cancel, build_id)
        db.audit(s.username, "build-cancel", True, detail=f"{done['repo']}: {done['name']}")
        return done

    @app.post("/api/builds/{build_id}/retry")
    async def retry(build_id: int, s=Depends(current_session)) -> dict:
        done = await call(builds.retry, build_id)
        db.audit(s.username, "build-retry", True, detail=f"{done['repo']}: {done['name']}")
        return done
