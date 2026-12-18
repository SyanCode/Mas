"""Which old backups to delete: never only "the N most recent".

Keeping only the N newest lets a burst of manual backups (a script, an agent with an API token, a nervous click)
push out every backup of the previous nights in a few minutes. Here the N newest are kept *and* the newest backup
of each of the N most recent days, so last week's copies survive whatever happens today.
"""

from __future__ import annotations

import re

_DAY = re.compile(r"(\d{8})-\d{6}")


def to_prune(names: list[str], keep: int) -> list[str]:
    """The names to delete among backup names stamped ``YYYYmmdd-HHMMSS`` (any order)."""
    if keep <= 0:
        return []
    stamped = sorted((n for n in names if _DAY.search(n)), key=lambda n: _DAY.search(n).group(0), reverse=True)
    kept = set(stamped[:keep])
    days: list[str] = []
    for name in stamped:  # newest first: the first one seen for a day is that day's newest
        day = _DAY.search(name).group(1)
        if day not in days:
            days.append(day)
            if len(days) <= keep:
                kept.add(name)
    return [n for n in stamped if n not in kept]
