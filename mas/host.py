"""Access to the host system.

Every collector reads the machine through a ``Host`` so the whole detection
pipeline can run against a fixture directory (tests, non-Linux dev machines).
Paths handled here are always *virtual* POSIX paths ("/etc/nginx/...").

Nothing in this module writes to the system. Commands are executed with an
argument list, never through a shell.
"""

from __future__ import annotations

import errno
import fnmatch
import http.client
import json
import logging
import os
import shutil
import socket
import stat
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any, BinaryIO

log = logging.getLogger(__name__)

DOCKER_SOCKET = "/var/run/docker.sock"
MAX_READ_BYTES = 4 * 1024 * 1024
# Folders whose every file is read (every file of /etc/init.d is a service): their backups go elsewhere.
BACKUP_ELSEWHERE = {"/etc/init.d": "/etc/mas/backups/init.d", "/etc/dinit.d": "/etc/mas/backups/dinit.d",
                    "/etc/mas/dinit": "/etc/mas/backups/dinit"}
# runit service folders (Void, Artix): the copy of a ``run`` script is kept outside its folder, removed with the app.
RUNIT_SV_DIRS = ("/etc/sv", "/etc/runit/sv")
RUNIT_BACKUPS = "/etc/mas/backups/sv"


@dataclass
class CommandResult:
    returncode: int
    stdout: str
    stderr: str = ""

    @property
    def ok(self) -> bool:
        return self.returncode == 0


class _UnixHTTPConnection(http.client.HTTPConnection):
    def __init__(self, socket_path: str, timeout: float) -> None:
        super().__init__("localhost", timeout=timeout)
        self._socket_path = socket_path

    def connect(self) -> None:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(self.timeout)
        sock.connect(self._socket_path)
        self.sock = sock



def _write_at(dfd: int, name: str, content: bytes | BinaryIO, mode: int,
              owner: tuple[int, int] | None = None) -> None:
    """Write ``name`` in the open folder ``dfd`` through a new temporary file (never a link someone left there),
    then rename it over ``name`` (a link there is replaced, not followed)."""
    tmp = f".{name}.mas-tmp"
    try:
        os.unlink(tmp, dir_fd=dfd)
    except FileNotFoundError:
        pass
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, mode, dir_fd=dfd)
    with os.fdopen(fd, "wb") as out:
        if isinstance(content, bytes):
            out.write(content)
        else:
            shutil.copyfileobj(content, out)
        if owner is not None and os.geteuid() == 0:
            os.fchown(out.fileno(), *owner)  # on the open file: never a path its user could swap meanwhile
        os.fchmod(out.fileno(), mode)
    os.replace(tmp, name, src_dir_fd=dfd, dst_dir_fd=dfd)

