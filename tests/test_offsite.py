"""Copy of the backups of Mas to an S3-compatible storage."""

from __future__ import annotations

import hashlib
from datetime import datetime, timezone

import pytest

from mas import sealedfile
from mas.offsite import OffsiteError, sign_v4
from tests.test_notify import make

BODY = {"enabled": True, "endpoint": "https://s3.fr-par.scw.cloud", "region": "fr-par", "bucket": "my-backups",
        "prefix": "mas/", "access_key": "SCWACCESS", "secret_key": "sup3r-s3cret"}


def test_signature_matches_the_aws_published_example():
    payload = hashlib.sha256(b"Welcome to Amazon S3.").hexdigest()
    headers = {"date": "Fri, 24 May 2013 00:00:00 GMT", "host": "examplebucket.s3.amazonaws.com",
               "x-amz-content-sha256": payload, "x-amz-date": "20130524T000000Z",
               "x-amz-storage-class": "REDUCED_REDUNDANCY"}
    auth = sign_v4("PUT", "https://examplebucket.s3.amazonaws.com/test%24file.text", headers, payload,
                   "AKIAIOSFODNN7EXAMPLE", "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY", "us-east-1",
                   datetime(2013, 5, 24, tzinfo=timezone.utc))
    assert auth.endswith("Signature=98ad721746da40c64f1a55b78f14c238d841ea1380cd77a1b5971af0ece108bd")


def setup(tmp_path):
    client, db, n, hooks, h = make(tmp_path)
    sent = []

    class Resp:
        status = 200
        def __enter__(self): return self
        def __exit__(self, *a): return False

    client.app.state.offsite.opener = lambda req, timeout=0: (sent.append(req), Resp())[1]
    return client, db, sent, h


def test_settings_are_validated_and_the_secret_never_comes_back(tmp_path):
    client, db, sent, h = setup(tmp_path)
    for bad in ({"endpoint": "http://insecure.example.com"}, {"region": "FR PAR"}, {"bucket": "UPPER"},
                {"access_key": ""}, {"prefix": "../x"}, {"endpoint": "https://127.0.0.1"},
                {"endpoint": "https://169.254.169.254"}, {"endpoint": "https://[::1]"}):
        r = client.put("/api/self-backup/remote", headers=h, json={**BODY, **bad})
        assert r.status_code == 400, bad
    r = client.put("/api/self-backup/remote", headers=h, json=BODY)
    assert r.status_code == 200 and r.json()["has_secret"] and "secret_key" not in r.json()
    assert "sup3r-s3cret" not in db.get_setting("selfbackup:remote")  # encrypted at rest
    kept = client.put("/api/self-backup/remote", headers=h, json={**BODY, "secret_key": ""})
    assert kept.json()["has_secret"]  # an empty field keeps the old key
    assert "sup3r-s3cret" not in client.get("/api/self-backup/remote").text
    lan = client.put("/api/self-backup/remote", headers=h, json={**BODY, "endpoint": "https://192.168.1.5"})
    assert lan.status_code == 200  # a NAS on the local network is a real off-site copy


def test_test_and_nightly_upload(tmp_path):
    client, db, sent, h = setup(tmp_path)
    client.put("/api/self-backup/remote", headers=h, json=BODY)
    assert client.post("/api/self-backup/remote/test", headers=h).json()["key"] == "mas/mas-test.txt"
    req = next(r for r in sent if r.get_method() == "PUT")
    assert req.full_url == "https://s3.fr-par.scw.cloud/my-backups/mas/mas-test.txt"
    assert req.get_header("Authorization").startswith("AWS4-HMAC-SHA256 Credential=SCWACCESS/")
    assert "sup3r-s3cret" not in req.get_header("Authorization")
    archive = tmp_path / "mas-20261114-030000.tar.gz"
    archive.write_bytes(b"archive")
    assert client.app.state.offsite.upload(archive) == "mas/mas-20261114-030000.tar.gz.enc"
    assert sent[-1].data.startswith(sealedfile.MAGIC) and b"archive" not in sent[-1].data  # only ciphertext leaves
    key = client.post("/api/self-backup/remote/key", headers=h).json()["key"]
    copy, plain = tmp_path / "copy.enc", tmp_path / "plain"
    copy.write_bytes(sent[-1].data)
    sealedfile.decrypt_file(copy, plain, key)
    assert plain.read_bytes() == b"archive"
    assert not list(tmp_path.glob(".mas-offsite-*"))  # the encrypted temporary file is gone


