"""``mas self-update``: refresh the source, reinstall, rebuild the dashboard, restart."""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import re
import shutil
import stat
import subprocess
import tarfile
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path, PurePosixPath, PureWindowsPath

from mas.config import Config

KEEP_BACKUPS = 2
REPOSITORY = "https://github.com/SyanCode/Mas.git"


class UpdateError(Exception):
    pass


def _run(argv: list[str], cwd: Path | None = None, log=print, env: dict | None = None) -> None:
    from mas.host import Host
    from mas.platform import translate_argv
    argv = translate_argv(argv, Host().init_system)  # OpenRC: rc-service mas restart, …
    log(f"$ {' '.join(argv)}")
    proc = subprocess.run(argv, cwd=cwd, check=False, env=env)
    if proc.returncode != 0:
        raise UpdateError(f"command failed ({proc.returncode}): {' '.join(argv)}")


def _extract(tarball: Path, dest: Path) -> Path:
    with tarfile.open(tarball) as tar:
        try:
            tar.extractall(dest, filter="data")
        except TypeError:  # Python without extraction filters
            for member in tar.getmembers():
                # Validate names using both archive (POSIX) and host (Windows)
                # path rules, then reject links and special files. Without the
                # data filter, a link could redirect a later archive member
                # outside dest even when that member's own name looks safe.
                posix = PurePosixPath(member.name)
                windows = PureWindowsPath(member.name)
                if (posix.is_absolute() or windows.is_absolute() or windows.drive
                        or ".." in posix.parts or ".." in windows.parts):
                    raise UpdateError(f"unsafe path in archive: {member.name}")
                if not (member.isdir() or member.isfile()):
                    raise UpdateError(f"unsupported member in archive: {member.name}")
            tar.extractall(dest)
    root = dest
    entries = [p for p in dest.iterdir()]
    if len(entries) == 1 and entries[0].is_dir():  # archive with a top-level folder
        root = entries[0]
    if not (root / "pyproject.toml").is_file() or not (root / "mas").is_dir():
        raise UpdateError("this archive does not look like the Mas source tree")
    return root


def replace_source(config: Config, tarball: Path, log=print) -> Path | None:
    """The previous source folder, kept aside (None if there was none)."""
    src = Path(config.src_dir)
    backup = None
    with tempfile.TemporaryDirectory(dir=src.parent) as tmp:
        new_root = _extract(tarball, Path(tmp))
        if src.exists():
            backup = src.with_name(f"{src.name}.mas-bak-{time.strftime('%Y%m%d%H%M%S')}")
            src.rename(backup)
            log(f"previous source kept in {backup}")
        shutil.move(str(new_root), str(src))
    backups = sorted(src.parent.glob(f"{src.name}.mas-bak-*"))
    for old in backups[:-KEEP_BACKUPS]:
        shutil.rmtree(old, ignore_errors=True)
    return backup


