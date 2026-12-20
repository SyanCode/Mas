"""Daily rotation of the logs of nginx where nothing else rotates them.

Mas writes one access log per app and reads them for the statistics: without rotation they grow until the disk is
full. logrotate does it on most systems, but some have none (Chimera Linux ships no logrotate, minimal images leave
it out) or have it without a rule for /var/log/nginx. There Mas does, once a day, what the usual rule does
(``daily rotate 14 compress delaycompress missingok notifempty``, then ``nginx -s reopen``): ``x.log`` becomes
``x.log.1``, the previous ``x.log.1`` is compressed to ``x.log.2.gz``, and so on, the 15th dropped. That is the
layout mas.sitestats reads.

Without systemd, Mas's own output goes to /var/log/mas.log and each app's to /var/log/mas/<unit>.log, held open by
the running processes (``>>``): where logrotate does not cover them either, a file past 20 MB is copied to ``.1`` and
emptied in place (``copytruncate``), 4 copies kept.

On some systems the folder belongs to nginx's user: a link is never followed (it is moved or removed as a link,
never read), and only regular files are compressed, opened without following links.
"""

from __future__ import annotations

import gzip
import os
import shutil
import stat
import time
from pathlib import Path

from mas.host import Host

LOG_DIR = "/var/log/nginx"
KEEP = 14  # rotated copies kept: x.log.1 to x.log.14.gz
EVERY = 86400
LAST = "logrotation:last"
BINS = ("/usr/sbin/logrotate", "/usr/bin/logrotate", "/sbin/logrotate")
MAX_FILES = 5000  # logs looked at in one run
MAS_LOG = "/var/log/mas.log"
MAS_LOG_DIR = "/var/log/mas"
MAS_KEEP = 4
MAS_MAX_BYTES = 20 * 1024 * 1024


def logrotate_covers(host: Host, folder: str) -> bool:
    """logrotate is installed and one of its rules names this folder."""
    if not any(host.exists(b) for b in BINS):
        return False
    if any(folder in (host.read_text(f, 65536) or "") for f in host.glob("/etc/logrotate.d/*")):
        return True
    return folder in (host.read_text("/etc/logrotate.conf") or "")


def logrotate_covers_nginx(host: Host) -> bool:
    return logrotate_covers(host, LOG_DIR)


def _remove(path: Path) -> None:
    if os.path.lexists(path):
        os.unlink(path)  # a link goes, never what it points to


def _compress(src: Path, dst: Path) -> bool:
    """src (a regular file, never through a link) to dst gzipped, with the same owner and mode; src removed."""
    try:
        fd = os.open(src, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return False
    tmp = dst.with_name(dst.name + ".mas-tmp")
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return False
        _remove(tmp)
        out = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, stat.S_IMODE(st.st_mode) & 0o664)
        try:
            os.fchown(out, st.st_uid, st.st_gid)
            with os.fdopen(out, "wb") as raw, gzip.GzipFile(filename="", mode="wb", fileobj=raw,
                                                            mtime=int(st.st_mtime)) as packed:
                out = -1  # closed with raw
                with os.fdopen(os.dup(fd), "rb") as source:
                    shutil.copyfileobj(source, packed, 1024 * 1024)
        finally:
            if out >= 0:
                os.close(out)
        os.replace(tmp, dst)
        os.unlink(src)
        return True
    except OSError:  # disk full, a name that changed under us: the copy stays as it is
        try:
            _remove(tmp)
        except OSError:
            pass
        return False
    finally:
        os.close(fd)


def _copy_truncate(path: Path) -> bool:
    """path copied to path.1 (same owner and mode), then emptied: the process writing it keeps its file open."""
    try:
        fd = os.open(path, os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return False
    one = path.with_name(path.name + ".1")
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return False
        _remove(one)
        out = os.open(one, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, stat.S_IMODE(st.st_mode) & 0o664)
        with os.fdopen(out, "wb") as target, os.fdopen(os.dup(fd), "rb") as source:
            os.fchown(target.fileno(), st.st_uid, st.st_gid)
            shutil.copyfileobj(source, target, 1024 * 1024)
        os.ftruncate(fd, 0)
        return True
    except OSError:
        return False
    finally:
        os.close(fd)


def _shift(folder: Path, name: str, keep: int) -> None:
    """x.log.N(.gz) to x.log.N+1(.gz), the oldest dropped; x.log.1 compressed to x.log.2.gz."""
    for ext in (".gz", ""):
        _remove(folder / f"{name}.{keep}{ext}")
    for n in range(keep - 1, 1, -1):
        for ext in (".gz", ""):
            src = folder / f"{name}.{n}{ext}"
            if os.path.lexists(src):
                os.rename(src, folder / f"{name}.{n + 1}{ext}")
    one = folder / f"{name}.1"
    if os.path.lexists(one) and not _compress(one, folder / f"{name}.2.gz"):
        os.rename(one, folder / f"{name}.2")


def rotate(host: Host, keep: int = KEEP) -> list[str]:
    """Rotate the non-empty logs of /var/log/nginx, then have nginx open new ones. The names rotated."""
    folder = host.real(LOG_DIR)
    try:
        names = sorted(n for n in os.listdir(folder) if n.endswith(".log"))[:MAX_FILES]
    except OSError:
        return []
    done = []
    for name in names:
        path = folder / name
        try:
            st = os.lstat(path)
            if not stat.S_ISREG(st.st_mode) or st.st_size == 0:  # never a link; an empty log stays (notifempty)
                continue
            _shift(folder, name, keep)
            os.rename(path, folder / f"{name}.1")
        except OSError:
            continue
        done.append(name)
    if done:
        host.run(["nginx", "-s", "reopen"], timeout=60)  # until then nginx writes on in x.log.1
    return done


def rotate_mas_logs(host: Host, keep: int = MAS_KEEP, max_bytes: int = MAS_MAX_BYTES) -> list[str]:
    """Mas's log and the apps' logs past max_bytes, rotated by copy and truncate. The paths rotated."""
    paths = [host.real(MAS_LOG)]
    try:
        folder = host.real(MAS_LOG_DIR)
        paths += [folder / n for n in sorted(os.listdir(folder)) if n.endswith(".log")][:MAX_FILES]
    except OSError:
        pass
    done = []
    for path in paths:
        try:
            st = os.lstat(path)
            if not stat.S_ISREG(st.st_mode) or st.st_size < max_bytes:
                continue
            _shift(path.parent, path.name, keep)
        except OSError:
            continue
        if _copy_truncate(path):
            done.append(host.virtual(path))
    return done


def tick(db, host: Host, now: float | None = None) -> list[str] | None:
    """Called often: once a day, the logs of nginx, Mas and the apps rotated where logrotate does not do it."""
    nginx = host.is_dir(LOG_DIR) and not logrotate_covers_nginx(host)
    own = (host.exists(MAS_LOG) or host.is_dir(MAS_LOG_DIR)) and not logrotate_covers(host, MAS_LOG_DIR)
    if not nginx and not own:
        return None
    now = now or time.time()
    try:
        last = float(db.get_setting(LAST) or 0)
    except ValueError:
        last = 0.0
    if now - last < EVERY:
        return None
    db.set_setting(LAST, str(now))
    done = (rotate(host) if nginx else []) + (rotate_mas_logs(host) if own else [])
    if done:
        db.audit("logs", "nginx-logs-rotated", True, detail=f"{len(done)} log(s) rotated (no logrotate)")
    return done
