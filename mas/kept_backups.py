"""Backups of the apps' kept folders (uploads, SQLite databases): every night and on demand.

A deployed app's kept folders live in ``<apps_dir>/<id>/shared/`` (mas.deploy, "Kept folders"); a backup is
``/var/lib/mas/backups/apps/<id>/<id>-<date>.tar.gz`` holding that folder as ``data/``, the same shape as the
backups of the ready-made services, so the read-back check, the rotation and the remote copy are theirs.

The app keeps running during the copy, unless a SQLite database is among its files: a database copied while it is
written may not open again, so the app is stopped for the copy then started (a few seconds, at night).
Restoring stops the app, puts the current folder aside in ``shared.before-restore`` (an older copy there is
renamed with its date, never deleted), unpacks the backup, gives the files back to the app's user and starts it.
"""

from __future__ import annotations

import logging
import os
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


class KeptBackups(StackBackups):
    checks_key = CHECKS
    label = "kept"
    errors = (BackupError, DeployError)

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

    def has_database(self, app_id: str) -> bool:
        """A SQLite file (or its write-ahead log) among the kept files."""
        seen = 0
        for top, _dirs, files in os.walk(self.host.real(self.shared(app_id))):
            for f in files:
                seen += 1
                if seen > SCAN_LIMIT:
                    return True  # too many to look at: stop the app, to be safe
                if f.endswith(("-wal", "-journal")):
                    return True
                try:
                    with open(os.path.join(top, f), "rb") as fh:
                        if fh.read(16) == SQLITE_MAGIC:
                            return True
                except OSError:
                    continue
        return False

    def _units(self, app: dict) -> list[str]:
        if ServiceType(app["type"]) not in PROXY_TYPES:
            return []  # nginx serves it: nothing writes but PHP, whose pool needs no stop for files
        return [u for u, _ in app_instances(app) if self.host.exists(unit_file(u, self.host.init_system))]

    def _control(self, units: list[str], op: str) -> None:
        for unit in units:
            res = self.host.run(["systemctl", op, unit], timeout=120)
            if res is None or not res.ok:
                log.warning("%s %s around a backup: %s", op, unit, (res.stderr if res else "missing").strip()[-300:])

    def _pack(self, source: Path, partial: Path) -> None:
        """tar.gz of source as data/: links kept as links, owners by number (Python's tarfile: no GNU tar needed)."""
        try:
            with tarfile.open(partial, "w:gz", compresslevel=6) as tar:
                tar.add(source, arcname="data", recursive=True)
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
            partial = target / f".{name}.partial"
            stopped = self._units(app) if self.has_database(app_id) else []
            try:
                self._control(stopped, "stop")
                try:
                    self._pack(source, partial)
                except BackupError:
                    if stopped:
                        raise
                    partial.unlink(missing_ok=True)
                    self._pack(source, partial)  # a file changed size while read (an upload): once more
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
            self._control(units, "stop")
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
        self.host.run(["chown", "-h", "root:root", str(real)])
        self.host.run(["chmod", "755", str(real)])
        for d in self.deployer.persistent_dirs(app["id"]):
            kept = Path(real) / d
            for parent in list(kept.relative_to(real).parents)[:-1]:  # public/ of public/uploads: root's, as a deploy makes it
                folder = Path(real) / parent
                if folder.is_dir() and not folder.is_symlink():
                    self.host.run(["chown", "-h", "root:root", str(folder)])
                    self.host.run(["chmod", "755", str(folder)])
            if kept.is_dir() and not kept.is_symlink():
                self.host.run(["chown", "-R", "-h", f"{user}:{group}", str(kept)], timeout=3600)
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
            except self.errors as exc:
                log.warning("nightly backup of the kept folders of %s failed: %s", app["id"], exc)
                self.db.audit("mas", "kept-backup", False, service_id=app["id"], detail=str(exc)[:300])
        return done
