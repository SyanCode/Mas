"""Mail filters of a docker-mailserver container: spam to Junk and folders, never a foreign script overwritten."""

from __future__ import annotations

import json

import pytest
import server
from fastapi.testclient import TestClient

from mas import auth, mailfilters
from mas.api import create_app
from mas.config import Config
from mas.db import Database
from mas.host import FixtureHost
from mas.mailfilters import MailFilterError
from mas.models import Manager, Service, ServiceType

PASSWORD = "correct horse battery"
DMS_ID = "d" * 64
CONFIG = "/srv/mail/config"
MAIL = "/srv/mail/data"
ACCOUNTS = "syan@sxnweb.fr|{SHA512-CRYPT}$6$secret-hash\ncontact@sxnweb.fr|{SHA512-CRYPT}$6$other-hash\n"


def dms_inspect(image="ghcr.io/docker-mailserver/docker-mailserver:latest", env=("ENABLE_RSPAMD=0",)):
    return {"Id": DMS_ID, "Config": {"Image": image, "Env": list(env)},
            "Mounts": [{"Source": CONFIG, "Destination": "/tmp/docker-mailserver"},
                       {"Source": MAIL, "Destination": "/var/mail"}]}


def setup_host(tmp_path, inspect=None) -> FixtureHost:
    host = FixtureHost(server.build(tmp_path / "srv"))
    host.write_text(f"{CONFIG}/postfix-accounts.cf", ACCOUNTS)
    host.makedirs(f"{MAIL}/sxnweb.fr/syan/home")  # syan has received mail already; contact not yet
    listing = json.loads((host.fixture_dir / "docker/containers.json").read_text())
    listing.append({"Id": DMS_ID, "Names": ["/sxnmail"], "Image": "mailserver/docker-mailserver", "State": "running",
                    "Status": "Up 2 days", "Ports": [{"IP": "0.0.0.0", "PrivatePort": 993, "PublicPort": 993,
                                                      "Type": "tcp"}], "Labels": {}})
    answers = {"/containers/json?all=1": listing, f"/containers/{DMS_ID}/json": inspect or dms_inspect()}
    real_get = host.docker_get
    host.docker_get = lambda path: answers[path] if path in answers else real_get(path)
    return host


def dms_service() -> Service:
    return Service(id="sxnmail", name="sxnmail", type=ServiceType.UNKNOWN, manager=Manager.DOCKER,
                   container_id=DMS_ID)


def test_only_docker_mailserver_containers(tmp_path):
    host = setup_host(tmp_path, inspect=dms_inspect(image="analogic/poste.io"))
    with pytest.raises(MailFilterError, match="not a docker-mailserver"):
        mailfilters.inspect(host, dms_service())
    with pytest.raises(MailFilterError, match="not a Docker container"):
        mailfilters.inspect(host, Service(id="x", name="x", type=ServiceType.UNKNOWN, manager=Manager.SYSTEMD))


def test_status_lists_addresses_never_hashes(tmp_path):
    host = setup_host(tmp_path)
    st = mailfilters.status(host, mailfilters.inspect(host, dms_service()))
    assert [b["address"] for b in st["mailboxes"]] == ["syan@sxnweb.fr", "contact@sxnweb.fr"]
    assert "hash" not in json.dumps(st) and "SHA512" not in json.dumps(st)
    assert st["spam_filter"]["engine"] is None and "No spam filter" in st["note"]


def test_write_applies_at_once_and_reads_back(tmp_path):
    host = setup_host(tmp_path)
    srv = mailfilters.inspect(host, dms_service())
    rules = [{"field": "from", "contains": "toitpourtoi.fr", "folder": "INBOX.Recherche appart"},
             {"field": "subject", "contains": 'say "hi" \\ there', "folder": "Promo"}]
    res = mailfilters.write(host, srv, "Syan@sxnweb.fr", {"spam_to_junk": True, "rules": rules})
    assert res["applied_now"] and not res["restart_needed"] and not res["removed"]
    live = host.read_text(f"{MAIL}/sxnweb.fr/syan/home/.dovecot.sieve")
    assert live == host.read_text(f"{CONFIG}/syan@sxnweb.fr.dovecot.sieve")
    assert 'fileinto "Junk";' in live and '"X-Spam-Flag" "YES"' in live
    assert 'address :contains "from" "toitpourtoi.fr"' in live
    assert 'fileinto :create "INBOX.Recherche appart";' in live
    assert 'header :contains "subject" "say \\"hi\\" \\\\ there"' in live  # quotes and backslash escaped
    box = mailfilters.status(host, srv)["mailboxes"][0]
    assert box["filters"]["rules"] == rules and not box["foreign_script"]

    # a mailbox without mail yet: only the config folder, read when the container starts
    res = mailfilters.write(host, srv, "contact@sxnweb.fr", {"spam_to_junk": True})
    assert res["restart_needed"] and host.exists(f"{CONFIG}/contact@sxnweb.fr.dovecot.sieve")

    # nothing left to do: the scripts go (a backup stays)
    res = mailfilters.write(host, srv, "syan@sxnweb.fr", {"spam_to_junk": False, "rules": []})
    assert res["removed"] and not host.exists(f"{CONFIG}/syan@sxnweb.fr.dovecot.sieve")
    assert res["backups"] and host.exists(res["backups"][0])