def test_upload_is_off_by_default_and_a_failure_never_raises(tmp_path):
    client, db, sent, h = setup(tmp_path)
    archive = tmp_path / "a.tar.gz"
    archive.write_bytes(b"x")
    offsite = client.app.state.offsite
    assert offsite.upload(archive) is None and sent == []
    client.put("/api/self-backup/remote", headers=h, json=BODY)

    def boom(req, timeout=0):
        raise OSError("down")
    offsite.opener = boom
    assert offsite.upload(archive) is None  # the local backup is what counts
    assert any(e["action"] == "mas-backup-offsite" and not e["ok"] for e in db.history(None, 20))
    with pytest.raises(OffsiteError):
        offsite.test()


def test_a_large_archive_goes_in_parts_and_a_failure_aborts_it(tmp_path, monkeypatch):
    from mas import offsite as offsite_mod
    client, db, sent, h = setup(tmp_path)
    client.put("/api/self-backup/remote", headers=h, json=BODY)
    monkeypatch.setattr(offsite_mod, "MAX_UPLOAD", 10)
    monkeypatch.setattr(offsite_mod, "PART", 8)
    calls, fail = [], {"part": None}

    class Resp:
        status = 200

        def __init__(self, body=b"", headers=None):
            self.body, self.headers = body, headers or {}

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self, n=-1):
            out, self.body = (self.body, b"") if n < 0 else (self.body[:n], self.body[n:])
            return out

    def opener(req, timeout=0):
        calls.append((req.get_method(), req.full_url.split("?", 1)[-1] if "?" in req.full_url else "", req.data))
        query = req.full_url.split("?", 1)[-1]
        if query == "uploads=":
            return Resp(b"<InitiateMultipartUploadResult><UploadId>up-1</UploadId></InitiateMultipartUploadResult>")
        if query.startswith("partNumber="):
            number = int(query.split("&")[0].split("=")[1])
            if number == fail["part"]:
                raise OSError("connection reset")
            return Resp(headers={"ETag": f'"e{number}"'})
        if req.get_method() == "POST" and query.startswith("uploadId="):
            return Resp(fail.get("complete", b"<CompleteMultipartUploadResult><Key>k</Key></CompleteMultipartUploadResult>"))
        if req.get_method() == "HEAD":
            sent = sum(len(c[2]) for c in calls if c[1].startswith("partNumber="))
            return Resp(headers={"Content-Length": str(sent)})
        return Resp()
    off = client.app.state.offsite
    off.opener = opener
    archive = tmp_path / "gitlab-20261124-030000.tar"
    archive.write_bytes(b"0123456789abcdefghij")  # 20 bytes: three parts of 8, 8, 4
    assert off.upload(archive) == "mas/gitlab-20261124-030000.tar.enc"
    parts = [c for c in calls if c[1].startswith("partNumber=")]
    assert len(parts) > 2 and all(len(p[2]) == 8 for p in parts[:-1])
    copy, plain = tmp_path / "copy.enc", tmp_path / "plain"
    copy.write_bytes(b"".join(p[2] for p in parts))
    sealedfile.decrypt_file(copy, plain, off.reveal_key())
    assert plain.read_bytes() == b"0123456789abcdefghij"
    assert calls[-1][0] == "HEAD"  # the size the storage holds is checked
    complete = calls[-2]
    assert complete[0] == "POST" and complete[1] == "uploadId=up-1"
    assert f"<PartNumber>{len(parts)}</PartNumber>".encode() in complete[2]
    calls.clear()
    fail["part"] = 2
    assert off.upload(archive) is None  # never raises: the local backup is what counts
    assert calls[-1][0] == "DELETE" and calls[-1][1] == "uploadId=up-1"  # no orphan parts left on the storage
    # S3 may answer 200 with an error in the body: the copy is not counted as sent
    calls.clear()
    fail["part"], fail["complete"] = 0, b"<Error><Code>InternalError</Code></Error>"
    assert off.upload(archive) is None and calls[-1][0] == "DELETE"