def build_web(src: Path, log=print) -> None:
    web = src / "web"
    if not (web / "package.json").is_file():
        return
    npm = shutil.which("npm")
    if npm is None:
        raise UpdateError("npm not found: install nodejs/npm to build the dashboard")
    drop = unprivileged()
    if drop is None:  # not root (a developer's machine), or no setpriv / build user here
        if os.geteuid() == 0:
            log("warning: setpriv or an unprivileged user is missing: the dashboard is built as root "
                "(install util-linux to build it unprivileged)")
        _run([npm, "ci", "--no-audit", "--no-fund"], cwd=web, log=log)
        _run([npm, "run", "build"], cwd=web, log=log)
        return
    # The install scripts of hundreds of npm packages run during `npm ci`: never as root. The dashboard is built
    # by mas_build in a copy of web/, and only its static output comes back (owned by root).
    uid, gid, prefix = drop
    # next the source (/opt/mas), not in /tmp: hardened servers mount /tmp noexec, and npm runs node_modules/.bin there
    with tempfile.TemporaryDirectory(prefix=".mas-web-", dir=src.parent) as tmp:
        build = Path(tmp) / "web"
        shutil.copytree(web, build, symlinks=True, ignore=shutil.ignore_patterns("node_modules", ".next", "out"))
        for path in [Path(tmp), *Path(tmp).rglob("*")]:
            os.lchown(path, uid, gid)
        env = {k: v for k, v in os.environ.items() if k in PASSED_ENV or k.lower().endswith("_proxy")}
        env.update(HOME=tmp, npm_config_cache=f"{tmp}/.npm", NEXT_TELEMETRY_DISABLED="1",
                   PATH=os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"))
        _run([*prefix, npm, "ci", "--no-audit", "--no-fund"], cwd=build, log=log, env=env)
        _run([*prefix, npm, "run", "build"], cwd=build, log=log, env=env)
        if os.geteuid() == 0 and _uid_name(uid) == BUILD_USER:  # never nobody's: other daemons run as it
            stop_processes_of(uid)
        fresh = web / "out.mas-new"
        shutil.rmtree(fresh, ignore_errors=True)
        copy_built(build / "out", fresh, uid)  # only the build's own regular files, never what a link points to
        if not (fresh / "index.html").is_file():
            shutil.rmtree(fresh, ignore_errors=True)
            raise UpdateError("the dashboard build produced no out/index.html")
        old = web / "out.mas-old"
        shutil.rmtree(old, ignore_errors=True)
        if (web / "out").exists():
            (web / "out").rename(old)
        fresh.rename(web / "out")
        shutil.rmtree(old, ignore_errors=True)


def copy_built(src: Path, dst: Path, owner: int) -> None:
    """Copy, as root, the output of a build made by an unprivileged user: directories and regular files that this
    user owns, opened without following links (a dependency's script could leave a link to /etc/mas/secret.key, or
    replace a file by one while root copies). Anything else is refused: the copy is served without a login."""
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK

    def walk(dir_fd: int, target: Path) -> None:
        target.mkdir(mode=0o755)
        for name in sorted(os.listdir(dir_fd)):
            try:
                fd = os.open(name, flags | getattr(os, "O_CLOEXEC", 0), dir_fd=dir_fd)
            except OSError as exc:
                raise UpdateError(f"the dashboard build left {name!r}, which is not a plain file: {exc.strerror}") from None
            try:
                st = os.fstat(fd)
                if st.st_uid != owner:
                    raise UpdateError(f"the dashboard build left {name!r}, owned by another user")
                if stat.S_ISDIR(st.st_mode):
                    walk(fd, target / name)
                elif stat.S_ISREG(st.st_mode) and st.st_nlink == 1:
                    with os.fdopen(os.dup(fd), "rb") as reader, open(target / name, "xb") as writer:
                        shutil.copyfileobj(reader, writer)
                    (target / name).chmod(0o644)
                else:
                    raise UpdateError(f"the dashboard build left {name!r}, which is not a plain file")
            finally:
                os.close(fd)

    try:
        top = os.open(src, flags | os.O_DIRECTORY)
    except OSError:
        raise UpdateError("the dashboard build produced no out/ folder") from None
    try:
        if os.fstat(top).st_uid != owner:
            raise UpdateError("the dashboard build's out/ folder is owned by another user")
        walk(top, dst)
    except Exception:
        shutil.rmtree(dst, ignore_errors=True)
        raise
    finally:
        os.close(top)


PASSED_ENV = ("LANG", "LC_ALL", "NODE_EXTRA_CA_CERTS", "SSL_CERT_FILE", "npm_config_registry", "NODE_OPTIONS")


BUILD_USER = "mas_build"  # an app user is mas-<id>, never with "_": no app can be it


def _build_user():
    """The user the dashboard is built by: mas_build, made when missing (no home, no shell, no login). nobody is
    shared with other daemons and with the browser audit's Chromium, which opens any site: a process of theirs
    could rewrite the build while it runs. Falls back to nobody when no user can be made."""
    import pwd
    try:
        return pwd.getpwnam(BUILD_USER)
    except KeyError:
        pass
    shell = next((p for p in ("/usr/sbin/nologin", "/sbin/nologin", "/bin/false") if os.path.exists(p)), "/bin/false")
    for argv in (["useradd", "--system", "--no-create-home", "--home-dir", "/nonexistent", "--shell", shell,
                  "--user-group", BUILD_USER],
                 ["adduser", "-S", "-D", "-H", "-h", "/nonexistent", "-s", shell, BUILD_USER]):  # Alpine (busybox)
        if shutil.which(argv[0]) is None:
            continue
        try:
            subprocess.run(argv, capture_output=True, timeout=30, check=False)
        except (OSError, subprocess.SubprocessError):
            continue
        try:
            return pwd.getpwnam(BUILD_USER)
        except KeyError:
            continue
    try:
        return pwd.getpwnam("nobody")
    except KeyError:
        return None


def _uid_name(uid: int) -> str | None:
    import pwd
    try:
        return pwd.getpwuid(uid).pw_name
    except KeyError:
        return None


def stop_processes_of(uid: int) -> None:
    """Kill what a build left running as ``uid`` (a postinstall script's background process), so nothing of it
    changes the output while root copies it. Only for the build user's own uid."""
    import signal
    for entry in os.listdir("/proc"):
        if not entry.isdigit():
            continue
        try:
            with open(f"/proc/{entry}/status", encoding="utf-8") as status:
                real = next((line.split()[1] for line in status if line.startswith("Uid:")), None)
        except OSError:
            continue
        if real == str(uid):
            try:
                os.kill(int(entry), signal.SIGKILL)
            except OSError:
                pass


def unprivileged() -> tuple[int, int, list[str]] | None:
    """(uid, gid, argv prefix) to run a command as the build user, when running as root with setpriv; else None."""
    setpriv = shutil.which("setpriv")
    if os.geteuid() != 0 or setpriv is None:
        return None
    user = _build_user()
    if user is None or user.pw_uid == 0:
        return None
    return user.pw_uid, user.pw_gid, [setpriv, f"--reuid={user.pw_uid}", f"--regid={user.pw_gid}", "--clear-groups", "--"]


DASHBOARD_VHOSTS = (Path("/etc/nginx/sites-available/mas.conf"), Path("/etc/nginx/conf.d/mas.conf"))
DASHBOARD_VHOST = next((p for p in DASHBOARD_VHOSTS if p.is_file()), DASHBOARD_VHOSTS[0])  # Debian, or the others


def _holds_quic(path: Path) -> bool:
    """HTTP/3 for the dashboard too, when Mas's default HTTPS server holds the QUIC socket."""
    try:
        return "quic reuseport" in path.read_text(encoding="utf-8")
    except OSError:
        return False


def refresh_dashboard_vhost(src: Path, log=print) -> None:
    """Re-render the dashboard vhost from the new template (backup, nginx -t, restore on failure)."""
    template = src / "deploy" / "nginx-mas.conf"
    if not DASHBOARD_VHOST.is_file() or not template.is_file():
        return
    current = DASHBOARD_VHOST.read_text(encoding="utf-8")
    match = re.search(r"server_name\s+([^;\s]+);", current)
    if not match:
        return
    from mas.templates import DEFAULT_TLS_PATH, adapt, nginx_version
    try:
        version = subprocess.run(["nginx", "-v"], capture_output=True, text=True, check=False, timeout=10)
        found = nginx_version(version.stderr + version.stdout)
    except (OSError, subprocess.SubprocessError):
        found = None
    # as the installer writes it: no [::] listen without IPv6, http2 on where listen … http2 is deprecated
    rendered = adapt(template.read_text(encoding="utf-8").replace("__DOMAIN__", match.group(1)),
                     Path("/proc/net/if_inet6").exists(), found is not None and found >= (1, 25, 1),
                     _holds_quic(Path(DEFAULT_TLS_PATH)))
    if rendered == current:
        return
    backup = DASHBOARD_VHOST.with_name(f"{DASHBOARD_VHOST.name}.mas-bak-{time.strftime('%Y%m%d%H%M%S')}")
    shutil.copy2(DASHBOARD_VHOST, backup)
    _write_atomic(DASHBOARD_VHOST, rendered)
    test = subprocess.run(["nginx", "-t"], capture_output=True, text=True, check=False)
    if test.returncode != 0:
        shutil.copy2(backup, DASHBOARD_VHOST)
        log(f"nginx -t failed with the new dashboard vhost, previous one restored:\n{test.stderr}")
        return
    _run(["systemctl", "reload", "nginx"], log=log)
    log(f"dashboard vhost updated (previous: {backup})")


UNIT_PATH = Path("/etc/systemd/system/mas.service")


def _write_atomic(path: Path, text: str, mode: int = 0o644) -> None:
    """Written whole or not at all (a full disk cuts a plain write in the middle: nginx or Mas would not start)."""
    tmp = path.with_name(f".{path.name}.mas-tmp")
    try:
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except OSError:
        tmp.unlink(missing_ok=True)
        raise


def refresh_unit(src: Path, log=print) -> None:
    """Install the mas.service of the new version (resource settings…) when it changed."""
    template = src / "deploy" / "mas.service"
    if not UNIT_PATH.is_file() or not template.is_file():
        return
    rendered = template.read_text(encoding="utf-8")
    if rendered == UNIT_PATH.read_text(encoding="utf-8"):
        return
    backup = UNIT_PATH.with_name(f"{UNIT_PATH.name}.mas-bak-{time.strftime('%Y%m%d%H%M%S')}")
    shutil.copy2(UNIT_PATH, backup)
    _write_atomic(UNIT_PATH, rendered)
    _run(["systemctl", "daemon-reload"], log=log)
    log(f"mas.service updated (previous: {backup})")


OPENRC_PATH = Path("/etc/init.d/mas")
OPENRC_BACKUPS = Path("/etc/mas")


RUNIT_PATH = Path("/etc/sv/mas/run")
DINIT_PATH = Path("/etc/dinit.d/mas")
DINIT_RUN_PATH = Path("/etc/mas/dinit/mas.run")


def _service_files() -> list[tuple[Path, str, int]]:
    """(file, its deploy/ template, mode) of Mas's own service on this server, when Mas wrote it (else none)."""
    def text(path: Path) -> str:
        try:
            return path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return ""
    if OPENRC_PATH.is_file():
        current = text(OPENRC_PATH)
        if current.startswith("#!/sbin/openrc-run"):
            return [(OPENRC_PATH, "mas.openrc", 0o755)]
        return [(OPENRC_PATH, "mas.sysv", 0o755)] if "mas-supervise:" in current else []
    if DINIT_PATH.is_file():
        if "mas-dinit-service" not in text(DINIT_PATH):
            return []
        return [(DINIT_PATH, "mas.dinit", 0o644)] + (
            [(DINIT_RUN_PATH, "mas.runit", 0o700)] if "mas-runit-run" in text(DINIT_RUN_PATH) else [])
    return [(RUNIT_PATH, "mas.runit", 0o755)] if "mas-runit-run" in text(RUNIT_PATH) else []


def refresh_openrc(src: Path, log=print) -> None:
    """OpenRC (Alpine…), sysvinit (Devuan), runit (Void) and dinit (Artix): install Mas's service files of the new
    version when they changed (taken on the restart), those written for the init system already there. A file
    someone else wrote is left alone."""
    for path, name, mode in _service_files():
        template = src / "deploy" / name
        if not template.is_file():
            continue
        rendered = template.read_text(encoding="utf-8")
        if rendered == path.read_text(encoding="utf-8", errors="replace"):
            continue
        # Not next to it: every file of /etc/init.d (or /etc/dinit.d) is a service.
        backup = OPENRC_BACKUPS / f"{name}.mas-bak-{time.strftime('%Y%m%d%H%M%S')}"
        backup.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(path, backup)
        backup.chmod(0o644 if mode != 0o700 else 0o600)
        _write_atomic(path, rendered, mode)
        log(f"{path} updated (previous: {backup})")


LOGROTATE_PATH = Path("/etc/logrotate.d/mas")


def refresh_logrotate(src: Path, log=print) -> None:
    """OpenRC, sysvinit and runit: the rotation of /var/log/mas.log and /var/log/mas/*.log, as install.sh writes it. A
    file without the "# Written by Mas" line is the administrator's and stays."""
    template = src / "deploy" / "mas.logrotate"
    if not (OPENRC_PATH.is_file() or RUNIT_PATH.is_file() or DINIT_PATH.is_file()) or not template.is_file() \
            or not LOGROTATE_PATH.parent.is_dir():
        return
    rendered = template.read_text(encoding="utf-8")
    try:
        current = LOGROTATE_PATH.read_text(encoding="utf-8")
    except FileNotFoundError:
        current = None
    except OSError:
        return
    if current == rendered or (current is not None and not current.startswith("# Written by Mas")):
        return
    _write_atomic(LOGROTATE_PATH, rendered)
    log("/etc/logrotate.d/mas updated")


CHECK_TTL = 6 * 3600
CHECK_TIMEOUT = 2


def local_head(src: Path) -> tuple[str, str] | None:
    """(branch, commit) of the source checkout, read from .git without running git
    (git refuses a root-owned repository to other users)."""
    git = src / ".git"
    try:
        head = (git / "HEAD").read_text(encoding="utf-8").strip()
        if not head.startswith("ref: refs/heads/"):
            return None  # detached
        ref = head[len("ref: "):]
        loose = git / ref
        if loose.is_file():
            return ref[len("refs/heads/"):], loose.read_text(encoding="utf-8").strip()
        for line in (git / "packed-refs").read_text(encoding="utf-8").splitlines():
            sha, _, name = line.partition(" ")
            if name == ref:
                return ref[len("refs/heads/"):], sha
    except OSError:
        return None
    return None


SLUG = REPOSITORY.removeprefix("https://github.com/").removesuffix(".git")


def compare_url(sha: str, branch: str) -> str:
    """How far the branch is ahead of a commit. The first page of this answer carries the diff of every changed file
    (megabytes for a server a few weeks behind); the second one has the same counts without it."""
    return f"https://api.github.com/repos/{SLUG}/compare/{sha}...{branch}?per_page=1&page=2"


def _commits_behind(sha: str, branch: str) -> int:
    req = urllib.request.Request(compare_url(sha, branch),
                                 headers={"Accept": "application/vnd.github+json", "User-Agent": "mas-update-check"})
    try:
        with urllib.request.urlopen(req, timeout=CHECK_TIMEOUT) as res:
            data = json.load(res)
    except urllib.error.HTTPError as exc:
        if exc.code == 404:  # commit unknown to GitHub (history rewritten): an update is needed
            return 1
        raise
    return int(data.get("ahead_by", 0)) if data.get("status") in ("ahead", "diverged") else 0


def update_available(config: Config, now: float | None = None, fetch=_commits_behind) -> int:
    """Commits the installed Mas is behind the official repository (0 if unknown).

    Cached for a few hours next to the database; skipped when the cache cannot be written
    (not root), so a plain ``mas`` never waits on the network more than once in a while."""
    head = local_head(Path(config.src_dir))
    if head is None:
        return 0
    branch, sha = head
    cache = Path(config.db_path).parent / "update-check.json"
    now = now or time.time()
    try:
        cached = json.loads(cache.read_text(encoding="utf-8"))
        if cached.get("sha") == sha and now - cached.get("checked_at", 0) < CHECK_TTL:
            return int(cached.get("behind", 0))
    except (OSError, ValueError):
        pass
    if not os.access(cache.parent, os.W_OK):
        return 0
    try:
        behind = fetch(sha, branch)
    except (OSError, ValueError):
        behind = 0  # offline or rate-limited: retried after the TTL
    try:
        cache.write_text(json.dumps({"sha": sha, "checked_at": now, "behind": behind}), encoding="utf-8")
    except OSError:
        pass
    return behind


def _git_output(src: Path, *args: str) -> str:
    proc = subprocess.run(["git", "-C", str(src), *args], capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        raise UpdateError(f"git {' '.join(args)} failed: {proc.stderr.strip()}")
    return proc.stdout.strip()


def update_checkout(src: Path, log=print) -> None:
    """Move the checkout to the published branch, even after a force-push; local edits stop it."""
    branch = _git_output(src, "rev-parse", "--abbrev-ref", "HEAD")
    if branch == "HEAD":
        raise UpdateError(f"{src} is on a detached HEAD: check out a branch first")
    changed = _git_output(src, "status", "--porcelain", "--untracked-files=no")
    if changed:
        raise UpdateError(f"{src} has local changes, nothing was updated:\n{changed}")
    remote = _git_output(src, "remote", "get-url", "origin")
    if re.match(r"(?i)(http|git)://", remote):
        # what is fetched runs as root: never over a connection anyone on the way can change
        raise UpdateError(f"{src} is updated from {remote}, which is not encrypted: "
                          f"git -C {src} remote set-url origin {REPOSITORY}")
    _run(["git", "-C", str(src), "fetch", "--prune", "origin"], log=log)
    _run(["git", "-C", str(src), "reset", "--hard", f"origin/{branch}"], log=log)


HEALTH_WAIT = 90  # seconds the new version has to answer after the restart


def _serving(config: Config, wait: float = HEALTH_WAIT) -> bool:
    """Mas answers on its port (the version just started: the restart waited for the old one to stop)."""
    host = "127.0.0.1"
    if getattr(config, "cluster_role", None) == "agent" and getattr(config, "cluster_address", None):
        host = config.cluster_address  # an agent listens on the private network only
    if ":" in host:
        host = f"[{host}]"
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))  # never through a proxy of the environment
    deadline = time.monotonic() + wait
    while True:
        try:
            with opener.open(f"http://{host}:{config.port}/api/health", timeout=5) as res:
                if res.status == 200:
                    return True
        except (OSError, ValueError):
            pass
        if time.monotonic() > deadline:
            return False
        time.sleep(2)


