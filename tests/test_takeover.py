"""A server takes the place of the main one: only when everything agrees, and never by two at once."""

from __future__ import annotations

import json
import time

import pytest
from test_cluster import pair  # noqa: F401 - fixture
from test_vip import LanHost

from mas.cluster import ClusterError
from mas.envcrypt import decrypt_env
from mas.takeover import AFTER, CONFIRM, MAINTENANCE_SETTING, PER_RANK, Takeover
from mas.vip import SETTING as VIP_SETTING
from mas.vip import VirtualIp

MAIN, MINE, ROUTER = "192.168.1.10", "192.168.1.20", "192.168.1.1"
ROUTE = "Iface Destination Gateway Flags\neth0 00000000 0101A8C0 0003\n"


class Net:
    """Which machines answer, for one server."""

    def __init__(self, *up):
        self.up = set(up)

    def __call__(self, address, port):
        return address in self.up or (address, port) in self.up


class NoRouter:
    def mappings_to(self, address):
        return []


@pytest.fixture
def two(pair, monkeypatch):  # noqa: F811
    """a (main) and b (standby) on the same local network, b holding a's state."""
    a, b = pair["a_app"].state.cluster, pair["b_app"].state.cluster
    for cluster, address in ((a, MAIN), (b, MINE)):
        lan = LanHost(address)
        lan.files["/proc/net/route"] = ROUTE
        real_run, real_read = cluster.host.run, cluster.host.read_text
        cluster.lan = lan
        monkeypatch.setattr(cluster.host, "run",
                            lambda argv, timeout=None, lan=lan, real=real_run:
                            lan.run(argv, timeout) if argv[0] in ("ip", "systemd-run") else real(argv, timeout))
        monkeypatch.setattr(cluster.host, "read_text",
                            lambda path, *x, lan=lan, real=real_read, **k: lan.files.get(path) or real(path, *x, **k))
    pair["b"].put("/api/cluster/self", json={"name": "b", "address": MINE}, headers=pair["bh"])
    pair["a"].put("/api/cluster/self", json={"name": "a", "address": MAIN}, headers=pair["ah"])
    token = pair["b"].post("/api/cluster/tokens", json={"name": "a"}, headers=pair["bh"]).json()["token"]
    sid = pair["a"].post("/api/cluster/servers", json={"url": "https://mas-b.example.com", "token": token},
                         headers=pair["ah"]).json()["id"]
    pair["a_db"].create_app("web", name="web", repo="acme/web", branch="main", installation_id=7,
                            domain="web.example.com", type="nextjs", port=7100, mode="managed")
    a.watch()
    net, restarts = Net(ROUTER), []
    taker = Takeover(b, vip=VirtualIp(b, net, sleep=lambda s: None), connect=net, asker=lambda t: [],
                     find_router=NoRouter, zones=dict, restart=lambda: restarts.append(1))
    state = b.stored_state()

    def tell(**changes):
        state.update({"takeover": {"auto": True, "rank": 0}, "public": [None, None], **changes})
        b.store_state(state)

    tell()
    late = time.monotonic() + AFTER + 1
    return {**pair, "ca": a, "cb": b, "sid": sid, "net": net, "taker": taker, "tell": tell, "restarts": restarts,
            "late": late}


def ticks(two, n=CONFIRM + 2, now=None):
    return [r for r in (two["taker"].tick(now or two["late"]) for _ in range(n)) if r]


def test_takes_over_after_agreeing_several_times(two):
    said = []
    two["cb"].announce = lambda title, text: said.append((title, text))
    for _ in range(CONFIRM - 1):
        assert two["taker"].tick(two["late"]) is None
    done = two["taker"].tick(two["late"])
    assert done["former_primary"] == "a" and done["apps"] == ["web"]
    assert any(f"point its ports 80 and 443 to {MINE}" in n for n in done["notes"])
    assert two["restarts"] == [1] and "does not answer anymore" in said[0][1]
    assert two["cb"].stored_state() is None  # not taken over a second time
    assert ticks(two) == [] and two["taker"].status()["armed"] is False


@pytest.mark.parametrize("case", ["off", "recent", "alive", "arp", "cut-off", "heard", "alone", "no-address"])
def test_in_doubt_nothing_happens(two, case):
    net, tell, now = two["net"], two["tell"], two["late"]
    other = [{"name": "c", "url": "http://192.168.1.30:7070", "address": "192.168.1.30", "token": "masc_" + "x" * 30}]
    if case == "off":
        tell(takeover={"auto": False, "rank": 0})
    elif case == "recent":
        now -= 30
    elif case == "alive":
        net.up.add((MAIN, 22))  # any port, accepted or refused
    elif case == "arp":
        two["cb"].lan.arp(MAIN)
    elif case == "cut-off":
        net.up.clear()
    elif case == "heard":
        tell(servers=other)
        two["taker"].asker = lambda t: [{"heard": 20}]
    elif case == "alone":
        tell(servers=other)
    elif case == "no-address":
        tell(primary={"name": "a", "address": None})
    assert ticks(two, now=now) == [] and two["restarts"] == []
    assert two["taker"].status()["reason"]
    assert two["cb"].stored_state() is not None and two["b_db"].get_app("web") is None


def test_one_look_that_disagrees_starts_over(two):
    two["taker"].tick(two["late"])
    two["taker"].tick(two["late"])
    two["net"].up.add(MAIN)
    two["taker"].tick(two["late"])
    two["net"].up.discard(MAIN)
    assert two["taker"].tick(two["late"]) is None and two["taker"].agreed == 1