def test_recovery_key_is_kept_shown_on_request_and_closed_to_tokens(tmp_path):
    client, db, sent, h = setup(tmp_path)
    first = client.put("/api/self-backup/remote", headers=h, json=BODY).json()
    assert first["key_fingerprint"] and not first["key_seen"] and "key" not in first
    again = client.put("/api/self-backup/remote", headers=h, json={**BODY, "region": "nl-ams"}).json()
    assert again["key_fingerprint"] == first["key_fingerprint"]  # changing the storage keeps the key
    assert "masbk1-" not in client.get("/api/self-backup/remote").text
    assert "masbk1-" not in db.get_setting("selfbackup:remote")  # sealed at rest
    shown = client.post("/api/self-backup/remote/key", headers=h).json()
    assert shown["key"].startswith("masbk1-") and shown["key_seen"]
    assert sealedfile.fingerprint(shown["key"]) == first["key_fingerprint"]
    assert any(e["action"] == "mas-backup-key" for e in db.history(None, 20))
    from mas import auth
    assert not auth.api_token_allowed("/api/self-backup/remote/key")


def test_sealed_files_refuse_a_wrong_key_a_cut_and_a_change(tmp_path, monkeypatch):
    monkeypatch.setattr(sealedfile, "CHUNK", 16)
    src, enc, out = tmp_path / "src", tmp_path / "src.enc", tmp_path / "out"
    src.write_bytes(bytes(range(256)) * 3)
    key = sealedfile.new_key()
    sealedfile.encrypt_file(src, enc, key)
    assert sealedfile.is_sealed(enc) and not sealedfile.is_sealed(src)
    sealedfile.decrypt_file(enc, out, key)
    assert out.read_bytes() == src.read_bytes()
    data = enc.read_bytes()
    for bad_key in (sealedfile.new_key(), "masbk1-short", "not-a-key"):
        with pytest.raises(sealedfile.SealError):
            sealedfile.decrypt_file(enc, out, bad_key)
        assert not out.exists()  # nothing half decrypted is left behind
    chunk = 5 + 12 + 16 + 16
    for broken in (data[:-chunk],  # last chunk dropped: refused, not a shorter archive
                   data[:8] + data[8 + chunk:],  # first chunk dropped
                   data[:8] + data[8 + chunk:8 + 2 * chunk] + data[8:8 + chunk] + data[8 + 2 * chunk:],  # swapped
                   data + data[-chunk:],  # appended
                   data[:40] + bytes([data[40] ^ 1]) + data[41:]):  # one bit changed
        enc.write_bytes(broken)
        with pytest.raises(sealedfile.SealError):
            sealedfile.decrypt_file(enc, out, key)
    empty = tmp_path / "empty"
    empty.write_bytes(b"")
    sealedfile.encrypt_file(empty, enc, key)
    sealedfile.decrypt_file(enc, out, key)
    assert out.read_bytes() == b""


