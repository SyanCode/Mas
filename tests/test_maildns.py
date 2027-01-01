"""MX, SPF, DKIM and DMARC of a domain of this server's SXN Mail, written in one call."""

from __future__ import annotations

import pytest
from test_dns import CREDS, FakeOvh, api, connect  # noqa: F401 - api is a fixture

from mas import auth
from mas.dnsproviders import CloudflareProvider, DnsConflict, DnsError, OvhProvider, set_record
from mas.maildns import MailDnsError, MailDomain, point_mail, read_domain

KEY = "MIIBIjANBgkqhkiG9w0BAQ" + "A" * 370
MAIL = MailDomain("sxn.fr", "mail.example.com", "s2027", KEY, "hello@sxn.fr")


def runner(selector="s2027", mailbox="hello@sxn.fr"):
    def run(argv):
        if argv[0] == "openssl":
            assert argv[3] == "/data/dkim/sxn.fr.s2027.key"
            return "-----BEGIN PUBLIC KEY-----\n" + "\n".join(KEY[i:i + 64] for i in range(0, len(KEY), 64)) \
                + "\n-----END PUBLIC KEY-----\n"
        return f"{selector if 'dkim_selector' in argv[-1] else mailbox}\n"
    return run


def targets(fake, sub="", kind=None):
    return [r["target"] for r in fake.records.values() if r["subDomain"] == sub and kind in (None, r["fieldType"])]


def test_read_domain():
    assert read_domain(runner(), "mail.example.com", "SXN.fr") == MAIL
    for run, word in ((runner(selector=""), "add it"), (runner(mailbox=""), "no mailbox"),
                      (runner(selector="../x"), "selector")):
        with pytest.raises(MailDnsError, match=word):
            read_domain(run, "mail.example.com", "sxn.fr")
    with pytest.raises(DnsError):
        read_domain(runner(), "mail.example.com", "x' OR 1=1 --")


def test_an_empty_zone_then_again():
    fake = FakeOvh()
    ovh = OvhProvider(CREDS, fake)
    assert len(point_mail(ovh, MAIL)["changes"]) == 4
    assert targets(fake, kind="MX") == ["10 mail.example.com."]
    assert targets(fake, "_dmarc") == ["v=DMARC1; p=quarantine; rua=mailto:hello@sxn.fr"]
    again = point_mail(ovh, MAIL)
    assert again["changes"] == [] and again["already_set"] == ["MX", "SPF", "DKIM", "DMARC"]


def test_the_mail_of_ovh_is_replaced_only_when_asked():
    fake = FakeOvh()
    ovh = OvhProvider(CREDS, fake)
    for n, prio in ((1, 1), (2, 5), (3, 100)):
        fake.add("sxn.fr", "", "MX", f"{prio} mx{n}.mail.ovh.net.")
    fake.add("sxn.fr", "", "SPF", '"v=spf1 include:mx.ovh.com -all"')  # a type of its own at OVH
    fake.add("sxn.fr", "", "TXT", '"v=spf1 mx ~all"')
    fake.add("sxn.fr", "", "TXT", '"1|www.sxn.fr"')
    fake.add("sxn.fr", "_dmarc", "DMARC", '"v=DMARC1; p=none"')
    before = {k: dict(v) for k, v in fake.records.items()}
    with pytest.raises(DnsConflict) as exc:
        point_mail(ovh, MAIL)
    assert "mx1.mail.ovh.net" in str(exc.value) and "include:mx.ovh.com" in str(exc.value)
    assert fake.records == before

    point_mail(ovh, MAIL, replace=True)
    assert targets(fake, kind="MX") == [f"{p} mail.example.com." for p in (10, 20, 30)]
    spf = {t.strip('"') for t in targets(fake) if "spf1" in t}
    assert spf == {"v=spf1 mx ~all"}
    assert '"1|www.sxn.fr"' in targets(fake)
    assert targets(fake, "_dmarc") == ['"v=DMARC1; p=none"']  # a policy already chosen is kept
    assert not [c for c in fake.calls if c[0] == "DELETE"]
    assert point_mail(ovh, MAIL)["changes"] == []


def test_a_second_spf_is_never_added_beside_the_one_of_ovh():
    fake = FakeOvh()
    ovh = OvhProvider(CREDS, fake)
    fake.add("sxn.fr", "", "SPF", '"v=spf1 include:mx.ovh.com -all"')
    with pytest.raises(DnsConflict):
        set_record(ovh, "sxn.fr", "", "TXT", "v=spf1 mx ~all")
    set_record(ovh, "sxn.fr", "", "TXT", "v=spf1 mx ~all", overwrite=True)
    assert targets(fake) == ["v=spf1 mx ~all"]


def test_a_provider_with_its_own_priority_field_is_refused():
    cf = CloudflareProvider({"api_token": "t"}, lambda *a: (200, {"success": True, "result": [
        {"id": "z", "name": "sxn.fr"}], "result_info": {"total_pages": 1}}))
    with pytest.raises(DnsError, match="Cloudflare"):
        point_mail(cf, MAIL)


def test_the_route_with_a_token(api, monkeypatch):  # noqa: F811
    client, db, fake, queued, h = api
    connect(client, h)
    body = {"template": "sxnmail", "id": "mailstack", "domain": "mail.example.com", "options": {"admin": "a@example.com"}}
    assert client.post("/api/stacks", json=body, headers=h).status_code == 200
    run = {"now": runner(mailbox="")}
    monkeypatch.setattr(client.app.state.stacks, "exec", lambda app, service, argv: run["now"](argv))
    fake.add("sxn.fr", "", "MX", "1 mx1.mail.ovh.net.")

    def token(scope, apps=None):
        value = auth.new_api_token()
        db.create_api_token(f"{scope}{apps}", auth.hash_token(value), db.get_user("admin")["id"], scope, None, apps=apps)
        return {"Authorization": f"Bearer {value}"}
    write, read, limited = token("write"), token("read"), token("write", ["mailstack"])
    client.cookies.clear()
    ask = {"app_id": "mailstack", "domain": "sxn.fr"}
    assert client.post("/api/dns/mail", json=ask, headers=read).status_code == 403
    assert client.post("/api/dns/mail", json={**ask, "replace": True}, headers=limited).status_code == 403
    r = client.post("/api/dns/mail", json={**ask, "replace": True}, headers=write)
    assert r.status_code == 409 and "no mailbox" in r.json()["detail"]
    run["now"] = runner()
    assert client.post("/api/dns/mail", json={**ask, "app_id": "web"}, headers=write).status_code == 404
    assert client.post("/api/dns/mail", json={**ask, "domain": "other.net"}, headers=write).status_code == 404
    r = client.post("/api/dns/mail", json=ask, headers=write)
    assert r.status_code == 409 and "mx1.mail.ovh.net" in r.json()["detail"]
    assert targets(fake) == ["1 mx1.mail.ovh.net."]
    r = client.post("/api/dns/mail", json={**ask, "replace": True}, headers=write)
    assert r.status_code == 200, r.text
    assert len(r.json()["changes"]) == 4 and targets(fake, kind="MX") == ["10 mail.example.com."]
