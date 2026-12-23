"use client";

/** The Servers page beyond the list: servers found on the network, pairing, takeover and maintenance. */

import Link from "next/link";
import { useCallback, useEffect, useRef, useState, type FormEvent } from "react";
import { usePathname } from "next/navigation";
import { Radar, Server } from "lucide-react";
import { Badge, Button, Card, ConfirmDialog, CopyCode, ErrorText, Input, Label, Notice, Spinner } from "@/components/ui";
import { api, ApiError } from "@/lib/api";
import { useT } from "@/lib/i18n";

export interface FoundServer { id: string; name: string; address: string; port: number; driven: boolean; former: boolean }
export interface PairRequest { id: string; name: string; address: string; code: string; expires_in: number }
export interface Join {
  id: string; name: string; address: string; code: string;
  state: "waiting" | "joining" | "joined" | "refused" | "expired" | "failed";
  error: string | null; notes: string[]; server_id: number | null;
}
export interface Discovery { discoverable: boolean; found: FoundServer[]; requests: PairRequest[]; joins: Join[]; searched_at: number }
export interface Takeover { auto: boolean; armed: boolean; reason: string }
export interface Vip { address: string; interface: string; held: boolean }
export interface ClusterNode { id: number; name: string; maintenance: boolean }

interface Plan {
  waves: { servers: { id: number; name: string }[]; remaining: string[]; load_percent: number | null; warnings: string[] }[];
  blocked: { id: number; name: string; reason: string }[];
}
interface WhatIf { id: number; name: string; ok: boolean; reason: string | null; load_percent: number | null }

const detail = (e: unknown) => (e instanceof ApiError ? e.detail : String(e));
const spaced = (code: string) => `${code.slice(0, 3)} ${code.slice(3)}`;

function Notes({ notes }: { notes: string[] }) {
  if (!notes.length) return null;
  return <ul className="list-disc space-y-0.5 pl-5 text-xs text-zinc-500">{notes.map((n, i) => <li key={i}>{n}</li>)}</ul>;
}

function Code({ code }: { code: string }) {
  return <div className="mono select-all text-3xl font-semibold tracking-[0.15em] tabular-nums">{spaced(code)}</div>;
}

// -- adding a server --------------------------------------------------------------------------------------------