def test_the_last_copy_is_read_back_decrypted_and_checked(tmp_path, monkeypatch):
    import json

    from mas import selfbackup
    from mas.config import Config
    from mas.db import Database
    from mas.health import check_backups
    client, db, sent, h = setup(tmp_path)
    client.app.state.offsite.work_dir = str(tmp_path)
    store: dict[str, bytes] = {}

    class Resp:
        status = 200
        headers: dict = {}

        def __init__(self, body=b""):
            self.body = body

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self, n=-1):
            out, self.body = (self.body, b"") if n < 0 else (self.body[:n], self.body[n:])
            return out

    def opener(req, timeout=0):
        if req.get_method() == "PUT":
            store[req.full_url] = req.data
            return Resp()
        return Resp(store[req.full_url])
    off = client.app.state.offsite
    off.opener = opener
    assert client.post("/api/self-backup/remote/verify", headers=h).status_code == 400  # nothing sent yet
    client.put("/api/self-backup/remote", headers=h, json=BODY)
    monkeypatch.setattr(selfbackup, "CONFIG_PATH", str(tmp_path / "none.toml"))
    (tmp_path / "secret.key").write_text("k")
    source = Config(db_path=str(tmp_path / "src.db"), secret_key_path=str(tmp_path / "secret.key"),
                    github_private_key_path=str(tmp_path / "none.pem"))
    Database(source.db_path).set_setting("hello", "world")
    archive = selfbackup.create(source, tmp_path / "out")
    assert off.upload(archive).endswith(".tar.gz.enc")

    r = client.post("/api/self-backup/remote/verify", headers=h)
    assert r.status_code == 200, r.text
    assert r.json()["verified"]["ok"] and r.json()["verified"]["name"] == archive.name + ".enc"
    assert not off.verify_tick()  # checked this week already

    (url,) = [u for u in store if u.endswith(".enc")]
    old_copy = store[url]
    store[url] = store[url][:-40]  # the storage lost the end of it
    r = client.post("/api/self-backup/remote/verify", headers=h)
    assert r.status_code == 400 and "cut short" in r.json()["detail"]
    (c,) = [c for c in check_backups(db, directory=str(tmp_path / "out")) if c.level == "error"]
    assert c.title == "The last remote copy could not be read back"
    seven_days_later = json.loads(db.get_setting("selfbackup:remote:verified"))["at"] + 7 * 86400 + 1
    assert off.verify_tick(seven_days_later)  # tried again a week later

    # whoever writes the bucket puts an older, genuine copy under the newest name: refused
    import time as timemod
    newer = selfbackup.create(source, tmp_path / "out", now=timemod.time() + 3600)
    off.upload(newer)
    (new_url,) = [u for u in store if u.endswith(newer.name + ".enc")]
    good = store[new_url]
    store[new_url] = old_copy
    r = client.post("/api/self-backup/remote/verify", headers=h)
    assert r.status_code == 400 and "not the one Mas sent" in r.json()["detail"], r.text
    store[new_url] = good
    assert client.post("/api/self-backup/remote/verify", headers=h).status_code == 200

    # a new recovery key: the copy made with the old one still reads back, the next one uses the new key
    before = client.post("/api/self-backup/remote/key", headers=h).json()["key"]
    rotated = client.post("/api/self-backup/remote/key/rotate", headers=h).json()
    assert rotated["key"] != before and not rotated["key_seen"]
    assert rotated["key_fingerprint"] == sealedfile.fingerprint(rotated["key"])
    assert client.post("/api/self-backup/remote/verify", headers=h).status_code == 200  # the old copy, old key
    latest = selfbackup.create(source, tmp_path / "out", now=timemod.time() + 7200)
    off.upload(latest)
    (latest_url,) = [u for u in store if u.endswith(latest.name + ".enc")]
    plain = tmp_path / "latest.tar.gz"
    (tmp_path / "latest.enc").write_bytes(store[latest_url])
    sealedfile.decrypt_file(tmp_path / "latest.enc", plain, rotated["key"])
    with pytest.raises(sealedfile.SealError):
        sealedfile.decrypt_file(tmp_path / "latest.enc", tmp_path / "x.tar.gz", before)


def test_the_storage_cannot_redirect_or_flood_mas(tmp_path):
    import urllib.request

    from mas.offsite import MAX_ANSWER, Offsite, _NoRedirect
    req = urllib.request.Request("https://s3.example.com/b/k", headers={"Authorization": "AWS4-HMAC-SHA256 x"})
    assert _NoRedirect().redirect_request(req, None, 307, "", {}, "http://169.254.169.254/latest") is None
    off = Offsite.__new__(Offsite)

    class Big:
        status = 200
        headers: dict = {}
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def read(self, n=-1): return b"x" * (n if n > 0 else 10 * MAX_ANSWER)
    off.opener = lambda req, timeout=0: Big()
    cfg = {"access_key": "a", "secret_key": "s", "region": "r"}
    with pytest.raises(OffsiteError, match="more than expected"):
        off._send("GET", "https://s3.example.com/b/?versioning=", b"", cfg)


