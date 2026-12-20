"""Backups of the ready-made services: their data folder, every night and on demand.

A backup is ``/var/lib/mas/backups/stacks/<id>/<id>-<date>.tar.gz`` holding ``data/``. The service is
stopped during the copy (a Minecraft world or a mailbox copied while written could not be restored),
then started again; the nightly one runs between 3 and 5 a.m. (server time), at most once a day.
Restoring puts the current data aside in ``data.before-restore`` first (an older copy there is renamed with its date,
never deleted). Backups outlive the service:
removing it keeps them.
"""

from __future__ import annotations

import gzip
import shutil
import json
import os
import logging
import re
import tarfile
import threading
import time
import zlib
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath

from mas.stacks import StackError, StackManager

log = logging.getLogger(__name__)

NAME_RE = re.compile(r"^[a-z][a-z0-9-]{1,23}-\d{8}-\d{6}\.tar\.gz$")
NIGHT = range(3, 5)  # hours of the nightly backup
DAY = 20 * 3600  # at most one nightly backup per window


CHECKS = "stack_backup:checks"  # {app_id: last read-back check of one of its backups}


STACK_ID_RE = re.compile(r"^[a-z][a-z0-9-]{1,23}$")  # as mas.stacks.ID_RE

class BackupError(Exception):
    pass