def test_foreign_scripts_are_left_alone(tmp_path):
    host = setup_host(tmp_path)
    srv = mailfilters.inspect(host, dms_service())
    host.write_text(f"{CONFIG}/syan@sxnweb.fr.dovecot.sieve", 'require "fileinto";\nfileinto "Mine";\n')
    with pytest.raises(MailFilterError, match="Mas did not write"):
        mailfilters.write(host, srv, "syan@sxnweb.fr", {"spam_to_junk": True})
    assert "Mine" in host.read_text(f"{CONFIG}/syan@sxnweb.fr.dovecot.sieve")
    assert mailfilters.status(host, srv)["mailboxes"][0]["foreign_script"] is True

    host.remove(f"{CONFIG}/syan@sxnweb.fr.dovecot.sieve")
    link = f"{MAIL}/sxnweb.fr/syan/home/.dovecot.sieve"
    host.write_text(link, "sieve/roundcube.sieve")  # a webmail's ManageSieve link (a file in the fixture)
    host.symlinks.add(".dovecot.sieve")
    with pytest.raises(MailFilterError, match="Mas did not write"):
        mailfilters.write(host, srv, "syan@sxnweb.fr", {"spam_to_junk": True})


@pytest.mark.parametrize("payload, message", [
    ({"rules": [{"field": "body", "contains": "x", "folder": "F"}]}, "field must be"),
    ({"rules": [{"field": "from", "contains": "x\nfileinto \"x\";", "folder": "F"}]}, "line breaks"),
    ({"rules": [{"field": "from", "contains": "x", "folder": "inbox"}]}, "another folder"),
    ({"rules": [{"field": "from", "contains": "", "folder": "F"}]}, "required"),
    ({"rules": [{"field": "from", "contains": "x", "folder": "F"}] * 51}, "50 at most"),
])
def test_validation(payload, message):
    with pytest.raises(MailFilterError, match=message):
        mailfilters.validate(payload)


def test_unknown_mailbox(tmp_path):
    host = setup_host(tmp_path)
    with pytest.raises(MailFilterError, match="unknown mailbox"):
        mailfilters.write(host, mailfilters.inspect(host, dms_service()), "nobody@sxnweb.fr", {})


