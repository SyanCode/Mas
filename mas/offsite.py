"""Copy of the backups of Mas outside the server: any S3-compatible storage (AWS, Scaleway, OVH, Backblaze,
MinIO…), over HTTPS, with requests signed here (AWS Signature V4, no SDK). The secret key is kept encrypted
and never sent back to the dashboard. Without this a backup shares the fate of the server's disk.

Every archive is encrypted here before it leaves (mas.sealedfile, ``<name>.enc``) with a recovery key the
administrator writes down: the storage, and whoever reads the bucket, never see the secret key of Mas, the
database or the data of a service.
"""

from __future__ import annotations

import hashlib
import hmac
import http.client
import ipaddress
import json
import logging
import os
import shutil
import re
import socket
import tempfile
import threading
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote, urlsplit

from mas import sealedfile
from mas.db import Database
from mas.envcrypt import EnvError
from mas.notify import Notifier, _resolve

log = logging.getLogger(__name__)

SETTING = "selfbackup:remote"
PROTECTION = "selfbackup:remote:protection"  # what the last storage test found a stolen key could do
LAST = "selfbackup:remote:last"  # storage key of the last backup of Mas sent
VERIFIED = "selfbackup:remote:verified"  # {"at", "name", "ok", "error"}: the last time a copy was read back
COPIES = "selfbackup:remote:copies"  # service backups sent: {app_id: {"key", "size", "at", "checked"}}
SAMPLE = "selfbackup:remote:sample"  # the last service copy read back, like VERIFIED
SAMPLE_MAX = 2 * 1024 * 1024 * 1024  # a weekly sample never downloads more than this (streamed to disk)
VERIFY_EVERY = 7 * 86400
MAX_DOWNLOAD = 2 * 1024 * 1024 * 1024
WORK_DIR = "/var/lib/mas/backups"  # copies are checked on disk here (not in /tmp, often in memory)
FAILED = "selfbackup:remote:failed"  # the last copy that did not reach the storage ("" once one does)
MAX_UPLOAD = 256 * 1024 * 1024  # sent in one request up to here
PART = 64 * 1024 * 1024  # above it: an S3 multipart upload, one part of this size in memory at a time
REGION_RE = __import__("re").compile(r"^[a-z0-9-]{2,30}$")
BUCKET_RE = __import__("re").compile(r"^[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]$")



class _Prefixed:
    """A reader giving ``head`` first, then the rest of ``body``."""

    def __init__(self, head: bytes, body) -> None:
        self.head, self.body = head, body

    def read(self, size: int = -1) -> bytes:
        if self.head:
            if size is None or size < 0:
                out, self.head = self.head + self.body.read(), b""
                return out
            out, self.head = self.head[:size], self.head[size:]
            if len(out) < size:
                out += self.body.read(size - len(out))
            return out
        return self.body.read(size)