def test_a_service_backup_is_sampled_and_read_back(tmp_path):
    import io
    import json
    import tarfile

    from mas.health import check_backups
    client, db, sent, h = setup(tmp_path)
    client.app.state.offsite.work_dir = str(tmp_path)
    store: dict[str, bytes] = {}

    class Resp:
        status = 200
        headers: dict = {}

        def __init__(self, body=b""):
            self.body = body

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self, n=-1):
            out, self.body = (self.body, b"") if n < 0 else (self.body[:n], self.body[n:])
            return out

    def opener(req, timeout=0):
        if req.get_method() == "PUT":
            store[req.full_url] = req.data
            return Resp()
        return Resp(store[req.full_url])
    off = client.app.state.offsite
    off.opener = opener
    client.put("/api/self-backup/remote", headers=h, json=BODY)
    assert off.verify_sample() is None  # nothing sent yet

    def archive(app_id, stamp, names):
        path = tmp_path / f"{app_id}-{stamp}.tar.gz"
        with tarfile.open(path, "w:gz") as tar:
            for n in names:
                info = tarfile.TarInfo(n)
                info.size = 5
                tar.addfile(info, io.BytesIO(b"hello"))
        return path
    for app_id in ("mail", "game", "gone"):
        db.create_app(app_id, name=app_id, repo="", branch="main", type="stack")
    off.upload(archive("mail", "20261201-030000", ["data/a.txt"]))
    off.upload(archive("game", "20261201-030000", ["etc/passwd"]))  # no data/ folder
    off.upload(archive("gone", "20261201-030000", ["data/x"]))
    db.delete_app("gone")  # a removed service is not sampled

    import tempfile as tempmod
    real = tempmod.TemporaryDirectory
    tempmod.TemporaryDirectory = None  # a service copy is checked without writing anything to disk
    try:
        first = off.verify_sample(1000)
    finally:
        tempmod.TemporaryDirectory = real
    second = off.verify_sample(2000)
    assert {first["app_id"], second["app_id"]} == {"game", "mail"}  # the one checked longest ago goes next
    bad = first if first["app_id"] == "game" else second
    assert not bad["ok"] and "data/" in bad["error"]
    assert off.verify_sample(3000)["app_id"] == first["app_id"]
    off.rotate_key()  # copies made before the rotation still read back, with the older key
    assert [r["ok"] for r in (off.verify_sample(4000), off.verify_sample(5000))].count(True) == 1  # mail ok, game not

    (url,) = [u for u in store if "/mail-" in u]
    store[url] = store[url][:-40]  # the storage lost the end of the mail copy
    while (r := off.verify_sample())["app_id"] != "mail":
        pass
    assert not r["ok"]
    assert json.loads(db.get_setting("selfbackup:remote:sample"))["app_id"] == "mail"
    (c,) = [c for c in check_backups(db, directory=str(tmp_path / "none"))
            if c.title == "A remote copy of a service could not be read back"]
    assert c.level == "error" and "mail" in c.detail
    assert client.get("/api/self-backup/remote").json()["sample"]["app_id"] == "mail"
    assert not [c for c in check_backups(db, directory=str(tmp_path / "none")) if "too large" in c.title]
    copies = json.loads(db.get_setting("selfbackup:remote:copies"))
    copies["game"]["size"] = 3 * 1024 * 1024 * 1024
    db.set_setting("selfbackup:remote:copies", json.dumps(copies))
    (big,) = [c for c in check_backups(db, directory=str(tmp_path / "none")) if "too large" in c.title]
    assert big.level == "info" and big.detail.startswith("game:")
    assert all(off.verify_sample()["app_id"] == "mail" for _ in range(3))  # the large one is never downloaded


def test_a_copy_larger_than_announced_is_cut_off(tmp_path):
    import io

    import pytest

    from mas.offsite import OffsiteError
    client, db, sent, h = setup(tmp_path)
    client.put("/api/self-backup/remote", headers=h, json=BODY)
    off = client.app.state.offsite

    class Resp:
        status = 200
        headers: dict = {}

        def __init__(self):
            self.stream = io.BytesIO(b"x" * (3 * 1024 * 1024))

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self, n=-1):
            return self.stream.read(n)
    off.opener = lambda req, timeout=0: Resp()
    cfg = off._ready(None)
    sink = io.BytesIO()
    with pytest.raises(OffsiteError, match="larger than expected"):
        off._send("GET", off._url(cfg, "k"), b"", cfg, sink=sink, limit=1024 * 1024)
    assert len(sink.getvalue()) <= 1024 * 1024  # stopped at the limit, nothing more kept