def test_api_and_mcp(tmp_path):
    host = setup_host(tmp_path)
    db = Database(tmp_path / "mas.db")
    db.create_user("admin", auth.hash_password(PASSWORD))
    app = create_app(host, Config(cookie_secure=False), db, background=False)
    with TestClient(app) as client:
        csrf = {"X-CSRF-Token": client.post("/api/login", json={"username": "admin", "password": PASSWORD})
                .json()["csrf"]}
        client.post("/api/scan", headers=csrf)
        sid = next(s["id"] for s in client.get("/api/services").json()["services"] if s.get("unit") == "sxnmail"
                   or s["name"] == "sxnmail")
        st = client.get(f"/api/services/{sid}/mail-filters").json()
        assert st["mailboxes"][0]["address"] == "syan@sxnweb.fr" and "hash" not in json.dumps(st)

        client.put("/api/mcp", headers=csrf, json={"enabled": True})
        tokens = []
        for write in (False, True):
            r = client.post("/api/tokens", headers=csrf, json={"name": "claude", "write": write, "password": PASSWORD})
            tokens.append(r.json()["token"])
        read, write = tokens
        assert auth.api_token_allowed(f"/api/services/{sid}/mail-filters/syan@sxnweb.fr")
        anon = TestClient(app)
        headers = {"Authorization": f"Bearer {read}"}
        body = {"spam_to_junk": True, "rules": [{"field": "from", "contains": "spam.example", "folder": "Junk"}]}
        assert anon.put(f"/api/services/{sid}/mail-filters/syan@sxnweb.fr", headers=headers, json=body).status_code == 403

        mcp_headers = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json",
                       "MCP-Protocol-Version": "2025-06-18", "Authorization": f"Bearer {write}"}

        def call(tool, args):
            r = anon.post("/mcp", headers=mcp_headers, json={"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                                                             "params": {"name": tool, "arguments": args}})
            assert r.status_code == 200, r.text
            return r.json()["result"]
        anon.post("/mcp", headers=mcp_headers, json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
            "protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}}})
        res = call("set_mail_filters", {"service_id": sid, "address": "syan@sxnweb.fr", "spam_to_junk": True,
                                        "rules": body["rules"]})
        assert not res.get("isError"), res
        assert 'address :contains "from" "spam.example"' in host.read_text(f"{CONFIG}/syan@sxnweb.fr.dovecot.sieve")
        shown = call("mail_filters", {"service_id": sid})
        assert not shown.get("isError") and "spam.example" in json.dumps(shown)
        bad = call("set_mail_filters", {"service_id": sid, "address": "syan@sxnweb.fr",
                                        "rules": [{"field": "body", "contains": "x", "folder": "F"}]})
        assert bad["isError"] and "field must be" in bad["content"][0]["text"]
        actions = [h for h in db.history(sid, 10) if h["action"] == "mail-filters"]
        assert actions[0]["ok"] is not None and "token claude" in json.dumps(db.history(sid, 10))


def test_filters_never_follow_a_link_the_container_planted(tmp_path):
    """The mail container owns its folders: a planted temporary link or a linked folder sends no write elsewhere."""
    host = setup_host(tmp_path)
    srv = mailfilters.inspect(host, dms_service())
    host.makedirs("/etc")
    host.write_text("/etc/ld.so.preload", "")
    host.real(f"{CONFIG}/.syan@sxnweb.fr.dovecot.sieve.mas-tmp").symlink_to(host.real("/etc/ld.so.preload"))
    mailfilters.write(host, srv, "syan@sxnweb.fr", {"spam_to_junk": True})
    assert host.read_text("/etc/ld.so.preload") == ""
    assert "fileinto" in host.read_text(f"{CONFIG}/syan@sxnweb.fr.dovecot.sieve")

    host.remove(f"{MAIL}/sxnweb.fr/syan/home")
    host.real(f"{MAIL}/sxnweb.fr/syan/home").symlink_to(host.real("/etc"))
    with pytest.raises(mailfilters.MailFilterError):
        mailfilters.write(host, srv, "syan@sxnweb.fr", {"spam_to_junk": True, "rules": []})
    assert not host.exists("/etc/.dovecot.sieve")


def test_the_copy_kept_before_a_change_follows_no_link(tmp_path):
    """The script swapped for a link (or its folder for a linked one) after the checks: no file of the server is read
    into the container's folder, none is written through a link; a real script gets a copy only root reads."""
    import os

    from mas.host import Host
    host = Host(tmp_path)
    host.makedirs("/etc")
    host.write_text("/etc/shadow", "root:secret-hash\n", mode=0o600)
    host.makedirs(f"{MAIL}/sxnweb.fr/syan/home")
    live = f"{MAIL}/sxnweb.fr/syan/home/.dovecot.sieve"
    host.real(live).symlink_to(host.real("/etc/shadow"))
    assert host.backup_beneath(MAIL, live) is None
    assert not [p for p in os.listdir(host.real(f"{MAIL}/sxnweb.fr/syan/home")) if "mas-bak" in p]
    host.real(live).unlink()
    host.real(f"{MAIL}/sxnweb.fr/syan/home").rmdir()
    host.real(f"{MAIL}/sxnweb.fr/syan/home").symlink_to(host.real("/etc"))
    host.real("/etc/.dovecot.sieve").write_text("x")
    assert host.backup_beneath(MAIL, live) is None and not [p for p in os.listdir(host.real("/etc")) if "mas-bak" in p]
    host.real(f"{MAIL}/sxnweb.fr/syan/home").unlink()
    host.write_beneath(MAIL, live, "# my filters\n")
    copy = host.backup_beneath(MAIL, live)
    assert copy and copy.startswith(f"{MAIL}/sxnweb.fr/syan/home/.dovecot.sieve.mas-bak-")
    assert host.read_text(copy) == "# my filters\n" and os.stat(host.real(copy)).st_mode & 0o077 == 0


def test_a_mailbox_named_dot_dot_is_never_a_folder():
    from mas.host import FixtureHost
    import tempfile
    from pathlib import Path
    root = Path(tempfile.mkdtemp())
    host = FixtureHost(root)
    host.write_text("/srv/mail/config/postfix-accounts.cf",
                    "..@example.com|{SHA512-CRYPT}x\n.hidden@example.com|{X}y\na..b@example.com|{X}z\nok@example.com|{X}w\n")
    from types import SimpleNamespace
    server = SimpleNamespace(config_dir="/srv/mail/config")
    assert mailfilters.mailboxes(host, server) == ["ok@example.com"]
