"""Backup and restore of Mas itself: its database, its secret key, its config and the GitHub App key.

A backup is ``/var/lib/mas/backups/mas/mas-<date>.tar.gz`` (mode 0600) holding ``mas.db`` (a consistent
snapshot taken with SQLite's backup API while Mas runs), ``files/<name>`` for each of ``config.toml``,
``secret.key`` and ``github-app.pem`` that exists, and ``manifest.json``. The archive contains the keys
that decrypt the stored secrets: keep it off the server too (``mas backup --output``).

Restoring puts the current files aside as ``<file>.before-restore`` first (an older copy there is renamed
with its date, never deleted), and never writes outside the
paths of the configuration.
"""

from __future__ import annotations

import io
import json
import os
import re
import shutil
import sqlite3
import stat
import tarfile
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

from mas import __version__
from mas.config import CONFIG_PATH, Config

BACKUP_DIR = "/var/lib/mas/backups/mas"
NAME_RE = re.compile(r"^mas-\d{8}-\d{6}\.tar\.gz$")
MAX_SIZE = 512 * 1024 * 1024
MAX_UNPACKED = 8 * 1024 * 1024 * 1024  # the database grows large, a gzip of it is 3-10 times smaller
UNPACK_ROOM = 512 * 1024 * 1024  # left free on the disk while an archive is read


class SelfBackupError(Exception):
    pass


def _files(config: Config) -> dict[str, str]:
    """Archive name -> path on the server, for the files Mas needs besides its database."""
    return {
        "config.toml": CONFIG_PATH,
        "secret.key": config.secret_key_path,
        "github-app.pem": config.github_private_key_path,
    }


def _snapshot(db_path: str, target: str) -> None:
    src = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=10)
    try:
        dst = sqlite3.connect(target)
        try:
            src.backup(dst)
        finally:
            dst.close()
    finally:
        src.close()


def list_backups(directory: str | Path = BACKUP_DIR) -> list[dict]:
    path = Path(directory)
    if not path.is_dir():
        return []
    out = []
    for f in sorted(path.iterdir(), reverse=True):
        if NAME_RE.fullmatch(f.name):
            try:
                st = f.lstat()
            except OSError:
                continue
            # only regular files this user wrote: in a folder others can write to (--output), a planted file (or a
            # link) must neither be listed as a backup nor count in the rotation that deletes the real ones
            if not stat.S_ISREG(st.st_mode) or st.st_uid != os.geteuid():
                continue
            out.append({"name": f.name, "path": str(f), "size": st.st_size, "modified": st.st_mtime})
    return out


def create(config: Config, directory: str | Path | None = None, keep: int = 7, now: float | None = None) -> Path:
    """Write a new backup into ``directory`` (default ``BACKUP_DIR``) and prune the old ones."""
    if not os.path.exists(config.db_path):
        raise SelfBackupError(f"no database at {config.db_path}")
    target_dir = Path(directory or BACKUP_DIR)
    target_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    stamp = datetime.fromtimestamp(now or time.time(), timezone.utc).strftime("%Y%m%d-%H%M%S")
    archive = target_dir / f"mas-{stamp}.tar.gz"
    present = {name: p for name, p in _files(config).items() if os.path.isfile(p)}
    manifest = {"version": __version__, "created": stamp, "db": config.db_path, "files": sorted(present)}
    with tempfile.TemporaryDirectory(prefix="mas-backup-") as tmp:
        snap = os.path.join(tmp, "mas.db")
        _snapshot(config.db_path, snap)
        # A fresh name of its own (O_EXCL, never through a link): --output may be a folder others can write to.
        fd, tmp_name = tempfile.mkstemp(prefix=f"mas-{stamp}.", suffix=".tmp", dir=target_dir)
        os.fchmod(fd, 0o600)
        tmp_archive = Path(tmp_name)
        try:
            with os.fdopen(fd, "wb") as raw:
                with tarfile.open(fileobj=raw, mode="w:gz") as tar:
                    tar.add(snap, arcname="mas.db")
                    for name, path in present.items():
                        tar.add(path, arcname=f"files/{name}")
                    data = json.dumps(manifest, indent=1).encode()
                    info = tarfile.TarInfo("manifest.json")
                    info.size = len(data)
                    info.mtime = int(now or time.time())
                    tar.addfile(info, io.BytesIO(data))
                raw.flush()
                os.fsync(raw.fileno())  # on disk before it replaces anything: a power cut keeps the older ones
        except OSError as exc:  # a full disk: the half-written file must not stay and fill it further
            tmp_archive.unlink(missing_ok=True)
            raise SelfBackupError(f"could not write the backup, older ones kept: {exc}") from None
        # Read back before it counts: a bad archive (full disk, damaged snapshot) must never push a good one out of
        # the ones kept.
        try:
            with tempfile.TemporaryDirectory(prefix="mas-verify-") as check:
                _read_archive(tmp_archive, check)
        except SelfBackupError as exc:
            tmp_archive.unlink(missing_ok=True)
            raise SelfBackupError(f"the new backup does not read back, older ones kept: {exc}") from None
        os.replace(tmp_archive, archive)
    if keep > 0:
        from mas.rotation import to_prune
        # a stamp in the future (a clock set wrong, a planted name) never pushes out the one just written
        latest = archive.name
        names = [b["name"] for b in list_backups(target_dir) if b["name"] <= latest]
        for name in to_prune(names, keep):
            if name != latest:
                (Path(target_dir) / name).unlink(missing_ok=True)
    return archive


