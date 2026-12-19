"""Wildcard certificates through DNS-01: TXT records written by the connected provider, never deleted."""

from __future__ import annotations

import pytest

from mas import acmedns, templates
from mas.acmedns import AcmeDnsError
from mas.config import Config
from mas.dnsproviders import DnsError
from mas.host import FixtureHost

TOKEN_A = "a" * 43
TOKEN_B = "b" * 43


class FakeProvider:
    label = "Fake DNS"

    def __init__(self, records=None):
        self.zone_records = records if records is not None else {}
        self.calls = []

    def records(self, zone, sub, types):
        return [dict(r) for r in self.zone_records.get(sub, []) if r["type"] in types]

    def create(self, zone, sub, rtype, target):
        self.calls.append(("create", zone, sub, target))
        rows = self.zone_records.setdefault(sub, [])
        rows.append({"id": len(rows) + 1, "type": rtype, "target": target})

    def update(self, zone, sub, record, target):
        self.calls.append(("update", zone, sub, target))
        for r in self.zone_records[sub]:
            if r["id"] == record["id"]:
                r["target"] = target

    def commit(self, zone):
        self.calls.append(("commit", zone))


@pytest.fixture
def setup(tmp_path, monkeypatch):
    host = FixtureHost(tmp_path / "root")
    provider = FakeProvider({"_acme-challenge": [{"id": 7, "type": "TXT", "target": "old-value"}]})
    monkeypatch.setattr("mas.dns.zone_index", lambda h, c, d, o=None: ({"example.com": provider,
                                                                         "other.org": FakeProvider()}, []))
    return host, Config(acme_dns_wait=0), provider


class FakeDb:
    def __init__(self, settings=None):
        self.settings = dict(settings or {})

    def get_setting(self, key):
        return self.settings.get(key)

    def set_setting(self, key, value):
        self.settings[key] = value


def env(domain, token):
    return {"CERTBOT_DOMAIN": domain, "CERTBOT_VALIDATION": token}


def test_the_two_challenges_of_one_name_each_get_a_record_and_none_is_deleted(setup):
    host, config, provider = setup
    waited = []
    db = FakeDb({"acme-dns:written:_acme-challenge.example.com": '["old-value"]'})  # written by Mas before
    # *.example.com and example.com: both ask for _acme-challenge.example.com, in the same run
    assert acmedns.auth(host, config, db, env("example.com", TOKEN_A), sleep=waited.append) == \
        "_acme-challenge.example.com"
    acmedns.auth(host, config, db, env("example.com", TOKEN_B), sleep=waited.append)
    targets = sorted(r["target"] for r in provider.zone_records["_acme-challenge"])
    assert targets == [TOKEN_A, TOKEN_B]  # the old record reused, a second one made for the other value
    assert ("update", "example.com", "_acme-challenge", TOKEN_A) in provider.calls
    assert ("create", "example.com", "_acme-challenge", TOKEN_B) in provider.calls
    assert waited == [0, 0]

    acmedns.cleanup(host, env("example.com", TOKEN_A))
    acmedns.cleanup(host, env("example.com", TOKEN_B))
    assert len(provider.zone_records["_acme-challenge"]) == 2  # kept at the provider for the next renewal
    # the next renewal reuses both records, it makes no third one
    provider.calls.clear()
    acmedns.auth(host, config, db, env("example.com", "c" * 43), sleep=waited.append)
    acmedns.auth(host, config, db, env("example.com", "d" * 43), sleep=waited.append)
    assert [c[0] for c in provider.calls if c[0] != "commit"] == ["update", "update"]
    assert len(provider.zone_records["_acme-challenge"]) == 2


def test_a_value_already_published_is_not_written_again(setup):
    host, config, provider = setup
    provider.zone_records["_acme-challenge"][0]["target"] = TOKEN_A
    acmedns.auth(host, config, None, env("example.com", TOKEN_A), sleep=lambda s: None)
    assert provider.calls == []


