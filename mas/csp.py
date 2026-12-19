"""The dashboard's Content-Security-Policy without 'unsafe-inline' for scripts.

The static export of Next.js puts its bootstrap in inline scripts; instead of allowing every inline script (an
injected one included), the policy lists the SHA-256 of the ones the build holds. They are read from the built
pages once per build. When they cannot be read, or there are too many for a header, the former policy stays.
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
MAX_HASHES = 300  # about 16 KB of header: beyond, the loose policy (a header that big may be refused on the way)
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


def policy(web_dir: Path | None) -> str:
    """The policy for the dashboard's pages, computed again when the build changes (its index.html)."""
    if web_dir is None:
        return LOOSE
    try:
        stamp = (web_dir / "index.html").stat().st_mtime_ns
    except OSError:
        return LOOSE
    cached = _cache.get(str(web_dir))
    if cached and cached[0] == stamp:
        return cached[1]
    hashes = script_hashes(web_dir)
    value = LOOSE if not hashes or len(hashes) > MAX_HASHES else BASE.format(scripts=" " + " ".join(hashes))
    _cache[str(web_dir)] = (stamp, value)
    return value
