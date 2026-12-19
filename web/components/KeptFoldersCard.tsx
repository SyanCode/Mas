"use client";

import { useEffect, useState } from "react";
import { BackupsCard } from "@/components/StackCard";
import { Badge, Button, Card, ErrorText, Textarea } from "@/components/ui";
import { api, ApiError } from "@/lib/api";
import { useT } from "@/lib/i18n";

interface Kept { dirs: { path: string; bytes: number | null }[]; dropped?: string[] }

function size(n: number): string {
  const units = ["B", "KB", "MB", "GB", "TB"];
  let v = n, i = 0;
  while (v >= 1024 && i < units.length - 1) { v /= 1024; i++; }
  return `${i === 0 ? v : v.toFixed(1)} ${units[i]}`;
}

export function KeptFoldersCard({ appId, type }: { appId: string; type: string }) {
  const t = useT();
  const url = `/apps/${encodeURIComponent(appId)}/persistent`;
  const [info, setInfo] = useState<Kept | null>(null);
  const [text, setText] = useState("");
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");

  useEffect(() => {
    api<Kept>(url).then((r) => { setInfo(r); setText(r.dirs.map((d) => d.path).join("\n")); }).catch(() => {});
  }, [url]);

  async function save() {
    setError("");
    setNotice("");
    try {
      const r = await api<Kept>(url, { method: "PUT", body: { dirs: text.split(/[\n,]+/).map((x) => x.trim()).filter(Boolean) } });
      setInfo(r);
      setText(r.dirs.map((d) => d.path).join("\n"));
      setNotice(r.dropped?.length
        ? t("Saved. No longer kept from the next deploy: {dirs} (their files stay in the app's shared folder).", { dirs: r.dropped.join(", ") })
        : t("Saved. Applied at the next deploy."));
    } catch (e) {
      setError((e as ApiError).detail);
    }
  }

  if (!info) return null;
  const example = type === "php" ? "public/uploads" : type === "python" ? "media" : "data";
  return (
    <>
    <Card title={t("Kept folders")} actions={info.dirs.length ? <Badge tone="emerald">{info.dirs.length}</Badge> : <Badge>{t("none")}</Badge>}>
      <div className="space-y-3 text-sm">
        <p className="text-zinc-600 dark:text-zinc-400">
          {t("Each deploy starts from a fresh copy of the repository: files the app writes (uploads, a SQLite database) are lost unless their folder is kept. A kept folder lives beside the releases and every release links to it; the first time, what the repository has there is its starting content.")}
        </p>
        {info.dirs.length > 0 && (
          <ul className="space-y-1">
            {info.dirs.map((d) => (
              <li key={d.path} className="flex items-center gap-2">
                <code className="mono rounded bg-zinc-100 px-1.5 text-xs dark:bg-white/5">{d.path}</code>
                <span className="text-xs text-zinc-500">{d.bytes === null ? t("created at the next deploy") : size(d.bytes)}</span>
              </li>
            ))}
          </ul>
        )}
        <Textarea rows={3} value={text} onChange={(e) => setText(e.target.value)} placeholder={example} className="mono text-xs" />
        <p className="text-xs text-zinc-500">{t("One folder of the repository per line. Mas backs them up every night (below).")}</p>
        <Button variant="primary" onClick={save}>{t("Save")}</Button>
        <ErrorText>{error}</ErrorText>
        {notice && <p className="text-emerald-700 dark:text-emerald-400">{notice}</p>}
      </div>
    </Card>
    {info.dirs.length > 0 && <BackupsCard appId={appId} kind="kept" />}
    </>
  );
}
