"""Processes killed by the kernel for lack of memory are told on the Health page."""
from __future__ import annotations

import server

from mas.health import check_oom
from mas.host import FixtureHost

GLOBAL = """\
postgres invoked oom-killer: gfp_mask=0x140cca(GFP_HIGHUSER_MOVABLE|__GFP_COMP), order=0, oom_score_adj=0
oom-kill:constraint=CONSTRAINT_NONE,nodemask=(null),cpuset=/,mems_allowed=0,global_oom,task_memcg=/system.slice/postgresql.service,task=postgres,pid=812,uid=106
Out of memory: Killed process 812 (postgres) total-vm:2155432kB, anon-rss:812340kB, file-rss:0kB, shmem-rss:4kB, UID:106 pgtables:2012kB oom_score_adj:0
"""
OWN = """\
node invoked oom-killer: gfp_mask=0xcc0(GFP_KERNEL), order=0, oom_score_adj=0
oom-kill:constraint=CONSTRAINT_MEMCG,nodemask=(null),cpuset=/,mems_allowed=0,oom_memcg=/system.slice/mas-web.service,task_memcg=/system.slice/mas-web.service,task=node,pid=1234,uid=999
Memory cgroup out of memory: Killed process 1234 (node) total-vm:1268804kB, anon-rss:262144kB, file-rss:0kB
"""


def host_with(tmp_path, journal: str | None, dmesg: str | None = None, files: dict | None = None):
    host = FixtureHost(server.build(tmp_path / "srv"))
    host._commands = {"journalctl -k *": {"output": journal} if journal is not None else {"returncode": 1},
                      "dmesg": {"output": dmesg} if dmesg is not None else {"returncode": 1}}
    for path, text in (files or {}).items():
        host.write_text(path, text)
    return host


def test_a_process_killed_by_the_kernel_is_told(tmp_path):
    (c,) = check_oom(host_with(tmp_path, GLOBAL))
    assert c.level == "warning" and c.title.startswith("1 process killed") and "postgres (postgresql.service)" in c.detail
    assert "whole server ran out of memory" in c.detail


def test_an_app_that_reached_its_own_limit_is_told_so(tmp_path):
    (c,) = check_oom(host_with(tmp_path, OWN * 3))
    assert c.level == "error" and "node (mas-web.service) ×3" in c.detail and "Resources page" in c.fix


def test_nothing_when_the_journal_is_quiet_or_missing(tmp_path):
    assert check_oom(host_with(tmp_path, "usb 1-1: new device\n")) == []
    assert check_oom(host_with(tmp_path, None)) == []  # nothing readable at all: nothing to say


def test_without_journald_the_kernel_buffer_is_read(tmp_path):
    """Alpine, OpenRC: dmesg, its lines stamped in seconds since boot, the last 24 hours kept."""
    stamped = "".join(f"[{t:>12.6f}] {line}\n" for t, line in
                      [(100.0, "Out of memory: Killed process 5 (php-fpm) total-vm:1kB")] +
                      [(200000.5, line) for line in GLOBAL.splitlines()])
    (c,) = check_oom(host_with(tmp_path, None, stamped, {"/proc/uptime": "200100.00 1000.00\n"}))
    assert c.title.startswith("1 process killed") and "in the last 24 hours" in c.title and "php-fpm" not in c.detail
    # no time stamps: everything since boot, as an information
    (c,) = check_oom(host_with(tmp_path / "b", None, GLOBAL))
    assert c.level == "info" and "since the server started" in c.title
    # no dmesg either: the kernel's counter
    (c,) = check_oom(host_with(tmp_path / "c", None, None, {"/proc/vmstat": "nr_free_pages 1\noom_kill 2\n"}))
    assert c.title.startswith("2 processes killed") and c.level == "info"
    assert check_oom(host_with(tmp_path / "d", None, None, {"/proc/vmstat": "oom_kill 0\n"})) == []
