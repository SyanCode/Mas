"""Routes of the file sharing (see mas.shares): administration under /api/shares, public pages under /d/<id>."""

from __future__ import annotations

import asyncio
import re
import shutil
import time
from collections.abc import Callable

from fastapi import Depends, FastAPI, Form, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse
from pydantic import BaseModel, Field

from mas import auth, shares
from mas.db import Database

# Whatever the file is, the browser downloads it and never renders it, and nothing it holds can run.
FILE_HEADERS = {"X-Content-Type-Options": "nosniff", "Content-Security-Policy": "default-src 'none'; sandbox",
                "Cache-Control": "no-store", "X-Robots-Tag": "noindex, nofollow", "Referrer-Policy": "no-referrer"}
PAGE_HEADERS = {"Cache-Control": "no-store", "X-Robots-Tag": "noindex, nofollow", "Referrer-Policy": "no-referrer"}


class ShareBody(BaseModel):
    name: str = Field(min_length=1, max_length=shares.MAX_NAME)
    size: int = Field(ge=1)
    password: str | None = Field(default=None, max_length=200)
    expires_hours: int | None = Field(default=None, ge=1, le=shares.MAX_EXPIRES_HOURS)
    max_downloads: int | None = Field(default=None, ge=1, le=shares.MAX_DOWNLOADS)


class ShareChange(BaseModel):
    password: str | None = Field(default=None, max_length=200)
    remove_password: bool = False
    expires_hours: int | None = Field(default=None, ge=1, le=shares.MAX_EXPIRES_HOURS)
    no_expiry: bool = False
    max_downloads: int | None = Field(default=None, ge=1, le=shares.MAX_DOWNLOADS)
    no_limit: bool = False



RESUME_WINDOW = 86400  # a download resumed within a day is the same download
RESUME_RE = re.compile(r"bytes=(\d+)-(\d*)", re.IGNORECASE)


def resumed(header: str) -> bool:
    """A Range that continues a download: one range starting after the first byte. Anything else (a suffix range,
    several ranges, a start written 00) can serve the whole file, so it uses up a download."""
    m = RESUME_RE.fullmatch(header.replace(" ", ""))
    return bool(m) and int(m.group(1)) > 0

def resumed_range(header: str, size: int) -> int | None:
    """Bytes a resuming Range asks for, or None when it is not a resume."""
    m = RESUME_RE.fullmatch(header.replace(" ", ""))
    if not m or int(m.group(1)) <= 0:
        return None
    end = min(int(m.group(2)), size - 1) if m.group(2) else size - 1
    return max(0, end - int(m.group(1)) + 1)


CHECK_EVERY = 64 * 1024 * 1024  # bytes between two looks at the free disk space during an upload

