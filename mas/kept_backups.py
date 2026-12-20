"""Backups of the apps' kept folders (uploads, SQLite databases): every night and on demand.

A deployed app's kept folders live in ``<apps_dir>/<id>/shared/`` (mas.deploy, "Kept folders"); a backup is
``/var/lib/mas/backups/apps/<id>/<id>-<date>.tar.gz`` holding that folder as ``data/``, the same shape as the
backups of the ready-made services, so the read-back check, the rotation and the remote copy are theirs.

The app keeps running during the copy, unless a SQLite database is among its files: a database copied while it is
written may not open again, so the app is stopped for the copy then started (a few seconds, at night). PHP and
static apps are not stopped (one PHP-FPM serves every site): each database is copied through SQLite's backup API,
which reads it whole under its lock, its write-ahead log included.
Restoring stops the app, puts the current folder aside in ``shared.before-restore`` (an older copy there is
renamed with its date, never deleted), unpacks the backup, gives the files back to the app's user and starts it.
"""

from __future__ import annotations

import logging
import os
import sqlite3
import stat
import tempfile
import tarfile
import threading
from datetime import datetime
from pathlib import Path

from mas.deploy import (Deployer, DeployError, PROXY_TYPES, app_instances, app_paths, app_user, unit_file)
from mas.models import ServiceType
from mas.stack_backups import DAY, NAME_RE, NIGHT, BackupError, StackBackups

log = logging.getLogger(__name__)

CHECKS = "kept_backup:checks"
SQLITE_MAGIC = b"SQLite format 3\x00"
SCAN_LIMIT = 20000  # files looked at for a database before the copy


def _uri(name: str) -> str:
    from urllib.parse import quote
    return quote(name, safe="")