/** From one click on a found server to its first copies: two choices, a code to compare, done. */
function AddFound({ server, onJoined, onClose }: { server: { name: string; address: string; port: number }; onJoined: () => void; onClose: () => void }) {
  const t = useT();
  const [spread, setSpread] = useState(true);
  const [takeover, setTakeover] = useState(true);
  const [join, setJoin] = useState<Join | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const joined = useRef(onJoined);
  joined.current = onJoined;
  const pending = join?.state === "waiting" || join?.state === "joining";

  useEffect(() => {
    if (!pending || !join) return;
    let live = true;
    const timer = setInterval(() => {
      api<Join>(`/cluster/joins/${join.id}`).then((next) => {
        if (!live) return;
        setJoin(next);
        if (next.state === "joined") joined.current();
      }).catch((e) => {
        if (live && e instanceof ApiError && e.status === 404) setJoin({ ...join, state: "expired" });
      });
    }, 2000);
    return () => { live = false; clearInterval(timer); };
  }, [pending, join]);

  async function ask() {
    setBusy(true); setError("");
    try {
      setJoin(await api<Join>("/cluster/joins", { method: "POST", body: { address: server.address, port: server.port, spread, takeover } }));
    } catch (e) { setError(detail(e)); } finally { setBusy(false); }
  }

  if (!join) {
    return (
      <div className="space-y-3 text-sm">
        <label className="flex items-start gap-2">
          <input type="checkbox" className="mt-1" checked={spread} onChange={(e) => setSpread(e.target.checked)} />
          <span>{t("Run my apps on both servers")}<span className="block text-xs text-zinc-500">{t("The requests are spread over them, and one keeps answering if the other stops. Apps that keep files or a database on this server stay here.")}</span></span>
        </label>
        <label className="flex items-start gap-2">
          <input type="checkbox" className="mt-1" checked={takeover} onChange={(e) => setTakeover(e.target.checked)} />
          <span>{t("If this server goes down, the new one takes over by itself")}<span className="block text-xs text-zinc-500">{t("It then receives every secret of this server (app variables, GitHub App key, accounts): only for a server you trust as much as this one.")}</span></span>
        </label>
        <ErrorText>{error}</ErrorText>
        <div className="flex gap-2">
          <Button variant="primary" disabled={busy} onClick={ask}>{busy && <Spinner />}{t("Continue")}</Button>
          <Button variant="ghost" onClick={onClose}>{t("Cancel")}</Button>
        </div>
      </div>
    );
  }
  if (join.state === "joined") {
    return (
      <div className="space-y-3 text-sm">
        <Notice>{t("{name} is in the cluster.", { name: join.name })}</Notice>
        <Notes notes={join.notes} />
        <Button onClick={onClose}>{t("Close")}</Button>
      </div>
    );
  }
  if (pending) {
    return (
      <div className="space-y-3 text-sm">
        <Code code={join.code} />
        {join.state === "waiting" ? <>
          <p>{t("On {name}, open Mas: it shows this request. Accept it if the code there is the same.", { name: join.name })}</p>
          <p className="text-xs text-zinc-500">{t("Or, in a terminal on that server:")}</p>
          <CopyCode text={`sudo mas cluster accept ${join.code}`} />
          <p className="flex items-center gap-2 text-xs text-zinc-500"><Spinner />{t("Waiting for the answer (10 minutes at most)…")}</p>
        </> : <p className="flex items-center gap-2"><Spinner />{t("Accepted: adding it to the cluster…")}</p>}
      </div>
    );
  }
  return (
    <div className="space-y-3 text-sm">
      <ErrorText>{join.state === "refused" ? t("The request was refused on that server.") : join.state === "expired" ? t("Nobody accepted in time: start again.") : join.error ?? t("That server could not be added.")}</ErrorText>
      <div className="flex gap-2"><Button variant="primary" onClick={() => { setJoin(null); setError(""); }}>{t("Try again")}</Button><Button variant="ghost" onClick={onClose}>{t("Cancel")}</Button></div>
    </div>
  );
}

export function FoundServers({ onJoined }: { onJoined: () => void }) {
  const t = useT();
  const [data, setData] = useState<Discovery | null>(null);
  const [adding, setAdding] = useState<FoundServer | null>(null);
  const [address, setAddress] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [missed, setMissed] = useState(false);
  const wanted = useRef(false);

  const search = useCallback(async (at?: string) => {
    setBusy(true); setError(""); setMissed(false);
    try {
      const r = await api<Discovery>("/cluster/discovery", { method: "POST", body: at ? { address: at } : {} });
      setData(r);
      if (at) {
        const hit = r.found.find((s) => s.address === at);
        if (hit && !hit.driven) setAdding(hit); else setMissed(!hit);
      }
    } catch (e) { setError(detail(e)); } finally { setBusy(false); }
  }, []);

  useEffect(() => {
    let live = true;
    const read = () => api<Discovery>("/cluster/discovery").then((r) => {
      if (!live) return;
      setData(r);
      if (!wanted.current && r.discoverable && Date.now() / 1000 - (r.searched_at || 0) > 120) { wanted.current = true; search(); }
    }).catch(() => {});
    read();
    const timer = setInterval(read, 20_000);
    return () => { live = false; clearInterval(timer); };
  }, [search]);

  if (!data) return null;
  // the server being added leaves the list once it has joined: its last step stays on screen
  const list = adding && !data.found.some((s) => s.id === adding.id) ? [adding, ...data.found] : data.found;
  return (
    <Card title={t("Servers found on your network")} actions={<Button variant="ghost" className="!px-2 text-xs" disabled={busy} onClick={() => search()}>{busy ? <Spinner /> : <Radar className="size-3.5" />}{t("Search again")}</Button>}>
      <div className="space-y-4">
        {list.length > 0 && (
          <ul className="divide-y divide-zinc-100 dark:divide-white/[0.06]">
            {list.map((s) => (
              <li key={s.id} className="space-y-3 py-3 first:pt-0 last:pb-0">
                <div className="flex flex-wrap items-center gap-2">
                  <Server className="size-4 text-indigo-500" />
                  <span className="text-sm font-medium">{s.name}</span>
                  <span className="mono text-xs text-zinc-500">{s.address}</span>
                  {s.former && <Badge tone="amber">{t("former main server")}</Badge>}
                  <span className="ml-auto">
                    {s.driven ? <Badge>{t("already in another cluster")}</Badge>
                      : adding?.id !== s.id && <Button variant="primary" onClick={() => setAdding(s)}>{t("Add this server")}</Button>}
                  </span>
                </div>
                {adding?.id === s.id && <AddFound key={s.id} server={s} onJoined={onJoined} onClose={() => setAdding(null)} />}
              </li>
            ))}
          </ul>
        )}
        {list.length === 0 && (busy ? <p className="flex items-center gap-2 text-sm text-zinc-500"><Spinner />{t("Looking for other servers…")}</p> : (
          <div className="space-y-2 text-sm text-zinc-500">
            <p>{t("No other server with Mas was found. Install Mas on it, then run there, so that its firewall lets this server in:")}</p>
            <CopyCode text="sudo mas cluster open" />
          </div>
        ))}
        <form onSubmit={(e: FormEvent) => { e.preventDefault(); if (address.trim()) search(address.trim()); }} className="space-y-1.5">
          <div className="flex gap-2">
            <Input value={address} onChange={(e) => setAddress(e.target.value)} placeholder="10.0.0.2" className="mono" aria-label={t("Address of another server")} />
            <Button disabled={busy || !address.trim()}>{t("Look there")}</Button>
          </div>
          <p className="text-xs text-zinc-500">{t("For a server on a VPN (WireGuard, Tailscale) or another subnet: its private address.")}</p>
        </form>
        {missed && <ErrorText>{t("No Mas answered at that address.")}</ErrorText>}
        <ErrorText>{error}</ErrorText>
      </div>
    </Card>
  );
}

