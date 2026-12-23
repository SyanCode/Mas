"""A cap on request bodies, before any route reads them.

Starlette keeps a whole body in memory when a route (or a JSON model) reads it, and uvicorn sets no limit. The
dashboard sits behind nginx, which already refuses large bodies; an agent of a cluster listens on its private
address without nginx, and anyone on that network could send gigabytes before the token is even checked.

Routes that read their body as a stream and count it themselves (hosted files, CMS uploads, webhooks) are listed
in ``exempt``. A body whose Content-Length is too large is refused at once; a chunked one is cut off when it
passes the limit.
"""

from __future__ import annotations

import json
import re

DEFAULT_LIMIT = 16 * 1024 * 1024
AGENT_LIMIT = 8 * 1024 * 1024
STREAMED = re.compile(r"^/api/(shares/[^/]+/content|cms/sites/[^/]+/(media|uploads|backups/upload)|github/webhook"
                      r"|gitlab/webhook)$")


# Routes open to anyone, whose bodies are a few hundred bytes (a goal, a cookie choice, a sign-in, a password form):
# capped much lower, so a stranger cannot make Mas hold 16 MB per request before anything is checked.
PUBLIC_LIMIT = 64 * 1024
PUBLIC_SMALL = re.compile(r"^/(t/[ek]|d/[^/]+|api/(login(/passkey(/options)?)?|signup|cluster/pair(/[0-9a-f]{32})?))$")


class TooLarge(Exception):
    pass


class BodyLimit:
    def __init__(self, app, limit: int = DEFAULT_LIMIT, exempt: re.Pattern | None = None,
                 small: re.Pattern | None = PUBLIC_SMALL):
        self.app, self.default, self.exempt, self.small = app, limit, exempt, small

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or (self.exempt is not None and self.exempt.match(scope.get("path", ""))):
            await self.app(scope, receive, send)
            return
        limit = self.default
        if self.small is not None and self.small.match(scope.get("path", "")):
            limit = min(limit, PUBLIC_LIMIT)
        for name, value in scope.get("headers", []):
            if name == b"content-length":
                try:
                    if int(value) > limit:
                        await self._refuse(send)
                        return
                except ValueError:
                    await self._refuse(send, 400, "invalid Content-Length")
                    return
        received = 0
        over = started = False

        async def limited_receive():
            nonlocal received, over
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > limit:
                    over = True
                    raise TooLarge
            return message

        async def tracking_send(message):
            nonlocal started
            if over:  # whatever the route made of the cut (FastAPI answers 400 to a body it could not read): 413
                if message["type"] == "http.response.start" and not started:
                    started = True
                    await self._refuse(send)
                return
            if message["type"] == "http.response.start":
                started = True
            await send(message)

        try:
            await self.app(scope, limited_receive, tracking_send)
        except Exception:  # TooLarge, alone or inside the ExceptionGroup of a middleware's task group
            if not over:
                raise
            if not started:
                await self._refuse(send)

    async def _refuse(self, send, status: int = 413, detail: str = "request body too large") -> None:
        body = json.dumps({"detail": detail}).encode()
        await send({"type": "http.response.start", "status": status,
                    "headers": [(b"content-type", b"application/json"), (b"content-length", str(len(body)).encode()),
                                (b"connection", b"close")]})
        await send({"type": "http.response.body", "body": body})
