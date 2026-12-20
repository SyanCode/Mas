"""Scheduled jobs of an app: a command run on a schedule (``0 3 * * *``, ``@hourly``), like cron.

Each job runs as the app's own user, in its current release, with its variables (and the project's), exactly as the
app itself would: ``runuser -u mas-<app> -- sh -c <command>``. Mas runs them from its own clock, the same way on
systemd and OpenRC, so nothing is written to crontabs or timer units. A job still running when its next turn
comes is not started twice. The last runs are kept with the end of their output (the app's variables hidden),
and a failure is sent to the site's notifications (event ``deploy_failed``: things that broke on the site).

Schedules use the server's local time, five fields: minute hour day-of-month month day-of-week, each ``*``, a
number, a range ``1-5``, a list ``1,15`` or a step ``*/10``; or one of @hourly @daily @weekly @monthly @yearly.
"""

from __future__ import annotations

import json
import logging
import re
import secrets
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass

from mas import redact
from mas.db import Database

log = logging.getLogger("mas.jobs")

MAX_JOBS = 20
MAX_RUNS = 30  # kept per app
TAIL_LINES = 60
TAIL_CHARS = 8000
DEFAULT_TIMEOUT = 30  # minutes
CATCH_UP = 10  # minutes a late clock tick still starts the missed jobs of
MAX_TIMEOUT = 24 * 60
SETTING = "jobs:{}"
RUNS_SETTING = "jobs:runs:{}"
ID_RE = re.compile(r"^[a-z0-9]{8}$")
CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")

ALIASES = {"@yearly": "0 0 1 1 *", "@annually": "0 0 1 1 *", "@monthly": "0 0 1 * *", "@weekly": "0 0 * * 0",
           "@daily": "0 0 * * *", "@midnight": "0 0 * * *", "@hourly": "0 * * * *"}
FIELDS = (("minute", 0, 59), ("hour", 0, 23), ("day of month", 1, 31), ("month", 1, 12), ("day of week", 0, 7))


class JobError(Exception):
    pass


@dataclass(frozen=True)
class Schedule:
    minutes: frozenset[int]
    hours: frozenset[int]
    days: frozenset[int]
    months: frozenset[int]
    weekdays: frozenset[int]  # 0 = Sunday (7 is folded into 0)
    any_day: bool  # day of month was *
    any_weekday: bool  # day of week was *

    def matches(self, t: time.struct_time) -> bool:
        if t.tm_min not in self.minutes or t.tm_hour not in self.hours or t.tm_mon not in self.months:
            return False
        weekday = (t.tm_wday + 1) % 7  # struct_time: Monday = 0
        day_ok, weekday_ok = t.tm_mday in self.days, weekday in self.weekdays
        if self.any_day or self.any_weekday:  # cron: both restricted means either one
            return day_ok and weekday_ok
        return day_ok or weekday_ok


def _field(text: str, name: str, low: int, high: int) -> frozenset[int]:
    out: set[int] = set()
    for part in text.split(","):
        rng, _, step_text = part.partition("/")
        try:
            step = int(step_text) if step_text else 1
            if rng == "*":
                start, end = low, high
            elif "-" in rng:
                a, _, b = rng.partition("-")
                start, end = int(a), int(b)
            else:
                start = int(rng)
                end = high if step_text else start
        except ValueError:
            raise JobError(f"schedule: {part!r} is not valid for the {name}") from None
        if step < 1 or not low <= start <= end <= high:
            raise JobError(f"schedule: {part!r} is out of range for the {name} ({low}-{high})")
        out.update(range(start, end + 1, step))
    return frozenset(out)


def parse_schedule(text: str) -> Schedule:
    expr = ALIASES.get(str(text).strip().lower(), str(text).strip())
    parts = expr.split()
    if len(parts) != 5:
        raise JobError("schedule: five fields (minute hour day month weekday) such as 0 3 * * *, or @daily")
    values = [_field(p, name, low, high) for p, (name, low, high) in zip(parts, FIELDS)]
    weekdays = frozenset(d % 7 for d in values[4])
    return Schedule(values[0], values[1], values[2], values[3], weekdays, parts[2] == "*", parts[4] == "*")