class _Capped:
    """A response body that refuses to go past limit bytes."""

    def __init__(self, resp, limit: int) -> None:
        self.resp, self.left = resp, limit

    def read(self, n: int = -1) -> bytes:
        chunk = self.resp.read(1024 * 1024 if n is None or n < 0 else n)
        self.left -= len(chunk)
        if self.left < 0:
            raise OffsiteError("the copy is larger than expected")
        return chunk


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """A storage that answers with a redirect is refused: urllib would send the signed request (its Authorization
    header) to whatever address the answer names, http or private ones included."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: ANN001 - urllib's signature
        return None


MAX_ANSWER = 4 * 1024 * 1024  # an answer without a body to download (XML of a multipart upload, versioning…)


class OffsiteError(Exception):
    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


def _hmac(key: bytes, text: str) -> bytes:
    return hmac.new(key, text.encode(), hashlib.sha256).digest()


def sign_v4(method: str, url: str, headers: dict[str, str], payload_hash: str, access_key: str, secret_key: str,
            region: str, now: datetime, service: str = "s3") -> str:
    """The ``Authorization`` header of a request. ``headers`` are the ones to sign (``host`` included)."""
    parts = urlsplit(url)
    names = sorted(h.lower() for h in headers)
    lowered = {k.lower(): " ".join(str(v).split()) for k, v in headers.items()}
    canonical = "\n".join([
        method, parts.path or "/",
        "&".join(sorted(parts.query.split("&"))) if parts.query else "",
        "".join(f"{n}:{lowered[n]}\n" for n in names), ";".join(names), payload_hash])
    day, stamp = now.strftime("%Y%m%d"), now.strftime("%Y%m%dT%H%M%SZ")
    scope = f"{day}/{region}/{service}/aws4_request"
    to_sign = f"AWS4-HMAC-SHA256\n{stamp}\n{scope}\n{hashlib.sha256(canonical.encode()).hexdigest()}"
    key = _hmac(_hmac(_hmac(_hmac(("AWS4" + secret_key).encode(), day), region), service), "aws4_request")
    signature = hmac.new(key, to_sign.encode(), hashlib.sha256).hexdigest()
    return (f"AWS4-HMAC-SHA256 Credential={access_key}/{scope}, SignedHeaders={';'.join(names)}, "
            f"Signature={signature}")


def _not_offsite(address: str) -> bool:
    """This server or the cloud metadata service: a NAS on the LAN (10/8, 192.168/16) is a fine off-site copy."""
    try:
        ip = ipaddress.ip_address(address.split("%", 1)[0].strip("[]"))
    except ValueError:
        return False
    if ip.version == 6 and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    elif ip.version == 6 and (ip in ipaddress.ip_network("64:ff9b::/96") or int(ip) >> 32 == 0):
        ip = ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)  # NAT64 and IPv4-compatible forms reach the IPv4 inside
    return (ip.is_loopback or ip.is_link_local or ip.is_unspecified or ip.is_multicast
            or ip in ipaddress.ip_network("0.0.0.0/8"))


class _CheckedHTTPS(http.client.HTTPSConnection):
    """Checks the address really reached, right after the TCP connection and before TLS or any byte of the
    request, not only the one the name gave when it was configured: a later DNS answer would otherwise send the
    signed requests to 127.0.0.1 or the metadata service."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._create_connection = self._checked

    def _checked(self, address, *args, **kwargs):
        sock = socket.create_connection(address, *args, **kwargs)
        if self._tunnel_host:  # through a proxy, the proxy resolves the name
            return sock
        try:
            peer = sock.getpeername()[0]
        except (OSError, IndexError):
            peer = ""
        if _not_offsite(peer):
            sock.close()
            raise OSError(f"{self.host} now points to {peer}, this server or a link-local address")
        return sock


class _CheckedHTTPSHandler(urllib.request.HTTPSHandler):
    def https_open(self, req):
        return self.do_open(_CheckedHTTPS, req, context=self._context)