class Host:
    """The real machine. ``root`` is "/" except in tests."""

    def __init__(self, root: str | Path = "/", timeout: float = 10.0) -> None:
        self.root = Path(root)
        self.timeout = timeout

    # -- paths -----------------------------------------------------------

    def real(self, path: str) -> Path:
        p = PurePosixPath(path)
        parts = p.parts[1:] if p.is_absolute() else p.parts
        return self.root.joinpath(*parts)

    def virtual(self, real_path: Path) -> str:
        rel = Path(real_path).relative_to(self.root)
        return "/" + rel.as_posix() if rel.parts else "/"

    def exists(self, path: str) -> bool:
        try:
            return self.real(path).exists()
        except OSError:
            return False

    def is_dir(self, path: str) -> bool:
        try:
            return self.real(path).is_dir()
        except OSError:
            return False

    def is_file(self, path: str) -> bool:
        try:
            return self.real(path).is_file()
        except OSError:
            return False

    def read_bytes(self, path: str, max_bytes: int = MAX_READ_BYTES, follow: bool = True) -> bytes | None:
        """Regular files only: a FIFO or a device planted by a build (package.json, a log) would block root's read
        forever. ``follow=False`` for files of a release: a link there could point at any file root can read."""
        flags = os.O_RDONLY | os.O_NONBLOCK | (0 if follow else os.O_NOFOLLOW)
        try:
            fd = os.open(self.real(path), flags)
        except OSError:
            return None
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                return None
            with os.fdopen(fd, "rb", closefd=False) as fh:
                return fh.read(max_bytes)
        except OSError:
            return None
        finally:
            os.close(fd)

    def file_id(self, path: str) -> tuple[int, int] | None:
        """(inode, size): a log that was rotated has another inode."""
        try:
            st = os.stat(self.real(path))
        except OSError:
            return None
        return st.st_ino, st.st_size

    def _open_log(self, path: str):
        """A log file read as it grows (nginx's): a regular file with a single link, never through a symbolic link,
        and never blocking (a FIFO planted in a log folder its owner may write would hang root's read)."""
        fd = os.open(self.real(path), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
            os.close(fd)
            raise OSError(errno.EPERM, "not a plain log file")
        return os.fdopen(fd, "rb")

    def read_from(self, path: str, offset: int, max_bytes: int) -> bytes:
        try:
            with self._open_log(path) as fh:
                fh.seek(offset)
                return fh.read(max_bytes)
        except OSError:
            return b""

    def read_tail(self, path: str, max_bytes: int) -> bytes:
        """The last ``max_bytes`` of a file (a log), from its first complete line."""
        try:
            with self._open_log(path) as fh:
                fh.seek(0, os.SEEK_END)
                size = fh.tell()
                fh.seek(max(0, size - max_bytes))
                data = fh.read(max_bytes)
        except OSError:
            return b""
        return data.split(b"\n", 1)[1] if size > max_bytes and b"\n" in data else data

    def read_text(self, path: str, max_bytes: int = MAX_READ_BYTES, follow: bool = True) -> str | None:
        data = self.read_bytes(path, max_bytes, follow)
        return None if data is None else data.decode("utf-8", errors="replace")

    def listdir(self, path: str) -> list[str]:
        try:
            return sorted(os.listdir(self.real(path)))
        except OSError:
            return []

    def glob(self, pattern: str) -> list[str]:
        """Expand a virtual glob pattern, returning sorted virtual paths."""
        p = PurePosixPath(pattern)
        parts = p.parts[1:] if p.is_absolute() else p.parts
        if not parts:
            return []
        try:
            matches = self.root.glob("/".join(parts))
            return sorted(self.virtual(m) for m in matches)
        except (OSError, ValueError):
            return []

    def readlink(self, path: str) -> str | None:
        try:
            return os.readlink(self.real(path))
        except OSError:
            return None

    def tail(self, path: str, lines: int, chunk: int = 64 * 1024, owner: int | None = None) -> list[str] | None:
        """Last ``lines`` lines of a regular file, reading backwards from the end. Never through a symbolic link
        (the last part of the path) nor a file with another hard link (where fs.protected_hardlinks is off, a user can
        link /etc/shadow into a log folder of theirs); with ``owner``, only a file that user owns: a path a user chose
        (a PM2 log) must not make root read /etc/shadow or the secret key."""
        try:
            fd = os.open(self.real(path), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except OSError:
            return None
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1 or (owner is not None and st.st_uid != owner):
                os.close(fd)
                return None
            with os.fdopen(fd, "rb") as fh:
                fh.seek(0, os.SEEK_END)
                end = pos = fh.tell()
                data = b""
                while pos > 0 and data.count(b"\n") <= lines and end - pos < MAX_READ_BYTES:
                    step = min(chunk, pos)
                    pos -= step
                    fh.seek(pos)
                    data = fh.read(step) + data
        except OSError:
            return None
        return data.decode("utf-8", "replace").splitlines()[-lines:]

    def is_symlink(self, path: str) -> bool:
        try:
            return self.real(path).is_symlink()
        except OSError:
            return False

    def owner_uid(self, path: str) -> int | None:
        try:
            return self.real(path).stat().st_uid
        except OSError:
            return None

    # -- writes (deployments only; discovery never calls these) -----------

    def user_ids(self, user: str) -> tuple[int, int] | None:
        """(uid, gid) of a user of this machine."""
        if str(self.root) == "/":
            import pwd
            try:
                entry = pwd.getpwnam(user)
            except KeyError:
                return None
            return entry.pw_uid, entry.pw_gid
        for line in (self.read_text("/etc/passwd") or "").splitlines():
            parts = line.split(":")
            if len(parts) >= 4 and parts[0] == user and parts[2].isdigit() and parts[3].isdigit():
                return int(parts[2]), int(parts[3])
        return None

    def give(self, folder: str, name: str, uid: int, gid: int, content: bytes | None = None,
             mode: int = 0o700) -> None:
        """A folder (``content`` None) or a file ``name`` in ``folder``, owned by uid:gid. The folder may belong to
        that user, who can swap anything in it for a link or a hard link: the entry is opened without following a
        link and its owner changed on the open descriptor, never on a path (chown -h still follows a hard link)."""
        dfd = os.open(self.real(folder), os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            if content is not None:
                _write_at(dfd, name, content, mode, owner=(uid, gid))
                return
            for _ in range(2):
                try:
                    os.mkdir(name, mode, dir_fd=dfd)
                except FileExistsError:
                    pass
                try:
                    fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=dfd)
                except OSError:  # a link or a file in its place: taken away, then a folder made
                    os.unlink(name, dir_fd=dfd)
                    continue
                try:
                    if os.geteuid() == 0:
                        os.fchown(fd, uid, gid)
                    os.fchmod(fd, mode)
                finally:
                    os.close(fd)
                return
            raise OSError(f"{folder}/{name}: could not be made a folder")
        finally:
            os.close(dfd)

    def makedirs(self, path: str, mode: int = 0o755) -> None:
        self.real(path).mkdir(parents=True, exist_ok=True, mode=mode)

    def write_text(self, path: str, content: str, mode: int = 0o644) -> None:
        """Atomic write: temporary file in the same directory, then rename."""
        self.write_bytes(path, content.encode("utf-8"), mode)

    def write_bytes(self, path: str, content: bytes, mode: int = 0o644) -> None:
        real = self.real(path)
        real.parent.mkdir(parents=True, exist_ok=True)
        dfd = os.open(real.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            _write_at(dfd, real.name, content, mode)
        finally:
            os.close(dfd)

    # Folders a container (or an app's user) can change: a symlink planted there must not send a write of root
    # elsewhere. Every component below ``base`` is opened with O_NOFOLLOW, relative to the one above it.

    def _beneath(self, base: str, path: str) -> list[str]:
        base = base.rstrip("/")
        if not path.startswith(base + "/"):
            raise OSError(errno.EINVAL, f"{path} is not under {base}")
        parts = path[len(base) + 1:].split("/")
        if any(p in ("", ".", "..") for p in parts):
            raise OSError(errno.EINVAL, f"unexpected path {path}")
        return parts

    def _open_dirs(self, base: str, parts: list[str], create: bool) -> int:
        fd = os.open(self.real(base), os.O_RDONLY | os.O_DIRECTORY)
        try:
            for part in parts:
                if create:
                    try:
                        os.mkdir(part, 0o755, dir_fd=fd)
                    except FileExistsError:
                        pass
                nfd = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
                os.close(fd)
                fd = nfd
            return fd
        except BaseException:
            os.close(fd)
            raise

    def write_beneath(self, base: str, path: str, content: bytes | str | BinaryIO, mode: int = 0o644) -> None:
        """Atomic write of ``path`` inside ``base`` that follows no symlink below ``base`` (OSError on one)."""
        parts = self._beneath(base, path)
        dfd = self._open_dirs(base, parts[:-1], create=True)
        try:
            _write_at(dfd, parts[-1], content.encode("utf-8") if isinstance(content, str) else content, mode)
        finally:
            os.close(dfd)

    def remove_beneath(self, base: str, path: str) -> None:
        """Remove the file (or link) ``path`` inside ``base``, without following a symlink below ``base``."""
        parts = self._beneath(base, path)
        try:
            dfd = self._open_dirs(base, parts[:-1], create=False)
        except FileNotFoundError:
            return
        try:
            os.unlink(parts[-1], dir_fd=dfd)
        except FileNotFoundError:
            pass
        finally:
            os.close(dfd)

    def read_bytes_beneath(self, base: str, path: str, max_bytes: int = MAX_READ_BYTES) -> bytes | None:
        """Read ``path`` inside ``base`` (a folder a container or an app user controls) without following any link
        below ``base``, the file itself included: a link planted there cannot make root read a file of its choosing.
        None when there is no regular file."""
        try:
            parts = self._beneath(base, path)
            dfd = self._open_dirs(base, parts[:-1], create=False)
        except OSError:
            return None
        try:
            fd = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dfd)
        except OSError:
            return None
        finally:
            os.close(dfd)
        with os.fdopen(fd, "rb") as fh:
            if not stat.S_ISREG(os.fstat(fh.fileno()).st_mode):
                return None
            return fh.read(max_bytes)

    def read_beneath(self, base: str, path: str, max_bytes: int = MAX_READ_BYTES) -> str | None:
        data = self.read_bytes_beneath(base, path, max_bytes)
        return None if data is None else data.decode("utf-8", errors="replace")

    def listdir_beneath(self, base: str, path: str) -> list[str]:
        """The names in the folder ``path`` inside ``base``, reached without following a link; [] when there is none."""
        try:
            parts = self._beneath(base, path)
            dfd = self._open_dirs(base, parts, create=False)
        except OSError:
            return []
        try:
            return sorted(os.listdir(dfd))
        finally:
            os.close(dfd)

    def backup_beneath(self, base: str, path: str) -> str | None:
        """Like ``backup``, in a folder someone else can change: the file is read and its copy written without
        following any link below ``base`` (a link swapped in meanwhile is neither read nor written through). The copy
        is root's alone (0600). None when there is no regular file to copy."""
        parts = self._beneath(base, path)
        try:
            dfd = self._open_dirs(base, parts[:-1], create=False)
        except OSError:
            return None
        try:
            try:
                fd = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dfd)
            except OSError:
                return None
            with os.fdopen(fd, "rb") as fh:
                if not stat.S_ISREG(os.fstat(fh.fileno()).st_mode):
                    return None
                data = fh.read(MAX_READ_BYTES)
            name = f"{parts[-1]}.mas-bak-{time.strftime('%Y%m%d%H%M%S')}"
            _write_at(dfd, name, data, 0o600)
        finally:
            os.close(dfd)
        return path.rsplit("/", 1)[0] + "/" + name

    def link_beneath(self, base: str, path: str, target: str, owner: tuple[int, int] | None = None,
                     keep_into: str | None = None) -> str:
        """Make ``path`` (inside ``base``) a symbolic link to ``target``, following no link below ``base``: every
        folder on the way is opened with O_NOFOLLOW, and what is there is removed through its folder's descriptor, so
        a folder the app's user swaps for a link meanwhile cannot send root's removal or link elsewhere. A folder
        there moves to ``keep_into`` when it is given, else it is removed with all it holds; a file or link is
        removed. A missing last folder is made, ``owner``'s, as the link is. Returns "moved", "removed" or ""."""
        parts = self._beneath(base, path)
        try:
            dfd = self._open_dirs(base, parts[:-1], create=False)
        except FileNotFoundError:
            dfd = self._open_dirs(base, parts[:-1], create=True)
            if owner and parts[:-1]:
                os.fchown(dfd, *owner)
        name, done = parts[-1], ""
        try:
            try:
                st = os.stat(name, dir_fd=dfd, follow_symlinks=False)
            except FileNotFoundError:
                st = None
            if st is not None and stat.S_ISDIR(st.st_mode):
                if keep_into is not None:
                    os.rename(name, self.real(keep_into), src_dir_fd=dfd)
                    done = "moved"
                else:
                    shutil.rmtree(name, dir_fd=dfd)
                    done = "removed"
            elif st is not None:
                os.unlink(name, dir_fd=dfd)
                done = "removed"
            os.symlink(target, name, dir_fd=dfd)
            if owner:
                os.chown(name, *owner, dir_fd=dfd, follow_symlinks=False)
            return done
        finally:
            os.close(dfd)

    def symlink_beneath(self, base: str, path: str, last: bool = True) -> bool:
        """True when a component of ``path`` below ``base`` is a symlink (the last one too, unless ``last`` is
        False: a file that is a link is replaced, not followed, by write_beneath)."""
        parts = self._beneath(base, path)
        current = base.rstrip("/")
        for part in parts if last else parts[:-1]:
            current = f"{current}/{part}"
            if self.is_symlink(current):
                return True
        return False

    def backup(self, path: str) -> str | None:
        """Copy ``path`` to ``<path>.mas-bak-<timestamp>`` before it is changed. A file of a folder where every file
        counts (an /etc/init.d script: a copy there would be one more service, with the same name inside), or a runit
        ``run`` script (its folder is removed with the app), is copied to /etc/mas/backups/<folder> instead, not
        executable."""
        real = self.real(path)
        if not real.is_file():
            return None
        name = f"{real.name}.mas-bak-{time.strftime('%Y%m%d%H%M%S')}"
        parent = PurePosixPath(path).parent
        elsewhere = BACKUP_ELSEWHERE.get(str(parent))
        if str(parent.parent) in RUNIT_SV_DIRS:  # a runit service folder goes away whole when the app does
            elsewhere = RUNIT_BACKUPS
            name = f"{parent.name}.{name}"
        if elsewhere:
            self.makedirs(elsewhere, mode=0o700)
            dest = self.real(f"{elsewhere}/{name}")
        else:
            dest = real.with_name(name)
        if dest.is_symlink():
            dest.unlink()
        shutil.copy2(real, dest)
        if elsewhere:
            dest.chmod(0o600)
        return self.virtual(dest)

    def symlink_atomic(self, target: str, link: str) -> None:
        real_link = self.real(link)
        tmp = real_link.with_name(f".{real_link.name}.mas-tmp")
        if tmp.is_symlink() or tmp.exists():
            tmp.unlink()
        os.symlink(target, tmp)
        os.replace(tmp, real_link)

    def remove(self, path: str) -> None:
        real = self.real(path)
        if real.is_symlink() or real.is_file():
            real.unlink()
        elif real.is_dir():
            shutil.rmtree(real)

    def rename(self, src: str, dst: str) -> None:
        os.replace(self.real(src), self.real(dst))

    # -- commands --------------------------------------------------------

    def stream(self, argv: list[str], on_line, cwd: str | None = None, env: dict | None = None,
               timeout: float = 1800) -> int | None:
        """Run a command, calling ``on_line`` for each output line. Returns the exit
        code, or None if the binary is missing. ``env`` replaces the environment."""
        # mas.service runs with UMask=0077; built files must stay readable by nginx/php-fpm.
        extra = {"umask": 0o022} if os.name == "posix" else {}
        argv = self._argv(argv)
        try:
            proc = subprocess.Popen(
                argv, cwd=self.real(cwd) if cwd else None, env=env, stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, errors="replace", **extra,
            )
        except FileNotFoundError:
            return None
        deadline = time.monotonic() + timeout
        assert proc.stdout is not None
        try:
            for line in proc.stdout:
                on_line(line.rstrip("\n"))
                if time.monotonic() > deadline:
                    proc.kill()
                    on_line(f"[mas] timeout after {int(timeout)}s, command killed")
                    return 124
            return proc.wait()
        finally:  # on_line raised (or a timeout): the command never runs on, nor stays a zombie
            if proc.poll() is None:
                proc.kill()
            proc.wait()

    @property
    def init_system(self) -> str:
        """"systemd", "openrc", "sysvinit" or "unknown" (mas.platform.detect_init), found once."""
        if getattr(self, "_init", None) is None:
            from mas.platform import detect_init
            self._init = detect_init(self)
        return self._init

    def _argv(self, argv: list[str]) -> list[str]:
        """Commands are written for systemd + Docker: on OpenRC or Podman they are translated."""
        from mas.platform import translate_argv
        return translate_argv(list(argv), self.init_system)

    def run(self, argv: list[str], timeout: float | None = None) -> CommandResult | None:
        """Run a command. Returns None when the binary is missing or times out."""
        argv = self._argv(argv)
        try:
            proc = subprocess.run(
                argv,
                capture_output=True,
                text=True,
                timeout=timeout or self.timeout,
                check=False,
                stdin=subprocess.DEVNULL,
            )
        except FileNotFoundError:
            return None
        except (subprocess.TimeoutExpired, OSError) as exc:
            log.warning("command %s failed: %s", argv[0], exc)
            return None
        return CommandResult(proc.returncode, proc.stdout, proc.stderr)

    @property
    def euid(self) -> int:
        geteuid = getattr(os, "geteuid", None)
        return geteuid() if geteuid else 0

    # -- docker ----------------------------------------------------------

    @property
    def docker_socket(self) -> str | None:
        """Docker's API socket, or Podman's Docker-compatible one (mas.platform.DOCKER_SOCKETS)."""
        from mas.platform import docker_socket
        return docker_socket(self)

    def has_docker(self) -> bool:
        return self.docker_socket is not None

    def docker_request(self, method: str, api_path: str, timeout: float | None = None, body: dict | None = None) -> bytes:
        """Call the Docker Engine API over the unix socket. Raises on failure."""
        conn = _UnixHTTPConnection(str(self.real(self.docker_socket or DOCKER_SOCKET)), timeout or self.timeout)
        try:
            if body is None:
                conn.request(method, api_path)
            else:
                conn.request(method, api_path, body=json.dumps(body), headers={"Content-Type": "application/json"})
            resp = conn.getresponse()
            body = resp.read()
            if resp.status not in (200, 204, 304):  # 304: already started/stopped
                raise OSError(f"docker API {method} {api_path} returned HTTP {resp.status}")
            return body
        finally:
            conn.close()

    def docker_get(self, api_path: str) -> Any:
        return json.loads(self.docker_request("GET", api_path))


class FixtureHost(Host):
    """A fake server described by a directory.

    Layout::

        <fixture>/root/...        virtual filesystem ("/" of the fake server)
        <fixture>/commands.json   {"<argv fnmatch pattern>": "<file with stdout>"}
        <fixture>/docker.json     {"<api path>": "<file with JSON body>"}

    Symlinks are awkward to commit (and to create on Windows), so a plain file
    is accepted where a symlink is expected: its content is the link target.
    """

    def __init__(self, fixture_dir: str | Path) -> None:
        self.fixture_dir = Path(fixture_dir)
        super().__init__(self.fixture_dir / "root")
        self._commands = self._load_map("commands.json")
        self._docker = self._load_map("docker.json")
        self.executed: list[list[str]] = []
        self.symlinks: set[str] = set()
        self.stream_hooks: list = []  # tests: callables(argv, cwd, env) run before stream()

    def _load_map(self, name: str) -> dict[str, Any]:
        path = self.fixture_dir / name
        if not path.is_file():
            return {}
        return json.loads(path.read_text(encoding="utf-8"))

    def readlink(self, path: str) -> str | None:
        real = self.real(path)
        if real.is_symlink():
            return os.readlink(real)
        if real.is_file():
            return real.read_text(encoding="utf-8").strip()
        return None

    def is_symlink(self, path: str) -> bool:
        real = self.real(path)
        return real.is_symlink() or (real.is_file() and real.name in self.symlinks)

    def symlink_atomic(self, target: str, link: str) -> None:
        # Plain file holding the target (see readlink), works without privileges.
        self.write_text(link, target)
        self.symlinks.add(self.real(link).name)

    def owner_uid(self, path: str) -> int | None:
        return 0 if self.exists(path) else None

    def tail(self, path: str, lines: int, chunk: int = 64 * 1024, owner: int | None = None) -> list[str] | None:
        # the root of the fake server is whoever runs the tests
        return super().tail(path, lines, chunk, os.getuid() if owner == 0 else owner)

    def user_ids(self, user: str) -> tuple[int, int] | None:
        # users "created" by a mocked useradd are not in the fixture's passwd: the test process's own ids
        return super().user_ids(user) or (os.getuid(), os.getgid())

    def run(self, argv: list[str], timeout: float | None = None) -> CommandResult | None:
        self.executed.append(list(argv))
        joined = " ".join(argv)
        for pattern, spec in self._commands.items():
            if not fnmatch.fnmatchcase(joined, pattern):
                continue
            if isinstance(spec, str):
                spec = {"stdout": spec}
            stdout = spec.get("output", "")
            if spec.get("stdout"):
                stdout = (self.fixture_dir / spec["stdout"]).read_text(encoding="utf-8")
            return CommandResult(spec.get("returncode", 0), stdout, spec.get("stderr", ""))
        return None

    def stream(self, argv: list[str], on_line, cwd: str | None = None, env: dict | None = None,
               timeout: float = 1800) -> int | None:
        for hook in self.stream_hooks:
            hook(argv, cwd, env)
        res = self.run(argv)
        if res is None:
            return None
        for line in (res.stdout + res.stderr).splitlines():
            on_line(line)
        return res.returncode

    @property
    def euid(self) -> int:
        return 0

    def docker_request(self, method: str, api_path: str, timeout: float | None = None, body: dict | None = None) -> bytes:
        if not self.has_docker():
            raise FileNotFoundError(DOCKER_SOCKET)
        if method != "GET":
            self.executed.append(["docker-api", method, api_path] + ([json.dumps(body, sort_keys=True)] if body else []))
            return b""
        if api_path not in self._docker:
            raise OSError(f"docker API {api_path} not in fixture")
        return (self.fixture_dir / self._docker[api_path]).read_bytes()
