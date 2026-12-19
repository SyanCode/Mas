"""Files encrypted before they leave the server (the remote copies of backups).

The storage only ever holds ciphertext: AES-256-GCM, by chunks of 1 MiB so an archive of any size is encrypted
without being read whole into memory. Each chunk is authenticated with its index and an end mark, so a chunk cannot
be dropped, moved or appended, and a cut file is refused. The key is a recovery key the administrator writes down:
without it, a remote copy cannot be restored on a new server.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import io
import os
import stat
import struct
from pathlib import Path
from typing import BinaryIO

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

MAGIC = b"MASENC1\n"
CHUNK = 1 << 20
KEY_PREFIX = "masbk1-"
SUFFIX = ".enc"
_HEADER = struct.Struct(">IB")  # ciphertext length, last chunk


class SealError(Exception):
    pass


def new_key() -> str:
    return KEY_PREFIX + base64.urlsafe_b64encode(os.urandom(32)).rstrip(b"=").decode()


def _raw(key: str) -> bytes:
    text = "".join(str(key).split())
    if not text.startswith(KEY_PREFIX):
        raise SealError(f"not a recovery key of Mas (it starts with {KEY_PREFIX})")
    body = text[len(KEY_PREFIX):]
    try:
        raw = base64.urlsafe_b64decode(body + "=" * (-len(body) % 4))
    except (binascii.Error, ValueError):
        raise SealError("the recovery key is damaged") from None
    if len(raw) != 32:
        raise SealError("the recovery key is damaged")
    return raw


def fingerprint(key: str) -> str:
    """Short form shown next to the key, to tell two keys apart without showing either."""
    digest = hashlib.sha256(b"mas-backup-key\0" + _raw(key)).hexdigest()[:12]
    return "-".join(digest[i:i + 4] for i in range(0, 12, 4))


def _aad(index: int, last: bool) -> bytes:
    return MAGIC + struct.pack(">QB", index, last)


def _private(path: Path) -> BinaryIO:
    """Writing over an existing file must not keep its mode (the plain database readable by all) nor write
    through a hard link into another file."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)  # a FIFO never blocks
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink > 1:
            raise SealError(f"{path} is not a plain file of its own: choose a new file")
        os.fchmod(fd, 0o600)
        os.ftruncate(fd, 0)
    except BaseException:
        os.close(fd)
        raise
    return os.fdopen(fd, "wb")


def encrypt_file(src: str | Path, dst: str | Path, key: str) -> None:
    aes = AESGCM(_raw(key))
    with open(src, "rb") as fin, _private(Path(dst)) as out:
        out.write(MAGIC)
        index, chunk = 0, fin.read(CHUNK)
        while True:
            following = fin.read(CHUNK) if chunk else b""
            last = not following
            nonce = os.urandom(12)
            sealed = aes.encrypt(nonce, chunk, _aad(index, last))
            out.write(_HEADER.pack(len(sealed), last) + nonce + sealed)
            if last:
                return
            chunk, index = following, index + 1


def is_sealed(path: str | Path) -> bool:
    try:
        with open(path, "rb") as fh:
            return fh.read(len(MAGIC)) == MAGIC
    except OSError:
        return False


def decrypt_stream(fin, key: str):
    """Yield the plain bytes of a sealed stream chunk by chunk (each one authenticated before it is given out).
    Raises SealError on a wrong key, a changed byte, a cut or anything after the end."""
    aes = AESGCM(_raw(key))

    def read(n: int) -> bytes:
        buf = b""
        while len(buf) < n and (part := fin.read(n - len(buf))):
            buf += part
        return buf
    if read(len(MAGIC)) != MAGIC:
        raise SealError("not an encrypted copy made by Mas")
    index = 0
    while True:
        header = read(_HEADER.size)
        if len(header) != _HEADER.size:
            raise SealError("the file is cut short")
        size, last = _HEADER.unpack(header)
        if size > CHUNK + 16 or last not in (0, 1):
            raise SealError("the file is damaged")
        nonce, sealed = read(12), read(size)
        if len(nonce) != 12 or len(sealed) != size:
            raise SealError("the file is cut short")
        try:
            plain = aes.decrypt(nonce, sealed, _aad(index, bool(last)))
        except InvalidTag:
            raise SealError("wrong recovery key, or the file was changed") from None
        if last:
            if read(1):
                raise SealError("the file is damaged (data after its end)")
            yield plain
            return
        yield plain
        index += 1


class PlainReader(io.RawIOBase):
    """A readable file over decrypt_stream, for tarfile's stream mode: nothing is written to disk."""

    def __init__(self, fin, key: str) -> None:
        self._chunks, self._buf = decrypt_stream(fin, key), b""

    def readable(self) -> bool:
        return True

    def readinto(self, b) -> int:
        while not self._buf:
            try:
                self._buf = next(self._chunks)
            except StopIteration:
                return 0
        n = min(len(b), len(self._buf))
        b[:n], self._buf = self._buf[:n], self._buf[n:]
        return n


def decrypt_file(src: str | Path, dst: str | Path, key: str) -> None:
    try:
        with open(src, "rb") as fin, _private(Path(dst)) as out:
            for plain in decrypt_stream(fin, key):
                out.write(plain)
    except SealError:
        Path(dst).unlink(missing_ok=True)
        raise
