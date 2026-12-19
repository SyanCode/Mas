"""File sharing: upload, public link, password, limits, expiry, and what an API token or a viewer cannot do."""

from __future__ import annotations

import threading
import time

import pytest
import server
from fastapi.testclient import TestClient

from mas import auth, shares
from mas.api import create_app
from mas.config import Config
from mas.db import Database
from mas.host import FixtureHost

PASSWORD = "correct horse battery"
DATA = bytes(range(256)) * 400  # 102400 bytes


@pytest.fixture
def env(tmp_path):
    host = FixtureHost(server.build(tmp_path / "srv"))
    db = Database(tmp_path / "data" / "mas.db")
    uid = db.create_user("admin", auth.hash_password(PASSWORD))
    client = TestClient(create_app(host, Config(cookie_secure=False), db, background=False))
    session = client.post("/api/login", json={"username": "admin", "password": PASSWORD}).json()
    admin = {"X-CSRF-Token": session["csrf"]}
    return client, db, uid, admin


def share(client, admin, data=DATA, name="big.bin", **options):
    r = client.post("/api/shares", headers=admin, json={"name": name, "size": len(data), **options})
    assert r.status_code == 200, r.text
    item = r.json()
    r = client.put(f"/api/shares/{item['id']}/content", headers=admin, content=data)
    assert r.status_code == 200, r.text
    return r.json()


def test_upload_then_anyone_downloads(env):
    client, db, _, admin = env
    item = share(client, admin)
    assert item["ready"] and item["url_path"] == f"/d/{item['id']}" and not item["has_password"]
    anonymous = TestClient(client.app)  # no cookie: a visitor
    page = anonymous.get(item["url_path"])
    assert page.status_code == 200 and "big.bin" in page.text and "<script" not in page.text
    r = anonymous.get(f"{item['url_path']}/file")
    assert r.status_code == 200 and r.content == DATA
    assert 'attachment; filename="big.bin"' in r.headers["content-disposition"]
    assert r.headers["content-type"] == "application/octet-stream" and r.headers["x-content-type-options"] == "nosniff"
    assert "sandbox" in r.headers["content-security-policy"]
    assert shares.get(db, item["id"])["downloads"] == 1
    assert (shares.folder(db) / item["id"]).stat().st_mode & 0o077 == 0


def test_resume_with_a_range_keeps_the_count(env):
    client, db, _, admin = env
    item = share(client, admin)
    anonymous = TestClient(client.app)
    assert anonymous.get(f"{item['url_path']}/file").status_code == 200  # the download starts: counted
    r = anonymous.get(f"{item['url_path']}/file", headers={"Range": "bytes=1000-1999"})
    assert r.status_code == 206 and r.content == DATA[1000:2000]
    assert shares.get(db, item["id"])["downloads"] == 1  # the same address resuming: not counted again


def test_a_range_alone_is_not_a_free_download(env):
    client, db, _, admin = env
    item = share(client, admin, max_downloads=2)
    anonymous = TestClient(client.app)
    # "bytes=1-" again and again: the first is counted, the next resumes once for free, the third is counted…
    codes = [anonymous.get(f"{item['url_path']}/file", headers={"Range": "bytes=1-"}).status_code for _ in range(5)]
    assert codes == [206, 206, 206, 404, 404]  # two downloads allowed: the link closes with the second
    assert shares.get(db, item["id"])["downloads"] == 2


def test_a_range_with_an_if_range_that_fails_is_a_counted_download(env):
    """Starlette sends the whole file when If-Range does not match: that is a new download, never a free resume."""
    client, db, _, admin = env
    item = share(client, admin, max_downloads=2)
    anonymous = TestClient(client.app)
    assert anonymous.get(f"{item['url_path']}/file").status_code == 200
    r = anonymous.get(f"{item['url_path']}/file", headers={"Range": "bytes=1-1", "If-Range": "x"})
    assert r.status_code == 200 and r.content == DATA
    assert shares.get(db, item["id"])["downloads"] == 2
    assert anonymous.get(f"{item['url_path']}/file", headers={"Range": "bytes=1-1", "If-Range": "x"}).status_code == 404


