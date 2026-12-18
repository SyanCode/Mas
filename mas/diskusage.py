"""What takes room on the disk: the biggest folders of the root filesystem, three levels down, measured with ``du``.

``du -x`` stays on the disk holding ``/`` (no /proc, no other mounts), and runs once on demand (it reads every
folder: a minute on a large disk), its answer kept 10 minutes. Each folder says what it is when Mas knows (the
releases of an app, the data of a service, backups, logs, the container engine…) and whether the cleanup of the
Health page frees it.
"""

from __future__ import annotations

import threading
import time
from pathlib import PurePosixPath

from mas.host import Host

DEPTH = 3
SHOWN = 8  # children shown under a folder
MIN_SHARE = 0.01  # a folder under 1% of what is used is not worth a line
KEEP_SECONDS = 600

KNOWN = {
    "/var/log": "System and web server logs",
    "/var/log/journal": "System journal (the cleanup keeps 30 days, 200 MB at most)",
    "/var/cache/apt": "Package cache (the cleanup empties it)",
    "/var/cache/dnf": "Package cache (the cleanup empties it)",
    "/var/cache/yum": "Package cache (the cleanup empties it)",
    "/var/cache/pacman": "Package cache (the cleanup empties it)",
    "/var/cache/zypp": "Package cache (the cleanup empties it)",
    "/var/cache/apk": "Package cache (the cleanup empties it)",
    "/var/lib/docker": "Docker: images, containers and volumes (the cleanup removes untagged images and build cache)",
    "/var/lib/containers": "Podman: images and containers (the cleanup removes untagged images)",
    "/var/lib/mysql": "MySQL / MariaDB databases",
    "/var/lib/postgresql": "PostgreSQL databases",
    "/var/lib/pgsql": "PostgreSQL databases",
    "/var/lib/mas": "Mas: its database and backups",
    "/var/lib/mas/backups": "Backups made by Mas",
    "/var/www": "Web sites outside Mas",
    "/home": "Users' folders",
    "/root": "Root's folder",
    "/usr": "Installed programs",
    "/opt": "Programs installed by hand",
    "/tmp": "Temporary files",
    "/swapfile": "Swap file",
}


def parse(output: str, root: str = "/") -> dict[str, int]:
    """``du -k`` lines → {path: bytes}."""
    sizes: dict[str, int] = {}
    for line in output.splitlines():
        size, _, path = line.partition("\t")
        if not size.strip().isdigit() or not path.startswith("/"):
            continue
        sizes[path.rstrip("/") or "/"] = int(size) * 1024
    return sizes


def tree(sizes: dict[str, int], labels: dict[str, str], root: str = "/") -> dict:
    total = sizes.get(root, 0)

    def node(path: str, level: int) -> dict:
        label = labels.get(path)
        out = {"path": path, "bytes": sizes.get(path, 0), "label": label[0] if isinstance(label, tuple) else label}
        if isinstance(label, tuple):  # (text with {placeholders}, their values): the dashboard translates the text
            out["params"] = label[1]
        # as deep as du measured: three levels, and one more under the folders of Mas (each site, each service)
        parent = PurePosixPath(path)
        kids = sorted((p for p in sizes if p != path and PurePosixPath(p).parent == parent
                       and sizes[p] >= total * MIN_SHARE), key=lambda p: -sizes[p])[:SHOWN]
        if kids:
            out["children"] = [node(p, level + 1) for p in kids]
        return out

    return node(root, 0)


class DiskUsage:
    def __init__(self, host: Host, labels=None, deeper=None) -> None:
        self.host = host
        self.labels = labels or (lambda: {})  # {path: what it is}, from what Mas runs
        self.deeper = deeper or (lambda: [])  # folders measured one level further (each site, each service)
        self._lock = threading.Lock()
        self._last: dict | None = None

    def get(self, refresh: bool = False) -> dict | None:
        if not refresh:
            return self._last
        if not self._lock.acquire(blocking=False):
            raise RuntimeError("a measure is already running")
        try:
            start = time.time()
            res = self.host.run(["du", "-x", "-k", "-d", str(DEPTH), str(self.host.real("/"))], timeout=300)
            if res is None:
                raise RuntimeError("du is missing or took more than 5 minutes")
            base = str(self.host.real("/")).rstrip("/")
            sizes = {}
            for path, size in parse(res.stdout).items():  # paths as the server sees them (tests: a fixture root)
                inside = path[len(base):] if base and path.startswith(base) else path
                sizes[inside or "/"] = size
            for folder in self.deeper():
                if not self.host.is_dir(folder):
                    continue
                more = self.host.run(["du", "-x", "-k", "-d", "1", str(self.host.real(folder))], timeout=120)
                for path, size in parse(more.stdout if more is not None else "").items():
                    inside = path[len(base):] if base and path.startswith(base) else path
                    sizes.setdefault(inside or "/", size)
            if "/" not in sizes:
                raise RuntimeError((res.stderr or "du answered nothing").strip()[-300:])
            labels = {**KNOWN, **self.labels()}
            self._last = {"tree": tree(sizes, labels), "measured_at": int(start), "seconds": round(time.time() - start, 1),
                          "partial": not res.ok}  # some folders could not be read: their size is missing
            return self._last
        finally:
            self._lock.release()