def register(app: FastAPI, *, db: Database, current_session: Callable, client_ip: Callable) -> None:
    limiter = auth.RateLimiter(max_hits=8, window_seconds=600)  # wrong passwords per address and share
    # Wrong passwords per share, from every address together: guesses spread over many addresses stop too.
    share_limiter = auth.RateLimiter(max_hits=50, window_seconds=3600)
    LOCKED = "Too many wrong passwords for this link: it is locked for an hour."
    # "address|share" -> (when that address began a counted download, bytes it may still resume for free)
    started: dict[str, tuple[float, int]] = {}
    uploading: set[str] = set()  # shares whose file is arriving: a second upload would write into the same .part

    def public(share_id: str):
        row = shares._raw(db, share_id)
        return row if shares.alive(row) else None

    def gone() -> HTMLResponse:
        return HTMLResponse(shares.GONE_PAGE, status_code=404, headers=PAGE_HEADERS)

    def payload(item: dict) -> dict:
        return {**item, "url_path": f"/d/{item['id']}"}

    # -- administration ------------------------------------------------------------------------

    @app.get("/api/shares")
    def list_shares(_=Depends(current_session)) -> dict:
        free = shutil.disk_usage(shares._existing(shares.folder(db))).free
        return {"shares": [payload(s) for s in shares.listing(db)], "free": max(0, free - shares.RESERVE)}

    @app.post("/api/shares")
    def create_share(body: ShareBody, s=Depends(current_session)) -> dict:
        """Announce a file; its bytes follow with PUT /api/shares/<id>/content."""
        try:
            item = shares.create(db, s.username, body.name, body.size, body.password or None, body.expires_hours,
                                 body.max_downloads)
        except shares.ShareError as exc:
            raise HTTPException(400, str(exc)) from None
        db.audit(s.username, "share-create", True, detail=f"{item['name']} ({item['size']} bytes)")
        return payload(item)

    @app.put("/api/shares/{share_id}/content")
    async def upload(share_id: str, request: Request, s=Depends(current_session)) -> dict:
        """The file, as the raw body: written to disk as it arrives."""
        row = shares._raw(db, share_id)
        if row is None:
            raise HTTPException(404, "unknown share")
        if row["ready"]:
            raise HTTPException(409, "this share already has its file")
        if share_id in uploading:
            raise HTTPException(409, "this file is already being uploaded")
        uploading.add(share_id)
        try:
            return await _receive(share_id, row, request, s)
        finally:
            uploading.discard(share_id)

    async def _receive(share_id: str, row, request: Request, s) -> dict:
        part = shares.file_path(db, share_id).with_suffix(".part")
        part.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        # Free space was checked when the share was announced, but other uploads (or anything else) may have used it
        # since: checked again now, and as the bytes come, so the reserve Mas and the apps need is never eaten.
        def free() -> int:
            return shutil.disk_usage(part.parent).free

        if row["size"] > free() - shares.RESERVE:
            raise HTTPException(507, "not enough free disk space anymore")
        received, checked = 0, 0
        out = await asyncio.to_thread(part.open, "wb")
        try:
            await asyncio.to_thread(part.chmod, 0o600)
            async for chunk in request.stream():
                received += len(chunk)
                if received > row["size"]:
                    raise HTTPException(413, "more bytes than announced")
                if received - checked >= CHECK_EVERY:
                    checked = received
                    if await asyncio.to_thread(free) - len(chunk) < shares.RESERVE:
                        raise HTTPException(507, "the disk is nearly full: upload stopped")
                await asyncio.to_thread(out.write, chunk)
        except HTTPException:
            out.close()
            part.unlink(missing_ok=True)
            raise
        except Exception:  # connection dropped: nothing worth keeping, the person starts again
            out.close()
            part.unlink(missing_ok=True)
            raise HTTPException(400, "upload interrupted") from None
        out.close()
        try:
            item = shares.finish_upload(db, share_id, part, received)
        except shares.ShareError as exc:
            raise HTTPException(400, str(exc)) from None
        db.audit(s.username, "share-upload", True, detail=f"{item['name']} ({item['size']} bytes)")
        return payload(item)

    @app.patch("/api/shares/{share_id}")
    def change_share(share_id: str, body: ShareChange, s=Depends(current_session)) -> dict:
        try:
            item = shares.update(db, share_id, **body.model_dump())
        except shares.ShareError as exc:
            raise HTTPException(404 if "unknown" in str(exc) else 400, str(exc)) from None
        db.audit(s.username, "share-update", True, detail=item["name"])
        return payload(item)

    @app.delete("/api/shares/{share_id}")
    def delete_share(share_id: str, s=Depends(current_session)) -> dict:
        item = shares.get(db, share_id)
        if item is None or not shares.delete(db, share_id):
            raise HTTPException(404, "unknown share")
        db.audit(s.username, "share-delete", True, detail=item["name"])
        return {"ok": True}

    # -- public pages: the link ----------------------------------------------------------------

    @app.get("/d/{share_id}", include_in_schema=False)
    def download_page(share_id: str) -> Response:
        row = public(share_id)
        if row is None:
            return gone()
        return HTMLResponse(shares.page(row), headers=PAGE_HEADERS)

    @app.post("/d/{share_id}", include_in_schema=False)
    def unlock(share_id: str, request: Request, password: str = Form("", max_length=200)) -> Response:
        """The password form: the right one leads to the file through a link signed for an hour."""
        row = public(share_id)
        if row is None:
            return gone()
        key = f"{client_ip(request)}|{share_id}"
        if limiter.blocked(key):
            return HTMLResponse(shares.page(row, error="Too many attempts. Try again in a few minutes."),
                                status_code=429, headers={**PAGE_HEADERS, "Retry-After": "600"})
        if share_limiter.blocked(share_id):
            return HTMLResponse(shares.page(row, error=LOCKED), status_code=429,
                                headers={**PAGE_HEADERS, "Retry-After": "3600"})
        if not row["password_hash"]:
            return RedirectResponse(f"/d/{share_id}", status_code=303)
        if not shares.check_password(row, password):
            limiter.hit(key)
            share_limiter.hit(share_id)
            return HTMLResponse(shares.page(row, error="Wrong password."), status_code=403, headers=PAGE_HEADERS)
        # The page it answers carries the signed link: GET, so that it can be refreshed, copied, resumed.
        return HTMLResponse(shares.page(row, token=shares.make_link_token(db, row)), headers=PAGE_HEADERS)

    @app.api_route("/d/{share_id}/file", methods=["GET", "HEAD"], include_in_schema=False)
    def download(share_id: str, request: Request, t: str = Query("", max_length=200)) -> Response:
        row = public(share_id)
        if row is None:
            return Response("This link has expired or does not exist.", status_code=404, media_type="text/plain",
                            headers=FILE_HEADERS)
        if row["password_hash"]:
            key = f"{client_ip(request)}|{share_id}"
            allowed = bool(t) and shares.check_link_token(db, row, t)
            if not allowed:
                supplied = shares.basic_password(request.headers.get("authorization", ""))
                if supplied is not None:
                    if limiter.blocked(key) or share_limiter.blocked(share_id):
                        return Response("Too many attempts.", status_code=429, media_type="text/plain",
                                        headers={**FILE_HEADERS, "Retry-After": "600"})
                    allowed = shares.check_password(row, supplied)
                    if not allowed:
                        limiter.hit(key)
                        share_limiter.hit(share_id)
            if not allowed:
                return Response("Password required.", status_code=401, media_type="text/plain",
                                headers={**FILE_HEADERS, "WWW-Authenticate": 'Basic realm="download", charset="UTF-8"'})
        path = shares.file_path(db, share_id)
        if not path.is_file():
            return Response("This link has expired or does not exist.", status_code=404, media_type="text/plain",
                            headers=FILE_HEADERS)
        # A HEAD, and a resumed download (a range after the first byte) from an address that began a counted
        # download of this file in the last day, do not use one up, for at most the file's size in bytes: "bytes=1-"
        # alone fetches all but one byte, as often as anyone likes.
        now, who, size = time.time(), f"{client_ip(request)}|{share_id}", path.stat().st_size
        rng = resumed_range(request.headers.get("range", ""), size)
        if request.headers.get("if-range") is not None:
            rng = None  # an If-Range that does not match gets the whole file: a new download, counted
        when, credit = started.get(who, (0.0, 0))
        resume = rng is not None and now - when < RESUME_WINDOW and credit >= rng
        if request.method == "GET" and resume:
            started[who] = (when, credit - rng)
        elif request.method == "GET":
            if not shares.count_download(db, share_id):
                return Response("This link has expired or does not exist.", status_code=404, media_type="text/plain",
                                headers=FILE_HEADERS)
            if len(started) >= 10_000:  # bounded: forget the oldest half
                for k in sorted(started, key=lambda k: started[k][0])[:5_000]:
                    del started[k]
            started[who] = (now, size)
        return FileResponse(path, media_type="application/octet-stream", filename=row["name"],
                            content_disposition_type="attachment", headers=FILE_HEADERS)