def test_password(env):
    client, db, _, admin = env
    item = share(client, admin, password="s3cret!!")
    assert item["has_password"] and "s3cret" not in str(shares.listing(db))
    anonymous = TestClient(client.app)
    url = item["url_path"]
    assert "type=\"password\"" in anonymous.get(url).text
    assert anonymous.get(f"{url}/file").status_code == 401
    assert anonymous.get(f"{url}/file", params={"t": "1.forged"}).status_code == 401
    bad = anonymous.post(url, data={"password": "nope"})
    assert bad.status_code == 403 and "Wrong password" in bad.text and "?t=" not in bad.text
    good = anonymous.post(url, data={"password": "s3cret!!"})
    assert good.status_code == 200 and "?t=" in good.text
    link = good.text.split('href="')[1].split('"')[0].replace("&amp;", "&")
    assert anonymous.get(link).content == DATA
    # curl -u :password
    assert anonymous.get(f"{url}/file", auth=("", "s3cret!!")).content == DATA
    assert anonymous.get(f"{url}/file", auth=("", "wrong")).status_code == 401


def test_changing_the_password_revokes_signed_links(env):
    client, db, _, admin = env
    item = share(client, admin, password="first-pass")
    anonymous = TestClient(client.app)
    page = anonymous.post(item["url_path"], data={"password": "first-pass"}).text
    link = page.split('href="')[1].split('"')[0].replace("&amp;", "&")
    assert anonymous.get(link).status_code == 200
    r = client.patch(f"/api/shares/{item['id']}", headers=admin, json={"password": "second-pass"})
    assert r.status_code == 200
    assert anonymous.get(link).status_code == 401
    assert anonymous.get(item["url_path"] + "/file", auth=("", "second-pass")).status_code == 200


def test_wrong_passwords_are_rate_limited(env):
    client, db, _, admin = env
    item = share(client, admin, password="s3cret!!")
    anonymous = TestClient(client.app)
    codes = [anonymous.post(item["url_path"], data={"password": f"bad{i}"}).status_code for i in range(10)]
    assert codes[:8] == [403] * 8 and codes[8:] == [429, 429]
    assert anonymous.post(item["url_path"], data={"password": "s3cret!!"}).status_code == 429


def test_download_limit_and_expiry(env):
    client, db, _, admin = env
    item = share(client, admin, max_downloads=2)
    anonymous = TestClient(client.app)
    assert [anonymous.get(f"{item['url_path']}/file").status_code for _ in range(3)] == [200, 200, 404]
    assert anonymous.get(item["url_path"]).status_code == 404
    other = share(client, admin, expires_hours=1)
    with db.tx() as c:
        c.execute("UPDATE shares SET expires_at = ? WHERE id = ?", (time.time() - 5, other["id"]))
    assert anonymous.get(f"{other['url_path']}/file").status_code == 404
    assert shares.sweep(db) == 2
    assert not list((shares.folder(db)).iterdir()) and shares.listing(db) == []


def test_upload_must_match_the_announced_size(env):
    client, db, _, admin = env
    item = client.post("/api/shares", headers=admin, json={"name": "a", "size": 100}).json()
    r = client.put(f"/api/shares/{item['id']}/content", headers=admin, content=b"x" * 99)
    assert r.status_code == 400
    r = client.put(f"/api/shares/{item['id']}/content", headers=admin, content=b"x" * 101)
    assert r.status_code == 413
    assert list((shares.folder(db)).iterdir()) == []
    assert TestClient(client.app).get(f"{item['url_path']}/file").status_code == 404  # not ready: not public
    assert client.put(f"/api/shares/{item['id']}/content", headers=admin, content=b"x" * 100).status_code == 200
    assert client.put(f"/api/shares/{item['id']}/content", headers=admin, content=b"x" * 100).status_code == 409