@contextlib.contextmanager
def update_lock(config: Config, wait: bool = False):
    """One update at a time, whoever started it (the dashboard or a shell): two would install into the same
    virtual environment and build the same dashboard folder at once."""
    path = Path(config.db_path).parent / "self-update.lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_RDWR | os.O_CREAT | getattr(os, "O_CLOEXEC", 0), 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | (0 if wait else fcntl.LOCK_NB))
        except BlockingIOError:
            raise UpdateError("an update of Mas is already running") from None
        yield
    finally:
        os.close(fd)  # releases the lock


def update_running(config: Config) -> bool:
    try:
        with update_lock(config):
            return False
    except UpdateError:
        return True
    except OSError:
        return False


def _backup_database(config: Config, log=print) -> None:
    """A copy of the database next to it before the new version opens it (and migrates it)."""
    import sqlite3
    db = Path(config.db_path)
    if not db.is_file():
        return
    dest = db.with_name(db.name + ".before-update")
    tmp = dest.with_name(dest.name + ".partial")
    tmp.unlink(missing_ok=True)
    src = sqlite3.connect(db, timeout=30)
    try:
        out = sqlite3.connect(tmp)
        try:
            src.backup(out)
        finally:
            out.close()
    finally:
        src.close()
    os.chmod(tmp, 0o600)
    os.replace(tmp, dest)
    log(f"database copied to {dest}")