def test_one_check_at_a_time(tmp_path):
    import pytest

    from mas.offsite import OffsiteError
    client, db, sent, h = setup(tmp_path)
    off = client.app.state.offsite
    off._checking.acquire()
    try:
        with pytest.raises(OffsiteError, match="already running"):
            off.verify()
        assert off.verify_sample() is None
    finally:
        off._checking.release()


def test_a_viewer_cannot_start_a_check_or_see_the_settings(tmp_path):
    from fastapi.testclient import TestClient

    from mas import auth
    client, db, sent, h = setup(tmp_path)
    db.create_user("eve", auth.hash_password("correct horse battery"), role="viewer")
    other = TestClient(client.app)
    login = other.post("/api/login", json={"username": "eve", "password": "correct horse battery"})
    csrf = {"X-CSRF-Token": login.json()["csrf"]}
    assert other.get("/api/self-backup/remote").status_code == 403
    assert other.post("/api/self-backup/remote/verify", headers=csrf).status_code == 403
    assert not sent  # nothing was downloaded


def test_the_storage_test_says_what_a_stolen_key_could_do(tmp_path):
    """Mas never deletes a copy: a key that can is more than it needs, and only versioning or Object Lock stops
    a stolen key from overwriting the copies."""
    import io
    import urllib.error

    from mas.health import check_backups
    client, db, sent, h = setup(tmp_path)
    client.put("/api/self-backup/remote", headers=h, json=BODY)
    off = client.app.state.offsite
    bucket = {"delete": 204, "versioning": b"<VersioningConfiguration/>", "lock": 404}

    class Resp:
        def __init__(self, status=200, body=b""):
            self.status, self.body = status, body
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def read(self, n=-1): return self.body

    def opener(req, timeout=0):
        url, method = req.full_url, req.get_method()
        def refuse(code):
            raise urllib.error.HTTPError(url, code, "no", {}, io.BytesIO(b""))
        if method == "DELETE":
            return Resp(204) if bucket["delete"] == 204 else refuse(bucket["delete"])
        if url.endswith("?versioning="):
            return Resp(200, bucket["versioning"]) if isinstance(bucket["versioning"], bytes) else refuse(bucket["versioning"])
        if url.endswith("?object-lock="):
            return Resp(200, bucket["lock"]) if isinstance(bucket["lock"], bytes) else refuse(bucket["lock"])
        return Resp()

    off.opener = opener
    r = client.post("/api/self-backup/remote/test", headers=h).json()
    assert r["can_delete"] is True and r["versioning"] == "Off" and r["object_lock"] is False and r["protected"] is False
    warn = [c for c in check_backups(db) if "stolen" in c.title]
    assert warn and warn[0].level == "warning"
    # versioning on, a key without the right to delete: protected
    bucket.update(delete=403, versioning=b"<VersioningConfiguration><Status>Enabled</Status></VersioningConfiguration>")
    r = client.post("/api/self-backup/remote/test", headers=h).json()
    assert r["can_delete"] is False and r["versioning"] == "Enabled" and r["protected"] is True
    assert not [c for c in check_backups(db) if "stolen" in c.title]
    # Object Lock alone protects too; settings the key cannot read stay unknown
    bucket.update(versioning=403, lock=b"<ObjectLockConfiguration><ObjectLockEnabled>Enabled</ObjectLockEnabled></ObjectLockConfiguration>")
    r = client.post("/api/self-backup/remote/test", headers=h).json()
    assert r["versioning"] is None and r["object_lock"] is True and r["protected"] is True
    bucket.update(lock=403)
    r = client.post("/api/self-backup/remote/test", headers=h).json()
    assert r["protected"] is None  # unknown: no warning on a guess
    assert not [c for c in check_backups(db) if "stolen" in c.title]
    assert client.get("/api/self-backup/remote").json()["protection"]["protected"] is None
    client.post("/api/self-backup/remote/test", headers=h)
    client.put("/api/self-backup/remote", headers=h, json={**BODY, "bucket": "other-bucket"})
    assert client.get("/api/self-backup/remote").json()["protection"] is None  # another bucket: test again