def test_a_name_under_the_zone_and_the_longest_zone(setup, monkeypatch):
    host, config, provider = setup
    deep = FakeProvider()
    monkeypatch.setattr("mas.dns.zone_index", lambda h, c, d, o=None: ({"example.com": provider,
                                                                         "dev.example.com": deep}, []))
    acmedns.auth(host, config, None, env("app.dev.example.com", TOKEN_A), sleep=lambda s: None)
    assert deep.calls[0] == ("create", "dev.example.com", "_acme-challenge.app", TOKEN_A)
    assert provider.calls == []


def test_refusals(setup, monkeypatch):
    host, config, provider = setup
    with pytest.raises(AcmeDnsError, match="certbot"):
        acmedns.auth(host, config, None, {}, sleep=lambda s: None)
    with pytest.raises(AcmeDnsError, match="certbot"):  # a value that is no ACME token
        acmedns.auth(host, config, None, env("example.com", 'x" ; rm -rf /'), sleep=lambda s: None)
    with pytest.raises(AcmeDnsError, match="no DNS provider"):
        acmedns.auth(host, config, None, env("example.net", TOKEN_A), sleep=lambda s: None)

    def broken(*a):
        raise DnsError("HTTP 403 forbidden")
    provider.records = broken
    with pytest.raises(AcmeDnsError, match="Fake DNS: HTTP 403"):
        acmedns.auth(host, config, None, env("example.com", TOKEN_A), sleep=lambda s: None)
    with pytest.raises(AcmeDnsError, match="invalid domain"):
        acmedns.certbot_argv(host, config, "exa mple.com")


def test_certbot_asks_for_the_wildcard_with_the_hooks_of_mas(tmp_path):
    host = FixtureHost(tmp_path / "root")
    argv = acmedns.certbot_argv(host, Config(letsencrypt_email="ops@example.com"), "*.Example.com")
    assert argv[:3] == ["certbot", "certonly", "--manual"]
    assert argv[argv.index("--cert-name") + 1] == "mas-wildcard-example.com"
    assert argv[-4:] == ["-d", "*.example.com", "-d", "example.com"]
    assert argv[argv.index("--manual-auth-hook") + 1].endswith("mas acme-dns auth")
    assert argv[argv.index("--manual-cleanup-hook") + 1].endswith("mas acme-dns cleanup")


def test_apps_use_the_wildcard_certificate_that_covers_all_their_names(tmp_path):
    host = FixtureHost(tmp_path / "root")
    host.write_text("/etc/letsencrypt/live/mas-wildcard-example.com/fullchain.pem", "x")
    assert acmedns.covering(host, ["pr12.example.com"]) == "mas-wildcard-example.com"
    assert acmedns.covering(host, ["example.com", "www.example.com"]) == "mas-wildcard-example.com"
    assert acmedns.covering(host, ["a.b.example.com"]) is None  # one label only
    assert acmedns.covering(host, ["pr12.example.com", "shop.other.org"]) is None
    assert acmedns.covering(host, ["badexample.com"]) is None

    from mas.deploy import Deployer
    deployer = Deployer.__new__(Deployer)
    deployer.host = host
    assert deployer.cert_folder("pr12.example.com") == "mas-wildcard-example.com"
    host.write_text("/etc/letsencrypt/live/pr12.example.com/fullchain.pem", "x")
    assert deployer.cert_folder("pr12.example.com") == "pr12.example.com"  # its own first

    site = templates.vhost("pr12", "pr12.example.com", "", True, cert="mas-wildcard-example.com")
    assert "ssl_certificate /etc/letsencrypt/live/mas-wildcard-example.com/fullchain.pem;" in site
    assert "server_name pr12.example.com;" in site
    assert "/live/pr12.example.com/" in templates.vhost("pr12", "pr12.example.com", "", True)



def test_a_record_another_tool_wrote_is_left_alone(setup):
    """A TXT at _acme-challenge that Mas never wrote (another ACME client mid-validation) is not overwritten."""
    host, config, provider = setup
    acmedns.auth(host, config, FakeDb(), env("example.com", TOKEN_A), sleep=lambda s: None)
    targets = sorted(r["target"] for r in provider.zone_records["_acme-challenge"])
    assert targets == sorted(["old-value", TOKEN_A])
    assert not any(c[0] == "update" for c in provider.calls)
