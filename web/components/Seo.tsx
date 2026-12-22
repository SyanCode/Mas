"use client";

import Link from "next/link";
import { useSearchParams } from "next/navigation";
import { useCallback, useEffect, useState } from "react";
import { ArrowLeft, Rocket, RefreshCw, Trash2 } from "lucide-react";
import { toast } from "sonner";
import { SeoSearch, engineLabel } from "@/components/SeoSearch";
import { Badge, Button, Card, ConfirmDialog, CopyCode, ErrorText, Input, Label, PageHeader, Spinner, Textarea } from "@/components/ui";
import { api, ApiError, timeAgo, type SeoEngineId, type SeoLink, type SeoOverview, type SeoSite } from "@/lib/api";
import { msg, useT } from "@/lib/i18n";

const ENGINES: SeoEngineId[] = ["google", "bing"];
const SKIPPED: Record<string, string> = {
  "not-a-website": msg("Not a website: nothing to search for"),
  private: msg("Closed to search engines on purpose"),
};
const STEPS: Record<string, string> = {
  files: msg("robots.txt, sitemap and main address"), awake: msg("Kept awake for search robots"),
  google: "Google", bing: "Bing", look: msg("Pages and figures read"),
};
const A = "text-indigo-600 hover:underline dark:text-indigo-400";

function Out({ href, children }: { href: string; children: React.ReactNode }) {
  return <a className={A} href={href} target="_blank" rel="noreferrer">{children}</a>;
}

function GoogleCard({ data, reload }: { data: SeoOverview; reload: () => void }) {
  const t = useT();
  const [key, setKey] = useState("");
  const [owner, setOwner] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [leaving, setLeaving] = useState(false);
  const google = data.engines.google;

  async function save() {
    setBusy(true);
    setError("");
    try {
      await api("/seo/engines/google", { method: "PUT", body: { key, owner } });
      setKey("");
      toast.success(t("Google is connected."));
      reload();
    } catch (e) { setError((e as ApiError).detail); } finally { setBusy(false); }
  }

  return (
    <Card title="Google Search Console" actions={google ? <Badge tone="emerald">{t("connected")}</Badge> : <Badge>{t("not connected")}</Badge>}>
      {google ? (
        <div className="space-y-3 text-sm">
          <p className="break-all text-zinc-600 dark:text-zinc-400">{google.email}</p>
          <p className="text-zinc-500">{google.owner ? t("{email} also becomes an owner of the sites Mas proves.", { email: google.owner }) : t("To see a site in your own Search Console, connect again with your Google address.")}</p>
          <Button variant="ghost" onClick={() => setLeaving(true)}>{t("Disconnect")}</Button>
          <ConfirmDialog open={leaving} title={t("Disconnect Google?")} confirmLabel={t("Disconnect")} onCancel={() => setLeaving(false)}
            onConfirm={() => api("/seo/engines/google", { method: "DELETE" }).then(() => { setLeaving(false); reload(); }).catch((e: ApiError) => setError(e.detail))} message={t("The key and the figures are removed from Mas. The sites stay in Search Console.")} />
        </div>
      ) : (
        <div className="space-y-4">
          <ol className="list-decimal space-y-1.5 pl-5 text-sm text-zinc-600 dark:text-zinc-400">
            <li>{t("In Google Cloud, create a project, then turn on these two APIs:")} <Out href="https://console.cloud.google.com/apis/library/searchconsole.googleapis.com">Search Console API</Out>, <Out href="https://console.cloud.google.com/apis/library/siteverification.googleapis.com">Site Verification API</Out>.</li>
            <li><Out href="https://console.cloud.google.com/iam-admin/serviceaccounts">{t("Create a service account")}</Out>{" · "}{t("no role needed")}</li>
            <li>{t("Open it, tab Keys, Add key, JSON: a file is downloaded. Paste all of it here.")}</li>
          </ol>
          <Label title={t("Key file (JSON)")} hint={t("Kept encrypted on this server, never shown again.")}>
            <Textarea rows={4} value={key} autoComplete="off" spellCheck={false} placeholder={'{ "type": "service_account", … }'} onChange={(e) => setKey(e.target.value)} />
          </Label>
          <Label title={t("Your Google address (optional)")} hint={t("You then see the sites in your own Search Console too.")}>
            <Input type="email" value={owner} placeholder="you@gmail.com" onChange={(e) => setOwner(e.target.value)} />
          </Label>
          {error && <ErrorText>{error}</ErrorText>}
          <Button variant="primary" disabled={busy || !key.trim()} onClick={save}>{t("Connect Google")}</Button>
        </div>
      )}
    </Card>
  );
}