def _read_archive(archive: Path, tmp: str) -> dict:
    """Extract only the expected members into ``tmp``; returns the manifest."""
    if not archive.is_file():
        raise SelfBackupError(f"{archive} is not a file")
    if archive.stat().st_size > MAX_SIZE:
        raise SelfBackupError("archive too large")
    allowed = {"mas.db", "manifest.json", *(f"files/{n}" for n in ("config.toml", "secret.key", "github-app.pem"))}
    try:
        with tarfile.open(archive, "r:gz") as tar:
            members = tar.getmembers()
            for member in members:
                if member.name not in allowed or not member.isfile():
                    raise SelfBackupError(f"unexpected entry in the archive: {member.name!r}")
            # A small archive can unpack into gigabytes (a crafted one, a few MB of zeros): the room is checked
            # before anything is written, so reading a backup never fills the disk.
            unpacked = sum(m.size for m in members)
            if unpacked > MAX_UNPACKED:
                raise SelfBackupError(f"the archive unpacks into {unpacked // 1048576} MB: more than a Mas backup holds")
            if unpacked + UNPACK_ROOM > shutil.disk_usage(tmp).free:
                raise SelfBackupError(f"not enough free disk space to read the archive ({unpacked // 1048576} MB)")
            for member in members:
                (Path(tmp) / member.name).parent.mkdir(parents=True, exist_ok=True)
                src = tar.extractfile(member)
                with open(Path(tmp) / member.name, "wb") as out:
                    shutil.copyfileobj(src, out)
    except (tarfile.TarError, OSError, EOFError) as exc:
        raise SelfBackupError(f"cannot read the archive: {exc}") from exc
    try:
        manifest = json.loads((Path(tmp) / "manifest.json").read_text())
    except (OSError, ValueError) as exc:
        raise SelfBackupError("not a Mas backup (no manifest)") from exc
    if not (Path(tmp) / "mas.db").is_file():
        raise SelfBackupError("not a Mas backup (no database)")
    try:
        con = sqlite3.connect(os.path.join(tmp, "mas.db"))
        try:
            ok = con.execute("PRAGMA integrity_check").fetchone()[0]
        finally:
            con.close()
    except sqlite3.DatabaseError as exc:
        raise SelfBackupError(f"the database in the archive is damaged: {exc}") from exc
    if ok != "ok":
        raise SelfBackupError("the database in the archive is damaged")
    return manifest


def _version(text: str) -> tuple[int, ...]:
    return tuple(int(n) for n in re.findall(r"\d+", text or "")[:3])


