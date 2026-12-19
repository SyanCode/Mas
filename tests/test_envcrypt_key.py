"""The secret key is made once and never replaced by a read failure or a damaged file."""

import os
import threading

import pytest

from mas.envcrypt import EnvError, decrypt_env, encrypt_env, load_fernet
from mas.host import Host


def test_the_key_is_made_once_then_kept(tmp_path):
    host = Host(str(tmp_path))
    token = encrypt_env(load_fernet(host, "/etc/mas/secret.key"), {"A": "1"})
    key = tmp_path / "etc/mas/secret.key"
    assert oct(key.stat().st_mode & 0o777) == "0o600"
    assert decrypt_env(load_fernet(host, "/etc/mas/secret.key"), token) == {"A": "1"}
    assert [p.name for p in key.parent.iterdir()] == ["secret.key"]  # no temporary file left


@pytest.mark.parametrize("damage", ["empty", "garbage", "fifo", "link"])
def test_a_damaged_or_unreadable_key_is_never_replaced(tmp_path, damage):
    host = Host(str(tmp_path))
    key = tmp_path / "etc/mas/secret.key"
    key.parent.mkdir(parents=True)
    if damage == "empty":
        key.write_text("")
    elif damage == "garbage":
        key.write_text("not a key\n")
    elif damage == "fifo":
        os.mkfifo(key)
    else:
        (tmp_path / "other").write_text("x")
        key.symlink_to(tmp_path / "other")
    before = os.lstat(key)
    with pytest.raises(EnvError):
        load_fernet(host, "/etc/mas/secret.key")
    after = os.lstat(key)
    assert (before.st_ino, before.st_mtime_ns) == (after.st_ino, after.st_mtime_ns)


def test_two_threads_making_the_key_share_it(tmp_path):
    host = Host(str(tmp_path))
    keys = []
    threads = [threading.Thread(target=lambda: keys.append(load_fernet(host, "/k/secret.key"))) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    token = keys[0].encrypt(b"x")
    assert all(k.decrypt(token) == b"x" for k in keys)
