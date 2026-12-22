"""The dashboard's Content-Security-Policy without 'unsafe-inline' for scripts.

The static export of Next.js puts its bootstrap in inline scripts; instead of allowing every inline script (an
injected one included), the policy lists the SHA-256 of the ones the build holds. They are read from the built
pages once per build, for the page served only: the hashes of every page together made a header too big for
nginx's default buffer (502 Bad Gateway). When they cannot be read, or the header would still be too big, the former
policy stays.
"""

from __future__ import annotations

import base64
import hashlib
import re
from pathlib import Path

BASE = ("default-src 'self'; script-src 'self'{scripts}; style-src 'self' 'unsafe-inline'; "
        "img-src 'self' data:; connect-src 'self'; frame-ancestors 'self'; base-uri 'self'; "
        "form-action 'self' https://github.com")  # GitHub App manifest form
LOOSE = BASE.format(scripts=" 'unsafe-inline'")
MAX_HASHES = 300
MAX_LENGTH = 2500  # bytes: nginx's default proxy buffer (4 KB) holds every header of the answer, cookies included
_INLINE = re.compile(rb"<script(?![^>]*\bsrc\s*=)[^>]*>(.*?)</script\s*>", re.S | re.I)
_cache: dict[str, tuple[int, str]] = {}


def script_hashes(web_dir: Path) -> list[str] | None:
    found: set[str] = set()
    try:
        for page in web_dir.rglob("*.html"):
            for m in _INLINE.finditer(page.read_bytes()):
                found.add("'sha256-" + base64.b64encode(hashlib.sha256(m.group(1)).digest()).decode() + "'")
    except OSError:
        return None
    return sorted(found)


def page_file(web_dir: Path, path: str) -> Path | None:
    """The HTML file of the static export served for this address (trailingSlash export: /apps/ → apps/index.html)."""
    parts = [p for p in path.split("/") if p]
    if any(p in (".", "..") or "\\" in p for p in parts):
        return None
    base = web_dir.joinpath(*parts) if parts else web_dir
    for candidate in (base / "index.html", base.with_name(base.name + ".html") if parts else None,
                      web_dir / "404.html"):
        if candidate is not None and candidate.is_file():
            return candidate
    return None


def _build(hashes: list[str] | None) -> str:
    if not hashes or len(hashes) > MAX_HASHES:
        return LOOSE
    value = BASE.format(scripts=" " + " ".join(hashes))
    return LOOSE if len(value) > MAX_LENGTH else value


def policy(web_dir: Path | None, path: str | None = None) -> str:
    """The policy for a page of the dashboard (every page of the build when path is None), computed again when the
    build changes (its index.html)."""
    if web_dir is None:
        return LOOSE
    try:
        stamp = (web_dir / "index.html").stat().st_mtime_ns
    except OSError:
        return LOOSE
    page = page_file(web_dir, path) if path is not None else None
    key = f"{web_dir}\0{page or ''}"
    cached = _cache.get(key)
    if cached and cached[0] == stamp:
        return cached[1]
    if page is not None:
        try:
            hashes = sorted({"'sha256-" + base64.b64encode(hashlib.sha256(m.group(1)).digest()).decode() + "'"
                             for m in _INLINE.finditer(page.read_bytes())})
        except OSError:
            hashes = None
    else:
        hashes = script_hashes(web_dir)
    value = _build(hashes)
    if len(_cache) > 512:
        _cache.clear()
    _cache[key] = (stamp, value)
    return value
