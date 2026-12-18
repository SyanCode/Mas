"""Listening sockets from ``ss`` (TCP and unix stream sockets).

Without ``ss`` (Alpine and BusyBox systems, minimal containers, iproute2 missing) the same records are read from
``/proc/net/tcp``, ``/proc/net/tcp6`` and ``/proc/net/unix``, and the owning processes found through the
``socket:[inode]`` links of ``/proc/<pid>/fd``.
"""

from __future__ import annotations

import ipaddress
import re
from dataclasses import dataclass, field

from mas.collectors import ScanContext

_USERS_RE = re.compile(r'\("([^"]*)",pid=(\d+),fd=\d+\)')


@dataclass
class ListeningSocket:
    port: int | None  # None for unix sockets
    address: str
    process: str | None = None
    pids: list[int] = field(default_factory=list)

    @property
    def pid(self) -> int | None:
        # ss lists workers before the master; the lowest pid is usually the parent.
        return self.pids[0] if self.pids else None

    @property
    def is_loopback(self) -> bool:
        return self.address.startswith("127.") or self.address in ("::1", "localhost")


def _split_local(local: str) -> tuple[str, int | None]:
    addr, _, port = local.rpartition(":")
    addr = addr.strip("[]")
    addr = addr.split("%", 1)[0]  # 127.0.0.53%lo
    if addr.startswith("::ffff:"):
        addr = addr[len("::ffff:"):]
    return addr, int(port) if port.isdigit() else None


def _users(text: str) -> tuple[str | None, list[int]]:
    """Return the owning process name and its pids, lowest (master) first.

    With socket activation systemd (PID 1) holds the socket too; the real
    service is the other process, so PID 1 only counts when it is alone.
    """
    owners = {int(pid): name for name, pid in _USERS_RE.findall(text)}
    if len(owners) > 1:
        owners.pop(1, None)
    if not owners:
        return None, []
    pids = sorted(owners)
    return owners[pids[0]], pids


def parse_ss_tcp(output: str) -> list[ListeningSocket]:
    """Parse ``ss -tlnpH`` output."""
    merged: dict[tuple[int, tuple[int, ...] | str], ListeningSocket] = {}
    for line in output.splitlines():
        cols = line.split(None, 5)
        if len(cols) < 5 or cols[0] != "LISTEN":
            continue
        addr, port = _split_local(cols[3])
        if port is None:
            continue
        process, pids = _users(cols[5] if len(cols) > 5 else "")
        key = (port, tuple(pids) if pids else addr)
        if key in merged:
            # Same service on IPv4 and IPv6: keep the most specific address.
            if merged[key].address in ("0.0.0.0", "*", "::") and addr not in ("0.0.0.0", "*", "::"):
                merged[key].address = addr
            continue
        merged[key] = ListeningSocket(port, addr, process, pids)
    return sorted(merged.values(), key=lambda s: (s.port or 0, s.address))


def parse_ss_unix(output: str) -> list[ListeningSocket]:
    """Parse ``ss -xlnpH`` output (path-bound unix stream sockets only)."""
    out: list[ListeningSocket] = []
    for line in output.splitlines():
        cols = line.split()
        if len(cols) < 5 or cols[0] != "u_str":
            continue
        path = next((c for c in cols[4:] if c.startswith("/")), None)
        if not path:
            continue
        process, pids = _users(line)
        out.append(ListeningSocket(None, path, process, pids))
    return out


def _hex_ip(text: str) -> str:
    """Address of /proc/net/tcp{,6}: little-endian 32-bit words in hex."""
    raw = bytes.fromhex(text)
    words = b"".join(raw[i:i + 4][::-1] for i in range(0, len(raw), 4))
    if len(words) == 4:
        return ".".join(str(b) for b in words)
    addr = ipaddress.IPv6Address(words)
    if addr.ipv4_mapped:
        return str(addr.ipv4_mapped)
    return "::" if addr == ipaddress.IPv6Address(0) else str(addr)


