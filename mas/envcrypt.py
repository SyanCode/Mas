"""Encryption of app environment variables (Fernet, key in /etc/mas/secret.key)."""

from __future__ import annotations

import json
import os
import re
import stat
import threading

from cryptography.fernet import Fernet, InvalidToken

from mas.host import Host

ENV_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


class EnvError(ValueError):
    pass


_KEY_LOCK = threading.Lock()


def load_fernet(host: Host, path: str) -> Fernet:
    """The key that encrypts every secret Mas keeps. Made once, when the file does not exist; never replaced
    because a read failed or the file is empty or damaged: that would make every stored secret unreadable."""
    real = str(host.real(path))
    with _KEY_LOCK:
        try:
            key = _read_key(real)
        except FileNotFoundError:
            key = _make_key(real)
    try:
        return Fernet(key.encode())
    except ValueError as exc:
        raise EnvError(f"the secret key in {path} is damaged; Mas does not replace it (put the right one back "
                       "from a backup of Mas)") from exc


def _read_key(real: str) -> str:
    try:
        fd = os.open(real, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        raise
    except OSError as exc:
        raise EnvError(f"cannot read the secret key {real}: {exc.strerror}") from exc
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise EnvError(f"the secret key {real} is not a regular file")
        key = os.read(fd, 4096).decode("ascii", "replace").strip()
    finally:
        os.close(fd)
    if not key:
        raise EnvError(f"the secret key {real} is empty; Mas does not replace it (put the right one back from a "
                       "backup of Mas)")
    return key


def _make_key(real: str) -> str:
    """Written to a temporary file, flushed to disk, then linked to its name: the key file is never seen empty
    or half written, and two processes making it at once keep the same key."""
    folder = os.path.dirname(real) or "."
    os.makedirs(folder, mode=0o700, exist_ok=True)
    key = Fernet.generate_key().decode()
    tmp = f"{real}.{os.getpid()}.{threading.get_ident()}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        os.write(fd, (key + "\n").encode())
        os.fsync(fd)
    finally:
        os.close(fd)
    try:
        os.link(tmp, real)
    except FileExistsError:
        return _read_key(real)  # someone else made it first: theirs is the key
    finally:
        os.unlink(tmp)
    dfd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(dfd)
    finally:
        os.close(dfd)
    return key


def encrypt_env(fernet: Fernet, env: dict[str, str]) -> str:
    return fernet.encrypt(json.dumps(env, sort_keys=True).encode()).decode()


def decrypt_env(fernet: Fernet, token: str | None) -> dict[str, str]:
    if not token:
        return {}
    try:
        return json.loads(fernet.decrypt(token.encode()))
    except (InvalidToken, ValueError) as exc:
        raise EnvError("cannot decrypt environment (secret key changed?)") from exc


def parse_env(text: str) -> dict[str, str]:
    """Parse ``KEY=value`` lines (``#`` comments, optional quotes, ``export`` prefix)."""
    env: dict[str, str] = {}
    for n, raw in enumerate(text.splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        line = line.removeprefix("export ").strip()
        key, sep, value = line.partition("=")
        key, value = key.strip(), value.strip()
        if not sep or not ENV_KEY_RE.fullmatch(key):
            raise EnvError(f"line {n}: expected KEY=value")
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        env[key] = value
    return env


SHELL_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


SHELL_PREFIX = "_masenv_"


def shell_env_file(env: dict[str, str]) -> str:
    """Environment for an OpenRC service script, which sources it as root: every value single-quoted (no expansion,
    no command substitution), keys plain shell names, each one prefixed with SHELL_PREFIX. The prefix matters: the
    root shell of openrc-run reads its own variables (command_user, command, supervisor, rc_*...) after sourcing,
    so an app variable named command_user=root would otherwise run the app as root. The app's own shell, already
    running as its user, takes the prefix off (templates.OPENRC_UNIT)."""
    lines = []
    for key, value in sorted(env.items()):
        if not SHELL_KEY_RE.fullmatch(key):
            raise EnvError(f"{key}: not a valid variable name")
        if "\n" in value or "\r" in value or "\0" in value:
            raise EnvError(f"{key}: multi-line values are not supported")
        lines.append(f"{SHELL_PREFIX}{key}='" + value.replace("'", "'\\''") + "'")
    return "\n".join(lines) + ("\n" if lines else "")


def systemd_env_file(env: dict[str, str]) -> str:
    """EnvironmentFile= content: double-quoted values, \\ and " escaped."""
    lines = []
    for key, value in sorted(env.items()):
        if not ENV_KEY_RE.fullmatch(key):  # every way in checks it; this file is the last line of defense
            raise EnvError(f"{key!r}: not a valid variable name")
        if "\n" in value or "\r" in value:
            raise EnvError(f"{key}: multi-line values are not supported")
        escaped = value.replace("\\", "\\\\").replace('"', '\\"')
        lines.append(f'{key}="{escaped}"')
    return "\n".join(lines) + ("\n" if lines else "")