function BingCard({ data, reload }: { data: SeoOverview; reload: () => void }) {
  const t = useT();
  const [key, setKey] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [leaving, setLeaving] = useState(false);

  async function send(path: string, method: string, body?: object, done?: string) {
    setBusy(true);
    setError("");
    try {
      await api(path, { method, body });
      if (done) toast.success(done);
      setKey("");
      setLeaving(false);
      reload();
    } catch (e) { setError((e as ApiError).detail); } finally { setBusy(false); }
  }

  return (
    <Card title="Bing Webmaster Tools" actions={data.engines.bing ? <Badge tone="emerald">{t("connected")}</Badge> : <Badge>{t("not connected")}</Badge>}>
      <div className="space-y-4">
        {data.engines.bing ? (
          <>
            <Button variant="ghost" onClick={() => setLeaving(true)}>{t("Disconnect")}</Button>
            <ConfirmDialog open={leaving} title={t("Disconnect Bing?")} confirmLabel={t("Disconnect")} onCancel={() => setLeaving(false)}
              onConfirm={() => send("/seo/engines/bing", "DELETE")} message={t("The key and the figures are removed from Mas. The sites stay in Bing Webmaster Tools.")} />
          </>
        ) : (
          <>
            <ol className="list-decimal space-y-1.5 pl-5 text-sm text-zinc-600 dark:text-zinc-400">
              <li>{t("Sign in to")} <Out href="https://www.bing.com/webmasters">Bing Webmaster Tools</Out>.</li>
              <li>{t("Settings (top right), API access, API key: generate it and paste it here.")}</li>
            </ol>
            <Label title={t("API key")} hint={t("Kept encrypted on this server, never shown again.")}>
              <Input type="password" value={key} autoComplete="off" onChange={(e) => setKey(e.target.value)} />
            </Label>
            <Button variant="primary" disabled={busy || !key.trim()} onClick={() => send("/seo/engines/bing", "PUT", { key }, t("Bing is connected."))}>{t("Connect Bing")}</Button>
          </>
        )}
        {error && <ErrorText>{error}</ErrorText>}
        <label className="flex items-start gap-2.5 border-t border-zinc-200/70 pt-4 text-sm dark:border-white/[0.06]">
          <input type="checkbox" className="mt-0.5 size-4" checked={data.engines.indexnow} disabled={busy} onChange={(e) => send("/seo/engines/indexnow", "PUT", { enabled: e.target.checked })} />
          <span>{t("Announce changed pages after each deployment (IndexNow)")}
            <span className="block text-xs text-zinc-500">{t("Bing, Yandex and others read them within hours. Google does not take part. No account needed.")}</span></span>
        </label>
      </div>
    </Card>
  );
}

function LinkState({ state }: { state: string | null }) {
  const t = useT();
  if (state === "ok") return <Badge tone="emerald">{t("connected")}</Badge>;
  if (state === "pending") return <Badge tone="amber">{t("waiting for DNS")}</Badge>;
  return <span className="text-zinc-400">–</span>;
}

function Connection({ engine, link, ready, busy, connect }: { engine: SeoEngineId; link: SeoLink | null; ready: boolean; busy: boolean; connect: () => void }) {
  const t = useT();
  return (
    <div className="space-y-2 text-sm">
      <div className="flex flex-wrap items-center gap-2">
        <span className="font-medium">{engineLabel(engine)}</span><LinkState state={link?.state ?? null} />
        {ready ? <Button disabled={busy} onClick={connect}>{link ? t("Check again") : t("Connect this site")}</Button> : <span className="text-xs text-zinc-500">{t("Connect the engine on the SEO page first.")}</span>}
      </div>
      {link?.state === "ok" && <p className="text-xs text-zinc-500">{link.sitemap_error || (link.sitemap ? t("Sitemap sent: {url}", { url: link.sitemap }) : t("No sitemap to send yet."))}</p>}
      {link?.state === "pending" && link.record && (
        <div className="space-y-1.5 text-xs text-zinc-500">
          <p>{link.written ? t("Mas wrote this record at the registrar. It is checked again every 15 minutes.") : t("Add this record at your registrar. Mas checks it again every 15 minutes.")}</p>
          <p>{link.record.type} · {link.record.name}</p>
          <CopyCode text={link.record.value} />
        </div>
      )}
    </div>
  );
}

