"use client";

import { useCallback, useEffect, useState } from "react";
import { AddonsCard } from "@/components/AddonsCard";
import { StackFields, type StackValues } from "@/components/StackFields";
import { Button, Card, ConfirmDialog, CopyCode, ErrorText, Input, Spinner } from "@/components/ui";
import { api, ApiError, type StackTemplate } from "@/lib/api";
import { useT } from "@/lib/i18n";

interface Row { label: string; value: string; copy?: boolean; secret?: boolean; hidden?: boolean; link?: boolean }
interface StackInfo {
  template: StackTemplate;
  options: StackValues;
  ports: Record<string, number>;
  folder: string;
  rows: Row[];
  dns: { type: string; name: string; value: string }[];
  notes: { text: string; vars: Record<string, string> }[];
}

function Secret({ value }: { value: string }) {
  const t = useT();
  const [shown, setShown] = useState(false);
  return (
    <span className="flex items-center gap-2">
      <code className="mono truncate text-xs">{shown ? value : "•".repeat(16)}</code>
      <button className="text-xs text-zinc-500 hover:underline" onClick={() => setShown(!shown)}>{shown ? t("hide") : t("reveal")}</button>
      {shown && <button className="text-xs text-zinc-500 hover:underline" onClick={() => navigator.clipboard?.writeText(value)}>{t("Copy")}</button>}
    </span>
  );
}

function Action({ appId, action }: { appId: string; action: StackTemplate["actions"][number] }) {
  const t = useT();
  const [values, setValues] = useState<StackValues>({});
  const [busy, setBusy] = useState(false);
  const [output, setOutput] = useState("");
  const [error, setError] = useState("");

  async function run() {
    setBusy(true);
    setError("");
    setOutput("");
    try {
      const r = await api<{ output: string }>(`/apps/${encodeURIComponent(appId)}/stack/actions/${action.id}`, { method: "POST", body: { values } });
      setOutput(r.output);
      setValues({});
    } catch (e) {
      setError((e as ApiError).detail);
    } finally {
      setBusy(false);
    }
  }

  return (
    <details className="rounded-lg border border-zinc-200/80 p-3 dark:border-white/[0.06]">
      <summary className="cursor-pointer text-sm font-medium">{t(action.label)}</summary>
      <div className="mt-3 space-y-3">
        <StackFields fields={action.fields} values={values} onChange={setValues} />
        <ErrorText>{error}</ErrorText>
        {output && <CopyCode text={output} />}
        <Button onClick={run} disabled={busy}>{busy ? <Spinner /> : null}{t(action.label)}</Button>
      </div>
    </details>
  );
}

interface Backups {
  backups: { name: string; size: number; created_at: string; check: { ok: boolean; at: number; files: number; error: string | null } | null }[];
  job: { op: "backup" | "restore" | "verify"; running: boolean; error: string | null; result: string | null } | null;
  folder: string;
  keep: number;
}

