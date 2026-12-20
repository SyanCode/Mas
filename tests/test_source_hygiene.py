"""No invisible or bidirectional control character in the sources: a line must read as it runs ("Trojan Source")."""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
HIDDEN = re.compile("[\u200b-\u200f\u202a-\u202e\u2060-\u2064\u2066-\u2069\ufeff]")
FOLDERS = ("mas", "web/app", "web/components", "web/lib", "deploy", "tests")
SUFFIXES = {".py", ".ts", ".tsx", ".js", ".sh", ".conf", ".service", ".toml"}


def test_no_hidden_characters_in_the_sources():
    bad = []
    for folder in FOLDERS:
        for path in (ROOT / folder).rglob("*"):
            if path.suffix in SUFFIXES and path.is_file() and "node_modules" not in path.parts:
                for n, line in enumerate(path.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
                    if HIDDEN.search(line):
                        bad.append(f"{path.relative_to(ROOT)}:{n}")
    assert not bad, "invisible or direction characters (write them as \\u escapes): " + ", ".join(bad[:20])