def _problems(config: Config | None, tmp: str, manifest: dict) -> list[str]:
    """What would leave Mas broken after this restore, found before anything is replaced."""
    out: list[str] = []
    made, running = _version(str(manifest.get("version", ""))), _version(__version__)
    if made and running and made > running:
        out.append(f"made by a newer Mas ({manifest['version']}, this one is {__version__}): its database may not "
                   "open here. Update Mas first (mas self-update), then restore.")
    if config is None:
        return out
    try:
        con = sqlite3.connect(f"file:{os.path.join(tmp, 'mas.db')}?mode=ro", uri=True)
        try:
            row = con.execute("SELECT env FROM apps WHERE env IS NOT NULL AND env != '' LIMIT 1").fetchone()
        finally:
            con.close()
    except sqlite3.DatabaseError:
        row = None  # an older schema without apps: nothing sealed to check
    if row is None:
        return out
    bundled = os.path.join(tmp, "files", "secret.key")
    source = "the secret key of the backup" if os.path.isfile(bundled) else f"the current key ({config.secret_key_path})"
    try:
        key = Path(bundled if os.path.isfile(bundled) else config.secret_key_path).read_text().strip()
        from cryptography.fernet import Fernet
        Fernet(key.encode()).decrypt(row[0].encode())
    except Exception:  # noqa: BLE001 - missing file, bad key, wrong key: all the same for the owner
        out.append(f"the app variables in this backup cannot be decrypted with {source}: the apps would lose their "
                   "secrets. Restore the backup that holds its key, or put the right /etc/mas/secret.key back first.")
    return out


def inspect(archive: str | Path, config: Config | None = None) -> dict:
    """The manifest, plus ``problems``: why restoring it would leave Mas broken (empty when it is fine)."""
    with tempfile.TemporaryDirectory(prefix="mas-restore-") as tmp:
        manifest = _read_archive(Path(archive), tmp)
        return {**manifest, "problems": _problems(config, tmp, manifest)}


# Where root takes the code, the venv and the dashboard it runs and serves, the GitHub App key it signs with and the
# folder it creates and hands over to the apps: never decided by an archive (a tampered one would point them elsewhere).
PROTECTED = {"paths": None, "github": ("private_key_path",), "deploy": ("apps_dir",)}


def _dump_toml(data: dict) -> str:
    """config.toml from its parsed form (tables of values and lists: what Mas's configuration holds)."""
    from mas.config import _toml_value

    def value(v) -> str:
        if isinstance(v, list):
            return "[" + ", ".join(value(x) for x in v) + "]"
        if isinstance(v, dict):
            return "{ " + ", ".join(f"{json.dumps(k)} = {value(x)}" for k, x in v.items()) + " }"
        return _toml_value(v)

    def key(k: str) -> str:
        return k if re.fullmatch(r"[A-Za-z0-9_-]+", k) else json.dumps(k)

    lines = [f"{key(k)} = {value(v)}" for k, v in data.items() if not isinstance(v, dict)]
    for name, table in data.items():
        if isinstance(table, dict):
            lines += ["", f"[{key(name)}]"] + [f"{key(k)} = {value(v)}" for k, v in table.items()]
    return "\n".join(lines).lstrip("\n") + "\n"


def keep_paths(restored: str, current: str) -> str:
    """The restored config.toml with this server's own values for the PROTECTED keys, however the archive writes
    them (a table, dotted keys, an inline table). An archive whose config cannot be read keeps the current one."""
    import tomllib
    try:
        new = tomllib.loads(restored)
    except (tomllib.TOMLDecodeError, ValueError):
        return current
    try:
        mine = tomllib.loads(current) if current.strip() else {}
    except (tomllib.TOMLDecodeError, ValueError):
        mine = {}
    for table, keys in PROTECTED.items():
        if keys is None:
            new.pop(table, None)
            if isinstance(mine.get(table), dict):
                new[table] = mine[table]
            continue
        if table in new and not isinstance(new[table], dict):
            new.pop(table)
        section = new.get(table)
        if isinstance(section, dict):
            for key in keys:
                section.pop(key, None)
        own = mine.get(table) if isinstance(mine.get(table), dict) else {}
        for key in keys:
            if key in own:
                new.setdefault(table, {})[key] = own[key]
    if new == tomllib.loads(restored):  # nothing of this server's own to put back: as written, comments kept
        return restored
    return _dump_toml(new)


def holders(path: str) -> list[int]:
    """The other processes that have ``path`` open (Linux /proc; empty where it cannot be read)."""
    target = os.path.realpath(path)
    found = []
    try:
        pids = [p for p in os.listdir("/proc") if p.isdigit() and int(p) != os.getpid()]
    except OSError:
        return []
    for pid in pids:
        try:
            for fd in os.listdir(f"/proc/{pid}/fd"):
                if os.readlink(f"/proc/{pid}/fd/{fd}") == target:
                    found.append(int(pid))
                    break
        except OSError:
            continue
    return found


