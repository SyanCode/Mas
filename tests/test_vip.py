"""The floating address: free when chosen, carried by one server only."""

from __future__ import annotations

import subprocess
import sys
from types import SimpleNamespace

import pytest

from mas.cluster import ClusterError
from mas.db import Database
from mas.host import CommandResult
from mas.vip import SETTING, VirtualIp, announcement, arp_known


class LanHost:
    def __init__(self, address="192.168.1.10"):
        self.addresses, self.ran, self.files = [f"{address}/24"], [], {}
        self.readable = True

    def read_text(self, path):
        return self.files.get(path)

    def run(self, argv, timeout=None):
        self.ran.append(argv)
        if argv[:2] == ["ip", "-o"]:
            return CommandResult(0, "".join(f"2: eth0    inet {a} scope global eth0\n" for a in self.addresses), "") \
                if self.readable else None
        if argv[:3] == ["ip", "addr", "add"]:
            self.addresses.append(argv[3])
        if argv[:3] == ["ip", "addr", "del"]:
            self.addresses.remove(argv[3])
        return CommandResult(0, "", "")

    def arp(self, address, flags="0x2"):
        self.files["/proc/net/arp"] = ("IP address HW type Flags HW address Mask Device\n"
                                       f"{address} 0x1 {flags} aa:bb:cc:dd:ee:ff * eth0\n")


@pytest.fixture
def vip(tmp_path):
    db = Database(tmp_path / "mas.db")
    cluster = SimpleNamespace(host=LanHost(), db=db, address=lambda: "192.168.1.10", former=None, driver=None)
    cluster.superseded, cluster.driven_by = lambda: cluster.former, lambda: cluster.driver
    up = set()
    v = VirtualIp(cluster, connect=lambda a, p: a in up, sleep=lambda s: None)
    v.up = up
    return v


@pytest.mark.parametrize("address", ["203.0.113.5", "192.168.2.5", "192.168.1.10", "192.168.1.0", "192.168.1.255",
                                     "fd00::1", "nonsense", "127.0.0.1"])
def test_refused_addresses(vip, address):
    with pytest.raises(ClusterError):
        vip.set(address)
    assert vip.status() is None


def test_set_move_and_remove(vip):
    assert vip.set("192.168.1.250") == {"address": "192.168.1.250", "interface": "eth0", "held": True}
    assert any(c[0] == "systemd-run" and c[-3:] == ["mas.vip", "eth0", "192.168.1.250"] for c in vip.cluster.host.ran)
    assert vip.claim() is False  # already carried
    vip.set("192.168.1.251")
    assert vip.cluster.host.addresses == ["192.168.1.10/24", "192.168.1.251/32"]
    assert vip.set(None) is None and vip.cluster.host.addresses == ["192.168.1.10/24"]
    assert vip.cluster.db.get_setting(SETTING) is None


def test_an_address_in_use_is_refused(vip):
    vip.up.add("192.168.1.250")
    with pytest.raises(ClusterError, match="already used"):
        vip.set("192.168.1.250")
    vip.up.clear()
    vip.cluster.host.arp("192.168.1.250")  # a device that drops every packet still answers ARP
    with pytest.raises(ClusterError, match="already used"):
        vip.set("192.168.1.250")
    vip.cluster.host.arp("192.168.1.250", "0x0")
    assert not arp_known(vip.cluster.host, "192.168.1.250") and vip.set("192.168.1.250")["held"]


def test_never_carried_by_two(vip):
    vip.set("192.168.1.250")
    vip.cluster.host.addresses.pop()  # rebooted, another server took it meanwhile
    vip.up.add("192.168.1.250")
    vip.tick()
    assert not vip.status()["held"]
    vip.up.clear()
    vip.cluster.driver = "web-2"  # driven: not this server's to carry
    vip.tick()
    assert not vip.status()["held"]
    vip.cluster.driver = None
    vip.tick()
    assert vip.status()["held"]
    vip.cluster.former = {"by": "web-2", "at": 1}
    vip.tick()
    assert not vip.status()["held"]


def test_unreadable_addresses_claim_nothing(vip):
    vip.cluster.db.set_setting(SETTING, "192.168.1.250")
    vip.cluster.host.readable = False
    vip.tick()
    assert not any(c[:3] == ["ip", "addr", "add"] for c in vip.cluster.host.ran)


def test_the_announcement_frame():
    frame = announcement(b"\xaa\xbb\xcc\xdd\xee\xff", "192.168.1.250")
    assert len(frame) == 42 and frame[:6] == b"\xff" * 6 and frame[12:14] == b"\x08\x06"
    assert frame[28:32] == frame[38:42] == bytes([192, 168, 1, 250])
    assert subprocess.run([sys.executable, "-m", "mas.vip", "bad iface;", "1.2.3.4"], capture_output=True).returncode == 2


def test_suggests_a_free_address_and_names_the_ports_of_the_own_address(vip):
    vip.up.add("192.168.1.250")
    assert vip.suggest() == "192.168.1.249"
    run = vip.cluster.host.run
    vip.cluster.host.run = lambda argv, timeout=None: CommandResult(0, (
        "LISTEN 0 511 0.0.0.0:80 0.0.0.0:*\nLISTEN 0 511 192.168.1.10:25 0.0.0.0:*\n"
        "LISTEN 0 511 192.168.1.10:7070 0.0.0.0:*\nLISTEN 0 511 [::]:443 [::]:*\n"), "") if argv[0] == "ss" else run(argv)
    vip.set("192.168.1.249")
    assert vip.own_ports() == [25]
    assert vip.network()["address"] == "192.168.1.10"


def test_token_sets_only_the_first_floating_address(tmp_path, monkeypatch):
    import server
    from fastapi.testclient import TestClient

    from mas import auth
    from mas.api import create_app
    from mas.config import Config
    from mas.host import FixtureHost

    db = Database(tmp_path / "mas.db")
    uid = db.create_user("admin", auth.hash_password("correct horse battery"))
    app = create_app(FixtureHost(server.build(tmp_path / "srv")), Config(cookie_secure=False), db, background=False)
    app.state.vip.cluster.host = LanHost()
    app.state.vip.connect, app.state.vip.sleep = lambda a, p: False, lambda s: None
    client = TestClient(app)

    def token(scope):
        value = auth.new_api_token()
        db.create_api_token(scope, auth.hash_token(value), uid, scope, None)
        return {"Authorization": f"Bearer {value}"}
    read, write = token("read"), token("write")
    assert client.get("/api/floating-address?suggest=true", headers=read).json()["suggested"] == "192.168.1.250"
    assert client.post("/api/floating-address", headers=read, json={"address": "192.168.1.250"}).status_code == 403
    assert client.post("/api/floating-address", headers=write, json={}).status_code == 422
    done = client.post("/api/floating-address", headers=write, json={"address": "192.168.1.250"})
    assert done.status_code == 200 and done.json()["vip"]["held"]
    assert client.post("/api/floating-address", headers=write, json={"address": "192.168.1.249"}).status_code == 409
    assert client.put("/api/cluster/vip", headers=write, json={"address": None}).status_code == 403
    assert app.state.vip.address() == "192.168.1.250"