def parse_proc_net_tcp(text: str) -> list[tuple[str, int, int]]:
    """(address, port, inode) of the listening sockets of a /proc/net/tcp or tcp6 file."""
    out = []
    for line in text.splitlines()[1:]:
        cols = line.split()
        if len(cols) < 10 or cols[3] != "0A":  # 0A: TCP_LISTEN
            continue
        addr, _, port = cols[1].partition(":")
        try:
            out.append((_hex_ip(addr), int(port, 16), int(cols[9])))
        except ValueError:
            continue
    return out


def parse_proc_net_unix(text: str) -> list[tuple[str, int]]:
    """(path, inode) of the listening, path-bound stream sockets of /proc/net/unix."""
    out = []
    for line in text.splitlines()[1:]:
        cols = line.split()
        # Num RefCount Protocol Flags Type St Inode Path; flag 0x10000 is __SO_ACCEPTCON (listening), type 1 stream.
        if len(cols) < 8 or not cols[7].startswith("/"):
            continue
        try:
            if not int(cols[3], 16) & 0x10000 or int(cols[4], 16) != 1:
                continue
            out.append((cols[7], int(cols[6])))
        except ValueError:
            continue
    return out


MAX_PROC_FDS = 200_000  # links looked at, whatever the number of processes


def _socket_owners(ctx: ScanContext) -> dict[int, list[tuple[str, int]]]:
    """inode → [(comm, pid)] from the socket links of /proc/<pid>/fd."""
    owners: dict[int, list[tuple[str, int]]] = {}
    seen = 0
    for entry in ctx.host.listdir("/proc"):
        if not entry.isdigit():
            continue
        comm = (ctx.host.read_text(f"/proc/{entry}/comm") or "").strip()
        for fd in ctx.host.listdir(f"/proc/{entry}/fd"):
            seen += 1
            if seen > MAX_PROC_FDS:
                return owners
            link = ctx.host.readlink(f"/proc/{entry}/fd/{fd}") or ""
            if link.startswith("socket:[") and link.endswith("]") and link[8:-1].isdigit():
                owners.setdefault(int(link[8:-1]), []).append((comm, int(entry)))
    return owners


def _owner(owners: dict[int, list[tuple[str, int]]], inode: int) -> tuple[str | None, list[int]]:
    found = {pid: comm for comm, pid in owners.get(inode, [])}
    if len(found) > 1:
        found.pop(1, None)  # socket activation, as in _users
    if not found:
        return None, []
    pids = sorted(found)
    return found[pids[0]], pids


def collect_proc(ctx: ScanContext) -> list[ListeningSocket] | None:
    """Listening TCP sockets from /proc/net (no ss). None when /proc/net cannot be read."""
    texts = [ctx.host.read_text(p) for p in ("/proc/net/tcp", "/proc/net/tcp6")]
    if not any(texts):
        return None
    owners = _socket_owners(ctx)
    merged: dict[tuple, ListeningSocket] = {}
    for text in texts:
        for addr, port, inode in parse_proc_net_tcp(text or ""):
            process, pids = _owner(owners, inode)
            key = (port, tuple(pids) if pids else addr)
            if key in merged:
                if merged[key].address in ("0.0.0.0", "::") and addr not in ("0.0.0.0", "::"):
                    merged[key].address = addr
                continue
            merged[key] = ListeningSocket(port, addr, process, pids)
    return sorted(merged.values(), key=lambda s: (s.port or 0, s.address))


def collect(ctx: ScanContext) -> list[ListeningSocket]:
    res = ctx.host.run(["ss", "-tlnpH"])
    if res is None or not res.ok:
        sockets = collect_proc(ctx)
        if sockets is None:
            ctx.warn("ports: neither `ss -tlnpH` nor /proc/net/tcp readable, listening ports not detected")
            return []
        return sockets
    sockets = parse_ss_tcp(res.stdout)
    if sockets and not any(s.pids for s in sockets):
        ctx.warn("ports: no process info from ss (run as root to see PIDs)")
    return sockets


def collect_unix(ctx: ScanContext) -> list[ListeningSocket]:
    res = ctx.host.run(["ss", "-xlnpH"])
    if res is None or not res.ok:
        text = ctx.host.read_text("/proc/net/unix")
        if not text:
            return []
        owners = _socket_owners(ctx)
        return [ListeningSocket(None, path, *_owner(owners, inode)) for path, inode in parse_proc_net_unix(text)]
    return parse_ss_unix(res.stdout)