def test_not_enough_disk_space(env, monkeypatch):
    client, _, _, admin = env
    import collections
    usage = collections.namedtuple("usage", "total used free")
    monkeypatch.setattr(shares.shutil, "disk_usage", lambda _p: usage(10, 10, shares.RESERVE + 50))
    r = client.post("/api/shares", headers=admin, json={"name": "a", "size": 100})
    assert r.status_code == 400 and "disk" in r.json()["detail"]


def test_names_cannot_escape_or_render(env):
    client, db, _, admin = env
    assert shares.clean_name("../../etc/passwd") == "passwd"
    assert shares.clean_name('..\\x"y\r\n.html') == "xy.html"
    item = share(client, admin, name="<script>alert(1)</script>.html")
    anonymous = TestClient(client.app)
    assert "<script>alert" not in anonymous.get(item["url_path"]).text
    assert anonymous.get(f"{item['url_path']}/file").headers["content-type"] == "application/octet-stream"
    assert anonymous.get("/d/..%2f..%2fetc%2fpasswd").status_code in (404,)
    assert anonymous.get("/d/short/file").status_code == 404


def test_delete_removes_the_file(env):
    client, db, _, admin = env
    item = share(client, admin)
    assert client.delete(f"/api/shares/{item['id']}", headers=admin).status_code == 200
    assert not (shares.folder(db) / item["id"]).exists()
    assert client.delete(f"/api/shares/{item['id']}", headers=admin).status_code == 404


def test_admin_only_and_never_with_an_api_token_or_a_viewer(env):
    client, db, uid, admin = env
    item = share(client, admin)
    token = auth.new_api_token()
    db.create_api_token("agent", auth.hash_token(token), uid, "write", None)
    bearer = {"Authorization": f"Bearer {token}"}
    anonymous = TestClient(client.app)
    for c, headers in ((anonymous, {}), (anonymous, bearer), (TestClient(client.app), bearer)):
        assert c.get("/api/shares", headers=headers).status_code in (401, 403)
    assert not auth.api_token_allowed("/api/shares") and not auth.api_token_allowed(f"/api/shares/{item['id']}/content")
    db.create_user("viewer", auth.hash_password(PASSWORD), role="viewer")
    other = TestClient(client.app)
    other.post("/api/login", json={"username": "viewer", "password": PASSWORD})
    assert other.get("/api/shares").status_code == 403


def test_a_range_serving_the_whole_file_uses_up_a_download(env):
    client, db, _, admin = env
    item = share(client, admin)
    anonymous = TestClient(client.app)
    for n, header in enumerate(("bytes=-999999999", "bytes=00-", "Bytes=0-", "bytes=5-,0-", "bytes=0-"), start=1):
        anonymous.get(f"{item['url_path']}/file", headers={"Range": header})
        assert shares.get(db, item["id"])["downloads"] == n, header
    from mas.api_shares import resumed
    assert resumed("bytes=1000-") and resumed("bytes = 7-9") and not resumed("bytes=1-2,0-")


def test_uploads_never_eat_the_disk_reserve(env, monkeypatch):
    """Two shares announced while there was room: the second upload finds the room taken and stops."""
    from mas import api_shares
    client, db, _, admin = env
    import collections
    usage = collections.namedtuple("usage", "total used free")
    room = {"free": shares.RESERVE + 150}
    monkeypatch.setattr(shares.shutil, "disk_usage", lambda _p: usage(10, 10, room["free"]))
    one = client.post("/api/shares", headers=admin, json={"name": "a", "size": 100}).json()
    two = client.post("/api/shares", headers=admin, json={"name": "b", "size": 100}).json()
    assert client.put(f"/api/shares/{one['id']}/content", headers=admin, content=b"x" * 100).status_code == 200
    room["free"] -= 100  # the first file took its room
    r = client.put(f"/api/shares/{two['id']}/content", headers=admin, content=b"y" * 100)
    assert r.status_code == 507 and "disk" in r.json()["detail"]
    assert not list(shares.folder(db).glob("*.part"))

    # and during an upload: the disk fills up while the bytes come
    room["free"] = shares.RESERVE + 1000
    three = client.post("/api/shares", headers=admin, json={"name": "c", "size": 900}).json()
    monkeypatch.setattr(api_shares, "CHECK_EVERY", 100)
    calls = {"n": 0}

    def shrinking(_p):
        calls["n"] += 1
        return usage(10, 10, room["free"] - (0 if calls["n"] == 1 else 950))
    monkeypatch.setattr(shares.shutil, "disk_usage", shrinking)

    def body():
        for _ in range(9):
            yield b"z" * 100
    r = client.put(f"/api/shares/{three['id']}/content", headers=admin, content=body())
    assert r.status_code == 507 and "nearly full" in r.json()["detail"]
    assert not list(shares.folder(db).glob("*.part"))