// -- the banner of every page ----------------------------------------------------------------------------------

const HIDDEN = "mas-found-hidden";
function hiddenIds(): string[] {
  try { const v = JSON.parse(localStorage.getItem(HIDDEN) ?? "[]"); return Array.isArray(v) ? v : []; } catch { return []; }
}

/** A server asks to drive this one (compare the code), or a new one was found on the network. */
export function ClusterBanner() {
  const t = useT();
  const pathname = usePathname();
  const [data, setData] = useState<Discovery | null>(null);
  const [hidden, setHidden] = useState<string[]>([]);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [done, setDone] = useState<{ name: string; notes: string[] } | null>(null);
  const load = useCallback(() => { api<Discovery>("/cluster/discovery").then(setData).catch(() => {}); }, []);
  useEffect(() => {
    setHidden(hiddenIds());
    load();
    const timer = setInterval(() => { if (!document.hidden) load(); }, 30_000);
    return () => clearInterval(timer);
  }, [load]);

  async function reply(r: PairRequest, accept: boolean) {
    setBusy(true); setError("");
    try {
      if (accept) setDone(await api<{ name: string; notes: string[] }>(`/cluster/requests/${r.id}/accept`, { method: "POST" }));
      else await api(`/cluster/requests/${r.id}`, { method: "DELETE" });
    } catch (e) { setError(detail(e)); } finally { setBusy(false); load(); }
  }
  function hide(id: string) {
    const next = [...hiddenIds().filter((x) => x !== id), id].slice(-50);
    try { localStorage.setItem(HIDDEN, JSON.stringify(next)); } catch {}
    setHidden(next);
  }

  const requests = data?.requests ?? [];
  const found = pathname.startsWith("/cluster") ? [] : (data?.found ?? []).filter((s) => !s.driven && !hidden.includes(s.id)).slice(0, 2);
  if (!requests.length && !found.length && !done && !error) return null;
  return (
    <div className="mb-6 space-y-3">
      {requests.map((r) => (
        <div key={r.id} role="alert" className="space-y-3 rounded-xl border border-amber-500/40 bg-amber-500/[0.08] px-4 py-3 text-sm">
          <p><span className="font-medium">{t("{name} ({address}) wants to add this server to its cluster", { name: r.name, address: r.address })}</span></p>
          <Code code={r.code} />
          <p className="text-xs text-zinc-600 dark:text-zinc-400">{t("Accept only if you asked for it and the other screen shows the same code: that server will be able to run code on this one.")}</p>
          <div className="flex gap-2">
            <Button variant="primary" disabled={busy} onClick={() => reply(r, true)}>{busy && <Spinner />}{t("Same code: accept")}</Button>
            <Button disabled={busy} onClick={() => reply(r, false)}>{t("Refuse")}</Button>
          </div>
        </div>
      ))}
      <ErrorText>{error}</ErrorText>
      {done && (
        <div role="status" className="space-y-2">
          <Notice>{t("Accepted: {name} now drives this server.", { name: done.name })}</Notice>
          <Notes notes={done.notes ?? []} />
          <Button variant="ghost" className="!px-2 text-xs" onClick={() => setDone(null)}>{t("Close")}</Button>
        </div>
      )}
      {found.map((s) => (
        <div key={s.id} role="status" className="flex flex-wrap items-center gap-3 rounded-xl border border-indigo-500/25 bg-indigo-500/[0.07] px-4 py-2.5 text-[13px]">
          <Server className="size-4 shrink-0 text-indigo-500" />
          <span className="min-w-0 flex-1">{t("Another server with Mas is on your network: {name}", { name: s.name })} <span className="mono text-xs text-zinc-500">{s.address}</span></span>
          <Link href="/cluster/" className="font-medium text-indigo-600 hover:underline dark:text-indigo-400">{t("Add it to the cluster")}</Link>
          <button type="button" onClick={() => hide(s.id)} className="text-xs text-zinc-500 hover:text-zinc-800 dark:hover:text-zinc-200">{t("Dismiss")}</button>
        </div>
      ))}
    </div>
  );
}

