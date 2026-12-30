"use client";

import { useCallback, useEffect, useState } from "react";
import { Badge, Button, Card, ErrorText } from "@/components/ui";
import { api, ApiError } from "@/lib/api";
import { useT } from "@/lib/i18n";

interface HelperServer { id: number; name: string; status: string; error: string | null; sha: string | null }
interface Helpers { declared: boolean; enabled: boolean; needs_domain: boolean; servers: HelperServer[] }

/** The helper an app declares in its mas.json: where it runs on the other servers. Hidden when there is none. */
export function HelpersCard({ appId }: { appId: string }) {
  const t = useT();
  const url = `/apps/${encodeURIComponent(appId)}/helpers`;
  const [info, setInfo] = useState<Helpers | null>(null);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);

  const load = useCallback(() => { api<Helpers>(url).then(setInfo).catch(() => {}); }, [url]);
  useEffect(() => {
    load();
    const timer = setInterval(load, 10000);
    return () => clearInterval(timer);
  }, [load]);

  async function turn(enabled: boolean) {
    setError("");
    setBusy(true);
    try {
      setInfo(await api<Helpers>(url, { method: "PUT", body: { enabled } }));
    } catch (e) {
      setError((e as ApiError).detail);
    } finally {
      setBusy(false);
    }
  }

  if (!info?.declared) return null;
  const label: Record<string, string> = {
    live: t("helper running"), building: t("helper being built"), failed: t("helper failed"),
    waiting: t("helper waiting"), off: t("helper off"),
  };
  const failed = info.servers.some((s) => s.status === "failed");
  return (
    <Card title={t("Helpers on the other servers")}
      actions={<Badge tone={info.enabled ? "emerald" : undefined}>{info.enabled ? t("helper on") : t("helper off")}</Badge>}>
      <div className="space-y-3 text-sm">
        <p className="text-zinc-600 dark:text-zinc-400">
          {t("This app shares its heavy work with the other servers of the cluster (mas.json in its repository). Mas builds the helper there after each deploy; the app and its data stay here.")}
        </p>
        {info.needs_domain && <p>{t("The app needs a domain: its helpers reach it through it.")}</p>}
        {!info.servers.length && <p>{t("No other server yet: helpers start by themselves when one joins (Servers page).")}</p>}
        <ul className="space-y-2">
          {info.servers.map((s) => (
            <li key={s.id}>
              <span className="font-medium">{s.name}</span>{" "}
              <Badge tone={s.status === "live" ? "emerald" : undefined}>{label[s.status] ?? s.status}</Badge>
              {s.sha && <code className="mono ml-2 text-xs text-zinc-500">{s.sha.slice(0, 7)}</code>}
              {s.error && <p className="mono mt-1 break-words text-xs text-zinc-500">{s.error}</p>}
            </li>
          ))}
        </ul>
        <div className="flex gap-2">
          {info.enabled && failed && <Button variant="primary" disabled={busy} onClick={() => turn(true)}>{t("Try again")}</Button>}
          <Button disabled={busy} onClick={() => turn(!info.enabled)}>{info.enabled ? t("Turn the helpers off") : t("Turn the helpers on")}</Button>
        </div>
        <ErrorText>{error}</ErrorText>
      </div>
    </Card>
  );
}
