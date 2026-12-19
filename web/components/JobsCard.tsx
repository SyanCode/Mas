"use client";

import { useCallback, useEffect, useState } from "react";
import { Badge, Button, Card, ErrorText, Input, Label } from "@/components/ui";
import { api, ApiError, timeAgo } from "@/lib/api";
import { msg, useT } from "@/lib/i18n";

interface Job {
  id?: string; name: string; schedule: string; command: string; enabled: boolean; timeout_min: number;
  next_at?: number | null; running_since?: number | null;
}
interface Run {
  job: string; name: string; trigger: string; started_at: number; duration_s: number;
  exit_code: number | null; ok: boolean; skipped?: boolean; output: string;
}
interface JobsInfo { jobs: Job[]; runs: Run[] }

const PRESETS: [string, string][] = [
  ["@hourly", msg("every hour")], ["*/15 * * * *", msg("every 15 minutes")], ["0 3 * * *", msg("every night at 3:00")],
  ["0 8 * * 1", msg("every Monday at 8:00")], ["0 0 1 * *", msg("the 1st of each month")],
];

const EMPTY: Job = { name: "", schedule: "0 3 * * *", command: "", enabled: true, timeout_min: 30 };

const iso = (ts: number) => new Date(ts * 1000).toISOString();

function when(ts: number): string {
  return new Date(ts * 1000).toLocaleString(undefined, { weekday: "short", day: "numeric", month: "short", hour: "2-digit", minute: "2-digit" });
}