def restore(config: Config, archive: str | Path) -> list[str]:
    """Put the database and files of a backup back. Returns what was restored.

    In two steps, so that a full disk or a read-only folder never leaves a restored database with the current key:
    every file is first written next to its destination (``<file>.restoring``) and every current one copied aside
    (``<file>.before-restore``); only then are they all swapped in. If a swap fails, the ones already swapped are
    put back."""
    with tempfile.TemporaryDirectory(prefix="mas-restore-") as tmp:
        _read_archive(Path(archive), tmp)
        plan: list[tuple[str, str]] = [(os.path.join(tmp, "mas.db"), config.db_path)]
        for name, dest in _files(config).items():
            src = os.path.join(tmp, "files", name)
            if os.path.isfile(src):
                if name == "config.toml":
                    current = Path(dest).read_text(encoding="utf-8") if Path(dest).is_file() else ""
                    text = Path(src).read_text(encoding="utf-8", errors="replace")
                    Path(src).write_text(keep_paths(text, current), encoding="utf-8")
                plan.append((src, dest))
        staged: list[str] = []
        asides: dict[str, str] = {}
        try:
            for src, dest in plan:  # 1. everything written, nothing replaced
                dest_path = Path(dest)
                dest_path.parent.mkdir(parents=True, exist_ok=True)
                if dest_path.exists():
                    aside = Path(f"{dest}.before-restore")
                    if aside.exists() or aside.is_symlink():  # an earlier restore's copy: kept under its own date
                        stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime(aside.lstat().st_mtime))
                        older, n = Path(f"{aside}-{stamp}"), 1
                        while older.exists() or older.is_symlink():
                            older, n = Path(f"{aside}-{stamp}-{n}"), n + 1
                        os.replace(aside, older)
                    shutil.copy2(dest_path, aside)
                    asides[dest] = str(aside)
                stage = f"{dest}.restoring"
                staged.append(stage)
                shutil.copyfile(src, stage)
                os.chmod(stage, 0o600)
                with open(stage, "rb") as fh:
                    os.fsync(fh.fileno())
        except OSError as exc:
            for stage in staged:
                Path(stage).unlink(missing_ok=True)
            raise SelfBackupError(f"nothing was changed: {exc.strerror or exc} ({getattr(exc, 'filename', '') or ''})") from None
        done: list[str] = []
        try:
            for _, dest in plan:  # 2. swapped in
                os.replace(f"{dest}.restoring", dest)
                done.append(dest)
        except OSError as exc:
            for dest in done:
                if dest in asides:
                    shutil.copyfile(asides[dest], f"{dest}.restoring")
                    os.chmod(f"{dest}.restoring", 0o600)
                    os.replace(f"{dest}.restoring", dest)
                else:  # there was none before
                    Path(dest).unlink(missing_ok=True)
            for _, dest in plan:
                Path(f"{dest}.restoring").unlink(missing_ok=True)
            raise SelfBackupError(f"the restore failed and was undone: {exc.strerror or exc}") from None
        for suffix in ("-wal", "-shm"):  # leftovers of the replaced database
            Path(config.db_path + suffix).unlink(missing_ok=True)
    return done


# -- every night ---------------------------------------------------------------------------------------------

NIGHT = range(3, 5)  # hours (server time) of the nightly backup
DAY = 20 * 3600  # at most one per window
AUTO = "selfbackup:auto"  # setting: "0" turns the nightly backup off, on by default
LAST = "selfbackup:last"


FAILED = "selfbackup:failed"  # why the last nightly backup failed ("" once one works again)


def auto_enabled(db) -> bool:
    return db.get_setting(AUTO) != "0"


def nightly(db, config: Config, now: float | None = None, directory: str | Path | None = None, keep: int = 7) -> Path | None:
    """Back up once a night, between 3 and 5 a.m., unless it was turned off. Returns the archive or None."""
    now = now or time.time()
    if not auto_enabled(db) or datetime.fromtimestamp(now).hour not in NIGHT:
        return None
    if now - float(db.get_setting(LAST) or 0) < DAY:
        return None
    db.set_setting(LAST, str(now))
    try:
        path = create(config, directory, keep, now)
    except (SelfBackupError, OSError, sqlite3.Error) as exc:
        db.audit("selfbackup", "mas-backup", False, detail=str(exc)[:300])
        db.set_setting(FAILED, str(exc)[:300])  # the Health page and the host alerts say it the same night
        return None
    db.audit("selfbackup", "mas-backup", True, detail=f"{path.name} (nightly)")
    db.set_setting(FAILED, "")
    return path