def test_a_decrypted_file_is_private_and_never_written_through_a_link(tmp_path):
    import os
    key = sealedfile.new_key()
    src, enc, out = tmp_path / "a.tar.gz", tmp_path / "a.enc", tmp_path / "out.tar.gz"
    src.write_bytes(b"secret database")
    sealedfile.encrypt_file(src, enc, key)
    out.write_text("old")
    out.chmod(0o644)
    sealedfile.decrypt_file(enc, out, key)
    assert out.read_bytes() == b"secret database" and (out.stat().st_mode & 0o777) == 0o600
    other = tmp_path / "other"
    other.write_text("keep")
    out.unlink()
    os.link(other, out)
    with pytest.raises(sealedfile.SealError, match="plain file of its own"):
        sealedfile.decrypt_file(enc, out, key)
    assert other.read_text() == "keep"


def test_every_address_of_the_endpoint_is_checked_and_again_when_connecting(tmp_path, monkeypatch):
    import socket
    import threading
    from mas import offsite as offsite_mod
    client, db, sent, h = setup(tmp_path)
    monkeypatch.setattr(offsite_mod, "_resolve", lambda name: ["10.0.0.5", "127.0.0.1"])
    r = client.put("/api/self-backup/remote", headers=h, json={**BODY, "endpoint": "https://nas.example.com"})
    assert r.status_code == 400 and "127.0.0.1" in r.text  # the second address counts too
    assert offsite_mod._not_offsite("::ffff:169.254.169.254") and offsite_mod._not_offsite("::1")
    assert not offsite_mod._not_offsite("10.0.0.5") and not offsite_mod._not_offsite("203.0.113.9")
    # a name that later points to this server: the connection is refused before anything is sent
    server = socket.socket()
    server.bind(("127.0.0.1", 0))
    server.listen(1)
    got = []
    threading.Thread(target=lambda: got.append(server.accept()[0].recv(100)), daemon=True).start()
    conn = offsite_mod._CheckedHTTPS("127.0.0.1", server.getsockname()[1], timeout=3)
    with pytest.raises(OSError, match="this server or a link-local address"):
        conn.request("PUT", "/bucket/x", body=b"signed")
    server.close()


def test_a_service_called_mas_is_never_taken_for_mas_itself(tmp_path):
    import json

    from mas.deploy import DeployError, validate_app
    from mas.stacks import StackError

    client, db, sent, h = setup(tmp_path)
    client.put("/api/self-backup/remote", headers=h, json=BODY)
    offsite = client.app.state.offsite
    own = tmp_path / "mas-20261114-030000.tar.gz"
    own.write_bytes(b"mas")
    offsite.upload(own)
    folder = tmp_path / "backups" / "stacks" / "mas"
    folder.mkdir(parents=True)
    theirs = folder / "mas-20261115-030000.tar.gz"
    theirs.write_bytes(b"service")
    offsite.upload(theirs)
    assert db.get_setting("selfbackup:remote:last").endswith("mas-20261114-030000.tar.gz.enc")
    assert json.loads(db.get_setting("selfbackup:remote:copies"))["mas"]["key"].endswith("mas-20261115-030000.tar.gz.enc")
    # and no new one can be called so
    with pytest.raises(DeployError, match="reserved"):
        validate_app("mas", "acme/web", "main", None, "node")
    with pytest.raises(StackError, match="reserved"):
        client.app.state.stacks.create("custom", "mas", {"image": "nginx:alpine"}, {}, None, "admin")


def test_no_encrypted_copy_on_an_almost_full_disk(tmp_path, monkeypatch):
    import shutil as _shutil

    from mas import offsite as offsite_mod

    client, db, sent, h = setup(tmp_path)
    client.put("/api/self-backup/remote", headers=h, json=BODY)
    archive = tmp_path / "mas-20261114-030000.tar.gz"
    archive.write_bytes(b"archive")
    monkeypatch.setattr(offsite_mod.shutil, "disk_usage", lambda p: _shutil._ntuple_diskusage(1, 1, 1024 ** 2))
    assert client.app.state.offsite.upload(archive) is None
    assert "not enough room" in db.get_setting("selfbackup:remote:failed")
    assert not list(tmp_path.glob(".mas-offsite-*"))