function SiteDetail({ id }: { id: string }) {
  const t = useT();
  const path = `/seo/sites/${encodeURIComponent(id)}`;
  const [site, setSite] = useState<SeoSite | null>(null);
  const [brand, setBrand] = useState("");
  const [targets, setTargets] = useState("");
  const [busy, setBusy] = useState("");
  const [error, setError] = useState("");
  const [steps, setSteps] = useState<{ step: string; ok: boolean; detail: string }[]>([]);

  const show = useCallback((s: SeoSite) => { setSite(s); setBrand(s.brand); setTargets(s.targets.join("\n")); }, []);
  useEffect(() => { api<SeoSite>(path).then(show).catch((e: ApiError) => setError(e.detail)); }, [path, show]);

  async function run(name: string, fn: () => Promise<SeoSite>) {
    setBusy(name);
    setError("");
    try { show(await fn()); } catch (e) { setError((e as ApiError).detail); } finally { setBusy(""); }
  }
  const boost = () => run("boost", async () => {
    const r = await api<{ steps: typeof steps; site: SeoSite }>(`${path}/boost`, { method: "POST" });
    setSteps(r.steps);
    return r.site;
  });

  if (!site) return error ? <ErrorText>{error}</ErrorText> : <Spinner />;
  return (
    <>
      <PageHeader eyebrow={<Link href="/seo/" className="inline-flex items-center gap-1 normal-case tracking-normal hover:underline"><ArrowLeft className="size-3" />{t("All sites")}</Link>}
        title={site.name} subtitle={<><Out href={`https://${site.domain}`}>{site.domain}</Out>{site.at ? <> · {t("read {when}", { when: timeAgo(new Date(site.at * 1000).toISOString()) })}</> : null}</>}
        actions={<>
          <Button disabled={!!busy} onClick={() => run("refresh", () => api<SeoSite>(`${path}/refresh`, { method: "POST" }))}><RefreshCw className={`size-3.5 ${busy === "refresh" ? "animate-spin" : ""}`} />{t("Refresh")}</Button>
          <Button variant="glow" disabled={!!busy} onClick={boost}><Rocket className="size-3.5" />{busy === "boost" ? t("Working…") : t("Optimize everything")}</Button>
        </>} />
      {error && <div className="mb-4"><ErrorText>{error}</ErrorText></div>}
      {steps.length > 0 && (
        <Card className="mb-6" title={t("Done just now")}>
          <ul className="space-y-1 text-sm">
            {steps.map((s) => <li key={s.step}>{s.ok ? "✓" : "✗"} {t(STEPS[s.step] ?? s.step)}{!s.ok && <span className="text-rose-600 dark:text-rose-400"> · {s.detail}</span>}</li>)}
          </ul>
        </Card>
      )}
      <div className="grid items-start gap-6 lg:grid-cols-[minmax(0,1fr)_22rem]">
        <Card title={t("In search results")} actions={site.score !== null ? <Badge tone={site.score >= 90 ? "emerald" : site.score >= 70 ? "amber" : "red"}>{t("Pages: {n}/100", { n: site.score })}</Badge> : undefined}>
          <SeoSearch site={site} />
          {!site.external && <p className="mt-6 text-sm"><Link className={A} href={`/cms/seo/?app=${encodeURIComponent(site.key)}`}>{t("Page by page audit, redirects, robots.txt and sitemap")} →</Link></p>}
        </Card>
        <div className="space-y-6">
          <Card title={t("What people should find it for")}>
            <div className="space-y-4">
              <Label title={t("Name people type")} hint={t("Exactly as they write it, in one piece if they do.")}><Input value={brand} maxLength={60} onChange={(e) => setBrand(e.target.value)} /></Label>
              <Label title={t("Searches to win (one per line)")} hint={t("Like “plumber Lyon”. Mas follows the position and checks the pages.")}><Textarea rows={5} value={targets} onChange={(e) => setTargets(e.target.value)} /></Label>
              <Button variant="primary" disabled={!!busy} onClick={() => run("save", () => api<SeoSite>(path, { method: "PUT", body: { brand, targets: targets.split("\n").map((x) => x.trim()).filter(Boolean) } }))}>{t("Save")}</Button>
            </div>
          </Card>
          <Card title={t("Connections")}>
            <div className="space-y-5">
              {ENGINES.map((e) => (
                <Connection key={e} engine={e} link={site.engines[e]} ready={!!site.status[e]} busy={!!busy}
                  connect={() => run(e, async () => { await api(`${path}/connect`, { method: "POST", body: { engine: e } }); return api<SeoSite>(path); })} />
              ))}
              <label className="flex items-center gap-2.5 border-t border-zinc-200/70 pt-4 text-sm dark:border-white/[0.06]">
                <input type="checkbox" className="size-4" checked={site.enabled} disabled={!!busy} onChange={(ev) => run("save", () => api<SeoSite>(path, { method: "PUT", body: { enabled: ev.target.checked } }))} />
                {t("Follow this site every day")}
              </label>
            </div>
          </Card>
        </div>
      </div>
    </>
  );
}

