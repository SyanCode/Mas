"""Scheduled jobs of an app (mas.jobs): list, replace, run now."""

from __future__ import annotations

import asyncio
from collections.abc import Callable

from fastapi import Depends, FastAPI, HTTPException
from pydantic import BaseModel, Field

from mas import redact
from mas.db import Database
from mas.jobs import JobError, Jobs


class JobsBody(BaseModel):
    jobs: list[dict] = Field(default_factory=list, max_length=50)


def register(app: FastAPI, *, db: Database, current_session: Callable, jobs: Jobs) -> None:
    def managed(app_id: str) -> dict:
        found = db.get_app(app_id)
        if found is None:
            raise HTTPException(404, f"unknown app {app_id}")
        if found["mode"] != "managed" or found.get("replica_of"):
            raise HTTPException(400, "scheduled jobs are for apps Mas deploys (not adopted folders nor copies)")
        return found

    @app.get("/api/apps/{app_id}/jobs")
    def list_jobs(app_id: str, s=Depends(current_session)) -> dict:
        managed(app_id)
        view = jobs.overview(app_id)
        if s.role != "admin" or s.token_id is not None:
            # Read-only accounts and API tokens: a command may carry a key written inline (curl -H "Authorization:
            # Bearer ..."), and an output something shaped like one that is not among the app's variables.
            view["jobs"] = [{**j, "command": redact.hide_log(j["command"])} for j in view["jobs"]]
            view["runs"] = [{**r, "output": redact.hide_log(r.get("output") or "")} for r in view["runs"]]
        return view

    # Commands run with the app's variables, like its build command: a person sets them (never an API token).
    @app.put("/api/apps/{app_id}/jobs")
    def set_jobs(app_id: str, body: JobsBody, s=Depends(current_session)) -> dict:
        managed(app_id)
        if s.token_id is not None:
            raise HTTPException(403, "scheduled jobs are set from the dashboard, not with an API token")
        try:
            jobs.set_jobs(app_id, body.jobs, s.username)
        except JobError as exc:
            raise HTTPException(400, str(exc)) from None
        return jobs.overview(app_id)

    @app.post("/api/apps/{app_id}/jobs/{job_id}/run")
    async def run_job(app_id: str, job_id: str, s=Depends(current_session)) -> dict:
        target = managed(app_id)
        try:
            job = await asyncio.to_thread(jobs.run_now, target, job_id)
        except JobError as exc:
            raise HTTPException(400, str(exc)) from None
        db.audit(s.username, "job-run", True, service_id=app_id, detail=job["name"])
        return {"ok": True, "started": job["name"]}