/** The backups of a ready-made service (stack/backups) or of an app's kept folders (persistent/backups). */
export function BackupsCard({ appId, kind = "stack" }: { appId: string; kind?: "stack" | "kept" }) {
  const t = useT();
  const kept = kind === "kept";
  const base = `/apps/${encodeURIComponent(appId)}/${kept ? "persistent" : "stack"}/backups`;
  const [data, setData] = useState<Backups | null>(null);
  const [error, setError] = useState("");
  const [restoring, setRestoring] = useState<string | null>(null);
  const load = useCallback(() => {
    api<Backups>(base).then(setData).catch((e: ApiError) => setError(e.detail));
  }, [base]);
  useEffect(load, [load]);
  const running = !!data?.job?.running;
  useEffect(() => {
    if (!running) return;
    const timer = setInterval(load, 2000);
    return () => clearInterval(timer);
  }, [running, load]);

  async function start(path: string) {
    setError("");
    setRestoring(null);
    try {
      await api(`${base}${path}`, { method: "POST" });
      load();
    } catch (e) {
      setError((e as ApiError).detail);
    }
  }

  const title = kept ? t("Backups of the kept folders") : t("Backups");
  if (!data) return error ? <Card title={title}><ErrorText>{error}</ErrorText></Card> : null;
  const job = data.job;
  return (
    <Card title={title} actions={<Button disabled={running} onClick={() => start("")}>{running && job?.op === "backup" ? <Spinner /> : null}{t("Back up now")}</Button>}>
      <div className="space-y-3 text-sm">
        <p className="break-words text-xs text-zinc-500 [overflow-wrap:anywhere]">{kept
          ? t("Every night between 3 and 5 a.m. once the app is deployed, the last {n} kept in {folder}. The app is stopped during the copy only when a SQLite database is among its files.", { n: data.keep, folder: data.folder })
          : t("Every night between 3 and 5 a.m., the last {n} kept in {folder}. The service is stopped during the copy, a few seconds for most.", { n: data.keep, folder: data.folder })}</p>
        {job?.running && <p className="flex items-center gap-2 text-zinc-500"><Spinner /> {job.op === "backup" ? t("Backing up…") : job.op === "verify" ? t("Reading the backup back…") : t("Restoring…")}</p>}
        {job && !job.running && job.error && <ErrorText>{job.error}</ErrorText>}
        {job && !job.running && !job.error && job.result && <p className="text-xs text-emerald-600 dark:text-emerald-400">✓ {job.op === "backup" ? t("Backup done.") : job.op === "verify" ? t("This backup can be restored: every file was read back.") : kept ? t("Restored. The previous folder is kept in shared.before-restore.") : t("Restored. The previous data is kept in data.before-restore.")}</p>}
        <ErrorText>{error}</ErrorText>
        <ul className="space-y-1.5">
          {data.backups.map((b) => (
            <li key={b.name} className="flex items-center justify-between gap-2">
              <span className="min-w-0">
                <span className="block text-xs">{new Date(b.created_at).toLocaleString()}</span>
                <span className="mono block text-[11px] text-zinc-500">{b.size < 1048576 ? `${Math.max(1, Math.round(b.size / 1024))} KB` : `${(b.size / 1048576).toFixed(1)} MB`}</span>
                {b.check && (b.check.ok
                  ? <span className="block text-[11px] text-emerald-600 dark:text-emerald-400">✓ {t("Read back, {n} files", { n: b.check.files })}</span>
                  : <span className="block text-[11px] text-red-600 dark:text-red-400">{t("Cannot be restored: {error}", { error: b.check.error || "" })}</span>)}
              </span>
              <span className="flex shrink-0 gap-1">
                <Button variant="ghost" disabled={running} onClick={() => start(`/${encodeURIComponent(b.name)}/verify`)}>{t("Check")}</Button>
                <Button variant="ghost" disabled={running} onClick={() => setRestoring(b.name)}>{t("Restore")}</Button>
              </span>
            </li>
          ))}
          {data.backups.length === 0 && <li className="text-xs text-zinc-500">{t("No backup yet.")}</li>}
        </ul>
      </div>
      <ConfirmDialog open={!!restoring} danger title={t("Restore this backup?")}
        message={kept
          ? t("The app is stopped, its kept folders replaced by the backup, then started again. The current folder is kept aside in shared.before-restore.")
          : t("The service is stopped, its data replaced by the backup, then started again. The current data is kept aside in data.before-restore.")}
        confirmLabel={t("Restore")} onConfirm={() => restoring && start(`/${encodeURIComponent(restoring)}/restore`)}
        onCancel={() => setRestoring(null)} />
    </Card>
  );
}