function SitesCard({ data, reload }: { data: SeoOverview; reload: () => void }) {
  const t = useT();
  const [domain, setDomain] = useState("");
  const [error, setError] = useState("");
  const [removing, setRemoving] = useState("");
  const head = "px-3 py-2 text-left text-xs font-medium text-zinc-500";
  const cell = "border-t border-zinc-200/70 px-3 py-2.5 dark:border-white/[0.06]";
  const add = () => {
    setError("");
    api("/seo/external", { method: "POST", body: { domain } }).then(() => { setDomain(""); reload(); }).catch((e: ApiError) => setError(e.detail));
  };
  return (
    <Card title={t("Websites")} padded={false}>
      <div className="overflow-x-auto">
        <table className="w-full min-w-[44rem] text-sm">
          <thead><tr>{[t("Site"), t("Pages"), "Google", "Bing", t("Indexed"), t("Clicks"), t("To do"), ""].map((h, n) => <th key={n} className={head}>{h}</th>)}</tr></thead>
          <tbody>
            {data.sites.map((s) => (
              <tr key={s.key} className={s.enabled ? "" : "opacity-60"}>
                <td className={cell}><Link className="font-medium hover:underline" href={`/seo/?site=${encodeURIComponent(s.key)}`}>{s.domain}</Link>
                  <div className="text-xs text-zinc-500">{s.skipped && !s.enabled ? t(SKIPPED[s.skipped] ?? s.skipped) : s.external ? t("hosted elsewhere") : s.name}</div></td>
                <td className={`${cell} tabular-nums`}>{s.score ?? "–"}</td>
                <td className={cell}><LinkState state={s.engines.google} /></td>
                <td className={cell}><LinkState state={s.engines.bing} /></td>
                <td className={`${cell} tabular-nums`}>{s.indexed === null ? "–" : `${s.indexed}/${s.inspected}`}</td>
                <td className={`${cell} tabular-nums`}>{s.clicks === null && s.bing_clicks === null ? "–" : (s.clicks ?? 0) + (s.bing_clicks ?? 0)}</td>
                <td className={`${cell} tabular-nums`}>{s.enabled ? s.todo : "–"}</td>
                <td className={`${cell} text-right`}>{s.external && <Button variant="ghost" aria-label={t("Remove")} onClick={() => setRemoving(s.domain)}><Trash2 className="size-3.5" /></Button>}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      <form className="flex flex-wrap items-end gap-3 border-t border-zinc-200/70 p-4 dark:border-white/[0.06]" onSubmit={(e) => { e.preventDefault(); add(); }}>
        <div className="min-w-56 flex-1"><Label title={t("Follow a site hosted elsewhere")}><Input value={domain} placeholder="www.example.com" onChange={(e) => setDomain(e.target.value)} /></Label></div>
        <Button type="submit" disabled={!domain.trim()}>{t("Add")}</Button>
        {error && <div className="w-full"><ErrorText>{error}</ErrorText></div>}
      </form>
      <ConfirmDialog open={!!removing} title={t("Stop following {domain}?", { domain: removing })} confirmLabel={t("Remove")} onCancel={() => setRemoving("")}
        onConfirm={() => api(`/seo/external/${encodeURIComponent(removing)}`, { method: "DELETE" }).then(() => { setRemoving(""); reload(); }).catch((e: ApiError) => { setRemoving(""); setError(e.detail); })} message={t("Its figures are removed from Mas. The site itself does not change.")} />
    </Card>
  );
}

function Overview() {
  const t = useT();
  const [data, setData] = useState<SeoOverview | null>(null);
  const [error, setError] = useState("");
  const load = useCallback(() => { api<SeoOverview>("/seo").then(setData).catch((e: ApiError) => setError(e.detail)); }, []);
  useEffect(load, [load]);
  return (
    <>
      <PageHeader title={t("SEO")} subtitle={t("Your websites in Google and Bing: indexed or not, for which searches, and what to improve. Services and private tools are left out.")} />
      {error && <ErrorText>{error}</ErrorText>}
      {!data ? !error && <Spinner /> : (
        <div className="space-y-6">
          <SitesCard data={data} reload={load} />
          <div className="grid items-start gap-6 lg:grid-cols-2"><GoogleCard data={data} reload={load} /><BingCard data={data} reload={load} /></div>
        </div>
      )}
    </>
  );
}

export function SeoView() {
  const site = useSearchParams().get("site");
  return site ? <SiteDetail key={site} id={site} /> : <Overview />;
}
