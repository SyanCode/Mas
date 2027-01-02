"use client";

import { useCallback, useEffect, useState } from "react";
import { RepoPicker } from "@/components/RepoPicker";
import { Shell, useSession } from "@/components/Shell";
import {
  Badge, Button, Card, ConfirmDialog, CopyCode, EmptyState, ErrorText, Input, Label, Notice, PageHeader, Select, Spinner, StatusDot, Terminal,
} from "@/components/ui";
import { api, ApiError, timeAgo, type Repo } from "@/lib/api";
import { RECIPES, recipe } from "@/lib/buildRecipes";
import { msg, useT } from "@/lib/i18n";

interface Build {
  id: number; repo: string; name: string | null; workflow: string | null; branch: string | null; sha: string | null; url: string | null;
  status: "queued" | "starting" | "running" | "success" | "failure" | "cancelled" | "error"; note: string | null; server: string | null;
  created_at: number; started_at: number | null; finished_at: number | null; has_log: boolean; can_retry: boolean;
}
interface Conf { enabled: boolean; concurrency: number; memory_mb: number; cpus: number; timeout_min: number; cache: boolean; packages: string[]; skip: number[] }
interface Overview { active: boolean; settings: Conf; repos: string[]; builds: Build[] }
interface BuildServer {
  id: number; name: string; label: string; allowed: boolean; ok: boolean; problem: string | null; image: string | null; image_error?: string | null;
  arch?: string; cpus?: number; available_mb?: number; free_gb?: number;
}
interface Setup { connected: boolean; error: string | null; missing: string[]; event: boolean; app_url: string | null; accept: { account: string; url: string }[] }

/** Notes the server writes as they are: listed here for the translations. */
const NOTES = [
  msg("waiting for a build to finish"),
  msg("no server is allowed to build"),
  msg("the GitHub App lacks a permission: see the setup at the top of the Builds page"),
  msg("GitHub gave it no job"),
  msg("cancelled in Mas"),
  msg("cancelled in Mas: the job still waits on GitHub, cancel it there too"),
  msg("cancelled on GitHub before it started"),
  msg("no longer waiting on GitHub"),
  msg("builds need Docker on this server"),
  msg("Docker is not running on this server"),
];

const ALIVE = ["queued", "starting", "running"];
const DOTS: Record<Build["status"], string> = {
  queued: "queued", starting: "building", running: "building", success: "live", failure: "failed", error: "failed", cancelled: "superseded",
};
const link = "text-indigo-600 hover:underline dark:text-indigo-400";

function duration(b: Build): string {
  if (!b.started_at) return "";
  const s = Math.max(0, Math.round((b.finished_at ?? Date.now() / 1000) - b.started_at));
  return s < 60 ? `${s} s` : `${Math.floor(s / 60)} min ${String(s % 60).padStart(2, "0")}`;
}

