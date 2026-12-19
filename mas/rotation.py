"""Which old backups to delete: never only "the N most recent".

Keeping only the N newest lets a burst of manual backups (a script, an agent with an API token, a nervous click)
push out every backup of the previous nights in a few minutes. Here the N newest are kept *and* the newest backup
of each of the N most recent days, so last week's copies survive whatever happens today.
"""

from __future__ import annotations

import re

_DAY = re.compile(r"(\d{8})-\d{6}")


def _stamp(name: str) -> re.Match | None:
    """The last stamp of the name: the one Mas added. A name chosen by someone (``x20250101-000000-...``) may
    hold another one before it."""
    found = list(_DAY.finditer(name))
    return found[-1] if found else None


def to_prune(names: list[str], keep: int, good: set[str] | None = None) -> list[str]:
    """The names to delete among backup names stamped ``YYYYmmdd-HHMMSS`` (any order). ``good``: those a read-back
    check found whole; the newest of them is always kept, however many damaged ones came after it."""
    if keep <= 0:
        return []
    stamped = sorted((n for n in names if _stamp(n)), key=lambda n: _stamp(n).group(0), reverse=True)
    kept = set(stamped[:keep])
    days: list[str] = []
    for name in stamped:  # newest first: the first one seen for a day is that day's newest
        day = _stamp(name).group(1)
        if day not in days:
            days.append(day)
            if len(days) <= keep:
                kept.add(name)
    if good:
        whole = next((n for n in stamped if n in good), None)
        if whole is not None:
            kept.add(whole)
    return [n for n in stamped if n not in kept]
