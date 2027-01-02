"""GitHub Actions jobs run on the servers of Mas instead of GitHub's, which count minutes.

A workflow asks for it with its labels, and nothing else changes in it:

    runs-on: [self-hosted, mas]            # any server of the cluster
    runs-on: [self-hosted, mas, arm64]     # one of this kind
    runs-on: [self-hosted, mas-prod-02]    # this very server

GitHub says a job waits (the ``workflow_job`` event, or a look every minute where the GitHub App does not send it); Mas
chooses a server with room, registers a runner good for that single job and starts it in a container there
(mas.buildhost). The logs, the artifacts and the releases stay on GitHub, where the workflow puts them.

Only private repositories an administrator turned on are served. On a public one, anyone could open a pull request
whose workflow runs on this server; Mas checks it again before each build, as a repository may become public.
"""

from __future__ import annotations

import json
import logging
import re
import secrets
import threading
import time
from collections.abc import Callable
from typing import Any

from mas.buildhost import NAME_RE, REPO_RE, BuildError, BuildHost, check_packages
from mas.cluster import Cluster, ClusterError
from mas.db import Database
from mas.github import GitHubApp, GitHubError

log = logging.getLogger(__name__)

SETTING = "builds:settings"
REPOS = "builds:repos"          # {repo: {installation_id, by, at}}
WAITING, ACTIVE = ("queued",), ("starting", "running")
FINAL = ("success", "failure", "cancelled", "error")
DEFAULTS: dict = {"enabled": False, "concurrency": 1, "memory_mb": 4096, "cpus": 0, "timeout_min": 60, "cache": True,
                  "packages": [], "skip": []}  # skip: servers that never build (0: this one); cpus 0: half of them
LIMITS = {"concurrency": (1, 8), "memory_mb": (1024, 131072), "cpus": (0, 128), "timeout_min": (5, 720)}
POLL_GITHUB = 60                # seconds between two looks at the jobs GitHub has waiting
IDLE = 300                      # a runner that got no job by then is taken away
MAX_ATTEMPTS = 3
KEEP = 200                      # finished builds remembered
LOST = 600                      # a server that stops answering is given this long before its build is given up
ARCHS = ("x64", "arm64", "arm")
NEEDED = {"administration": "write", "actions": "read"}


class BuildsError(Exception):
    pass


def server_label(name: str) -> str:
    return "mas-" + (re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:40] or "server")


def _line(value: Any, limit: int = 200) -> str | None:
    """A text written by whoever pushes: one printable line."""
    return "".join(c for c in value if c.isprintable())[:limit] or None if isinstance(value, str) else None