/** What GitHub still has to be told, in the order to do it. Nothing once all is set. */
function SetupCard({ setup, onCheck, busy }: { setup: Setup; onCheck: () => void; busy: boolean }) {
  const t = useT();
  const permission: Record<string, string> = { administration: t("Administration: read and write"), actions: t("Actions: read-only") };
  if (setup.connected && !setup.error && !setup.missing.length && !setup.accept.length && setup.event) return null;
  return (
    <Card title={t("Link with GitHub")} actions={<Button disabled={busy} onClick={onCheck}>{busy && <Spinner />}{t("Check again")}</Button>}>
      <div className="space-y-3 text-sm">
        {!setup.connected && <p>{t("Connect the GitHub App first:")} <a className={link} href="/settings/">{t("Settings")}</a></p>}
        <ErrorText>{setup.error}</ErrorText>
        {setup.missing.length > 0 && (
          <>
            <p>{t("The GitHub App needs these repository permissions to register a runner:")}</p>
            <ul className="list-disc space-y-1 pl-5">{setup.missing.map((m) => <li key={m}>{permission[m] ?? m}</li>)}</ul>
            <p className="text-zinc-500">{t("Administration also allows deleting repositories. Mas only uses it for runners, with a key made for each build and revoked at once; its other features never receive it.")}</p>
          </>
        )}
        {setup.connected && !setup.event && !setup.error && (
          <p>{setup.missing.length > 0
            ? t("On the same page, tick the “Workflow job” event so that builds start at once.")
            : t("Optional: tick the “Workflow job” event of the GitHub App. Without it, a build starts within a minute instead of at once.")}</p>
        )}
        {(setup.missing.length > 0 || !setup.event) && setup.app_url && (
          <a className={link} href={setup.app_url} target="_blank" rel="noreferrer">{t("Open the permissions of the GitHub App")}</a>
        )}
        {setup.accept.length > 0 && (
          <>
            <p>{t("GitHub waits for you to accept the new permissions:")}</p>
            <ul className="space-y-1">{setup.accept.map((a) => <li key={a.url}><a className={link} href={a.url} target="_blank" rel="noreferrer">{a.account}</a></li>)}</ul>
          </>
        )}
      </div>
    </Card>
  );
}

function BuildRow({ build, admin, onAct }: { build: Build; admin: boolean; onAct: (b: Build, what: "cancel" | "retry") => void }) {
  const t = useT();
  const [log, setLog] = useState<string | null>(null);
  const label: Record<Build["status"], string> = {
    queued: t("Queued"), starting: t("Starting"), running: t("Build running"), success: t("Succeeded"), failure: t("Failed"),
    cancelled: t("Build cancelled"), error: t("Error"),
  };
  const title = build.name ?? `#${build.id}`;
  return (
    <li className="px-4 py-3 sm:px-5">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div className="min-w-0 flex-1">
          <div className="flex items-center gap-2 text-sm">
            <StatusDot status={DOTS[build.status]} size="sm" />
            {build.url ? <a className="truncate font-medium hover:underline" href={build.url} target="_blank" rel="noreferrer">{title}</a>
              : <span className="truncate font-medium">{title}</span>}
            <span className="shrink-0 text-xs text-zinc-500">{label[build.status]}</span>
          </div>
          <div className="mt-0.5 truncate text-xs text-zinc-500">
            {[build.repo, build.branch, build.server, duration(build), timeAgo(new Date(build.created_at * 1000).toISOString())].filter(Boolean).join(" · ")}
          </div>
          {build.note && <div className={`mt-1 break-words text-xs ${build.status === "error" ? "text-rose-600 dark:text-rose-300" : "text-zinc-500"}`}>{NOTES.includes(build.note) ? t(build.note) : build.note}</div>}
        </div>
        <div className="flex items-center gap-2">
          {build.has_log && (
            <Button onClick={async () => setLog(log === null ? (await api<{ log: string }>(`/builds/${build.id}/log`).catch(() => ({ log: "" }))).log : null)}>
              {log === null ? t("Runner log") : t("Hide")}
            </Button>
          )}
          {admin && build.can_retry && <Button onClick={() => onAct(build, "retry")}>{t("Try again")}</Button>}
          {admin && ALIVE.includes(build.status) && <Button onClick={() => onAct(build, "cancel")}>{t("Cancel")}</Button>}
        </div>
      </div>
      {log !== null && <Terminal className="mt-3"><pre className="mono max-h-64 overflow-auto whitespace-pre-wrap break-words p-3 text-xs text-zinc-300">{log}</pre></Terminal>}
    </li>
  );
}