def self_update(config: Config, tarball: Path | None = None, restart: bool = True, log=print,
                serving=_serving) -> None:
    """Install the new version; if any step fails, or the new version does not answer after the restart, the
    previous source, dashboard and services are put back (and Mas restarted on them)."""
    with update_lock(config):
        _self_update(config, tarball, restart, log, serving)


def _self_update(config: Config, tarball: Path | None, restart: bool, log, serving) -> None:
    src = Path(config.src_dir)
    prev_sha: str | None = None
    kept: Path | None = None  # the previous source folder, put aside
    out, out_prev = src / "web" / "out", src / "web" / "out.mas-prev"
    shutil.rmtree(out_prev, ignore_errors=True)
    if tarball is None and (src / ".git").exists():
        prev_sha = _git_output(src, "rev-parse", "HEAD")
        if out.is_dir():  # git checks out no build: the current dashboard, to put back
            shutil.copytree(out, out_prev, symlinks=True)

    def roll_back(restarted: bool) -> str:
        log("putting the previous version back")
        if prev_sha is not None:
            _run(["git", "-C", str(src), "reset", "--hard", prev_sha], log=log)
            if out_prev.is_dir():
                shutil.rmtree(out, ignore_errors=True)
                out_prev.rename(out)
        elif kept is not None:
            failed = src.with_name(f"{src.name}.mas-failed-{time.strftime('%Y%m%d%H%M%S')}")
            if src.exists():
                src.rename(failed)  # kept to look at what went wrong: the last KEEP_BACKUPS only
            kept.rename(src)
            for old in sorted(src.parent.glob(f"{src.name}.mas-failed-*"))[:-KEEP_BACKUPS]:
                shutil.rmtree(old, ignore_errors=True)
        else:
            return "the previous source was not kept: reinstall it"
        _run([str(Path(config.venv_dir) / "bin" / "pip"), "install", "--quiet", "--upgrade", str(src)], log=log)
        for refresh in (refresh_dashboard_vhost, refresh_unit, refresh_openrc, refresh_logrotate):
            refresh(src, log=log)
        if restarted:
            _run(["systemctl", "restart", "mas"], log=log)
        return f"the previous version ({prev_sha[:12] if prev_sha else kept}) is back"

    def guarded(step, *args, **kw):
        try:
            return step(*args, **kw)
        except (UpdateError, OSError) as exc:
            try:
                back = roll_back(False)
            except (UpdateError, OSError) as again:
                back = f"putting the previous version back failed too: {again}"
            raise UpdateError(f"{exc}\n{back}; nothing else was changed") from None

    if tarball is not None:
        kept = replace_source(config, tarball, log=log)
    elif (src / ".git").exists():
        update_checkout(src, log=log)
    else:
        # Installed from an archive: switch to a git checkout of the official repository.
        log(f"{src} is not a git checkout, cloning {REPOSITORY}")
        with tempfile.TemporaryDirectory(dir=src.parent) as tmp:
            clone = Path(tmp) / "src"
            _run(["git", "clone", "--quiet", REPOSITORY, str(clone)], log=log)
            if src.exists():
                kept = src.with_name(f"{src.name}.mas-bak-{time.strftime('%Y%m%d%H%M%S')}")
                src.rename(kept)
                log(f"previous source kept in {kept}")
            shutil.move(str(clone), str(src))

    # What can fail slowly (the dashboard build) comes before the virtual environment the running Mas imports from.
    guarded(build_web, src, log=log)
    pip = Path(config.venv_dir) / "bin" / "pip"
    guarded(_run, [str(pip), "install", "--quiet", "--upgrade", str(src)], log=log)
    for refresh in (refresh_dashboard_vhost, refresh_unit, refresh_openrc, refresh_logrotate):
        guarded(refresh, src, log=log)
    if restart:
        guarded(_backup_database, config, log=log)
        _run(["systemctl", "restart", "mas"], log=log)
        if not serving(config):
            try:
                back = roll_back(True)
                back += " and answers again" if serving(config) else \
                    ", but does not answer either: see its log (mas logs mas, or /var/log/mas.log)"
            except (UpdateError, OSError) as exc:
                back = f"putting the previous version back failed: {exc}"
            raise UpdateError(f"the new version did not answer on port {config.port} within {HEALTH_WAIT}s: {back}"
                              f" (its database copy: {config.db_path}.before-update)")
    shutil.rmtree(out_prev, ignore_errors=True)


if __name__ == "__main__":  # the installer: python -m mas.selfupdate build-web <src>
    import sys
    if sys.argv[1:2] == ["build-web"] and len(sys.argv) == 3:
        build_web(Path(sys.argv[2]))
    else:
        raise SystemExit("usage: python -m mas.selfupdate build-web <src>")
