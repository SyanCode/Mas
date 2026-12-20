"""Guard of the public webhook routes (GitHub, GitLab): they are open to anyone, so reading a body costs nothing to
the sender and up to 25 MB of memory to Mas.

- a request without a signature is refused before its body is read;
- an address that sent too many invalid signatures is refused before its body is read, for a while;
- only a few bodies are read at the same time (the others are asked to come back: GitHub and GitLab retry).
"""

from __future__ import annotations

from fastapi import HTTPException, Request

from mas.auth import RateLimiter

MAX_WEBHOOK_BYTES = 25 * 1024 * 1024  # GitHub's maximum webhook payload size
MAX_READING = 6  # bodies read at once: 150 MB at most
FAILS = 20  # invalid signatures per address...
FAIL_WINDOW = 10 * 60  # ... in this window


class WebhookGuard:
    def __init__(self) -> None:
        self.fails = RateLimiter(max_hits=FAILS, window_seconds=FAIL_WINDOW, evict=True)
        self.reading = 0  # only changed on the event loop: no lock needed

    async def read(self, request: Request, ip: str, signature: str | None, limit: int = MAX_WEBHOOK_BYTES) -> bytes:
        if not signature:
            raise HTTPException(401, "missing signature")
        if self.fails.blocked(ip):
            raise HTTPException(429, "too many invalid signatures from this address", headers={"Retry-After": "600"})
        if self.reading >= MAX_READING:
            raise HTTPException(503, "busy, retry later", headers={"Retry-After": "30"})
        self.reading += 1
        try:
            # Do not trust Content-Length: chunked requests can omit it or lie.
            body = bytearray()
            async for chunk in request.stream():
                body.extend(chunk)
                if len(body) > limit:
                    raise HTTPException(413, "webhook payload too large")
            return bytes(body)
        finally:
            self.reading -= 1

    def failed(self, ip: str) -> None:
        self.fails.hit(ip)
