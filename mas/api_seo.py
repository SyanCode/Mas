"""API routes of the SEO engine: Google Search Console and Bing Webmaster Tools, the sites, what to do for each."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable

from fastapi import Depends, FastAPI, HTTPException
from pydantic import BaseModel, Field

from mas.db import Database
from mas.searchengines import SearchError
from mas.seoengine import ENGINES, EXT, MAX_TARGETS, SeoEngine, SeoError


class GoogleBody(BaseModel):
    key: str = Field(max_length=10000)
    owner: str = Field(default="", max_length=260)


class BingBody(BaseModel):
    key: str = Field(max_length=200)


class IndexNowBody(BaseModel):
    enabled: bool


class ExternalBody(BaseModel):
    domain: str = Field(max_length=300)


class ConnectBody(BaseModel):
    engine: str = Field(max_length=10)


class SiteBody(BaseModel):
    brand: str | None = Field(default=None, max_length=100)
    targets: list[str] | None = Field(default=None, max_length=MAX_TARGETS * 2)
    enabled: bool | None = None


def register(app: FastAPI, *, db: Database, engine: SeoEngine, any_session: Callable, current_session: Callable) -> None:

    def call(fn, *args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except SeoError as exc:
            raise HTTPException(400, str(exc)) from None
        except SearchError as exc:
            raise HTTPException(502 if exc.status == 429 or exc.status >= 500 else 400, str(exc)) from None

    async def run(s, action: str, key: str | None, fn, *args, **kwargs):
        """In a thread (the engines are far away), with its line in the audit log."""
        try:
            result = await asyncio.to_thread(call, fn, *args, **kwargs)
        except HTTPException as exc:
            db.audit(s.username, action, False, service_id=key, detail=str(exc.detail)[:300])
            raise
        db.audit(s.username, action, True, service_id=key)
        return result

    def allowed(s, key: str) -> None:
        """An administrator, or an account of this site that may see its SEO."""
        if s.role == "admin" or (not key.startswith(EXT) and "seo" in (db.site_perms(s.user_id, s.role, key) or [])):
            return
        raise HTTPException(404, "unknown site")

    def shown(s, key: str) -> dict:
        view = call(engine.view, key)
        if s.role != "admin":  # a client reads the figures of the site, not the accounts behind them
            view["status"] = {e: bool(view["status"][e]) for e in ENGINES}
            view["engines"] = {e: {"state": v["state"]} if v else None for e, v in view["engines"].items()}
        return view

    @app.get("/api/seo")
    def overview(_=Depends(current_session)) -> dict:
        sites = []
        for site in engine.sites():
            st, data, audit = engine.site_state(site["key"]), engine.data(site["key"]), engine.audit_of(site["key"])
            google = data.get("google") or {}
            index = [p for p in google.get("index", []) if p.get("indexed") is not None]
            advice = engine.advice(site, st, data, audit) if site["enabled"] else []
            sites.append({**site, "brand": st.get("brand", ""), "targets": st.get("targets", []),
                          "engines": {e: (st.get(e) or {}).get("state") for e in ENGINES},
                          "score": (audit or {}).get("score"), "at": data.get("at"),
                          "clicks": google.get("totals", {}).get("clicks"), "impressions": google.get("totals", {}).get("impressions"),
                          "bing_clicks": (data.get("bing") or {}).get("totals", {}).get("clicks"),
                          "indexed": sum(bool(p["indexed"]) for p in index) if index else None, "inspected": len(index),
                          "todo": sum(a["level"] != "info" for a in advice)})
        return {"engines": engine.status(), "sites": sites}

    @app.put("/api/seo/engines/google")
    async def google_connect(body: GoogleBody, s=Depends(current_session)) -> dict:
        return await run(s, "seo-google-connect", None, engine.set_google, body.key, body.owner)

    @app.put("/api/seo/engines/bing")
    async def bing_connect(body: BingBody, s=Depends(current_session)) -> dict:
        return await run(s, "seo-bing-connect", None, engine.set_bing, body.key)

    @app.put("/api/seo/engines/indexnow")
    async def indexnow_set(body: IndexNowBody, s=Depends(current_session)) -> dict:
        try:
            await run(s, "seo-indexnow", None, engine.set_indexnow, body.enabled)
        except HTTPException:
            raise
        except Exception as exc:  # nginx refused the files: the previous ones are back
            raise HTTPException(400, str(exc)[:500]) from None
        return {"enabled": body.enabled}

    @app.delete("/api/seo/engines/{name}")
    async def engine_forget(name: str, s=Depends(current_session)) -> dict:
        if name not in ENGINES or not await run(s, f"seo-{name}-disconnect", None, engine.forget, name):
            raise HTTPException(404, "not connected")
        return {"ok": True}

    @app.post("/api/seo/external")
    async def external_add(body: ExternalBody, s=Depends(current_session)) -> dict:
        return {"key": await run(s, "seo-site-add", body.domain[:100], engine.add_external, body.domain)}

    @app.delete("/api/seo/external/{domain}")
    async def external_remove(domain: str, s=Depends(current_session)) -> dict:
        if not await run(s, "seo-site-remove", domain[:100], engine.remove_external, domain):
            raise HTTPException(404, "unknown site")
        return {"ok": True}

    @app.get("/api/seo/sites/{key}")
    async def site_get(key: str, s=Depends(any_session)) -> dict:
        allowed(s, key)
        return await asyncio.to_thread(shown, s, key)

    @app.put("/api/seo/sites/{key}")
    async def site_put(key: str, body: SiteBody, s=Depends(current_session)) -> dict:
        await run(s, "seo-site", key, engine.configure, key, brand=body.brand, targets=body.targets, enabled=body.enabled)
        return await asyncio.to_thread(shown, s, key)

    @app.post("/api/seo/sites/{key}/refresh")
    async def site_refresh(key: str, s=Depends(any_session)) -> dict:
        allowed(s, key)
        if time.time() - (engine.data(key).get("at") or 0) > 60:  # each look asks the site and the engines dozens of times
            await run(s, "seo-refresh", key, engine.refresh, key)
        return await asyncio.to_thread(shown, s, key)

    @app.post("/api/seo/sites/{key}/connect")
    async def site_connect(key: str, body: ConnectBody, s=Depends(current_session)) -> dict:
        return await run(s, "seo-connect", key, engine.connect, key, body.engine)

    @app.post("/api/seo/sites/{key}/boost")
    async def site_boost(key: str, s=Depends(current_session)) -> dict:
        """Everything Mas can do for this site by itself, step by step; one that fails does not stop the others."""
        steps = await run(s, "seo-boost", key, engine.boost, key)
        return {"steps": steps, "site": await asyncio.to_thread(shown, s, key)}