def test_guesses_spread_over_many_addresses_still_stop():
    from mas.auth import RateLimiter, limit_key
    # one machine holds a whole IPv6 /64: its addresses count as one
    assert limit_key("2001:db8:1:2::1|abc") == limit_key("2001:db8:1:2:ffff::9|abc") == "2001:db8:1:2::/64|abc"
    assert limit_key("2001:db8:1:3::1") != limit_key("2001:db8:1:2::1")
    assert limit_key("203.0.113.7|x") == "203.0.113.7|x" and limit_key("::ffff:203.0.113.7") == "::ffff:203.0.113.7"
    lim = RateLimiter(max_hits=2, window_seconds=60)
    lim.hit("2001:db8::1")
    lim.hit("2001:db8::2")
    assert lim.blocked("2001:db8::3") and not lim.blocked("2001:db8:0:1::1")


def test_a_share_locks_after_many_wrong_passwords_from_any_address(env):
    client, db, _, admin = env
    item = share(client, admin, password="s3cret!!")
    codes = []
    for i in range(52):
        visitor = TestClient(client.app, client=(f"198.51.100.{i}", 4000))
        codes.append(visitor.post(item["url_path"], data={"password": f"bad{i}"}).status_code)
    assert codes[:50] == [403] * 50 and codes[50:] == [429, 429]
    fresh = TestClient(client.app, client=("192.0.2.200", 4000))
    r = fresh.post(item["url_path"], data={"password": "s3cret!!"})
    assert r.status_code == 429 and "locked for an hour" in r.text
    assert fresh.get(item["url_path"] + "/file", auth=("", "s3cret!!")).status_code == 429


def test_a_second_upload_of_the_same_file_waits_for_the_first(env, monkeypatch):
    client, db, _, admin = env
    item = client.post("/api/shares", headers=admin, json={"name": "a.bin", "size": len(DATA)}).json()
    url, seen, nested = f"/api/shares/{item['id']}/content", [], []
    real = shares.finish_upload

    def finish(db_, share_id, part, received):  # the first upload is still running: a second one arrives
        if not nested:  # once, in a thread, bounded: whatever goes wrong, the test ends
            nested.append(True)
            other = TestClient(client.app, cookies=client.cookies)
            t = threading.Thread(target=lambda: seen.append(other.put(url, headers=admin, content=b"x" * len(DATA))),
                                 daemon=True)
            t.start()
            t.join(20)
            assert seen, "the second upload never answered"
        return real(db_, share_id, part, received)

    monkeypatch.setattr(shares, "finish_upload", finish)
    first = client.put(url, headers=admin, content=DATA)
    assert first.status_code == 200, first.text
    assert seen[0].status_code == 409 and "already being uploaded" in seen[0].text
    monkeypatch.setattr(shares, "finish_upload", real)
    assert TestClient(client.app).get(f"/d/{item['id']}/file").content == DATA
    # once done, the lock is gone: the next try is told the file is there, not that an upload runs
    assert "already has its file" in client.put(url, headers=admin, content=DATA).text