class Builds:
    def __init__(self, db: Database, cluster: Cluster, here: BuildHost, github: Callable[[], GitHubApp | None],
                 announce: Callable[[str, str], Any] | None = None) -> None:
        self.db, self.cluster, self.here, self.github, self.announce = db, cluster, here, github, announce
        self.wake = threading.Event()
        self._tick = threading.Lock()
        self._change = threading.RLock()       # a webhook and the loop never change the same build at once
        self._polled = -1e9
        self._seen: dict[int, float] = {}      # build id -> when its server last answered
        self._setup: tuple[float, dict] | None = None

    # -- settings ------------------------------------------------------------------------

    def _json(self, key: str) -> dict:
        try:
            value = json.loads(self.db.get_setting(key) or "{}")
        except ValueError:
            return {}
        return value if isinstance(value, dict) else {}

    def settings(self) -> dict:
        return {**DEFAULTS, **{k: v for k, v in self._json(SETTING).items() if k in DEFAULTS}}

    def configure(self, changes: dict) -> dict:
        value = self.settings()
        for key, new in changes.items():
            if key in ("enabled", "cache"):
                value[key] = bool(new)
            elif key in LIMITS:
                low, high = LIMITS[key]
                if isinstance(new, bool) or not isinstance(new, int) or not low <= new <= high:
                    raise BuildsError(f"{key}: a number between {low} and {high}")
                value[key] = new
            elif key == "packages":
                try:
                    value[key] = check_packages(new)
                except BuildError as exc:
                    raise BuildsError(str(exc)) from None
            elif key == "skip":
                known = {0, *(s["id"] for s in self.db.list_cluster_servers())}
                value[key] = sorted({i for i in new if i in known})
        self.db.set_setting(SETTING, json.dumps(value))
        self.wake.set()
        return value

    def repos(self) -> dict[str, dict]:
        return self._json(REPOS)

    def set_repo(self, repo: str, enabled: bool, actor: str) -> dict[str, dict]:
        if not REPO_RE.fullmatch(repo) or ".." in repo:
            raise BuildsError("invalid repository")
        known = self.repos()
        name = next((r for r in known if r.lower() == repo.lower()), repo)
        if enabled:
            gh = self._client()
            try:
                installation = gh.installation_for(repo)
                private = gh.is_private(installation, repo)
            except GitHubError as exc:
                raise BuildsError(f"{repo}: the GitHub App does not reach it ({exc})") from None
            if not private:
                raise BuildsError(f"{repo} is public: anyone could run code on your server with a pull request. GitHub's "
                                  "own runners are free for public repositories, keep them there")
            known[name] = {"installation_id": installation, "by": actor, "at": time.time()}
        elif known.pop(name, None) is not None:
            for row in self.db.list_builds(500, WAITING + ACTIVE):
                if row["repo"].lower() == repo.lower():
                    self._end(row, "cancelled", "builds were turned off for this repository")
            self._clear_cache(name)
        self.db.set_setting(REPOS, json.dumps(known) if known else None)
        self._polled = -1e9
        self.wake.set()
        return known

    def _client(self) -> GitHubApp:
        gh = self.github()
        if gh is None:
            raise BuildsError("connect the GitHub App first (Settings → GitHub)")
        return gh

    def active(self) -> bool:
        """This server decides of the builds: not one another Mas drives, nor one that was replaced."""
        return not self.cluster.driven_by() and not self.cluster.superseded()

    # -- what GitHub says --------------------------------------------------------------------

    def wanted(self, labels: Any) -> bool:
        """A job for Mas names it: ``mas``, or ``mas-<server>``. Its other labels must be ones Mas can honour."""
        if not isinstance(labels, list) or not all(isinstance(x, str) for x in labels):
            return False
        low = {x.lower() for x in labels}
        pinned = {x for x in low if x.startswith("mas-")}
        return bool("mas" in low or pinned) and len(pinned) <= 1 \
            and low - pinned <= {"self-hosted", "mas", "linux", *ARCHS} and len(low & set(ARCHS)) <= 1

    def _add(self, repo: str, installation: int, job: dict) -> bool:
        job_id = job.get("id")
        if type(job_id) is not int or not self.wanted(job.get("labels")):
            return False
        with self._change:
            if self.db.find_build(job_id=job_id):
                return False
            self.db.create_build(repo, installation, **self._facts(job),
                                 labels=json.dumps(sorted({x.lower() for x in job["labels"]})))
        return True

    @staticmethod
    def _facts(job: dict) -> dict:
        url = job.get("html_url")
        return {"job_id": job["id"], "run_id": job.get("run_id") if type(job.get("run_id")) is int else None,
                "name": _line(job.get("name")), "workflow": _line(job.get("workflow_name")),
                "branch": _line(job.get("head_branch")), "sha": _line(job.get("head_sha"), 40),
                "url": url if isinstance(url, str) and re.fullmatch(r"https://github\.com/[\w./#?=&-]{1,300}", url) else None}

    def on_webhook(self, payload: dict) -> dict:
        """The ``workflow_job`` event, its signature checked already."""
        job, source = payload.get("workflow_job"), payload.get("repository")
        if not isinstance(job, dict) or not isinstance(source, dict) or not self.settings()["enabled"] or not self.active():
            return {"ok": True, "ignored": "builds are off"}
        repo = str(source.get("full_name") or "")
        known = next((v for r, v in self.repos().items() if r.lower() == repo.lower()), None)
        if known is None or source.get("private") is not True:
            return {"ok": True, "ignored": "not a repository that builds here"}
        action = payload.get("action")
        if action == "queued":
            added = self._add(repo, known["installation_id"], job)
            self.wake.set()
            return {"ok": True, "queued": added}
        if action in ("in_progress", "completed"):
            self._heard(job, action)
            self.wake.set()
        return {"ok": True}

    def _heard(self, job: dict, action: str) -> None:
        runner, job_id = job.get("runner_name"), job.get("id")
        with self._change:
            row = self.db.find_build(runner=runner) if isinstance(runner, str) and NAME_RE.fullmatch(runner) else None
            if row is None:
                waiting = self.db.find_build(job_id=job_id) if type(job_id) is int else None
                if waiting and waiting["status"] in WAITING + ("starting",) and action == "completed":
                    self._end(waiting, "cancelled", "cancelled on GitHub before it started")
                return
            if row["status"] in FINAL:
                return
            if row["job_id"] != job_id and type(job_id) is int:
                self._swap(row, job)
                row = self.db.get_build(row["id"])
            change: dict = {} if row["status"] == "running" else \
                {"status": "running", "started_at": time.time(), "note": None}
            if action == "completed":
                change["result"] = _line(job.get("conclusion"), 30)
            if change:
                self.db.update_build(row["id"], **change)

    def _swap(self, row: dict, job: dict) -> None:
        """GitHub gives a runner any job its labels fit, not always the one it was started for: two builds then
        exchange their jobs. (One Mas had not heard of: the job left aside is found again at the next look.)"""
        fields = ("job_id", "run_id", "name", "workflow", "branch", "sha", "url")
        other = self.db.find_build(job_id=job["id"])
        if other and other["id"] != row["id"] and other["status"] not in FINAL and other["repo"] == row["repo"]:
            self.db.update_build(row["id"], **{k: other[k] for k in fields})
            self.db.update_build(other["id"], **{k: row[k] for k in fields})
        elif other is None:
            self.db.update_build(row["id"], **self._facts(job))

    def poll(self) -> None:
        """The jobs whose event never came: Mas was stopped, or the GitHub App does not send it."""
        gh = self.github()
        if gh is None:
            return
        for repo, known in self.repos().items():
            try:
                for job in gh.queued_jobs(known["installation_id"], repo):
                    self._add(repo, known["installation_id"], job)
            except (GitHubError, KeyError, TypeError, ValueError) as exc:
                log.warning("builds: the jobs of %s could not be read: %s", repo, exc)

    # -- the servers -----------------------------------------------------------------------------

    def _server(self, server_id: int) -> dict | None:
        return None if server_id == 0 else self.db.get_cluster_server(server_id)

    def _on(self, server_id: int, what: str, name: str = "", **body) -> Any:
        """One call to the build host of a server: this one directly, another through its signed API."""
        if server_id == 0:
            return getattr(self.here, what)(*([name] if name else []), **body)
        server = self._server(server_id)
        if server is None:
            raise BuildError("its server left the cluster")
        method, path, timeout = {"check": ("POST", "/api/cluster/builds/check", 20),
                                 "prepare": ("POST", "/api/cluster/builds/prepare", 20),
                                 "clear_caches": ("POST", "/api/cluster/builds/clear", 130),
                                 "start": ("PUT", f"/api/cluster/builds/{name}", 150),
                                 "status": ("GET", f"/api/cluster/builds/{name}", 20),
                                 "stop": ("DELETE", f"/api/cluster/builds/{name}", 120)}[what]
        try:
            answer = self.cluster._call(server, method, path, body if method in ("POST", "PUT") else None, timeout)
        except ClusterError as exc:
            if str(exc).endswith(("HTTP 404", "Not Found", "not found", "Method Not Allowed")):
                raise BuildError(f"{server['name']}: its Mas does not know builds yet, update it") from None
            raise BuildError(str(exc)) from None
        if what in ("check", "status") and not isinstance(answer, dict):
            raise BuildError(f"{server['name']}: an unexpected answer")
        return answer

    def servers(self) -> list[dict]:
        """Every server with what it can do, the others before this one: it has the dashboard and the databases."""
        conf = self.settings()
        resting = self.cluster.in_maintenance()
        out = []
        for server in [*self.db.list_cluster_servers(), {"id": 0, "name": self.cluster.name()}]:
            row = {"id": server["id"], "name": server["name"], "label": server_label(server["name"]),
                   "allowed": server["id"] not in conf["skip"], "ok": False, "problem": None, "image": None}
            try:
                seen = self._on(server["id"], "check", packages=conf["packages"])
                row |= {"ok": seen.get("ok") is True, "problem": _line(seen.get("problem"), 300),
                        "arch": seen.get("arch") if seen.get("arch") in ARCHS else "x64",
                        "image": _line(seen.get("image"), 20), "image_error": _line(seen.get("image_error"), 600),
                        **{k: seen[k] for k in ("cpus", "available_mb", "free_gb")
                           if isinstance(seen.get(k), (int, float)) and not isinstance(seen[k], bool)},
                        "containers": [n for n in seen.get("containers") or []
                                       if isinstance(n, str) and NAME_RE.fullmatch(n)]}
            except BuildError as exc:
                row["problem"] = str(exc)[:300]
            if server["id"] in resting:
                row |= {"ok": False, "problem": "in maintenance"}
            out.append(row)
        return out

    def _choose(self, row: dict, servers: list[dict], busy: dict[int, int], conf: dict) -> tuple[dict | None, str]:
        """(server, why it waits). The first one with room, the others before this one."""
        labels = set(json.loads(row["labels"]))
        pinned = next((x for x in labels if x.startswith("mas-")), None)
        kinds = labels & set(ARCHS)
        why = f"no server is called {pinned}" if pinned else "no server is allowed to build"
        for s in servers:
            if (pinned and s["label"] != pinned) or not s["allowed"]:
                continue
            if not s["ok"]:
                why = f"{s['name']}: {s['problem']}"
            elif kinds and s["arch"] not in kinds:
                why = f"no {next(iter(kinds))} server"
            elif busy.get(s["id"], 0) >= conf["concurrency"]:
                why = "waiting for a build to finish"
            elif s["image"] != "ready":
                if s["image"] != "building":
                    try:
                        self._on(s["id"], "prepare", packages=conf["packages"])
                    except BuildError as exc:
                        why = f"{s['name']}: {exc}"
                        continue
                why = f"{s['name']}: " + (s.get("image_error") or "preparing the build tools, a few minutes the first time")
            elif s.get("available_mb") is not None and s["available_mb"] < conf["memory_mb"] + 256:
                why = f"{s['name']}: waiting for memory ({s['available_mb']:.0f} MB free, {conf['memory_mb'] + 256} needed)"
            else:
                return s, ""
        return None, why

    # -- the loop ----------------------------------------------------------------------------------

    def tick(self, now: float | None = None) -> None:
        """Called every few seconds: follows what runs, then starts what waits."""
        if not self._tick.acquire(blocking=False):
            return
        try:
            now = now or time.time()
            if not self.active():
                return
            for row in self.db.list_builds(100, ACTIVE):
                try:
                    self._follow(row, now)
                except Exception:  # noqa: BLE001 - one build never stops the others
                    log.exception("build %s", row["id"])
            conf = self.settings()
            if not conf["enabled"]:
                return
            if now - self._polled >= POLL_GITHUB:
                self._polled = now
                self.poll()
            waiting = [r for r in reversed(self.db.list_builds(500, WAITING)) if r["next_at"] <= now]
            if waiting:
                self._launch(waiting, conf, now)
        finally:
            self._tick.release()

    def _launch(self, waiting: list[dict], conf: dict, now: float) -> None:
        servers, busy = self.servers(), {}
        for r in self.db.list_builds(100, ACTIVE):
            busy[r["server"]] = busy.get(r["server"], 0) + 1
        self._sweep(servers)
        for row in waiting:
            server, why = self._choose(row, servers, busy, conf)
            if server is None:
                if row["note"] != why:
                    self.db.update_build(row["id"], note=why)
                continue
            if self._start(row, server, conf, now):
                busy[server["id"]] = busy.get(server["id"], 0) + 1
                server["available_mb"] = (server.get("available_mb") or conf["memory_mb"]) - conf["memory_mb"]

    def _sweep(self, servers: list[dict]) -> None:
        """Containers no build follows any more (Mas stopped at a bad moment) do not hold memory for ever."""
        for s in servers:
            for name in s.get("containers") or []:
                row = self.db.find_build(runner=name)
                if row is None or row["status"] in FINAL:
                    try:
                        self._on(s["id"], "stop", name)
                    except BuildError as exc:
                        log.warning("build container %s: %s", name, exc)

    def _start(self, row: dict, server: dict, conf: dict, now: float) -> bool:
        repo, installation = row["repo"], row["installation_id"]
        name = f"mas-build-{row['id']}-{secrets.token_hex(4)}"
        runner_id, launched = None, False
        try:
            gh = self._client()
            if not gh.is_private(installation, repo):
                self.set_repo(repo, False, "mas")
                self.db.audit("mas", "builds-repo", True, detail=f"{repo}: turned off, the repository is public now")
                self._tell(f"Builds turned off for {repo}", f"{repo} is public now: anyone could have run code on the "
                                                            "server through a pull request.")
                return False
            job = gh.workflow_job(installation, repo, row["job_id"])
            if job.get("status") not in ("queued", "waiting", "pending"):
                self._end(row, "cancelled", "no longer waiting on GitHub")
                return False
            labels = ["self-hosted", "linux", server["arch"], "mas", server["label"]]
            with self._change:  # cancelled while GitHub answered
                if (self.db.get_build(row["id"]) or {}).get("status") != "queued":
                    return False
                self.db.update_build(row["id"], status="starting", server=server["id"], runner=name, runner_id=None,
                                     launched_at=now, note=None, result=None, log=None)
            launched = True
            runner_id, jit = gh.runner_config(installation, repo, name, labels)
            self.db.update_build(row["id"], runner_id=runner_id)
            self._on(server["id"], "start", name, repo=repo, jit=jit, memory_mb=conf["memory_mb"],
                     cpus=float(conf["cpus"] or max(1, int(server.get("cpus") or 2) // 2)), packages=conf["packages"],
                     cache=conf["cache"])
            self._seen[row["id"]] = now
            return True
        except (GitHubError, BuildError, BuildsError, KeyError, TypeError, ValueError) as exc:
            why = str(exc) or type(exc).__name__
            refused = ("HTTP 422" if "/access_tokens" in why else "HTTP 403") in why and "rate limit" not in why.lower()
            if isinstance(exc, GitHubError) and refused:
                why = "the GitHub App lacks a permission: see the setup at the top of the Builds page"
            if launched and not isinstance(exc, GitHubError):
                self._stop_quietly(server["id"], name)  # an answer lost on the way: the container may be there
            self._unregister(row, runner_id)
            self._again(row["id"], why, now)
            return False

    def _again(self, build_id: int, why: str, now: float) -> None:
        """Back in the queue, a little later each time; given up and said after a few."""
        with self._change:
            row = self.db.get_build(build_id)
            if row is None or row["status"] in FINAL:
                return
            attempts = row["attempts"] + 1
            if attempts < MAX_ATTEMPTS:
                self.db.update_build(build_id, status="queued", attempts=attempts, next_at=now + 30 * attempts,
                                     note=why[:500], server=None, runner=None, runner_id=None, launched_at=None)
                return
            self.db.update_build(build_id, attempts=attempts)
        self._close(row, "error", why, now)
        self._tell(f"A build of {row['repo']} could not start", f"{row['name'] or 'job'} ({row['repo']}): {why}")

    def _tell(self, title: str, text: str) -> None:
        if self.announce is not None:
            try:
                self.announce(title, text)
            except Exception:  # noqa: BLE001
                log.exception("build alert")

    def _follow(self, row: dict, now: float) -> None:
        conf = self.settings()
        try:
            seen = self._on(row["server"], "status", row["runner"])
            self._seen[row["id"]] = now
        except BuildError as exc:
            # the grace also counts from a restart of Mas, which forgets when the server last answered
            if now - self._seen.setdefault(row["id"], now) < LOST:
                return
            self._unregister(row)
            self._close(row, "error", f"the server stopped answering: {exc}", now)
            return
        row = self.db.get_build(row["id"]) or row
        if row["status"] not in ACTIVE:
            return
        if seen.get("job") and row["status"] == "starting":
            self.db.update_build(row["id"], status="running", started_at=now, note=None)
            row = self.db.get_build(row["id"])
        if seen.get("state") == "running":
            if seen.get("stop"):
                self._halt(row, "error", _line(seen["stop"], 300) or "stopped", now)
            elif now - (row["launched_at"] or now) > conf["timeout_min"] * 60:
                self._halt(row, "error", f"stopped after {conf['timeout_min']} minutes (the limit set in Mas)", now)
            elif row["status"] == "starting" and now - (row["launched_at"] or now) > IDLE:
                self._stop_quietly(row["server"], row["runner"])
                self._unregister(row)
                self._again(row["id"], "GitHub gave it no job", now)
            return
        result = seen.get("result") if seen.get("result") in ("success", "failure", "cancelled", "skipped") else None
        result = result or row["result"]
        text = seen.get("log")[-8000:] if isinstance(seen.get("log"), str) else ""
        if seen.get("state") == "exited":
            self.db.update_build(row["id"], log=text)
            self._stop_quietly(row["server"], row["runner"])
        if row["status"] == "starting" and not result:  # it never took a job
            self._unregister(row)
            self._again(row["id"], "the runner stopped before taking the job: " + (_line(text[-200:]) or "no message"), now)
            return
        note = f"out of memory: more than {conf['memory_mb']} MB were needed" if seen.get("oom") and result != "success" else None
        if result is None:
            result, note = "error", note or "the container ended before the job did"
            self._unregister(row)
        self._close(row, "success" if result in ("success", "skipped") else result if result in FINAL else "failure",
                    note, now)

    def _close(self, row: dict, status: str, note: str | None, now: float) -> None:
        with self._change:
            self.db.update_build(row["id"], status=status, note=note[:500] if note else None, finished_at=now)
        self._seen.pop(row["id"], None)
        self.db.prune_builds(KEEP)
        self.wake.set()

    def _halt(self, row: dict, status: str, note: str, now: float) -> None:
        self._stop_quietly(row["server"], row["runner"])
        self._unregister(row)
        self._close(row, status, note, now)

    def _end(self, row: dict, status: str, note: str) -> None:
        """Ended by someone: the row at once, its container in the background (a runner takes seconds to stop)."""
        self._close(row, status, note, time.time())
        if row["runner"]:
            def clean() -> None:
                self._stop_quietly(row["server"], row["runner"])
                self._unregister(row)
            threading.Thread(target=clean, daemon=True, name="mas-build-stop").start()

    def _stop_quietly(self, server_id: int, name: str) -> None:
        try:
            self._on(server_id, "stop", name)
        except BuildError as exc:  # _sweep takes it at the next build
            log.warning("build container %s not removed: %s", name, exc)

    def _unregister(self, row: dict, runner_id: int | None = None) -> None:
        runner_id, gh = runner_id or row.get("runner_id"), self.github()
        if runner_id and gh is not None:
            try:
                gh.delete_runner(row["installation_id"], row["repo"], runner_id)
            except GitHubError:
                pass  # gone already: a runner for one job removes itself

    # -- the dashboard --------------------------------------------------------------------------------

    def cancel(self, build_id: int) -> dict:
        row = self.db.get_build(build_id)
        if row is None:
            raise BuildsError("unknown build")
        if row["status"] in FINAL:
            raise BuildsError("this build is finished")
        self._end(row, "cancelled", "cancelled in Mas" if row["runner"] else
                  "cancelled in Mas: the job still waits on GitHub, cancel it there too")
        return self.view(self.db.get_build(build_id))

    def retry(self, build_id: int) -> dict:
        """Once more for a job Mas could not start; one that ran is run again from GitHub."""
        row = self.db.get_build(build_id)
        if row is None:
            raise BuildsError("unknown build")
        if row["status"] not in ("error", "cancelled") or row["started_at"]:
            raise BuildsError("this job ran: use “Re-run jobs” on GitHub")
        self.db.update_build(build_id, status="queued", attempts=0, next_at=0, note=None, server=None, runner=None,
                             runner_id=None, launched_at=None, finished_at=None, log=None, result=None)
        self.wake.set()
        return self.view(self.db.get_build(build_id))

    def _clear_cache(self, repo: str | None = None) -> int:
        removed = 0
        for server_id in [0, *(s["id"] for s in self.db.list_cluster_servers())]:
            try:
                done = self._on(server_id, "clear_caches", repo=repo)
                removed += done if isinstance(done, int) else int((done or {}).get("removed") or 0)
            except (BuildError, TypeError, ValueError) as exc:
                log.warning("build caches: %s", exc)
        return removed

    def clear_cache(self) -> int:
        return self._clear_cache()

    def view(self, row: dict, names: dict[int, str] | None = None) -> dict:
        names = names if names is not None else self._names()
        out = {k: row[k] for k in ("id", "repo", "run_id", "name", "workflow", "branch", "sha", "url", "status", "note",
                                   "created_at", "started_at", "finished_at")}
        return out | {"server": names.get(row["server"]) if row["server"] is not None else None,
                      "labels": json.loads(row["labels"]), "has_log": bool(row["log"]),
                      "can_retry": row["status"] in ("error", "cancelled") and not row["started_at"]}

    def _names(self) -> dict[int, str]:
        return {0: self.cluster.name(), **{s["id"]: s["name"] for s in self.db.list_cluster_servers()}}

    def history(self, limit: int = 50) -> list[dict]:
        names = self._names()
        return [self.view(r, names) for r in self.db.list_builds(limit)]

    def overview(self) -> dict:
        return {"active": self.active(), "settings": self.settings(), "repos": sorted(self.repos(), key=str.lower),
                "builds": self.history()}

    def setup(self, fresh: bool = False) -> dict:
        """What is missing between this GitHub App and a first build, with the page of GitHub that changes it."""
        if self._setup and not fresh and time.monotonic() - self._setup[0] < 60:
            return self._setup[1]
        out: dict = {"connected": False, "error": None, "missing": [], "event": False, "app_url": None, "accept": []}
        gh = self.github()
        if gh is not None:
            out["connected"] = True
            try:
                app = gh.app_info()
                owner, slug = app.get("owner") or {}, app.get("slug")
                base = f"https://github.com/organizations/{owner.get('login')}" if owner.get("type") == "Organization" \
                    else "https://github.com"
                out["app_url"] = f"{base}/settings/apps/{slug}/permissions"
                out["missing"] = self._lacks(app.get("permissions"))
                out["event"] = "workflow_job" in (app.get("events") or [])
                if not out["missing"]:
                    out["accept"] = [{"account": (i.get("account") or {}).get("login"), "url": i.get("html_url")}
                                     for i in gh.installations() if self._lacks(i.get("permissions"))
                                     and str(i.get("html_url") or "").startswith("https://github.com/")]
            except (GitHubError, AttributeError, TypeError) as exc:
                out["error"] = str(exc)
        self._setup = (time.monotonic(), out)
        return out

    @staticmethod
    def _lacks(granted: Any) -> list[str]:
        granted, rank = granted if isinstance(granted, dict) else {}, {"read": 1, "write": 2, "admin": 3}
        return [k for k, v in NEEDED.items() if rank.get(granted.get(k), 0) < rank[v]]
