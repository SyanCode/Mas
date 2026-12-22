"use client";

import { AlertTriangle, CheckCircle2, ExternalLink, Info, XCircle } from "lucide-react";
import type { SeoEngineId, SeoIndexed, SeoQuery, SeoSite } from "@/lib/api";
import { useT } from "@/lib/i18n";

/** What the search engines know of one site: shared by the SEO page (administrators) and the CMS (clients). */

const ICON = { error: XCircle, warn: AlertTriangle, info: Info };
const TINT = { error: "text-rose-500", warn: "text-amber-500", info: "text-sky-500" };
const HEAD = "py-1.5 pr-3 text-left text-xs font-medium text-zinc-500";
const CELL = "border-t border-zinc-200/70 py-1.5 pr-3 dark:border-white/[0.06]";

export function engineLabel(e: SeoEngineId): string {
  return e === "google" ? "Google" : "Bing";
}

function Block({ title, children }: { title: string; children: React.ReactNode }) {
  return <section className="space-y-2"><h3 className="text-[13px] font-semibold">{title}</h3>{children}</section>;
}

function Figure({ label, value, before }: { label: string; value: string | number; before?: string }) {
  return (
    <div className="min-w-24">
      <div className="text-xs text-zinc-500">{label}</div>
      <div className="text-xl font-semibold tabular-nums">{value}</div>
      {before && <div className="text-xs text-zinc-500">{before}</div>}
    </div>
  );
}

function Queries({ rows }: { rows: SeoQuery[] }) {
  const t = useT();
  return (
    <div className="max-h-80 overflow-auto">
      <table className="w-full text-sm">
        <thead><tr><th className={HEAD}>{t("Search terms")}</th><th className={HEAD}>{t("Clicks")}</th><th className={HEAD}>{t("Seen")}</th><th className={HEAD}>{t("Position")}</th></tr></thead>
        <tbody>
          {rows.slice(0, 50).map((q) => (
            <tr key={q.query}><td className={`${CELL} break-words`}>{q.query}</td><td className={`${CELL} tabular-nums`}>{q.clicks}</td>
              <td className={`${CELL} tabular-nums`}>{q.impressions}</td><td className={`${CELL} tabular-nums`}>{q.position}</td></tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

function Pages({ rows }: { rows: SeoIndexed[] }) {
  const t = useT();
  return (
    <ul className="space-y-1.5 text-sm">
      {rows.map((p) => (
        <li key={p.url} className="flex flex-wrap items-center gap-x-2 gap-y-0.5">
          {p.indexed ? <CheckCircle2 className="size-4 shrink-0 text-emerald-500" /> : p.indexed === null ? <Info className="size-4 shrink-0 text-zinc-400" /> : <XCircle className="size-4 shrink-0 text-rose-500" />}
          <span className="min-w-0 break-all">{p.url.replace(/^https?:\/\//, "")}</span>
          <span className="text-xs text-zinc-500">{p.coverage}</span>
          {p.link && <a href={p.link} target="_blank" rel="noreferrer" className="inline-flex items-center gap-1 text-xs text-indigo-600 hover:underline dark:text-indigo-400">{p.indexed === false ? t("Request indexing") : t("Open in Search Console")}<ExternalLink className="size-3" /></a>}
        </li>
      ))}
    </ul>
  );
}

export function SeoSearch({ site }: { site: SeoSite }) {
  const t = useT();
  const { google, bing } = site.data;
  const place = (p: { position: number | null; clicks: number } | null) => (p === null ? "–" : p.position === null ? t("not shown") : String(p.position));
  return (
    <div className="space-y-6">
      {site.advice.length > 0 && (
        <Block title={t("What to do first")}>
          <ul className="space-y-2.5">
            {site.advice.map((a, n) => {
              const Icon = ICON[a.level];
              return (
                <li key={`${a.id}${n}`} className="flex gap-2.5 text-sm">
                  <Icon className={`mt-0.5 size-4 shrink-0 ${TINT[a.level]}`} />
                  <span className="min-w-0"><span className="font-medium">{t(a.title, a.vars)}</span>
                    <span className="block text-zinc-500">{t(a.fix, a.vars)}</span>
                    {a.link && <a href={a.link} target="_blank" rel="noreferrer" className="text-xs text-indigo-600 hover:underline dark:text-indigo-400">{t("Open in Search Console")}</a>}</span>
                </li>
              );
            })}
          </ul>
        </Block>
      )}

      {site.positions.length > 0 && (
        <Block title={t("Position for the searches you aim at")}>
          <table className="w-full text-sm">
            <thead><tr><th className={HEAD}>{t("Search terms")}</th><th className={HEAD}>Google</th><th className={HEAD}>Bing</th></tr></thead>
            <tbody>
              {site.positions.map((p) => (
                <tr key={p.kind + p.query}><td className={CELL}>{p.query}</td><td className={`${CELL} tabular-nums`}>{place(p.google)}</td><td className={`${CELL} tabular-nums`}>{place(p.bing)}</td></tr>
              ))}
            </tbody>
          </table>
        </Block>
      )}

      {google?.error && <p className="text-sm text-rose-600 dark:text-rose-400">{google.error}</p>}
      {google?.totals && (
        <Block title={t("Google, last 28 days")}>
          <div className="flex flex-wrap gap-6">
            <Figure label={t("Clicks")} value={google.totals.clicks} before={t("{n} before", { n: google.previous?.clicks ?? 0 })} />
            <Figure label={t("Seen")} value={google.totals.impressions} before={t("{n} before", { n: google.previous?.impressions ?? 0 })} />
            <Figure label={t("Average position")} value={google.totals.impressions ? google.totals.position : "–"} />
          </div>
        </Block>
      )}
      {!!google?.index?.length && <Block title={t("Pages in Google")}><Pages rows={google.index} /></Block>}
      {!!google?.queries?.length && <Block title={t("Searches on Google")}><Queries rows={google.queries} /></Block>}

      {bing?.error && <p className="text-sm text-rose-600 dark:text-rose-400">{bing.error}</p>}
      {bing?.totals && (
        <Block title={t("Bing, last 28 days")}>
          <div className="flex flex-wrap gap-6">
            <Figure label={t("Clicks")} value={bing.totals.clicks} />
            <Figure label={t("Seen")} value={bing.totals.impressions} />
            <Figure label={t("Pages in Bing")} value={bing.index?.pages ?? "–"} />
          </div>
        </Block>
      )}
      {!!bing?.queries?.length && <Block title={t("Searches on Bing")}><Queries rows={bing.queries} /></Block>}
    </div>
  );
}
