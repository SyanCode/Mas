"""One server running GitHub Actions jobs: a throw-away container per job (mas.builds decides which, and where).

The container holds GitHub's own runner (``ghcr.io/actions/actions-runner``) plus the usual build tools, and takes one
job with a configuration that works once. What runs in it is the code of a repository, its dependencies included, so:

- it never gets the Docker socket, nor ``--privileged``: whoever holds them is root on the server;
- it has a network of its own, whose packets to the server itself, its private networks and its other containers are
  dropped. Without those rules (no iptables) no build starts;
- memory, CPU and processes are limited, and the kernel kills a build before anything else when memory runs out;
- nothing of the server is mounted. A cache volume, one per repository, is the only thing kept between two builds.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import platform as py_platform
import re
import shutil
import threading
import time

from mas import redact
from mas.db import Database
from mas.host import Host

log = logging.getLogger(__name__)

NETWORK = BRIDGE = "mas-builds"  # an interface name has 15 characters at most
LABEL, CACHE_LABEL, IMAGE_LABEL = "mas.build", "mas.build-cache", "mas.build-image"
NAME_RE = re.compile(r"^mas-build-[a-z0-9-]{1,40}$")
PACKAGE_RE = re.compile(r"^[a-z0-9][a-z0-9.+-]{0,99}$")
REPO_RE = re.compile(r"^[A-Za-z0-9-]{1,39}/[A-Za-z0-9._-]{1,100}$")
JIT_RE = re.compile(r"^[A-Za-z0-9+/=_-]{20,65536}$")
MAX_PACKAGES = 50
IMAGE_DIR = "/var/lib/mas/builds/image"
IMAGE_SETTING = "builds:image"        # JSON {tag, at}: the image in use and when it was last built
REFRESH = 7 * 86400                   # GitHub stops giving jobs to a runner that is a month late on its updates
TOO_OLD = 25 * 86400
RETRY_IMAGE = 600
GUARD_EVERY = 30                      # seconds between two looks at the firewall rules while a build runs
MIN_DISK_GB = 10                      # free disk a build needs to start
CACHE_DISK_GB = 20                    # below this, the caches go first
STOP_DISK_GB = 2                      # below this, a running build is stopped: the sites need the disk
SPARE_MB = 256                        # memory left to the server on top of what the build may take
# Addresses a build never reaches: the server, its network, its other containers, a cloud's metadata service.
PRIVATE = ("10.0.0.0/8", "100.64.0.0/10", "127.0.0.0/8", "169.254.0.0/16", "172.16.0.0/12", "192.168.0.0/16",
           "198.18.0.0/15", "224.0.0.0/3")
# The resolver of the server is often its router, which builds cannot reach.
RESOLVERS = ("1.1.1.1", "9.9.9.9")
PACKAGES = ("build-essential", "ca-certificates", "curl", "file", "gh", "git", "git-lfs", "jq", "libssl-dev",
            "pkg-config", "python3", "python3-pip", "python3-venv", "rsync", "unzip", "wget", "xz-utils", "zip")
# Where the usual tools keep what they download. RUNNER_TOOL_CACHE: the versions the setup-* actions install.
CACHES = {"RUNNER_TOOL_CACHE": "tools", "AGENT_TOOLSDIRECTORY": "tools", "npm_config_cache": "npm",
          "YARN_CACHE_FOLDER": "yarn", "PIP_CACHE_DIR": "pip", "GRADLE_USER_HOME": "gradle", "GOMODCACHE": "go-mod",
          "GOCACHE": "go-build", "CCACHE_DIR": "ccache", "SCCACHE_DIR": "sccache", "MAS_CACHE": ""}
JOB_RE = re.compile(r"Job (?P<name>.+?) completed with result: (?P<result>\w+)")
RUNNING_RE = re.compile(r"Running job: (?P<name>.+)")
RESULTS = {"Succeeded": "success", "SucceededWithIssues": "success", "Failed": "failure", "Canceled": "cancelled",
           "Cancelled": "cancelled", "Skipped": "skipped", "Abandoned": "failure"}


class BuildError(Exception):
    pass


def dockerfile(packages: list[str]) -> str:
    wanted = sorted({*PACKAGES, *packages})
    return ("FROM ghcr.io/actions/actions-runner:latest\n"
            "USER root\n"
            "RUN apt-get update && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends "
            + " ".join(wanted) + " && rm -rf /var/lib/apt/lists/*\n"
            "RUN install -d -o runner -g runner /cache\n"
            f"LABEL {IMAGE_LABEL}=1\n"
            "USER runner\n")


def check_packages(packages) -> list[str]:
    if not isinstance(packages, list) or len(packages) > MAX_PACKAGES \
            or not all(isinstance(p, str) and PACKAGE_RE.fullmatch(p) for p in packages):
        raise BuildError(f"packages: at most {MAX_PACKAGES} names of Ubuntu packages, such as libgtk-3-dev")
    return sorted(set(packages))


def cache_volume(repo: str) -> str:
    return "mas-build-cache-" + hashlib.sha256(repo.lower().encode()).hexdigest()[:16]


def arch() -> str:
    """The label GitHub gives to this kind of machine."""
    machine = py_platform.machine().lower()
    return "arm64" if machine in ("aarch64", "arm64") else "arm" if machine.startswith("arm") else "x64"


class BuildHost:
    def __init__(self, host: Host, db: Database) -> None:
        self.host, self.db = host, db
        self._lock = threading.Lock()
        self._image_lock = threading.Lock()
        self._building: str | None = None          # the tag being built
        self._image_error: tuple[str, float, str] | None = None  # (tag, when, why)
        self._guarded = -1e9

    # -- the server --------------------------------------------------------------------

    def _docker(self, args: list[str], timeout: float = 60) -> str:
        res = self.host.run(["docker", *args], timeout=timeout)
        if res is None:
            raise BuildError(f"docker {args[0]}: no answer")
        if not res.ok:
            raise BuildError(f"docker {args[0]} failed: {redact.hide((res.stderr or res.stdout).strip())[-300:]}")
        return res.stdout

    def _engine_problem(self) -> str | None:
        from mas.platform import _binary, _container_engine
        engine, cli = _container_engine(self.host, self.host.docker_socket)
        if engine != "docker" or cli != "docker":
            return "builds need Docker on this server" + (" (Podman is not enough)" if engine else "")
        if not self.host.has_docker():
            return "Docker is not running on this server"
        if _binary(self.host, "iptables") is None:
            return "iptables is missing: builds could not be kept away from your network"
        return None

    def _available_mb(self) -> int | None:
        found = re.search(r"^MemAvailable:\s+(\d+)", self.host.read_text("/proc/meminfo") or "", re.M)
        return int(found.group(1)) // 1024 if found else None

    def _free_gb(self) -> float | None:
        for path in ("/var/lib/docker", "/var/lib", "/"):
            try:
                return round(shutil.disk_usage(self.host.real(path)).free / 1e9, 1)
            except OSError:
                continue
        return None

    def names(self) -> list[str]:
        """The containers of builds on this server, running or not."""
        out = self._docker(["ps", "-a", "--filter", f"label={LABEL}", "--format", "{{.Names}}"])
        return [n for n in out.split() if NAME_RE.fullmatch(n)]

    def check(self, packages: list[str]) -> dict:
        """Can this server build, and with what room."""
        packages = check_packages(packages)
        problem = self._engine_problem()
        out = {"ok": problem is None, "problem": problem, "arch": arch(), "cpus": os.cpu_count() or 1,
               "available_mb": self._available_mb(), "free_gb": self._free_gb(), "image": None, "image_error": None,
               "containers": []}
        if problem:
            return out
        try:
            out["containers"] = self.names()
        except BuildError as exc:
            return {**out, "ok": False, "problem": str(exc)}
        out["image"], out["image_error"] = self.image(packages)
        return out

    # -- the image ---------------------------------------------------------------------

    @staticmethod
    def tag(packages: list[str]) -> str:
        return "mas-build:" + hashlib.sha256(dockerfile(packages).encode()).hexdigest()[:12]

    def _image_state(self) -> dict:
        try:
            value = json.loads(self.db.get_setting(IMAGE_SETTING) or "{}")
        except ValueError:
            return {}
        return value if isinstance(value, dict) else {}

    def image(self, packages: list[str]) -> tuple[str, str | None]:
        """("ready" | "building" | "missing" | "failed", why it failed). Ready also while a newer one is built."""
        tag, state = self.tag(packages), self._image_state()
        age = time.time() - float(state.get("at") or 0)
        if state.get("tag") == tag and age < TOO_OLD:
            found = self.host.run(["docker", "image", "inspect", "--format", "{{.Id}}", tag], timeout=30)
            if found is not None and found.ok:
                if age > REFRESH:
                    self.prepare(packages)
                return "ready", None
        if self._building == tag:
            return "building", None
        if self._image_error and self._image_error[0] == tag:
            return "failed", self._image_error[2]
        return "missing", None

    def prepare(self, packages: list[str]) -> None:
        """Build the image in the background (a few minutes the first time); one at a time."""
        packages = check_packages(packages)
        problem = self._engine_problem()
        if problem:
            raise BuildError(problem)
        tag = self.tag(packages)
        with self._lock:
            failed = self._image_error
            if self._building or (failed and failed[0] == tag and time.time() - failed[1] < RETRY_IMAGE):
                return
            self._building = tag
        threading.Thread(target=self._prepare, args=(tag, packages), daemon=True, name="mas-build-image").start()

    def _prepare(self, tag: str, packages: list[str]) -> None:
        with self._image_lock:
            lines: list[str] = []

            def on_line(text: str) -> None:
                lines.append(text)
                del lines[:-60]
            try:
                self.host.makedirs(IMAGE_DIR, 0o700)
                self.host.write_text(f"{IMAGE_DIR}/Dockerfile", dockerfile(packages), 0o600)
                folder = str(self.host.real(IMAGE_DIR))
                rc = self.host.stream(["docker", "build", "--pull", "-t", tag, folder], on_line, timeout=3600)
                if rc != 0:
                    raise BuildError("the image of the builds could not be made: " + " ".join(lines)[-500:])
                self.db.set_setting(IMAGE_SETTING, json.dumps({"tag": tag, "at": time.time()}))
                self._image_error = None
                # the image this one replaces: -a would also take the one a build is about to start from
                self.host.run(["docker", "image", "prune", "-f", "--filter", f"label={IMAGE_LABEL}"], timeout=120)
            except Exception as exc:  # noqa: BLE001 - kept, shown, tried again later
                log.warning("build image: %s", exc)
                self._image_error = (tag, time.time(), redact.hide(str(exc))[:600])
            finally:
                self._building = None

    # -- the network ---------------------------------------------------------------------

    def _rules(self) -> list[tuple[str, list[str]]]:
        """(chain, rule): DOCKER-USER is read before Docker's own rules; FORWARD where there is none."""
        user = self.host.run(["iptables", "-w", "5", "-S", "DOCKER-USER"], timeout=20)
        chain = "DOCKER-USER" if user is not None and user.ok else "FORWARD"
        return [*((chain, ["-i", BRIDGE, "-d", net, "-j", "DROP"]) for net in PRIVATE),
                ("INPUT", ["-i", BRIDGE, "-j", "DROP"])]

    def isolate(self) -> None:
        """The network of the builds and the rules that close it; BuildError when one cannot be put in place."""
        found = self.host.run(["docker", "network", "inspect", "--format",
                               '{{index .Options "com.docker.network.bridge.name"}} {{.EnableIPv6}}', NETWORK], timeout=30)
        if found is None or not found.ok:
            self._docker(["network", "create", "--driver", "bridge", "--ipv6=false",
                          "-o", f"com.docker.network.bridge.name={BRIDGE}",
                          "-o", "com.docker.network.bridge.enable_icc=false", NETWORK])
        elif found.stdout.split() != [BRIDGE, "false"]:
            raise BuildError(f"a Docker network called {NETWORK} that Mas did not make is in the way: remove it")
        for chain, rule in self._rules():
            there = self.host.run(["iptables", "-w", "5", "-C", chain, *rule], timeout=20)
            if there is not None and there.ok:
                continue
            done = self.host.run(["iptables", "-w", "5", "-I", chain, "1", *rule], timeout=20)
            if done is None or not done.ok:
                why = (done.stderr.strip()[-200:] if done is not None else "") or "iptables did not answer"
                raise BuildError(f"the builds could not be kept away from your network, so none starts: {why}")

    # -- builds ----------------------------------------------------------------------------

    def start(self, name: str, repo: str, jit: str, memory_mb: int, cpus: float, packages: list[str],
              cache: bool = True) -> None:
        """The container of one job. ``jit`` is GitHub's single-use configuration: it goes through the environment
        of the command, never on a command line other users of the server can read."""
        packages = check_packages(packages)
        if not NAME_RE.fullmatch(name) or not REPO_RE.fullmatch(repo) or not JIT_RE.fullmatch(jit):
            raise BuildError("invalid build")
        if not 512 <= memory_mb <= 262144 or not 0 < cpus <= 512:
            raise BuildError("invalid limits")
        problem = self._engine_problem()
        if problem:
            raise BuildError(problem)
        state, why = self.image(packages)
        if state != "ready":
            raise BuildError(why or "the image of the builds is not ready")
        with self._lock:
            available, free = self._available_mb(), self._free_gb()
            if available is not None and available < memory_mb + SPARE_MB:
                raise BuildError(f"not enough free memory ({available} MB, {memory_mb + SPARE_MB} needed)")
            if free is not None and free < CACHE_DISK_GB:
                self.clear_caches()
                free = self._free_gb()
            if free is not None and free < MIN_DISK_GB:
                raise BuildError(f"not enough free disk ({free} GB, {MIN_DISK_GB} needed)")
            self.isolate()
            args = ["run", "-d", "--init", "--name", name, "--label", f"{LABEL}={name}", "--network", NETWORK,
                    *(x for ip in RESOLVERS for x in ("--dns", ip)),
                    "--memory", f"{memory_mb}m", "--memory-swap", f"{memory_mb}m",
                    "--cpus", f"{min(cpus, os.cpu_count() or 1):g}", "--cpu-shares", "256", "--pids-limit", "4096",
                    "--oom-score-adj", "800", "--shm-size", "512m", "--cap-drop", "NET_RAW", "--cap-drop", "MKNOD",
                    "--restart", "no", "--log-driver", "json-file", "--log-opt", "max-size=2m",
                    "-e", "ACTIONS_RUNNER_PRINT_LOG_TO_STDOUT=0", "-e", "ACTIONS_RUNNER_INPUT_JITCONFIG"]
            if cache:
                volume = cache_volume(repo)
                self._docker(["volume", "create", "--label", f"{CACHE_LABEL}=1", volume])
                args += ["-v", f"{volume}:/cache"]
                args += [x for k, v in CACHES.items() for x in ("-e", f"{k}=/cache/{v}".rstrip("/"))]
            lines: list[str] = []
            rc = self.host.stream(["docker", *args, self.tag(packages), "./run.sh"], lines.append,
                                  env={**os.environ, "ACTIONS_RUNNER_INPUT_JITCONFIG": jit}, timeout=120)
            if rc != 0:
                self.host.run(["docker", "rm", "-fv", name], timeout=60)
                raise BuildError("the container did not start: " + redact.hide(" ".join(lines)).replace(jit, "…")[-300:])

    def status(self, name: str) -> dict:
        """{state: running | exited | gone, job, result, oom, log, stop}. The log is the runner's own (which job it took and
        how it ended); the output of the steps is on GitHub, where its secrets are masked."""
        if not NAME_RE.fullmatch(name):
            raise BuildError("invalid build")
        res = self.host.run(["docker", "inspect", "--type", "container", "--format", "{{json .State}}", name], timeout=30)
        if res is None:
            raise BuildError("docker inspect: no answer")
        if not res.ok:
            if "no such" in (res.stderr + res.stdout).lower():
                return {"state": "gone", "job": None, "result": None, "oom": False, "log": "", "stop": None}
            raise BuildError(f"docker inspect failed: {res.stderr.strip()[-200:]}")
        try:
            state = json.loads(res.stdout)
        except ValueError:
            raise BuildError("docker inspect: an answer that is not JSON") from None
        logs = self.host.run(["docker", "logs", "--tail", "200", name], timeout=30)
        text = redact.hide((logs.stdout + logs.stderr) if logs is not None and logs.ok else "")[-8000:]
        ended, running = JOB_RE.search(text), RUNNING_RE.search(text)
        job = (ended or running).group("name").strip()[:200] if ended or running else None
        alive = state.get("Status") in ("created", "running", "restarting", "paused")
        return {"state": "running" if alive else "exited", "job": job,
                "result": RESULTS.get(ended.group("result"), "failure") if ended else None,
                "oom": bool(state.get("OOMKilled")), "log": text, "stop": self._guard() if alive else None}

    def _guard(self) -> str | None:
        """Why a running build must stop, if it must: its network is open again (a firewall reload drops rules) and
        cannot be closed, or it is filling the disk of the server."""
        free = self._free_gb()
        if free is not None and free < STOP_DISK_GB:
            return f"the disk of the server is almost full ({free} GB left)"
        if time.monotonic() - self._guarded < GUARD_EVERY:
            return None
        try:
            self.isolate()
        except BuildError as exc:
            return str(exc)
        self._guarded = time.monotonic()
        return None

    def stop(self, name: str) -> None:
        """Ends a build: the runner is asked first (it tells GitHub the job was cancelled), then removed."""
        if not NAME_RE.fullmatch(name):
            raise BuildError("invalid build")
        self.host.run(["docker", "stop", "-t", "20", name], timeout=45)
        res = self.host.run(["docker", "rm", "-fv", name], timeout=60)
        if res is not None and not res.ok and "no such" not in res.stderr.lower():
            raise BuildError(f"docker rm failed: {res.stderr.strip()[-200:]}")

    def clear_caches(self, repo: str | None = None) -> int:
        """Remove the cache of a repository, or every one. The one a build uses stays."""
        names = [cache_volume(repo)] if repo else \
            self._docker(["volume", "ls", "-q", "--filter", f"label={CACHE_LABEL}"]).split()
        removed = 0
        for name in names:
            res = self.host.run(["docker", "volume", "rm", name], timeout=120)
            removed += int(res is not None and res.ok)
        return removed