function ServersCard({ servers, conf, admin, onToggle }: { servers: BuildServer[] | null; conf: Conf; admin: boolean; onToggle: (id: number) => void }) {
  const t = useT();
  return (
    <Card title={t("Where builds run")} padded={false}>
      <ul className="divide-y divide-zinc-100 dark:divide-white/[0.05]">
        {!servers && <li className="p-5 text-sm text-zinc-500"><Spinner /></li>}
        {servers?.map((s) => (
          <li key={s.id} className="px-4 py-3 text-sm sm:px-5">
            <label className="flex items-start gap-3">
              <input type="checkbox" className="mt-0.5" disabled={!admin} checked={!conf.skip.includes(s.id)} onChange={() => onToggle(s.id)} />
              <span className="min-w-0 flex-1">
                <span className="flex flex-wrap items-center gap-2">
                  <span className="font-medium">{s.name}</span>
                  {s.ok ? (s.image === "ready" ? <Badge tone="emerald">{t("Ready")}</Badge>
                    : s.image === "building" ? <Badge tone="amber">{t("Preparing the tools")}</Badge>
                      : s.image === "failed" ? <Badge tone="red">{t("Error")}</Badge> : <Badge>{t("Prepared at the first build")}</Badge>)
                    : <Badge tone="red">{t("Unavailable")}</Badge>}
                </span>
                {s.ok && <span className="mt-0.5 block text-xs text-zinc-500">
                  {[s.arch, s.cpus && t("{n} CPUs", { n: s.cpus }), s.available_mb && t("{n} GB of memory free", { n: (s.available_mb / 1024).toFixed(1) }),
                    s.free_gb && t("{n} GB of disk free", { n: Math.round(s.free_gb) })].filter(Boolean).join(" · ")}
                </span>}
                {(s.problem || s.image_error) && <span className="mt-1 block break-words text-xs text-rose-600 dark:text-rose-300">{t(s.problem ?? s.image_error ?? "")}</span>}
                <span className="mono mt-1 block text-xs text-zinc-500">{s.label}</span>
              </span>
            </label>
          </li>
        ))}
      </ul>
    </Card>
  );
}

function LimitsCard({ conf, admin, onSave, onClear }: { conf: Conf; admin: boolean; onSave: (c: Partial<Conf>) => Promise<boolean>; onClear: () => void }) {
  const t = useT();
  const [form, setForm] = useState({ concurrency: conf.concurrency, memory: conf.memory_mb / 1024, cpus: conf.cpus, timeout: conf.timeout_min,
    cache: conf.cache, packages: conf.packages.join(" ") });
  const [saving, setSaving] = useState(false);
  const number = (key: "concurrency" | "memory" | "cpus" | "timeout", min: number) => (
    <Input type="number" min={min} disabled={!admin} value={form[key]} onChange={(e) => setForm({ ...form, [key]: Number(e.target.value) })} />
  );
  async function save() {
    setSaving(true);
    await onSave({ concurrency: form.concurrency, memory_mb: Math.round(form.memory * 1024), cpus: form.cpus, timeout_min: form.timeout,
      cache: form.cache, packages: form.packages.split(/[\s,]+/).filter(Boolean) });
    setSaving(false);
  }
  return (
    <Card title={t("Limits of a build")}>
      <div className="space-y-4 text-sm">
        <div className="grid grid-cols-2 gap-3">
          <Label title={t("Memory (GB)")}>{number("memory", 1)}</Label>
          <Label title={t("CPUs (0: half of them)")}>{number("cpus", 0)}</Label>
          <Label title={t("At once, per server")}>{number("concurrency", 1)}</Label>
          <Label title={t("Stopped after (minutes)")}>{number("timeout", 5)}</Label>
        </div>
        <Label title={t("More Ubuntu packages")} hint={t("Installed once for every build, e.g. libgtk-3-dev. Compilers, git, gh, zip and Python are there already.")}>
          <Input disabled={!admin} value={form.packages} onChange={(e) => setForm({ ...form, packages: e.target.value })} />
        </Label>
        <label className="flex items-start gap-2">
          <input type="checkbox" className="mt-0.5" disabled={!admin} checked={form.cache} onChange={(e) => setForm({ ...form, cache: e.target.checked })} />
          <span>{t("Keep downloads between two builds of the same repository (npm, Gradle, pip, Go…)")}</span>
        </label>
        {admin && <div className="flex flex-wrap gap-2">
          <Button variant="primary" disabled={saving} onClick={save}>{saving && <Spinner />}{t("Save")}</Button>
          <Button onClick={onClear}>{t("Empty the caches")}</Button>
        </div>}
      </div>
    </Card>
  );
}