class Offsite:
    def __init__(self, db: Database, notifier: Notifier) -> None:
        self.db, self.notifier = db, notifier
        self.opener = urllib.request.build_opener(_NoRedirect, _CheckedHTTPSHandler).open  # replaced in tests
        self.work_dir = WORK_DIR
        self._checking = threading.Lock()  # one read-back at a time: two would download the same copy twice

    # -- settings ---------------------------------------------------------------------------------------

    def settings(self, reveal: bool = False) -> dict:
        raw = json.loads(self.db.get_setting(SETTING) or "null") or {}
        out = {"endpoint": raw.get("endpoint", ""), "region": raw.get("region", "us-east-1"), "bucket": raw.get("bucket", ""),
               "prefix": raw.get("prefix", "mas/"), "access_key": raw.get("access_key", ""),
               "has_secret": bool(raw.get("secret_sealed")), "enabled": bool(raw.get("enabled")),
               "key_fingerprint": "", "key_seen": bool(raw.get("key_seen"))}
        if raw.get("key_sealed"):
            out["key_fingerprint"] = sealedfile.fingerprint(self.notifier._open(raw["key_sealed"]))
        if reveal:
            out["secret_key"] = self.notifier._open(raw.get("secret_sealed", "")) if raw.get("secret_sealed") else ""
        return out

    def configure(self, body: dict) -> dict:
        raw = json.loads(self.db.get_setting(SETTING) or "null") or {}
        endpoint = str(body.get("endpoint", "")).strip().rstrip("/")
        region, bucket = str(body.get("region", "")).strip(), str(body.get("bucket", "")).strip()
        prefix = str(body.get("prefix", "")).strip().lstrip("/")
        access = str(body.get("access_key", "")).strip()
        if body.get("enabled") or endpoint:
            parts = urlsplit(endpoint)
            if parts.scheme != "https" or not parts.hostname or parts.path not in ("", "/") or parts.query:
                raise OffsiteError("endpoint: an https:// address with no path (https://s3.fr-par.scw.cloud)")
            try:
                ipaddress.ip_address(parts.hostname.strip("[]"))
                addresses = [parts.hostname]
            except ValueError:
                addresses = _resolve(parts.hostname)
            near = next((a for a in addresses if _not_offsite(a)), None)  # every address, not only the first
            if near:
                # this server itself or the cloud metadata service is not an off-site copy (a NAS on the LAN is)
                raise OffsiteError(f"endpoint: {parts.hostname} is this server or a link-local address ({near})")
            if not REGION_RE.fullmatch(region):
                raise OffsiteError("region: letters, digits and dashes (us-east-1, fr-par…)")
            if not BUCKET_RE.fullmatch(bucket):
                raise OffsiteError("bucket: 3 to 63 lowercase letters, digits, dots and dashes")
            if not access or len(access) > 128:
                raise OffsiteError("access key: required")
        if prefix and (len(prefix) > 100 or ".." in prefix or any(c in prefix for c in "\n\r?#\\")):
            raise OffsiteError("prefix: a folder name such as mas/")
        sealed = raw.get("secret_sealed", "")
        if body.get("secret_key"):
            sealed = self.notifier._seal(str(body["secret_key"]))
        if body.get("enabled") and not sealed:
            raise OffsiteError("secret key: required")
        key_sealed = raw.get("key_sealed", "")
        if body.get("enabled") and not key_sealed:  # the copies are encrypted with it from the first one on
            key_sealed = self.notifier._seal(sealedfile.new_key())
        self.db.set_setting(SETTING, json.dumps({
            "enabled": bool(body.get("enabled")), "endpoint": endpoint, "region": region, "bucket": bucket,
            "prefix": prefix, "access_key": access, "secret_sealed": sealed,
            "key_sealed": key_sealed, "key_seen": bool(raw.get("key_seen")) and key_sealed == raw.get("key_sealed")}))
        if (endpoint, bucket, access) != (raw.get("endpoint"), raw.get("bucket"), raw.get("access_key")) \
                or body.get("secret_key"):
            self.db.set_setting(PROTECTION, None)  # found for another bucket or key: test again
        return self.settings()

    def _key(self) -> str:
        """The recovery key of the remote copies, made on first use."""
        raw = json.loads(self.db.get_setting(SETTING) or "null") or {}
        if not raw.get("key_sealed"):
            raw["key_sealed"], raw["key_seen"] = self.notifier._seal(sealedfile.new_key()), False
            self.db.set_setting(SETTING, json.dumps(raw))
        return self.notifier._open(raw["key_sealed"])

    def reveal_key(self) -> str:
        """For the administrator to write down: a new server restores the remote copies with it."""
        key = self._key()
        raw = json.loads(self.db.get_setting(SETTING) or "null") or {}
        raw["key_seen"] = True
        self.db.set_setting(SETTING, json.dumps(raw))
        return key

    def rotate_key(self) -> str:
        """A new recovery key for the copies sent from now on (a key that was seen by someone who should not keep
        it: a former administrator, a leaked note). The copies already sent stay readable with the key they were
        made with: Mas keeps the previous keys to read them back, the person keeps the old note for them."""
        raw = json.loads(self.db.get_setting(SETTING) or "null") or {}
        old = ([raw["key_sealed"]] if raw.get("key_sealed") else []) + list(raw.get("old_keys_sealed") or [])
        raw["key_sealed"], raw["key_seen"] = self.notifier._seal(sealedfile.new_key()), False
        raw["old_keys_sealed"] = old[:10]
        self.db.set_setting(SETTING, json.dumps(raw))
        return self.notifier._open(raw["key_sealed"])

    def _keys(self) -> list[str]:
        """The current recovery key, then the earlier ones (newest first)."""
        raw = json.loads(self.db.get_setting(SETTING) or "null") or {}
        return [self._key(), *(self.notifier._open(k) for k in raw.get("old_keys_sealed") or [])]

    # -- sending ---------------------------------------------------------------------------------------------

    def _send(self, method: str, url: str, data: bytes, cfg: dict, now: datetime | None = None,
              sink=None, limit: int = 0) -> tuple[dict, bytes]:
        """One signed request: (response headers, body). With a sink, the body is written to it 1 MiB at a time
        (never held in memory) and refused past limit bytes."""
        now = now or datetime.now(timezone.utc)
        payload = hashlib.sha256(data).hexdigest()
        headers = {"host": urlsplit(url).netloc, "x-amz-content-sha256": payload, "x-amz-date": now.strftime("%Y%m%dT%H%M%SZ")}
        auth = sign_v4(method, url, headers, payload, cfg["access_key"], cfg["secret_key"], cfg["region"], now)
        req = urllib.request.Request(url, data=data if method != "GET" else None, method=method, headers={
            "x-amz-content-sha256": payload, "x-amz-date": headers["x-amz-date"], "Authorization": auth,
            "Content-Type": "application/octet-stream", "User-Agent": "mas"})
        try:
            with self.opener(req, timeout=300) as resp:  # noqa: S310 - https only, set by an administrator
                if resp.status >= 300:
                    raise OffsiteError(f"the storage answered {resp.status}")
                if sink is not None:
                    capped = _Capped(resp, limit)
                    if callable(sink):
                        sink(capped)  # reads the body as it arrives
                    else:
                        while chunk := capped.read(1024 * 1024):
                            sink.write(chunk)
                    return dict(getattr(resp, "headers", None) or {}), b""
                body = resp.read(MAX_ANSWER + 1) if hasattr(resp, "read") else b""
                if len(body) > MAX_ANSWER:
                    raise OffsiteError("the storage answered more than expected")
                return dict(getattr(resp, "headers", None) or {}), body
        except urllib.error.HTTPError as exc:
            raise OffsiteError(f"the storage answered {exc.code}", exc.code) from None
        except OSError as exc:
            raise OffsiteError(f"cannot reach the storage: {exc}") from None

    def _ready(self, cfg: dict | None) -> dict:
        cfg = cfg or self.settings(reveal=True)
        if not (cfg["endpoint"] and cfg["bucket"] and cfg["access_key"] and cfg.get("secret_key")):
            raise OffsiteError("the remote storage is not set up")
        return cfg

    def _url(self, cfg: dict, key: str, query: str = "") -> str:
        return f"{cfg['endpoint']}/{cfg['bucket']}/{quote(key, safe='/~')}" + (f"?{query}" if query else "")

    def put(self, name: str, data: bytes, cfg: dict | None = None, now: datetime | None = None) -> str:
        cfg = self._ready(cfg)
        if len(data) > MAX_UPLOAD:
            raise OffsiteError("the archive is too large to send")
        key = f"{cfg['prefix']}{name}"
        self._send("PUT", self._url(cfg, key), data, cfg, now)
        return key

    def put_file(self, path: Path, name: str | None = None, cfg: dict | None = None) -> str:
        """Send a file of any size: in one request when small, else as an S3 multipart upload (64 MB parts, read one
        at a time); a failed multipart upload is aborted so the storage keeps no orphan parts."""
        cfg = self._ready(cfg)
        name = name or path.name
        size = path.stat().st_size
        if size <= MAX_UPLOAD:
            return self.put(name, path.read_bytes(), cfg)
        key = f"{cfg['prefix']}{name}"
        _, body = self._send("POST", self._url(cfg, key, "uploads="), b"", cfg)
        upload = re.search(rb"<UploadId>([^<]+)</UploadId>", body or b"")
        if not upload:
            raise OffsiteError("the storage did not start the upload")
        upload_id = upload.group(1).decode()
        etags = []
        try:
            with path.open("rb") as fh:
                number = 0
                while chunk := fh.read(PART):
                    number += 1
                    headers, _ = self._send("PUT", self._url(cfg, key, f"partNumber={number}&uploadId={quote(upload_id, safe='')}"), chunk, cfg)
                    etag = next((v for k, v in headers.items() if k.lower() == "etag"), "")
                    if not etag:
                        raise OffsiteError("the storage did not acknowledge a part")
                    etags.append((number, etag))
            done = "".join(f"<Part><PartNumber>{n}</PartNumber><ETag>{e}</ETag></Part>" for n, e in etags)
            _, answer = self._send("POST", self._url(cfg, key, f"uploadId={quote(upload_id, safe='')}"),
                                   f"<CompleteMultipartUpload>{done}</CompleteMultipartUpload>".encode(), cfg)
            # S3 may answer 200 with an <Error> in the body: the object was never assembled
            if b"<Error>" in (answer or b"") or b"<CompleteMultipartUploadResult" not in (answer or b""):
                code = re.search(rb"<Code>([^<]{1,80})</Code>", answer or b"")
                raise OffsiteError("the storage did not assemble the upload"
                                   + (f" ({code.group(1).decode(errors='replace')})" if code else ""))
            headers, _ = self._send("HEAD", self._url(cfg, key), b"", cfg)
            length = next((v for k, v in headers.items() if k.lower() == "content-length"), None)
            if length is not None and str(length).isdigit() and int(length) != size:
                raise OffsiteError(f"the storage holds {length} bytes of the {size} sent")
        except (OffsiteError, OSError):
            try:
                self._send("DELETE", self._url(cfg, key, f"uploadId={quote(upload_id, safe='')}"), b"", cfg)
            except OffsiteError:
                pass
            raise
        return key

    def upload(self, archive: Path) -> str | None:
        """Send a backup if the copy is on. Never raises: the local backup is what counts."""
        cfg = self.settings(reveal=True)
        if not cfg["enabled"]:
            return None
        try:
            if shutil.disk_usage(archive.parent).free < archive.stat().st_size + 1024 ** 3:
                raise OffsiteError("not enough room on the disk for the encrypted copy")
            fd, sealed = tempfile.mkstemp(prefix=".mas-offsite-", suffix=sealedfile.SUFFIX, dir=archive.parent)
            os.close(fd)
            try:
                sealedfile.encrypt_file(archive, sealed, self._key())
                key = self.put_file(Path(sealed), archive.name + sealedfile.SUFFIX, cfg)
            finally:
                Path(sealed).unlink(missing_ok=True)
        except (OffsiteError, EnvError, OSError, sealedfile.SealError) as exc:
            self.db.audit("offsite", "mas-backup-offsite", False, detail=f"{archive.name}: {exc}"[:300])
            self.db.set_setting(FAILED, f"{archive.name}: {exc}"[:300])
            log.warning("offsite copy of %s failed: %s", archive.name, exc)
            return None
        self.db.audit("offsite", "mas-backup-offsite", True, detail=f"{archive.name} → {cfg['bucket']}/{key}")
        self.db.set_setting(FAILED, "")
        from mas.selfbackup import NAME_RE
        from mas.stack_backups import NAME_RE as STACK_RE
        # By its folder, not its name alone: a service or app called "mas" has backups named as Mas's own.
        held = archive.resolve().parent
        of_a_service = held.parent.name in ("stacks", "apps") and held.parent.parent.name == "backups"
        if NAME_RE.match(archive.name) and not of_a_service:
            self.db.set_setting(LAST, key)
            self.db.set_setting(LAST + ":size", str(archive.stat().st_size))
        elif STACK_RE.match(archive.name):
            import time
            copies = self._copies()
            app_id = archive.name.rsplit("-", 2)[0]
            copies[app_id] = {"key": key, "size": archive.stat().st_size, "at": time.time(),
                              "checked": (copies.get(app_id) or {}).get("checked", 0)}
            self.db.set_setting(COPIES, json.dumps(copies))
        return key

    # -- reading a copy back -------------------------------------------------------------------------------

    def verify(self, now: float | None = None) -> dict:
        if not self._checking.acquire(blocking=False):
            raise OffsiteError("a check of the remote copies is already running")
        try:
            return self._verify(now)
        finally:
            self._checking.release()

    def _verify(self, now: float | None = None) -> dict:
        """Download the last backup of Mas sent, decrypt it with the recovery key and check it as a restore would
        (manifest, database integrity). Recorded either way; raises OffsiteError when the copy is not usable."""
        import time

        from mas import selfbackup
        now = now or time.time()
        key = self.db.get_setting(LAST) or ""
        if not key:
            raise OffsiteError("no backup of Mas was sent to the storage yet")
        name = key.rsplit("/", 1)[-1]
        try:
            cfg = self._ready(None)
            with self._tmp() as tmp:
                expected = int(self.db.get_setting(LAST + ":size") or 0) or 64 * 1024 * 1024
                plain = self._fetch_and_open(cfg, key, MAX_DOWNLOAD, Path(tmp), expected)
                try:
                    manifest = selfbackup.inspect(plain)
                except selfbackup.SelfBackupError as exc:
                    raise OffsiteError(str(exc)) from None
                # Every copy is sealed with the same key: whoever can write the bucket could put an older, genuine
                # copy under the newest name. The archive says when it was made, and its name too.
                stamp = re.match(r"mas-(\d{8}-\d{6})\.tar\.gz", name)
                if stamp and manifest.get("created") != stamp.group(1):
                    raise OffsiteError(f"this copy is not the one Mas sent: it holds the backup of "
                                       f"{str(manifest.get('created'))[:20]}, not of {stamp.group(1)}")
        except (OffsiteError, EnvError, OSError) as exc:
            result = {"at": now, "name": name, "ok": False, "error": str(exc)[:300]}
            self.db.set_setting(VERIFIED, json.dumps(result))
            self.db.audit("offsite", "mas-backup-verify", False, detail=f"{name}: {exc}"[:300])
            raise OffsiteError(str(exc)) from None
        result = {"at": now, "name": name, "ok": True, "error": "", "version": manifest.get("version", ""),
                  "files": manifest.get("files", [])}
        self.db.set_setting(VERIFIED, json.dumps(result))
        self.db.audit("offsite", "mas-backup-verify", True, detail=f"{name} read back and checked")
        return result

    def _fetch_and_open(self, cfg: dict, key: str, limit: int, tmp: Path, expected: int) -> Path:
        """Download key to tmp in chunks and decrypt it there: the plain archive's path. Needs about twice the
        copy's size of free disk; refused before downloading when it is not there."""
        import shutil
        if shutil.disk_usage(tmp).free < 2 * expected + 256 * 1024 * 1024:
            raise OffsiteError("not enough free disk space to check the copy")
        sealed, plain = tmp / "copy.enc", tmp / "copy.tar.gz"
        with open(sealed, "wb") as out:
            self._send("GET", self._url(cfg, key), b"", cfg, sink=out, limit=limit)
        try:
            for i, candidate in enumerate(self._keys()):
                try:
                    sealedfile.decrypt_file(sealed, plain, candidate)
                    break
                except sealedfile.SealError:
                    if i == len(self._keys()) - 1:
                        raise
        except sealedfile.SealError as exc:
            raise OffsiteError(str(exc)) from None
        finally:
            sealed.unlink(missing_ok=True)  # the plain copy takes its place on the disk
        return plain

    def _tmp(self):
        base = self.work_dir if os.path.isdir(self.work_dir) and os.access(self.work_dir, os.W_OK) else None
        return tempfile.TemporaryDirectory(prefix=".mas-verify-", dir=base)

    def _copies(self) -> dict:
        try:
            return json.loads(self.db.get_setting(COPIES) or "{}") or {}
        except ValueError:
            return {}

    def verify_sample(self, now: float | None = None) -> dict | None:
        if not self._checking.acquire(blocking=False):
            return None  # the other check is running: this one waits for next week (or the next click)
        try:
            return self._verify_sample(now)
        finally:
            self._checking.release()

    def _verify_sample(self, now: float | None = None) -> dict | None:
        """Read back one service backup (under SAMPLE_MAX, the one checked longest ago): decrypted and read as it
        downloads (nothing written to disk), every byte authenticated, its data/ folder present. None when there
        is none to check."""
        import tarfile
        import time
        now = now or time.time()
        copies = self._copies()
        eligible = [(c.get("checked", 0), app_id, c) for app_id, c in copies.items()
                    if c.get("size", 0) <= SAMPLE_MAX and self.db.get_app(app_id) is not None]
        if not eligible:
            return None
        _, app_id, copy = min(eligible, key=lambda e: (e[0], e[1]))
        name = copy["key"].rsplit("/", 1)[-1]
        try:
            cfg = self._ready(None)
            # the sealed copy is the archive plus 33 bytes per MiB: a little room above the size sent
            limit = copy.get("size", 0) + copy.get("size", 0) // 1000 + 1024 * 1024
            names: list[str] = []

            keys, sealed_with = self._keys(), {"wrong_key": False}

            def read_through(body, key: str) -> None:
                """Decrypt and read the archive as it downloads: no copy on disk, a few MiB in memory."""
                plain = sealedfile.PlainReader(body, key)
                started = False
                try:
                    first = plain.read(1)  # the key is tried on the first sealed chunk
                    started = True
                    with tarfile.open(fileobj=_Prefixed(first, plain), mode="r|gz") as tar:
                        names.extend(m.name for m in tar)  # a damaged archive fails here
                    while plain.read(1024 * 1024):  # to the sealed end: every byte authenticated, a cut seen
                        pass
                except (sealedfile.SealError, tarfile.TarError, EOFError, OSError) as exc:
                    sealed_with["wrong_key"] = isinstance(exc, sealedfile.SealError) and not started
                    raise OffsiteError(f"not readable: {exc}") from None
            for i, key in enumerate(keys):  # a copy made before the key was rotated opens with the older key
                names.clear()
                try:
                    self._send("GET", self._url(cfg, copy["key"]), b"", cfg,
                               sink=lambda body, key=key: read_through(body, key), limit=limit)
                    break
                except OffsiteError:
                    if not sealed_with["wrong_key"] or i == len(keys) - 1:
                        raise
            if not any(n == "data" or n.startswith("data/") for n in names):
                raise OffsiteError("the archive holds no data/ folder")
        except (OffsiteError, EnvError, OSError) as exc:
            result = {"at": now, "name": name, "app_id": app_id, "ok": False, "error": str(exc)[:300]}
            self.db.audit("offsite", "stack-backup-verify", False, service_id=app_id, detail=f"{name}: {exc}"[:300])
        else:
            result = {"at": now, "name": name, "app_id": app_id, "ok": True, "error": ""}
            self.db.audit("offsite", "stack-backup-verify", True, service_id=app_id, detail=f"{name} read back")
        copies[app_id]["checked"] = now
        self.db.set_setting(COPIES, json.dumps(copies))
        self.db.set_setting(SAMPLE, json.dumps(result))
        return result

    def sample(self) -> dict | None:
        """The last service backup read back by verify_sample."""
        try:
            return json.loads(self.db.get_setting(SAMPLE) or "null")
        except ValueError:
            return None

    def verified(self) -> dict | None:
        try:
            return json.loads(self.db.get_setting(VERIFIED) or "null")
        except ValueError:
            return None

    def verify_tick(self, now: float | None = None) -> bool:
        """Once a week, read the last copy back (the background loop). Never raises."""
        import time
        now = now or time.time()
        if not self.settings()["enabled"] or not self.db.get_setting(LAST):
            return False
        last = self.verified()
        if last and now - float(last.get("at") or 0) < VERIFY_EVERY:
            return False
        try:
            self.verify(now)
        except OffsiteError as exc:
            log.warning("remote copy check failed: %s", exc)
        try:
            self.verify_sample(now)
        except Exception:  # noqa: BLE001 - never stops the loop
            log.exception("remote service copy check failed")
        return True

    def test(self) -> dict:
        """Write a test file, then see what a stolen access key could do to the copies. Mas never deletes a copy
        (only unfinished multipart uploads), so the key needs no right to delete; and without versioning or
        Object Lock on the bucket, even a key that cannot delete can overwrite a copy with a new file."""
        cfg = self._ready(None)
        key = self.put("mas-test.txt", b"Mas can write here.\n", cfg)
        try:
            self._send("DELETE", self._url(cfg, key), b"", cfg)
            can_delete: bool | None = True
        except OffsiteError as exc:
            can_delete = False if exc.status in (401, 403) else None
        versioning = lock = None
        try:
            _, body = self._send("GET", f"{cfg['endpoint']}/{cfg['bucket']}?versioning=", b"", cfg)
            m = re.search(rb"<Status>(\w+)</Status>", body)
            versioning = m.group(1).decode() if m else "Off"
        except OffsiteError:
            pass  # the key may not read the bucket's settings: unknown
        try:
            _, body = self._send("GET", f"{cfg['endpoint']}/{cfg['bucket']}?object-lock=", b"", cfg)
            lock = b"<ObjectLockEnabled>Enabled</ObjectLockEnabled>" in body
        except OffsiteError as exc:
            lock = False if exc.status == 404 else None  # 404: no Object Lock configuration
        protected = versioning == "Enabled" or lock is True
        result = {"key": key, "can_delete": can_delete, "versioning": versioning, "object_lock": lock,
                  "protected": protected if (versioning is not None or lock is not None) else None,
                  "at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
        self.db.set_setting(PROTECTION, json.dumps(result))
        return result

    def protection(self) -> dict | None:
        try:
            return json.loads(self.db.get_setting(PROTECTION) or "null")
        except ValueError:
            return None