class KeptBackups(StackBackups):
    checks_key = CHECKS
    label = "kept"
    errors = (BackupError, DeployError)
    allow_devices = False

    def __init__(self, deployer: Deployer, keep: int = 7) -> None:
        self.deployer, self.host, self.db = deployer, deployer.host, deployer.db
        self.keep = keep
        self.root = Path(self.db.path).parent / "backups" / "apps"
        self._locks: dict[str, threading.Lock] = {}
        self.jobs: dict[str, dict] = {}
        self.offsite = None

    def shared(self, app_id: str) -> str:
        return f"{app_paths(self.deployer.config, app_id).base}/shared"

    def _app(self, app_id: str) -> dict:
        app = self.db.get_app(app_id)
        if app is None or app["mode"] != "managed":
            raise BackupError(f"unknown app {app_id}")
        return app

    def eligible(self, app: dict) -> bool:
        """A deployed app (not a preview) with kept folders that exist."""
        return (app["mode"] == "managed" and bool(app["current_release"]) and not app.get("replica_of")
                and not self.db.get_setting(f"preview:{app['id']}")
                and bool(self.deployer.persistent_dirs(app["id"])) and self.host.is_dir(self.shared(app["id"])))

    # -- the app around the copy -----------------------------------------------------------------

    @staticmethod
    def _walk(source: Path):
        """Every entry under source as (path inside, its lstat, the fd of its folder), through folder descriptors:
        the app owns these files and may swap one for a link while root reads, so nothing is opened by path and
        no link is followed (os.fwalk with follow_symlinks=False)."""
        for top, dirs, files, dir_fd in os.fwalk(source, follow_symlinks=False):
            rel = os.path.relpath(top, source)
            for name in sorted(dirs) + sorted(files):
                try:
                    st = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
                except OSError:
                    continue  # gone since listed
                yield (name if rel == "." else f"{rel}/{name}"), st, dir_fd, name

    @staticmethod
    def _open_regular(name: str, dir_fd: int):
        """A regular file opened without following a link nor blocking (a FIFO would hang root), or None."""
        try:
            fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | getattr(os, "O_CLOEXEC", 0), dir_fd=dir_fd)
        except OSError:
            return None
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            os.close(fd)
            return None
        return os.fdopen(fd, "rb")

    def has_database(self, app_id: str) -> bool:
        """A SQLite file (or its write-ahead log) among the kept files."""
        seen = 0
        for path, st, dir_fd, name in self._walk(Path(self.host.real(self.shared(app_id)))):
            if not stat.S_ISREG(st.st_mode):
                continue
            seen += 1
            if seen > SCAN_LIMIT:
                return True  # too many to look at: stop the app, to be safe
            if name.endswith(("-wal", "-journal")):
                return True
            fh = self._open_regular(name, dir_fd)
            if fh is not None:
                with fh:
                    if fh.read(16) == SQLITE_MAGIC:
                        return True
        return False

    def _units(self, app: dict) -> list[str]:
        if ServiceType(app["type"]) not in PROXY_TYPES:
            return []  # nginx serves it: nothing writes but PHP, whose pool needs no stop for files
        return [u for u, _ in app_instances(app) if self.host.exists(unit_file(u, self.host.init_system))]

    def _control(self, units: list[str], op: str) -> list[str]:
        """The units that did not do it."""
        failed = []
        for unit in units:
            res = self.host.run(["systemctl", op, unit], timeout=120)
            if res is None or not res.ok:
                failed.append(unit)
                log.warning("%s %s around a backup: %s", op, unit, (res.stderr if res else "missing").strip()[-300:])
        return failed

    @staticmethod
    def _sqlite_snapshot(fh, dir_fd: int, name: str, folder: Path) -> Path | None:
        """A consistent copy of the SQLite database open as ``fh`` (SQLite's backup API, write-ahead log included),
        in a private file of ``folder``, or None (then the file is copied as it is). The database is opened through
        its folder's descriptor, then the file SQLite opened is checked to be this very one: one swapped for a link
        to another database (Mas's own) in between is refused."""
        want = os.fstat(fh.fileno())
        fds = "/proc/self/fd"
        if not os.path.isdir(fds):
            return None

        def open_files() -> dict[str, tuple[int, int]]:
            found = {}
            for entry in os.listdir(fds):
                try:
                    st = os.stat(f"{fds}/{entry}")
                except OSError:
                    continue  # the listing's own descriptor, closed since
                found[entry] = (st.st_dev, st.st_ino)
            return found
        before = open_files()
        fd, tmp = tempfile.mkstemp(prefix=".sqlite-", dir=folder)
        os.close(fd)
        src = dst = None
        try:
            src = sqlite3.connect(f"file:{fds}/{dir_fd}/{_uri(name)}?mode=ro", uri=True, timeout=30)
            src.execute("PRAGMA schema_version").fetchone()  # opens the file, kept open by the connection
            opened = [ident for entry, ident in open_files().items() if before.get(entry) != ident]
            if (want.st_dev, want.st_ino) not in opened:
                raise sqlite3.DatabaseError("not the file that was checked")
            dst = sqlite3.connect(tmp)
            src.backup(dst)
            dst.close()
            dst = None
            return Path(tmp)
        except (sqlite3.Error, OSError) as exc:
            log.info("SQLite copy of %s: %s, copied as it is", name, exc)
            Path(tmp).unlink(missing_ok=True)
            return None
        finally:
            for conn in (dst, src):
                if conn is not None:
                    conn.close()

    def _pack(self, source: Path, partial: Path, owner: int | None = None) -> None:
        """tar.gz of source as data/: folders, regular files and links (kept as links), owners by number. Read
        through folder descriptors (see _walk): a file swapped for a link to /etc/shadow during the copy is skipped,
        never read. FIFOs, sockets and devices are left out."""
        def info(name: str, st: os.stat_result, kind: bytes) -> tarfile.TarInfo:
            t = tarfile.TarInfo(name)
            t.type, t.mode, t.uid, t.gid = kind, stat.S_IMODE(st.st_mode), st.st_uid, st.st_gid
            t.mtime, t.uname, t.gname = int(st.st_mtime), "", ""
            return t
        snapped: set[str] = set()  # databases copied through SQLite: their -wal, -shm and -journal are in the copy
        try:
            with tarfile.open(partial, "w:gz", compresslevel=6, format=tarfile.PAX_FORMAT) as tar:
                tar.addfile(info("data", os.lstat(source), tarfile.DIRTYPE))
                for rel, st, dir_fd, name in self._walk(source):
                    arc = f"data/{rel}"
                    if rel.endswith(("-wal", "-shm", "-journal")) and rel.rsplit("-", 1)[0] in snapped:
                        continue
                    if stat.S_ISDIR(st.st_mode):
                        tar.addfile(info(arc, st, tarfile.DIRTYPE))
                    elif stat.S_ISLNK(st.st_mode):
                        t = info(arc, st, tarfile.SYMTYPE)
                        try:
                            t.linkname = os.readlink(name, dir_fd=dir_fd)
                        except OSError:
                            continue
                        tar.addfile(t)
                    elif stat.S_ISREG(st.st_mode):
                        if st.st_nlink > 1 and owner is not None and st.st_uid != owner:
                            continue  # another user's file linked in (fs.protected_hardlinks=0): not the app's to keep
                        fh = self._open_regular(name, dir_fd)
                        if fh is None:
                            continue
                        with fh:
                            st = os.fstat(fh.fileno())  # what is read: this very file
                            t = info(arc, st, tarfile.REGTYPE)
                            snap = None
                            if fh.read(16) == SQLITE_MAGIC:
                                snap = self._sqlite_snapshot(fh, dir_fd, name, partial.parent)
                            fh.seek(0)
                            if snap is not None:
                                try:
                                    with open(snap, "rb") as copy:
                                        t.size = os.fstat(copy.fileno()).st_size
                                        tar.addfile(t, copy)
                                finally:
                                    snap.unlink(missing_ok=True)
                                snapped.add(rel)
                                continue
                            t.size = st.st_size
                            tar.addfile(t, fh)
        except (OSError, tarfile.TarError) as exc:
            raise BackupError(f"copy failed: {exc}"[:500]) from None

    # -- operations ----------------------------------------------------------------------------------

    def backup(self, app_id: str) -> str:
        app = self._app(app_id)
        if not self.host.is_dir(self.shared(app_id)):
            raise BackupError("this app has no kept folder yet: set one, then deploy")
        source = Path(self.host.real(self.shared(app_id)))
        if source.is_symlink():
            raise BackupError(f"{self.shared(app_id)} is a link, not a folder: check it")
        with self._locks.setdefault(app_id, threading.Lock()):
            target = self.dir(app_id)
            target.mkdir(parents=True, exist_ok=True, mode=0o700)
            name = f"{app_id}-{datetime.now().strftime('%Y%m%d-%H%M%S')}.tar.gz"
            for left in target.glob(f".{app_id}-*.partial"):
                left.unlink(missing_ok=True)
            self.check_room(app_id, target)
            partial = target / f".{name}.partial"
            stopped = self._units(app) if self.has_database(app_id) else []
            ids = self.host.user_ids(app_user(app_id))
            owner = ids[0] if ids else None
            try:
                if self._control(stopped, "stop"):
                    raise BackupError("the app could not be stopped for the copy of its database: nothing was copied")
                try:
                    self._pack(source, partial, owner)
                except BackupError:
                    if stopped:
                        raise
                    partial.unlink(missing_ok=True)
                    self._pack(source, partial, owner)  # a file changed size while read (an upload): once more
                os.replace(partial, target / name)
            except (BackupError, OSError):
                partial.unlink(missing_ok=True)
                raise
            finally:
                self._control(stopped, "start")
            from mas.rotation import to_prune
            good = {n for n, c in (self.checks().get(app_id) or {}).items() if c.get("ok")}
            for old in [target / n for n in to_prune([p.name for p in target.glob(f"{app_id}-*.tar.gz")], self.keep, good)]:
                old.unlink(missing_ok=True)
            return name

    def restore(self, app_id: str, name: str) -> str:
        app = self._app(app_id)
        archive = self.dir(app_id) / name
        if not NAME_RE.fullmatch(name) or not name.startswith(f"{app_id}-") or not archive.is_file():
            raise BackupError("unknown backup")
        check = self.verify(app_id, name)  # never unpack an archive with an entry outside data/
        if not check["ok"]:
            raise BackupError(f"this backup cannot be restored: {check['error']}")
        base = app_paths(self.deployer.config, app_id).base
        shared, aside = f"{base}/shared", f"{base}/shared.before-restore"
        work = f"{base}/.restore-{datetime.now().strftime('%Y%m%d-%H%M%S')}"
        units = self._units(app)
        with self._locks.setdefault(app_id, threading.Lock()):
            self.host.makedirs(work, 0o700)
            try:
                self._tar(["tar", "xzf", str(archive), "--numeric-owner", "-C", str(self.host.real(work))])
            except BackupError:
                self.host.remove(work)
                raise
            if self._control(units, "stop"):
                self._control(units, "start")
                self.host.remove(work)
                raise BackupError("the app could not be stopped: nothing was changed")
            try:
                if self.host.exists(aside) or self.host.is_symlink(aside):
                    stamp = datetime.fromtimestamp(self.host.real(aside).lstat().st_mtime).strftime("%Y%m%d-%H%M%S")
                    older, n = f"{aside}-{stamp}", 1
                    while self.host.exists(older) or self.host.is_symlink(older):
                        older, n = f"{aside}-{stamp}-{n}", n + 1
                    self.host.rename(aside, older)
                if self.host.exists(shared) or self.host.is_symlink(shared):
                    self.host.rename(shared, aside)
                self.host.rename(f"{work}/data", shared)
                self.host.remove(work)
                self._give_back(app, shared)
            finally:
                self._control(units, "start")
            return f"restored {name}; the previous folder is in {aside}"

    def _give_back(self, app: dict, shared: str) -> None:
        """The kept folders to the app's user (a backup from another server has other uids), shared/ to root."""
        user = app_user(app["id"])
        served = ServiceType(app["type"]) in (ServiceType.STATIC, ServiceType.PHP)
        group = (self.deployer.web_group() or user) if served else user
        real = self.host.real(shared)
        for d in self.deployer.persistent_dirs(app["id"]):
            kept = Path(real) / d
            # shared/ and the folders above d back to root, opened without following a link (deploy.root_folders)
            self.deployer.root_folders(shared, tuple(Path(d).parts[:-1]))
            if kept.is_dir() and not kept.is_symlink():  # its parent is root's now: it cannot be swapped any more
                self.host.run(["chown", "-R", "-h", "-P", f"{user}:{group}", str(kept)], timeout=3600)
                self.host.run(["chmod", "750", str(kept)])

    def auto_backup(self, now: datetime | None = None) -> list[str]:
        """Called periodically: one backup a night per app with kept folders."""
        now = now or datetime.now()
        if now.hour not in NIGHT:
            return []
        done = []
        for app in self.db.list_apps():
            if not self.eligible(app):
                continue
            key = f"kept_backup:{app['id']}"
            if now.timestamp() - float(self.db.get_setting(key) or 0) < DAY:
                continue
            self.db.set_setting(key, str(now.timestamp()))
            try:
                name = self.backup(app["id"])
                done.append(name)
                self.db.audit("mas", "kept-backup", True, service_id=app["id"], detail="nightly")
                check = self.verify(app["id"], name)
                if not check["ok"]:
                    self.db.audit("mas", "kept-backup-verify", False, service_id=app["id"],
                                  detail=f"{name}: {check['error']}"[:300])
                if self.offsite is not None:
                    self.offsite.upload(self.dir(app["id"]) / name)
                self._night_result(app["id"], None)
            except (*self.errors, OSError) as exc:
                log.warning("nightly backup of the kept folders of %s failed: %s", app["id"], exc)
                self.db.audit("mas", "kept-backup", False, service_id=app["id"], detail=str(exc)[:300])
                self._night_result(app["id"], str(exc) or repr(exc))
        return done