def test_the_second_in_line_waits_longer(two):
    two["tell"](takeover={"auto": True, "rank": 1})
    assert ticks(two) == []
    assert len(ticks(two, now=two["late"] + PER_RANK)) == 1


def test_the_public_address_is_checked_between_sites(two, monkeypatch):
    taker = two["taker"]
    monkeypatch.setattr(taker, "same_site", lambda main: False)
    assert "unknown" in taker.doubt(two["late"])
    two["tell"](public=["203.0.113.10", None])
    two["net"].up.add(("203.0.113.10", 443))
    assert "public address" in taker.doubt(two["late"])
    two["net"].up.discard(("203.0.113.10", 443))
    assert taker.doubt(two["late"]) is None


def test_the_floating_address_follows(two):
    two["tell"](vip="192.168.1.250")
    assert any("192.168.1.250 is carried" in n for n in ticks(two)[0]["notes"])
    assert two["cb"].lan.addresses[-1] == "192.168.1.250/32"


def test_dns_records_of_the_former_main_only(two):
    class Zone:
        label, changed = "fake", []
        targets = {"web": "203.0.113.10", "www.web": "198.51.100.1"}

        def zones(self):
            return ["example.com"]

        def records(self, zone, sub, types=()):
            return [{"type": "A", "target": self.targets[sub], "id": 1}]

        def update(self, zone, sub, record, target):
            self.changed.append((sub, target))

        def commit(self, zone):
            pass

    zone, state = Zone(), two["cb"].stored_state()
    state["apps"][0]["aliases"] = ["www.web.example.com"]
    two["tell"](public=["203.0.113.10", None], apps=state["apps"])
    two["b_db"].set_setting("dns_ipv4", "203.0.113.20")
    two["taker"].zones = lambda: {"example.com": zone}
    notes = ticks(two)[0]["notes"]
    assert zone.changed == [("web", "203.0.113.20")] and "web.example.com points to 203.0.113.20 now" in notes


def test_handover_gives_the_place_and_keeps_driving_possible(two, monkeypatch):
    a, b = two["ca"], two["cb"]
    a_vip = VirtualIp(a, Net(), sleep=lambda s: None)
    a_vip.set("192.168.1.250")
    giver = Takeover(a, vip=a_vip, connect=Net())
    real = a._call

    def call(server, method, path, body=None, timeout=15):
        if path != "/api/cluster/takeover":
            return real(server, method, path, body, timeout)
        assert "192.168.1.250/32" not in a.lan.addresses  # released before the other one takes it
        return two["taker"].accept_handover(body)

    monkeypatch.setattr(a, "_call", call)
    done = giver.handover(two["sid"], "admin")
    assert done["name"] == "b" and done["apps"] == ["web"] and a.superseded()["by"] == "b"
    assert b.lan.addresses[-1] == "192.168.1.250/32" and two["restarts"] == [1]
    row = two["b_db"].list_cluster_servers()[0]
    assert (row["name"], row["url"], row["address"]) == ("a", f"http://{MAIN}:7070", MAIN)
    token = decrypt_env(b._fernet(), row["token"])["token"]
    assert len(a.db.list_cluster_tokens()) == 1 and token.startswith("masc_")
    assert list(json.loads(two["b_db"].get_setting(MAINTENANCE_SETTING))) == [str(row["id"])]
    with pytest.raises(ClusterError, match="not the main one"):
        giver.handover(two["sid"], "admin")


def test_a_refused_handover_changes_nothing(two, monkeypatch):
    a = two["ca"]
    a_vip = VirtualIp(a, Net(), sleep=lambda s: None)
    a_vip.set("192.168.1.250")
    giver, real = Takeover(a, vip=a_vip, connect=Net()), a._call

    def call(server, method, path, body=None, timeout=15):
        if path == "/api/cluster/takeover":
            raise ClusterError("b: no")
        return real(server, method, path, body, timeout)

    monkeypatch.setattr(a, "_call", call)
    with pytest.raises(ClusterError, match="b: no"):
        giver.handover(two["sid"], "admin")
    assert a.superseded() is None and a.db.list_cluster_tokens() == [] and a_vip.status()["held"]
    a.set_standby(two["sid"], False)
    with pytest.raises(ClusterError, match="may not take over"):
        giver.handover(two["sid"], "admin")


def test_accept_handover_checks_the_request(two):
    good = {"token": "masc_" + "x" * 43, "name": "a", "address": MAIN, "port": 7070}
    for bad in ({"token": "x"}, {"port": 0}, {"port": True}, {"address": "192.168.1.99"}, {"address": "203.0.113.1"}):
        with pytest.raises(ClusterError):
            two["taker"].accept_handover({**good, **bad})
    assert two["cb"].stored_state() is not None and two["restarts"] == []
    assert two["b_db"].get_setting(VIP_SETTING) is None


def test_the_main_server_learns_its_own_address_when_it_adds_a_server(two, monkeypatch):
    """Nobody sets it when a server is added with a code: without it no takeover would ever start."""
    a = two["ca"]
    a.db.set_setting("cluster_address", None)
    a.set_auto_takeover(True)
    assert a.takeover_ready()["armed"] is False and "no private address" in a.takeover_ready()["reason"]

    class Route:
        def __init__(self, *_): pass
        def __enter__(self): return self
        def __exit__(self, *_): return None
        def connect(self, target): assert target[0] == MINE
        def getsockname(self): return (MAIN, 1)
    monkeypatch.setattr("mas.cluster.socket.socket", Route)
    a.learn_address(MINE)
    assert a.address() == MAIN