def next_run(schedule: Schedule, after: float, horizon_days: int = 400) -> float | None:
    """The next minute (epoch seconds, local time) the schedule fires, strictly after ``after``."""
    t = (int(after) // 60 + 1) * 60
    end = t + horizon_days * 86400
    while t < end:
        lt = time.localtime(t)
        if lt.tm_mon not in schedule.months:  # jump to the next month
            t = int(time.mktime((lt.tm_year + (lt.tm_mon == 12), lt.tm_mon % 12 + 1, 1, 0, 0, 0, 0, 0, -1)))
            continue
        if schedule.matches(lt):
            return float(t)
        if lt.tm_hour not in schedule.hours:  # jump to the next hour
            t = (t // 3600 + 1) * 3600
            continue
        t += 60
    return None


def check_job(raw: dict) -> dict:
    """One job from the dashboard, checked: the command ends up in ``sh -c`` as the app's user."""
    if not isinstance(raw, dict):
        raise JobError("a job is an object")
    name = str(raw.get("name") or "").strip()
    if not name or len(name) > 60 or CONTROL_RE.search(name):
        raise JobError("name: 1 to 60 characters on one line")
    command = str(raw.get("command") or "").strip()
    if not command or len(command) > 1000 or CONTROL_RE.search(command):
        raise JobError(f"{name}: the command is one line of at most 1000 characters")
    schedule = str(raw.get("schedule") or "").strip()
    parse_schedule(schedule)
    timeout = raw.get("timeout_min", DEFAULT_TIMEOUT)
    if isinstance(timeout, bool) or not isinstance(timeout, int) or not 1 <= timeout <= MAX_TIMEOUT:
        raise JobError(f"{name}: the time limit is 1 to {MAX_TIMEOUT} minutes")
    job_id = raw.get("id") if isinstance(raw.get("id"), str) and ID_RE.fullmatch(raw["id"]) else secrets.token_hex(4)
    return {"id": job_id, "name": name, "schedule": schedule, "command": command,
            "enabled": bool(raw.get("enabled", True)), "timeout_min": timeout}


class Jobs:
    """Owns the schedule; ``run_one`` is given by the deployer (it knows users, releases and variables)."""

    def __init__(self, db: Database, run_one: Callable[[dict, dict, Callable[[str], None], float], int | None],
                 on_failure: Callable[[dict, dict, dict], None] | None = None) -> None:
        self.db = db
        self.run_one = run_one  # (app, job, on_line, timeout_s) -> exit code (None: could not start)
        self.on_failure = on_failure
        self.running: dict[tuple[str, str], float] = {}
        self._lock = threading.Lock()
        self._last_minute = 0

    # -- stored jobs and runs ---------------------------------------------------------------------

    def jobs(self, app_id: str) -> list[dict]:
        try:
            raw = json.loads(self.db.get_setting(SETTING.format(app_id)) or "[]")
        except ValueError:
            return []
        return [j for j in raw if isinstance(j, dict) and isinstance(j.get("id"), str)] if isinstance(raw, list) else []

    def runs(self, app_id: str) -> list[dict]:
        try:
            raw = json.loads(self.db.get_setting(RUNS_SETTING.format(app_id)) or "[]")
        except ValueError:
            return []
        return raw if isinstance(raw, list) else []

    def set_jobs(self, app_id: str, wanted: list, actor: str) -> list[dict]:
        if not isinstance(wanted, list) or len(wanted) > MAX_JOBS:
            raise JobError(f"at most {MAX_JOBS} jobs per app")
        old = {j["id"]: j for j in self.jobs(app_id)}
        jobs = [check_job(raw) for raw in wanted]
        if len({j["id"] for j in jobs}) != len(jobs):
            raise JobError("two jobs have the same id")
        self.db.set_setting(SETTING.format(app_id), json.dumps(jobs) if jobs else None)
        changed = [j["name"] for j in jobs if old.get(j["id"]) != j]
        removed = [j["name"] for i, j in old.items() if i not in {x["id"] for x in jobs}]
        self.db.audit(actor, "jobs", True, service_id=app_id,
                      detail="; ".join(filter(None, [f"set: {', '.join(changed)}" if changed else "",
                                                     f"removed: {', '.join(removed)}" if removed else ""]))[:300]
                      or "unchanged")
        return jobs

    def forget(self, app_id: str) -> None:
        self.db.set_setting(SETTING.format(app_id), None)
        self.db.set_setting(RUNS_SETTING.format(app_id), None)

    def overview(self, app_id: str, now: float | None = None) -> dict:
        now = now or time.time()
        out = []
        for job in self.jobs(app_id):
            try:
                upcoming = next_run(parse_schedule(job["schedule"]), now) if job["enabled"] else None
            except JobError:
                upcoming = None
            out.append({**job, "next_at": upcoming, "running_since": self.running.get((app_id, job["id"]))})
        return {"jobs": out, "runs": list(reversed(self.runs(app_id)))}

    def _record(self, app_id: str, run: dict) -> None:
        with self._lock:
            runs = [*self.runs(app_id), run][-MAX_RUNS:]
            self.db.set_setting(RUNS_SETTING.format(app_id), json.dumps(runs))

    # -- running ----------------------------------------------------------------------------------

    def start(self, app: dict, job: dict, trigger: str) -> bool:
        """Run in the background; False when this job is still running."""
        key = (app["id"], job["id"])
        with self._lock:
            if key in self.running:
                return False
            self.running[key] = time.time()
        threading.Thread(target=self._run, args=(app, job, trigger), name=f"mas-job-{app['id']}",
                         daemon=True).start()
        return True

    def run_now(self, app: dict, job_id: str) -> dict:
        job = next((j for j in self.jobs(app["id"]) if j["id"] == job_id), None)
        if job is None:
            raise JobError("unknown job")
        if not self.start(app, job, "manual"):
            raise JobError(f"{job['name']} is still running")
        return job

    def _run(self, app: dict, job: dict, trigger: str) -> None:
        started = time.time()
        lines: list[str] = []

        def on_line(text: str) -> None:
            lines.append(text)
            if len(lines) > TAIL_LINES * 4:
                del lines[:-TAIL_LINES]

        try:
            rc = self.run_one(app, job, on_line, job["timeout_min"] * 60)
        except Exception as exc:  # noqa: BLE001 - a job must never take Mas down
            log.exception("job %s of %s", job["name"], app["id"])
            rc, lines = None, [*lines, f"[mas] {exc}"]
        finally:
            with self._lock:
                self.running.pop((app["id"], job["id"]), None)
        tail = redact.hide("\n".join(lines[-TAIL_LINES:]))[-TAIL_CHARS:]
        run = {"job": job["id"], "name": job["name"], "trigger": trigger, "started_at": started,
               "duration_s": round(time.time() - started, 1), "exit_code": rc, "ok": rc == 0, "output": tail}
        self._record(app["id"], run)
        if rc != 0 and self.on_failure is not None:
            try:
                self.on_failure(app, job, run)
            except Exception:  # noqa: BLE001
                log.exception("job failure not notified")

    def tick(self, apps: list[dict], now: float | None = None) -> list[str]:
        """Start the jobs due since the last call (called about every 15 s; each minute is handled once).

        A late call (a busy server, a slow database) still starts the jobs of the minutes it missed, up to
        ``CATCH_UP`` minutes back, each job once. Further back, or the clock set backwards, only the current minute
        counts: a job is never run for minutes from long ago, nor twice for the same one.
        """
        now = now or time.time()
        minute = int(now) // 60
        if minute <= self._last_minute:
            if self._last_minute - minute > CATCH_UP:  # the clock went back a long way: start over from now
                self._last_minute = minute
            return []
        first = minute if not self._last_minute or minute - self._last_minute > CATCH_UP else self._last_minute + 1
        self._last_minute = minute
        moments = [time.localtime(m * 60) for m in range(first, minute + 1)]
        started = []
        for app in apps:
            if app.get("mode") != "managed" or app.get("replica_of"):
                continue  # adopted folders have no release here; a copy's jobs run on its primary
            for job in self.jobs(app["id"]):
                try:
                    schedule = parse_schedule(job["schedule"])
                    due = job.get("enabled") and any(schedule.matches(lt) for lt in moments)
                except JobError:
                    continue
                if not due:
                    continue
                if self.start(app, job, "schedule"):
                    started.append(f"{app['id']}/{job['name']}")
                else:
                    self._record(app["id"], {"job": job["id"], "name": job["name"], "trigger": "schedule",
                                             "started_at": now, "duration_s": 0, "exit_code": None, "ok": False,
                                             "skipped": True, "output": "skipped: the previous run is still going"})
        return started