// -- if a server goes down -------------------------------------------------------------------------------------

export function TakeoverCard({ takeover, vip, minServers, hasServers, onChange }: { takeover: Takeover; vip: Vip | null; minServers: number; hasServers: boolean; onChange: () => void }) {
  const t = useT();
  const [address, setAddress] = useState(vip?.address ?? "");
  const [percent, setPercent] = useState(String(minServers));
  const [whatIf, setWhatIf] = useState<WhatIf[] | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [msg, setMsg] = useState("");
  useEffect(() => setAddress(vip?.address ?? ""), [vip?.address]);
  useEffect(() => setPercent(String(minServers)), [minServers]);
  useEffect(() => {
    if (!hasServers) { setWhatIf(null); return; }
    api<{ servers: WhatIf[] }>("/cluster/what-if").then((r) => setWhatIf(r.servers)).catch(() => {});
  }, [hasServers, takeover.auto, takeover.armed, minServers]);

  async function put(path: string, body: unknown) {
    setBusy(true); setError(""); setMsg("");
    try { await api(path, { method: "PUT", body }); setMsg(t("Saved.")); onChange(); } catch (e) { setError(detail(e)); } finally { setBusy(false); }
  }
  const n = Number(percent);
  return (
    <Card title={t("If a server goes down")} actions={hasServers ? (takeover.armed ? <Badge tone="emerald">{t("protected")}</Badge> : <Badge tone="amber">{t("not protected")}</Badge>) : undefined}>
      <div className="space-y-5 text-sm">
        <div className="space-y-1.5">
          <label className="flex items-start gap-2">
            <input type="checkbox" className="mt-1" checked={takeover.auto} disabled={busy} onChange={(e) => put("/cluster/takeover", { auto: e.target.checked })} />
            <span>{t("Another server takes over by itself if this one goes down")}<span className="block text-xs text-zinc-500">{t("After about 3 minutes of silence, and only once it has checked that it is not the one cut off from the network. Apps whose files or database live on this server are not started there.")}</span></span>
          </label>
          {takeover.auto && !takeover.armed && takeover.reason && <p className="text-xs text-amber-600 dark:text-amber-400">{takeover.reason}</p>}
        </div>

        {whatIf && whatIf.length > 0 && (
          <div className="space-y-2">
            <div className="text-[13px] font-medium">{t("If one stopped now:")}</div>
            <ul className="space-y-2">
              {whatIf.map((s) => (
                <li key={s.id}>
                  <div className="flex flex-wrap items-center gap-2">
                    <span>{s.name}</span>
                    {s.ok ? <Badge tone="emerald">{t("the others hold")}</Badge> : <Badge tone="red">{t("not covered")}</Badge>}
                    {s.load_percent !== null && <span className="text-xs text-zinc-500">{t("CPU at about {n} %", { n: s.load_percent })}</span>}
                  </div>
                  {s.reason && <p className="text-xs text-zinc-500">{s.reason}</p>}
                </li>
              ))}
            </ul>
          </div>
        )}

        <form className="space-y-2" onSubmit={(e: FormEvent) => { e.preventDefault(); put("/cluster/vip", { address: address.trim() || null }); }}>
          <Label title={t("Virtual IP (servers behind the same box)")} hint={t("A free address of your local network, outside the DHCP range of the box. The server in charge answers on it as well as on its own address, and the other one takes it over. Once it shows as active, point the port forwarding of the box to it, one time.")}>
            <div className="flex gap-2">
              <Input value={address} onChange={(e) => setAddress(e.target.value)} placeholder="192.168.1.250" className="mono" />
              <Button disabled={busy || address.trim() === (vip?.address ?? "")}>{t("Save")}</Button>
            </div>
          </Label>
          {vip && <div className="flex flex-wrap items-center gap-2">{vip.held ? <Badge tone="emerald">{t("active on this server")}</Badge> : <Badge tone="amber">{t("not active yet")}</Badge>}{vip.interface && <span className="mono text-xs text-zinc-500">{vip.interface}</span>}</div>}
          <p className="text-xs text-zinc-500">{t("Mas moves this address itself: do not install keepalived for the same one.")}</p>
        </form>

        <form className="space-y-2" onSubmit={(e: FormEvent) => { e.preventDefault(); put("/cluster/min-servers", { percent: n }); }}>
          <Label title={t("Servers always kept running (%)")} hint={t("During a maintenance, Mas never stops more servers at once than this allows.")}>
            <div className="flex gap-2">
              <Input type="number" min={1} max={100} value={percent} onChange={(e) => setPercent(e.target.value)} className="!w-24" />
              <Button disabled={busy || !(n >= 1 && n <= 100) || n === minServers}>{t("Save")}</Button>
            </div>
          </Label>
        </form>
        <ErrorText>{error}</ErrorText>
        <Notice>{msg}</Notice>
      </div>
    </Card>
  );
}