export function JobsCard({ appId }: { appId: string }) {
  const t = useT();
  const url = `/apps/${encodeURIComponent(appId)}/jobs`;
  const [info, setInfo] = useState<JobsInfo | null>(null);
  const [hidden, setHidden] = useState(false);
  const [edit, setEdit] = useState<{ index: number; job: Job } | null>(null);
  const [open, setOpen] = useState<number | null>(null);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");

  const load = useCallback(() => {
    api<JobsInfo>(url).then(setInfo).catch((e) => { if ((e as ApiError).status === 400) setHidden(true); });
  }, [url]);
  useEffect(() => { load(); }, [load]);
  useEffect(() => {  // follow a run that is going on
    if (!info?.jobs.some((j) => j.running_since)) return;
    const id = setInterval(load, 3000);
    return () => clearInterval(id);
  }, [info, load]);

  async function save(jobs: Job[]) {
    setError("");
    try {
      setInfo(await api<JobsInfo>(url, { method: "PUT", body: { jobs: jobs.map(({ next_at: _n, running_since: _r, ...j }) => j) } }));
      setEdit(null);
    } catch (e) {
      setError((e as ApiError).detail);
    }
  }

  async function run(job: Job) {
    setError("");
    setNotice("");
    try {
      await api(`${url}/${job.id}/run`, { method: "POST" });
      setNotice(t("{name} started.", { name: job.name }));
      setTimeout(load, 800);
    } catch (e) {
      setError((e as ApiError).detail);
    }
  }

  if (hidden || !info) return null;
  const jobs = info.jobs;
  const lastOf = (id?: string) => info.runs.find((r) => r.job === id);

  return (
    <Card title={t("Scheduled jobs")} actions={jobs.length ? <Badge tone="sky">{jobs.filter((j) => j.enabled).length}/{jobs.length}</Badge> : <Badge>{t("none")}</Badge>}>
      <div className="space-y-3 text-sm">
        <p className="text-zinc-600 dark:text-zinc-400">
          {t("Commands run on a schedule as this app, in its live release, with its variables (server time). A job still running is not started twice; a failure is sent to the site's notifications.")}
        </p>
        {jobs.length > 0 && (
          <ul className="divide-y divide-zinc-200 rounded-md border border-zinc-200 dark:divide-white/10 dark:border-white/10">
            {jobs.map((job, i) => {
              const last = lastOf(job.id);
              return (
                <li key={job.id ?? i} className="space-y-1 p-3">
                  <div className="flex flex-wrap items-center gap-2">
                    <span className="font-medium">{job.name}</span>
                    <code className="mono rounded bg-zinc-100 px-1.5 text-xs dark:bg-white/5">{job.schedule}</code>
                    {!job.enabled && <Badge>{t("paused")}</Badge>}
                    {job.running_since ? <Badge tone="amber">{t("running")}</Badge>
                      : last ? (last.skipped ? <Badge>{t("skipped")}</Badge>
                        : <Badge tone={last.ok ? "emerald" : "red"}>{last.ok ? t("ok") : last.exit_code === 124 ? t("time limit") : t("failed")}</Badge>) : null}
                    <span className="ml-auto flex gap-2">
                      <Button onClick={() => run(job)} disabled={!!job.running_since}>{t("Run now")}</Button>
                      <Button onClick={() => setEdit({ index: i, job: { ...job } })}>{t("Edit")}</Button>
                    </span>
                  </div>
                  <code className="mono block truncate text-xs text-zinc-500">$ {job.command}</code>
                  <div className="text-xs text-zinc-500">
                    {job.enabled && job.next_at ? t("Next run: {when}", { when: when(job.next_at) }) : null}
                    {last ? ` · ${t("last run {ago}, {s} s", { ago: timeAgo(iso(last.started_at)), s: last.duration_s })}` : ""}
                  </div>
                </li>
              );
            })}
          </ul>
        )}

        {edit ? (
          <div className="space-y-3 rounded-md border border-zinc-200 p-3 dark:border-white/10">
            <Label title={t("Name")}><Input value={edit.job.name} onChange={(e) => setEdit({ ...edit, job: { ...edit.job, name: e.target.value } })} placeholder={t("Nightly report")} /></Label>
            <Label title={t("Command")} hint={t("One line, run with sh in the app's folder, for example npm run cron or .venv/bin/python manage.py clearsessions")}>
              <Input value={edit.job.command} onChange={(e) => setEdit({ ...edit, job: { ...edit.job, command: e.target.value } })} className="mono text-xs" placeholder="npm run cron" />
            </Label>
            <Label title={t("Schedule")} hint={t("Five fields: minute hour day month weekday (cron), or @hourly, @daily, @weekly, @monthly")}>
              <Input value={edit.job.schedule} onChange={(e) => setEdit({ ...edit, job: { ...edit.job, schedule: e.target.value } })} className="mono text-xs" />
            </Label>
            <div className="flex flex-wrap gap-1.5">
              {PRESETS.map(([value, label]) => (
                <button key={value} type="button" onClick={() => setEdit({ ...edit, job: { ...edit.job, schedule: value } })}
                  className={`rounded-full border px-2 py-0.5 text-xs ${edit.job.schedule === value ? "border-indigo-400 bg-indigo-50 dark:bg-indigo-500/10" : "border-zinc-300 dark:border-white/10"}`}>
                  {t(label)}
                </button>
              ))}
            </div>
            <Label title={t("Time limit (minutes)")}>
              <Input type="number" min={1} max={1440} value={edit.job.timeout_min} onChange={(e) => setEdit({ ...edit, job: { ...edit.job, timeout_min: Number(e.target.value) || 1 } })} />
            </Label>
            <label className="flex items-center gap-2">
              <input type="checkbox" checked={edit.job.enabled} onChange={(e) => setEdit({ ...edit, job: { ...edit.job, enabled: e.target.checked } })} />
              {t("Enabled")}
            </label>
            <div className="flex flex-wrap gap-2">
              <Button variant="primary" onClick={() => save(edit.index < 0 ? [...jobs, edit.job] : jobs.map((j, i) => (i === edit.index ? edit.job : j)))}>{t("Save")}</Button>
              {edit.index >= 0 && <Button onClick={() => save(jobs.filter((_, i) => i !== edit.index))}>{t("Delete")}</Button>}
              <Button onClick={() => { setEdit(null); setError(""); }}>{t("Cancel")}</Button>
            </div>
          </div>
        ) : (
          <Button onClick={() => setEdit({ index: -1, job: { ...EMPTY } })}>{t("Add a job")}</Button>
        )}

        <ErrorText>{error}</ErrorText>
        {notice && <p className="text-emerald-700 dark:text-emerald-400">{notice}</p>}

        {info.runs.length > 0 && (
          <div className="space-y-1">
            <p className="font-medium">{t("Recent runs")}</p>
            <ul className="space-y-1">
              {info.runs.slice(0, 10).map((r, i) => (
                <li key={`${r.started_at}-${i}`}>
                  <button type="button" className="flex w-full items-center gap-2 text-left text-xs" onClick={() => setOpen(open === i ? null : i)}>
                    <span className={`h-2 w-2 rounded-full ${r.skipped ? "bg-zinc-400" : r.ok ? "bg-emerald-500" : "bg-red-500"}`} />
                    <span className="font-medium">{r.name}</span>
                    <span className="text-zinc-500">{timeAgo(iso(r.started_at))} · {r.duration_s} s · {r.trigger === "schedule" ? t("scheduled") : t("by hand")}</span>
                    {!r.ok && !r.skipped && <span className="text-red-600">{r.exit_code === null ? t("could not start") : t("exit code {n}", { n: r.exit_code })}</span>}
                  </button>
                  {open === i && <pre className="mono mt-1 max-h-64 overflow-auto rounded bg-zinc-950 p-2 text-[11px] text-zinc-100">{r.output || t("(no output)")}</pre>}
                </li>
              ))}
            </ul>
          </div>
        )}
      </div>
    </Card>
  );
}