/** A ready-made service (mode "stack"): how to use it, its DNS records, controls and settings. */
export function StackCard({ appId, onDeployed }: { appId: string; onDeployed: (releaseId: number) => void }) {
  const t = useT();
  const [info, setInfo] = useState<StackInfo | null>(null);
  const [values, setValues] = useState<StackValues>({});
  const [ports, setPorts] = useState<Record<string, number>>({});
  const [busy, setBusy] = useState("");
  const [error, setError] = useState("");
  const [logs, setLogs] = useState<string | null>(null);

  const load = useCallback(() => {
    api<StackInfo>(`/apps/${encodeURIComponent(appId)}/stack`).then((r) => {
      setInfo(r);
      setValues(r.options);
      setPorts(r.ports);
    }).catch((e: ApiError) => setError(e.detail));
  }, [appId]);
  useEffect(load, [load]);

  async function run(label: string, fn: () => Promise<void>) {
    setBusy(label);
    setError("");
    try {
      await fn();
    } catch (e) {
      setError((e as ApiError).detail);
    } finally {
      setBusy("");
    }
  }

  const control = (op: string) => run(op, async () => { await api(`/apps/${encodeURIComponent(appId)}/stack/${op}`, { method: "POST" }); });
  const showLogs = () => run("logs", async () => { setLogs((await api<{ text: string }>(`/apps/${encodeURIComponent(appId)}/stack/logs`)).text); });
  const save = () => run("save", async () => {
    const r = await api<{ release_id: number }>(`/apps/${encodeURIComponent(appId)}/stack`, { method: "PUT", body: { options: values, ports } });
    onDeployed(r.release_id);
    load();
  });

  const applyAddons = async (modrinth: string[], spiget: string[]) => {
    const r = await api<{ release_id: number }>(`/apps/${encodeURIComponent(appId)}/stack`, { method: "PUT", body: { options: { modrinth: modrinth.join(", "), spiget: spiget.join(", ") }, ports } });
    onDeployed(r.release_id);
    load();
  };

  if (!info) return error ? <Card title={t("Service")}><ErrorText>{error}</ErrorText></Card> : null;
  const editablePorts = info.template.ports.filter((p) => !p.fixed);

  return (
    <>
      <Card title={t(info.template.name)}>
        <div className="space-y-4 text-sm">
          {info.rows.length > 0 && (
            <dl className="space-y-2">
              {info.rows.map((r) => (
                <div key={r.label} className="space-y-0.5">
                  <dt className="text-xs text-zinc-500">{t(r.label)}</dt>
                  <dd className="min-w-0">
                    {r.secret && r.hidden ? <span className="text-zinc-500">{t("Hidden for this account")}</span> : r.secret ? <Secret value={r.value} />
                      : r.link ? <a href={r.value} target="_blank" rel="noreferrer" className="break-all text-indigo-500 hover:underline">{r.value} ↗</a>
                      : r.copy ? <CopyCode text={r.value} /> : <span className="break-all">{r.value}</span>}
                  </dd>
                </div>
              ))}
            </dl>
          )}
          {info.notes.map((n) => <p key={n.text} className="text-xs text-zinc-500">{t(n.text, n.vars)}</p>)}
          <div className="flex flex-wrap gap-2 border-t border-zinc-200/80 pt-3 dark:border-white/[0.06]">
            {(["restart", "stop", "start"] as const).map((op) => (
              <Button key={op} disabled={!!busy} onClick={() => control(op)}>{busy === op ? <Spinner /> : null}{op === "restart" ? t("Restart") : op === "stop" ? t("Stop") : t("Start")}</Button>
            ))}
            <Button variant="ghost" disabled={!!busy} onClick={showLogs}>{busy === "logs" ? <Spinner /> : null}{t("Logs")}</Button>
          </div>
          <ErrorText>{error}</ErrorText>
          {logs !== null && <pre className="mono max-h-72 overflow-auto whitespace-pre-wrap rounded-lg bg-black/40 p-3 text-[11px] text-zinc-300">{logs || t("No output yet.")}</pre>}
        </div>
      </Card>

      {info.dns.length > 0 && (
        <Card title={t("DNS records")}>
          <div className="space-y-3 text-sm">
            <p className="text-xs text-zinc-500">{t("Add them at your domain's DNS provider. Mail is refused or marked as spam without them.")}</p>
            {info.dns.map((r) => (
              <div key={`${r.type}-${r.name}`} className="space-y-1">
                <div className="flex gap-2 text-xs"><span className="mono font-semibold">{r.type}</span><span className="mono break-all text-zinc-500">{r.name}</span></div>
                <CopyCode text={r.value} />
              </div>
            ))}
          </div>
        </Card>
      )}

      {info.template.actions.map((a) => <Action key={a.id} appId={appId} action={a} />)}

      {info.template.id === "minecraft" && <AddonsCard key={JSON.stringify([info.options.modrinth, info.options.spiget, info.options.server_type, info.options.version])} appId={appId} onApply={applyAddons} />}

      <BackupsCard appId={appId} />

      {(info.template.fields.length > 0 || editablePorts.length > 0) && (
        <details className="glass rounded-2xl p-5">
          <summary className="cursor-pointer text-sm font-semibold">{t("Settings")}</summary>
          <div className="mt-4 space-y-4">
            <StackFields fields={info.template.id === "minecraft" ? info.template.fields.filter((f) => f.key !== "modrinth" && f.key !== "spiget") : info.template.fields} values={values} onChange={setValues} />
            {editablePorts.map((p) => (
              <label key={p.name} className="flex items-center gap-3 text-sm">
                <span className="text-zinc-500">{t(p.label || p.name)}</span>
                <Input type="number" className="max-w-[8rem]" value={ports[p.name] ?? p.container}
                  onChange={(e) => setPorts({ ...ports, [p.name]: Number(e.target.value) })} />
                <span className="text-xs text-zinc-500">/{p.protocol}</span>
              </label>
            ))}
            <div className="flex items-center gap-3">
              <Button variant="primary" disabled={!!busy} onClick={save}>{busy === "save" ? <Spinner /> : null}{t("Save and redeploy")}</Button>
              <span className="text-xs text-zinc-500">{t("Data in {folder}/data is kept.", { folder: info.folder })}</span>
            </div>
          </div>
        </details>
      )}
    </>
  );
}