function Builds() {
  const t = useT();
  const admin = useSession()?.role === "admin";
  const [data, setData] = useState<Overview | null>(null);
  const [servers, setServers] = useState<BuildServer[] | null>(null);
  const [setup, setSetup] = useState<Setup | null>(null);
  const [repos, setRepos] = useState<Repo[] | null>(null);
  const [picking, setPicking] = useState(false);
  const [kind, setKind] = useState("node");
  const [target, setTarget] = useState("mas");
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  const [checking, setChecking] = useState(false);
  const [removing, setRemoving] = useState<string | null>(null);

  const load = useCallback(() => api<Overview>("/builds").then(setData).catch((e) => setError((e as ApiError).detail)), []);
  const loadServers = useCallback(() => api<BuildServer[]>("/builds/servers").then(setServers).catch(() => {}), []);
  const check = useCallback(async (fresh: boolean) => {
    setChecking(true);
    await api<Setup>(`/builds/setup${fresh ? "?fresh=true" : ""}`).then(setSetup).catch(() => {});
    setChecking(false);
  }, []);
  const busy = data?.builds.some((b) => ALIVE.includes(b.status)) ?? false;
  useEffect(() => { load(); loadServers(); check(false); }, [load, loadServers, check]);
  useEffect(() => {
    const fast = setInterval(load, busy ? 3000 : 10000);
    const slow = setInterval(loadServers, 20000);
    return () => { clearInterval(fast); clearInterval(slow); };
  }, [load, loadServers, busy]);

  async function run(fn: () => Promise<unknown>): Promise<boolean> {
    setError("");
    setNotice("");
    try {
      await fn();
      await load();
      return true;
    } catch (e) {
      setError((e as ApiError).detail);
      return false;
    }
  }
  const save = async (changes: Partial<Conf>) => {
    const ok = await run(() => api("/builds/settings", { method: "PUT", body: changes }));
    if (ok) loadServers();
    return ok;
  };
  const setRepo = (repo: string, enabled: boolean) => run(() => api("/builds/repos", { method: "PUT", body: { repo, enabled } }));
  function choose() {
    setPicking(!picking);
    if (!repos) api<Repo[]>("/github/repos").then((r) => setRepos(r.filter((x) => x.private && !x.archived))).catch((e) => setError((e as ApiError).detail));
  }

  if (!data) return <><PageHeader eyebrow={t("Server")} title={t("Builds")} /><ErrorText>{error}</ErrorText>{!error && <div className="glass shimmer h-40 rounded-2xl" />}</>;
  const conf = data.settings;
  return (
    <>
      <PageHeader eyebrow={t("Server")} title={t("Builds")}
        subtitle={t("GitHub Actions jobs run on your servers, without using your GitHub minutes. Logs and releases stay on GitHub.")}
        actions={admin && data.active && (
          <Button variant={conf.enabled ? "secondary" : "primary"} onClick={() => save({ enabled: !conf.enabled })}>{conf.enabled ? t("Turn builds off") : t("Turn builds on")}</Button>
        )} />
      <div className="mb-6 space-y-3 empty:hidden">
        <ErrorText>{error}</ErrorText>
        <Notice>{notice}</Notice>
        {!data.active && <ErrorText>{t("Another server drives this one: builds are set up there.")}</ErrorText>}
      </div>
      <div className="grid gap-6 lg:grid-cols-3">
        <div className="min-w-0 space-y-6 lg:col-span-2">
          {setup && <SetupCard setup={setup} busy={checking} onCheck={() => check(true)} />}

          <Card title={t("Repositories that build here")} actions={admin && <Button onClick={choose}>{picking ? t("Close") : t("Choose")}</Button>}>
            <div className="space-y-4 text-sm">
              {!data.repos.length && !picking && <p className="text-zinc-500">{t("None yet. Only private repositories: a public one would let strangers run code here, and GitHub builds it for free.")}</p>}
              {data.repos.length > 0 && (
                <ul className="space-y-2">
                  {data.repos.map((r) => (
                    <li key={r} className="flex items-center justify-between gap-3">
                      <span className="mono truncate text-xs">{r}</span>
                      {admin && <Button onClick={() => setRemoving(r)}>{t("Remove")}</Button>}
                    </li>
                  ))}
                </ul>
              )}
              {picking && <RepoPicker repos={repos} selected={data.repos} onToggle={(r) => (data.repos.includes(r.full_name) ? setRemoving(r.full_name) : setRepo(r.full_name, true))}
                empty={t("No private repository: give the GitHub App access to one.")} />}
            </div>
          </Card>

          {data.builds.length === 0
            ? <EmptyState title={t("No build yet")}>{t("Push a tag in a repository turned on, with the workflow file below.")}</EmptyState>
            : <Card title={t("Latest builds")} padded={false}>
              <ul className="divide-y divide-zinc-100 dark:divide-white/[0.05]">
                {data.builds.map((b) => <BuildRow key={b.id} build={b} admin={admin} onAct={(x, what) => run(() => api(`/builds/${x.id}/${what}`, { method: "POST" }))} />)}
              </ul>
            </Card>}

          <Card title={t("Workflow file")}>
            <div className="space-y-4 text-sm">
              <p className="text-zinc-600 dark:text-zinc-400">{t("Save it as .github/workflows/release.yml. In a workflow you already have, only the runs-on line changes.")}</p>
              <div className="grid gap-3 sm:grid-cols-2">
                <Label title={t("Project")}>
                  <Select value={kind} onChange={(e) => setKind(e.target.value)}>{RECIPES.map(([id, name]) => <option key={id} value={id}>{name}</option>)}</Select>
                </Label>
                <Label title={t("Server")}>
                  <Select value={target} onChange={(e) => setTarget(e.target.value)}>
                    <option value="mas">{t("The first one with room")}</option>
                    {servers?.map((s) => <option key={s.id} value={s.label}>{s.name}</option>)}
                  </Select>
                </Label>
              </div>
              <CopyCode text={recipe(kind, target)} />
              <p className="text-xs text-zinc-500">{t("Linux only, without Docker inside: jobs with “container:”, “services:” or a Docker action, and macOS or Windows runners, stay on GitHub.")}</p>
            </div>
          </Card>
        </div>
        <div className="min-w-0 space-y-6">
          <ServersCard servers={servers} conf={conf} admin={admin}
            onToggle={(id) => save({ skip: conf.skip.includes(id) ? conf.skip.filter((x) => x !== id) : [...conf.skip, id] })} />
          <LimitsCard conf={conf} admin={admin} onSave={save}
            onClear={() => run(async () => { const r = await api<{ removed: number }>("/builds/cache/clear", { method: "POST" }); setNotice(t("{n} cache(s) emptied.", { n: r.removed })); })} />
        </div>
      </div>
      <ConfirmDialog open={removing !== null} title={t("Stop building {repo} here?", { repo: removing ?? "" })} danger
        message={t("Its builds under way are cancelled and its cache is deleted. Workflows that ask for Mas will wait until you turn it on again.")}
        confirmLabel={t("Remove")} onCancel={() => setRemoving(null)}
        onConfirm={() => { const r = removing; setRemoving(null); if (r) setRepo(r, false); }} />
    </>
  );
}

export default function BuildsPage() {
  return <Shell><Builds /></Shell>;
}