class StackBackups:
    checks_key = CHECKS
    label = "stack"  # the audit names: stack-backup, stack-restore, stack-verify
    errors: tuple = (BackupError, StackError)
    allow_devices = True  # a container's data may hold device nodes; an app's kept folder never does

    def __init__(self, stacks: StackManager, keep: int = 7) -> None:
        self.stacks, self.host, self.db = stacks, stacks.host, stacks.db
        self.keep = keep
        self.root = Path(self.db.path).parent / "backups" / "stacks"
        self._locks: dict[str, threading.Lock] = {}
        self.jobs: dict[str, dict] = {}  # app id -> running or last operation
        self.offsite = None  # mas.offsite.Offsite: the nightly backups are also sent to the remote storage

    def dir(self, app_id: str) -> Path:
        # a service's id only: "/etc" or "../x" joined to the root would name a folder anywhere on the server
        if not isinstance(app_id, str) or not STACK_ID_RE.fullmatch(app_id):
            raise ValueError(f"invalid service id {app_id!r}")
        return self.root / app_id

    def retire(self, app_id: str) -> str | None:
        """Move the backups of a removed service aside (``<id>.removed-<date>``), so that a new service given the
        same name does not get them. Nothing is deleted. The folder moved, or None."""
        try:
            folder = self.dir(app_id)
        except ValueError:
            return None
        if not folder.is_dir() or folder.is_symlink() or not any(folder.iterdir()):
            return None
        aside = self.root / f"{app_id}.removed-{datetime.now().strftime('%Y%m%d-%H%M%S')}"
        folder.rename(aside)
        log.info("backups of the removed service %s kept in %s", app_id, aside)
        return str(aside)

    def list(self, app_id: str) -> list[dict]:
        folder = self.dir(app_id)
        checks = self.checks().get(app_id) or {}
        out = []
        for p in sorted(folder.glob(f"{app_id}-*.tar.gz"), reverse=True) if folder.is_dir() else []:
            out.append({"name": p.name, "size": p.stat().st_size,
                        "created_at": datetime.fromtimestamp(p.stat().st_mtime, timezone.utc).isoformat(),
                        "check": checks.get(p.name)})
        return out

    def failures(self) -> dict:
        """{app_id: why its last nightly backup failed}; Health shows them (and the host alerts send them)."""
        try:
            return json.loads(self.db.get_setting(f"{self.label}_backup:failed") or "{}") or {}
        except ValueError:
            return {}

    def _night_result(self, app_id: str, error: str | None) -> None:
        failed = {k: v for k, v in self.failures().items() if k != app_id and self.db.get_app(k) is not None}
        if error:
            failed[app_id] = {"error": error[:300], "at": time.time()}
        self.db.set_setting(f"{self.label}_backup:failed", json.dumps(failed) if failed else None)

    def checks(self) -> dict:
        """{app_id: {backup name: its last read-back check}}."""
        try:
            return json.loads(self.db.get_setting(self.checks_key) or "{}") or {}
        except ValueError:
            return {}

    def verify(self, app_id: str, name: str) -> dict:
        """Read the whole backup as a restore would, without touching the service: every byte decompressed (the
        gzip checksum), every entry inside data/, data/ present. The result is kept (Health shows a failure)."""
        self._app(app_id)
        archive = self.dir(app_id) / name
        if not NAME_RE.fullmatch(name) or not name.startswith(f"{app_id}-") or not archive.is_file():
            raise BackupError("unknown backup")
        files = size = 0
        seen_data = False
        error = None
        try:
            # gzip checks the checksum and length at the very end: tar alone stops at its end marker before it
            with gzip.open(archive, "rb") as gz, tarfile.open(fileobj=gz, mode="r|") as tar:
                links: set[tuple] = set()
                for member in tar:
                    parts = PurePosixPath(member.name).parts
                    if not parts or parts[0] != "data" or ".." in parts or member.name.startswith("/"):
                        raise BackupError(f"unexpected entry {member.name[:200]!r}")
                    if any(parts[:i] in links for i in range(1, len(parts))):
                        # written through a link the archive made: it would land wherever the link points
                        raise BackupError(f"entry through a link {member.name[:200]!r}")
                    if member.islnk():  # a hard link is made to another entry of the archive, nothing else
                        target = PurePosixPath(member.linkname).parts
                        if not target or target[0] != "data" or ".." in target or member.linkname.startswith("/"):
                            raise BackupError(f"hard link outside the backup {member.name[:200]!r}")
                        if any(target[:i] in links for i in range(1, len(target))):
                            # data/l -> /etc then data/x hard-linked to data/l/shadow: tar would link the host's file
                            raise BackupError(f"hard link through a link {member.name[:200]!r}")
                    if (member.ischr() or member.isblk()) and not self.allow_devices:
                        raise BackupError(f"device file {member.name[:200]!r}")
                    if member.issym() or member.islnk():
                        links.add(parts)
                    seen_data = True
                    if member.isfile():
                        stream = tar.extractfile(member)
                        while stream is not None and (chunk := stream.read(1024 * 1024)):
                            size += len(chunk)
                        files += 1
                while gz.read(1024 * 1024):  # to the end of the gzip stream (its checksum)
                    pass
            if not seen_data:
                raise BackupError("no data/ folder inside")
        except BackupError as exc:
            error = str(exc)
        except EOFError:
            error = "the file is cut short (a copy that did not finish, or a full disk)"
        except (tarfile.TarError, OSError, zlib.error) as exc:
            error = f"damaged archive ({exc})"[:300]
        result = {"name": name, "ok": error is None, "at": time.time(), "files": files, "bytes": size, "error": error}
        checks = {k: v for k, v in self.checks().items() if self.db.get_app(k) is not None}
        present = {p.name for p in self.dir(app_id).glob(f"{app_id}-*.tar.gz")}  # rotated ones are forgotten
        checks[app_id] = {n: c for n, c in (checks.get(app_id) or {}).items() if n in present}
        checks[app_id][name] = result
        self.db.set_setting(self.checks_key, json.dumps(checks))
        return result

    def _app(self, app_id: str) -> dict:
        app = self.db.get_app(app_id)
        if app is None or app["mode"] != "stack":
            raise BackupError(f"unknown service {app_id}")
        return app

    def _running(self, app: dict) -> bool:
        res = self.host.run(self.stacks._cmd(app, ["ps", "--format", "json"]), timeout=30)
        for line in (res.stdout.splitlines() if res is not None and res.ok else []):
            try:
                items = json.loads(line)
            except ValueError:
                continue
            if any(c.get("State") == "running" for c in (items if isinstance(items, list) else [items])):
                return True
        return False

    MIN_FREE = 1024 ** 3  # left free after the copy: the database, the logs and the sites keep writing

    def check_room(self, app_id: str, target: Path) -> None:
        """Refuse a copy that would fill the disk (estimated from the last one, half again for growth): one that
        fails at 100% stops the service and breaks every other write on the disk meanwhile, every night."""
        last = sorted(target.glob(f"{app_id}-*.tar.gz"))
        if not last:
            return
        try:
            need = int(last[-1].stat().st_size * 1.5) + self.MIN_FREE
            free = shutil.disk_usage(target).free
        except OSError:
            return
        if free < need:
            raise BackupError(f"not enough room for the copy: {free // 1024 ** 2} MB free, about "
                              f"{need // 1024 ** 2} MB needed (free some space, or keep fewer copies)")

    def _tar(self, argv: list[str]) -> None:
        res = self.host.run(argv, timeout=6 * 3600)
        if res is None or not res.ok:
            raise BackupError(f"{argv[0]} failed: {(res.stderr if res else 'missing').strip()[-500:]}")

    # -- operations ----------------------------------------------------------------------

    def backup(self, app_id: str) -> str:
        """Stop, copy data/, start again. Returns the archive name."""
        app = self._app(app_id)
        folder = self.stacks.dir(app_id)
        if not self.host.is_dir(f"{folder}/data"):
            raise BackupError("this service has no data yet: deploy it first")
        with self._locks.setdefault(app_id, threading.Lock()):
            target = self.dir(app_id)
            target.mkdir(parents=True, exist_ok=True, mode=0o700)
            name = f"{app_id}-{datetime.now().strftime('%Y%m%d-%H%M%S')}.tar.gz"
            running = self._running(app)
            for left in target.glob(f".{app_id}-*.partial"):  # a copy cut short by a restart of Mas
                left.unlink(missing_ok=True)
            self.check_room(app_id, target)
            # Written under a name the list and the rotation never see, renamed once tar has finished: a copy cut
            # short (a full disk, Mas restarted) is never shown as a backup, nor pushes a good one out.
            partial = target / f".{name}.partial"
            try:
                if running:
                    self.stacks.compose(app, ["stop"], timeout=600)
                self._tar(["tar", "czf", str(partial), "--numeric-owner", "-C", str(self.host.real(folder)), "data"])
                os.replace(partial, target / name)
            except (BackupError, StackError, OSError):
                partial.unlink(missing_ok=True)
                raise
            finally:
                if running:
                    self.stacks.compose(app, ["start"], timeout=600)
            from mas.rotation import to_prune
            good = {n for n, c in (self.checks().get(app_id) or {}).items() if c.get("ok")}
            for old in [target / n for n in to_prune([p.name for p in target.glob(f"{app_id}-*.tar.gz")], self.keep, good)]:
                old.unlink(missing_ok=True)
            return name

    def restore(self, app_id: str, name: str) -> str:
        """Put the current data aside, unpack the backup, start the service."""
        app = self._app(app_id)
        archive = self.dir(app_id) / name
        if not NAME_RE.fullmatch(name) or not name.startswith(f"{app_id}-") or not archive.is_file():
            raise BackupError("unknown backup")
        # Read whole first, as Verify does: a damaged archive, or one with an entry outside data/, a link to go
        # through or a device, never reaches tar as root, and the service is not stopped for nothing.
        checked = self.verify(app_id, name)
        if not checked["ok"]:
            raise BackupError(f"{name} cannot be restored: {checked['error']}")
        folder = self.stacks.dir(app_id)
        data, aside = f"{folder}/data", f"{folder}/data.before-restore"
        with self._locks.setdefault(app_id, threading.Lock()):
            # A container left running keeps writing the folder put aside (its mount follows the folder, not
            # the path), and what it writes after the "restore" would be lost at its next start: never go on.
            try:
                self.stacks.compose(app, ["stop"], timeout=600)
            except StackError as exc:
                raise BackupError(f"the service could not be stopped: nothing was changed ({exc})"[:500]) from None
            if self.host.exists(aside) or self.host.is_symlink(aside):
                # an earlier restore's copy is kept under its own date, never deleted here
                stamp = datetime.fromtimestamp(self.host.real(aside).lstat().st_mtime).strftime("%Y%m%d-%H%M%S")
                older, n = f"{aside}-{stamp}", 1
                while self.host.exists(older) or self.host.is_symlink(older):
                    older, n = f"{aside}-{stamp}-{n}", n + 1
                self.host.rename(aside, older)
            if self.host.exists(data):
                self.host.rename(data, aside)
            try:
                # by uid, not by name: a container's postgres (999) or vmail (5000) means nothing to this server's
                # user list, and on another server a user of the same name may have another uid
                self._tar(["tar", "xzf", str(archive), "--numeric-owner", "-C", str(self.host.real(folder))])
            except BackupError:
                self.host.remove(data)
                if self.host.exists(aside):
                    self.host.rename(aside, data)  # as it was
                self.stacks.compose(app, ["up", "-d"], timeout=600)
                raise
            self.host.real(data).chmod(0o755)
            self.stacks.compose(app, ["up", "-d", "--force-recreate"], timeout=600)  # mounts the restored folder
            return f"restored {name}; the previous data is in {aside}"

    # -- in the background (dashboard) ---------------------------------------------------

    def start(self, app_id: str, op: str, actor: str, name: str | None = None) -> dict:
        self._app(app_id)
        job = self.jobs.get(app_id)
        if job and job["running"]:
            raise BackupError(f"a {job['op']} is already running")
        if op in ("restore", "verify") and (not name or not NAME_RE.fullmatch(name)):
            raise BackupError("unknown backup")
        job = {"op": op, "running": True, "started_at": time.time(), "error": None, "result": None}
        self.jobs[app_id] = job

        def run() -> None:
            try:
                if op == "verify":
                    check = self.verify(app_id, name or "")
                    if not check["ok"]:
                        raise BackupError(f"this backup cannot be restored: {check['error']}")
                    job["result"] = f"{name}: {check['files']} files, {check['bytes']} bytes read back"
                else:
                    job["result"] = self.backup(app_id) if op == "backup" else self.restore(app_id, name or "")
                self.db.audit(actor, f"{self.label}-{op}", True, service_id=app_id, detail=str(job["result"])[:300])
            except self.errors as exc:
                job["error"] = str(exc)
                self.db.audit(actor, f"{self.label}-{op}", False, service_id=app_id, detail=str(exc)[:300])
            except Exception as exc:  # noqa: BLE001 - shown in the dashboard
                log.exception("%s of %s failed", op, app_id)
                job["error"] = repr(exc)
            finally:
                job["running"] = False

        threading.Thread(target=run, daemon=True, name=f"mas-{op}-{app_id}").start()
        return job

    def auto_backup(self, now: datetime | None = None) -> list[str]:
        """Called periodically: one backup a night per deployed service."""
        now = now or datetime.now()
        if now.hour not in NIGHT:
            return []
        done = []
        for app in self.db.list_apps():
            if app["mode"] != "stack" or not app["current_release"]:
                continue
            key = f"stack_backup:{app['id']}"
            last = float(self.db.get_setting(key) or 0)
            if now.timestamp() - last < DAY:
                continue
            self.db.set_setting(key, str(now.timestamp()))  # once a night, even if it fails
            try:
                name = self.backup(app["id"])
                done.append(name)
                self.db.audit("mas", "stack-backup", True, service_id=app["id"], detail="nightly")
                check = self.verify(app["id"], name)  # read back at once: a disk that damaged it shows tonight
                if not check["ok"]:
                    self.db.audit("mas", "stack-backup-verify", False, service_id=app["id"],
                                  detail=f"{name}: {check['error']}"[:300])
                if self.offsite is not None:  # never raises: the local backup is what counts
                    self.offsite.upload(self.dir(app["id"]) / name)
                self._night_result(app["id"], None)
            except (BackupError, StackError, OSError) as exc:
                log.warning("nightly backup of %s failed: %s", app["id"], exc)
                self.db.audit("mas", "stack-backup", False, service_id=app["id"], detail=str(exc)[:300])
                self._night_result(app["id"], str(exc) or repr(exc))
        return done