// -- maintenance -----------------------------------------------------------------------------------------------

export function MaintenanceCard({ nodes, onChange }: { nodes: ClusterNode[]; onChange: () => void }) {
  const t = useT();
  const [chosen, setChosen] = useState<number[]>([]);
  const [plan, setPlan] = useState<Plan | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [notes, setNotes] = useState<string[]>([]);
  const [asking, setAsking] = useState<{ servers: number[]; force: boolean } | null>(null);
  const name = (id: number) => nodes.find((n) => n.id === id)?.name ?? String(id);

  function pick(id: number, on: boolean) {
    setChosen(on ? [...chosen, id] : chosen.filter((x) => x !== id));
    setPlan(null); setNotes([]);
  }
  async function run(fn: () => Promise<void>) {
    setBusy(true); setError("");
    try { await fn(); } catch (e) { setError(detail(e)); } finally { setBusy(false); }
  }
  const check = (servers: number[]) => run(async () => { setNotes([]); setPlan(await api<Plan>("/cluster/maintenance/plan", { method: "POST", body: { servers } })); });
  function start(servers: number[], force: boolean) {
    setAsking(null);
    run(async () => {
      const r = await api<{ notes: string[]; handed_to: string | null }>("/cluster/maintenance/start", { method: "POST", body: { servers, force } });
      setNotes([...(r.handed_to ? [t("{name} is in charge now: continue from its dashboard.", { name: r.handed_to })] : []), ...r.notes]);
      const left = chosen.filter((x) => !servers.includes(x));
      setChosen(left); setPlan(null);
      onChange();
    });
  }
  const end = (id: number) => run(async () => {
    setNotes((await api<{ notes: string[] }>("/cluster/maintenance/end", { method: "POST", body: { server: id } })).notes);
    setPlan(null);
    onChange();
  });

  return (
    <Card title={t("Maintenance")}>
      <div className="space-y-4 text-sm">
        <p className="text-zinc-500">{t("Tick the servers you have to stop (update, restart, disk…). Mas says in which order, so that enough servers stay up, and sends their visitors to the others.")}</p>
        <ul className="space-y-2">
          {nodes.map((s) => (
            <li key={s.id} className="flex flex-wrap items-center justify-between gap-2">
              <label className="flex items-center gap-2">
                <input type="checkbox" disabled={s.maintenance || busy} checked={chosen.includes(s.id)} onChange={(e) => pick(s.id, e.target.checked)} />
                <span>{s.name}{s.id === 0 ? ` (${t("this server")})` : ""}</span>
              </label>
              {s.maintenance && <span className="flex items-center gap-2"><Badge tone="amber">{t("in maintenance")}</Badge><Button className="!h-7 text-xs" disabled={busy} onClick={() => end(s.id)}>{t("End maintenance")}</Button></span>}
            </li>
          ))}
        </ul>
        {!plan && <Button variant="primary" disabled={busy || chosen.length === 0} onClick={() => check(chosen)}>{busy && <Spinner />}{t("Check")}</Button>}
        {plan && (
          <div className="space-y-3">
            {plan.waves.length > 0 && (
              <ol className="space-y-3">
                {plan.waves.map((w, i) => (
                  <li key={i} className="rounded-lg border border-zinc-200 p-3 dark:border-white/[0.08]">
                    <div className="flex flex-wrap items-center gap-2">
                      <span className="font-medium">{i + 1}. {w.servers.map((s) => s.name).join(", ")}</span>
                      <span className="text-xs text-zinc-500">{i === 0 ? t("can stop now") : t("then, once the previous ones are back")}</span>
                    </div>
                    <p className="mt-1 text-xs text-zinc-500">{t("Meanwhile: {names}", { names: w.remaining.join(", ") })}{w.load_percent !== null ? ` · ${t("CPU at about {n} %", { n: w.load_percent })}` : ""}</p>
                    {w.servers.some((s) => s.id === 0) && <p className="mt-1 text-xs text-amber-600 dark:text-amber-400">{t("This server is the one in charge: another one takes the lead first, and you continue from its dashboard.")}</p>}
                    {w.warnings.length > 0 && <ul className="mt-1 list-disc pl-5 text-xs text-amber-600 dark:text-amber-400">{w.warnings.map((x, j) => <li key={j}>{x}</li>)}</ul>}
                    {i === 0 && <Button variant="primary" className="mt-3" disabled={busy} onClick={() => setAsking({ servers: w.servers.map((s) => s.id), force: false })}>{busy && <Spinner />}{t("Start the maintenance")}</Button>}
                  </li>
                ))}
              </ol>
            )}
            {plan.blocked.map((b) => (
              <div key={b.id} className="space-y-2 rounded-lg border border-rose-400/30 bg-rose-500/[0.06] p-3">
                <p><span className="font-medium">{b.name}</span> · {t("cannot stop now")}</p>
                <p className="text-xs text-zinc-600 dark:text-zinc-400">{b.reason}</p>
                <Button className="!h-7 text-xs" disabled={busy} onClick={() => setAsking({ servers: [b.id], force: true })}>{t("Stop it anyway")}</Button>
              </div>
            ))}
            <Button variant="ghost" className="!px-2 text-xs" onClick={() => setPlan(null)}>{t("Back")}</Button>
          </div>
        )}
        <ErrorText>{error}</ErrorText>
        <Notes notes={notes} />
      </div>
      <ConfirmDialog open={asking !== null} danger={asking?.force}
        title={asking ? t("Put {names} in maintenance?", { names: asking.servers.map(name).join(", ") }) : ""}
        message={asking?.force ? t("Mas advises against it: the servers left may be too slow, or some sites may stop answering until the maintenance ends.") : t("Its visitors go to the other servers. Mas does not restart nor stop the machine: do your work, then end the maintenance here.")}
        confirmLabel={asking?.force ? t("Stop it anyway") : t("Start the maintenance")}
        onConfirm={() => asking && start(asking.servers, asking.force)} onCancel={() => setAsking(null)} />
    </Card>
  );
}
