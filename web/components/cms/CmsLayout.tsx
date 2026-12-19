"use client";

import { RobotPill } from "@/components/RobotPill";
import Link from "next/link";
import { usePathname, useSearchParams } from "next/navigation";
import { createContext, useContext, useEffect, useMemo, useState, type ReactNode } from "react";
import { Archive, Eye, ScanSearch,
  Activity, BarChart3, Bell, Cookie, FileSignature, HeartPulse, Search, ShieldCheck, ExternalLink, FileText, Image as ImageIcon, LayoutDashboard, LogOut, Menu, Moon, Newspaper,
  Server, Settings as SettingsIcon, Sun, Users, X,
} from "lucide-react";
import { Logo } from "@/components/Shell";
import { Avatar, myAvatarUrl, shownName } from "@/components/Avatar";
import { Button } from "@/components/cms/ui/button";
import { DropdownMenu, DropdownMenuContent, DropdownMenuItem, DropdownMenuLabel, DropdownMenuSeparator, DropdownMenuTrigger } from "@/components/cms/ui/dropdown-menu";
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/cms/ui/select";
import { Skeleton } from "@/components/cms/ui/skeleton";
import { SiteInbox } from "@/components/cms/Inbox";
import { Palette } from "@/components/cms/Palette";
import { Toaster } from "sonner";
import { api, rememberSession, stopViewAs, viewingAs, type CmsOverview, type CmsSite, type Session, type SitePerm } from "@/lib/api";
import { LanguagePicker, useT } from "@/lib/i18n";
import { useTheme } from "@/lib/theme";
import { cn } from "@/lib/utils";

interface CmsContextValue {
  session: Session;
  sites: CmsSite[];
  site: CmsSite | null;
  overview: CmsOverview | null;
  reloadOverview: () => void;
}
const CmsContext = createContext<CmsContextValue | null>(null);
export function useCms() {
  const ctx = useContext(CmsContext);
  if (!ctx) throw new Error("useCms outside CmsLayout");
  return ctx;
}

const SITE_KEY = "mas-cms-site";

function NavLink({ href, active, icon: Icon, children, count }: { href: string; active: boolean; icon: typeof FileText; children: ReactNode; count?: number }) {
  return (
    <Link href={href}
      className={cn("group flex items-center gap-2.5 rounded-lg px-3 py-2 text-[13.5px] transition-all",
        active ? "bg-sidebar-accent font-medium text-foreground shadow-[0_0_0_1px_var(--border),0_1px_2px_rgb(0_0_0/0.04)]" : "text-sidebar-foreground hover:bg-sidebar-accent/70 hover:text-foreground")}>
      <Icon className={cn("size-4 shrink-0 transition-colors", active ? "text-brand" : "opacity-70 group-hover:opacity-100")} />
      <span className="min-w-0 flex-1 truncate">{children}</span>
      {count != null && <span className="text-xs text-sidebar-foreground/60">{count}</span>}
    </Link>
  );
}

function Group({ title, children }: { title: string; children: ReactNode }) {
  return (
    <div className="space-y-0.5">
      <div className="px-3 pb-1.5 pt-6 text-[10.5px] font-medium uppercase tracking-[0.12em] text-sidebar-foreground/55">{title}</div>
      {children}
    </div>
  );
}

function Sidebar({ onNavigate }: { onNavigate: () => void }) {
  const t = useT();
  const { session, sites, site, overview } = useCms();
  const pathname = usePathname();
  const params = useSearchParams();
  const q = site ? `app=${encodeURIComponent(site.id)}` : "";
  const here = (p: string) => pathname.startsWith(p);
  const collection = params.get("c");
  const page = params.get("p");
  const may = (p: SitePerm) => !!site?.perms?.includes(p);

  return (
    <div className="flex h-full flex-col border-r border-sidebar-border bg-sidebar text-sidebar-foreground" onClick={(e) => { if ((e.target as HTMLElement).closest("a")) onNavigate(); }}>
      <div className="flex h-16 items-center gap-2.5 px-5">
        <Logo className="h-6 w-6" />
        <span className="text-[17px] font-semibold tracking-tight text-foreground">mas</span>
        <span className="rounded-full bg-foreground px-2 py-0.5 text-[9.5px] font-semibold uppercase tracking-[0.1em] text-background">CMS</span>
      </div>
      <nav className="flex-1 overflow-y-auto px-3 pb-4">
        <div className="pt-3">
          <NavLink href="/cms/" active={pathname === "/cms/" || pathname === "/cms"} icon={LayoutDashboard}>{t("Dashboard")}</NavLink>
        </div>
        {site && overview && (
          <>
            {overview.collections.length > 0 && (
              <Group title={t("Content")}>
                {overview.collections.map((c) => (
                  <NavLink key={c.id} href={`/cms/content/?${q}&c=${encodeURIComponent(c.id)}`} icon={Newspaper}
                    active={(here("/cms/content") || here("/cms/entry")) && collection === c.id} count={c.total}>{c.label}</NavLink>
                ))}
              </Group>
            )}
            {overview.pages.length > 0 && (
              <Group title={t("Pages")}>
                {overview.pages.map((p) => (
                  <NavLink key={p.id} href={`/cms/pages/?${q}&p=${encodeURIComponent(p.id)}`} icon={FileText}
                    active={here("/cms/pages") && page === p.id}>{p.label}</NavLink>
                ))}
              </Group>
            )}
            <Group title={t("Site")}>
              {may("content") && <NavLink href={`/cms/media/?${q}`} icon={ImageIcon} active={here("/cms/media")}>{t("Media")}</NavLink>}
              {site.domain && may("stats") && <NavLink href={`/cms/audience/?${q}`} icon={BarChart3} active={here("/cms/audience")}>{t("Statistics")}</NavLink>}
              {site.domain && may("stats") && <NavLink href={`/cms/uptime/?${q}`} icon={HeartPulse} active={here("/cms/uptime")}>{t("Availability")}</NavLink>}
              {site.domain && may("seo") && <NavLink href={`/cms/seo/?${q}`} icon={ScanSearch} active={here("/cms/seo")}>{t("Search engines")}</NavLink>}
              {may("privacy") && <NavLink href={`/cms/compliance/?${q}`} icon={ShieldCheck} active={here("/cms/compliance")}>{t("Compliance")}</NavLink>}
              {may("privacy") && <NavLink href={`/cms/legal/?${q}`} icon={FileSignature} active={here("/cms/legal")}>{t("Legal pages")}</NavLink>}
              {may("privacy") && <NavLink href={`/cms/cookies/?${q}`} icon={Cookie} active={here("/cms/cookies")}>{t("Cookie banner")}</NavLink>}
              {may("content") && <NavLink href={`/cms/activity/?${q}`} icon={Activity} active={here("/cms/activity")}>{t("History")}</NavLink>}
            </Group>
          </>
        )}
        {site && !overview && <div className="space-y-2 px-3 pt-6"><Skeleton className="h-4 bg-sidebar-accent" /><Skeleton className="h-4 bg-sidebar-accent" /><Skeleton className="h-4 w-2/3 bg-sidebar-accent" /></div>}
        {session.role === "admin" && (
          <Group title={t("Administration")}>
            <NavLink href="/cms/users/" icon={Users} active={here("/cms/users")}>{t("Users")}</NavLink>
            {site && <NavLink href={`/cms/backups/?${q}`} icon={Archive} active={here("/cms/backups")}>{t("Backups")}</NavLink>}
            <NavLink href={`/cms/notifications/?${q}`} icon={Bell} active={here("/cms/notifications")}>{t("Notifications")}</NavLink>
          </Group>
        )}
      </nav>
      <div className="border-t border-sidebar-border p-3">
        {session.role === "admin"
          ? <NavLink href="/" icon={Server} active={false}>{t("Server dashboard")}</NavLink>
          : <NavLink href="/cms/account/" icon={SettingsIcon} active={here("/cms/account")}>{t("Account")}</NavLink>}
      </div>
      {sites.length === 0 && null}
    </div>
  );
}

function Topbar({ onMenu, onSearch }: { onMenu: () => void; onSearch: () => void }) {
  const t = useT();
  const { session, sites, site } = useCms();
  const { setMode } = useTheme();
  const pathname = usePathname();
  const [dark, setDark] = useState(false);
  useEffect(() => setDark(document.documentElement.classList.contains("dark")), []);

  function switchSite(id: string) {
    try { localStorage.setItem(SITE_KEY, id); } catch {}
    const next = new URLSearchParams(window.location.search);
    next.set("app", id);
    next.delete("c"); next.delete("p"); next.delete("slug");
    const base = pathname.startsWith("/cms/entry") ? "/cms/" : pathname;
    window.location.href = `${base}?${next.toString()}`;
  }

  async function logout() {
    await api("/logout", { method: "POST" }).catch(() => {});
    window.location.href = "/login/";
  }

  return (
    <header className="sticky top-0 z-30 flex h-16 items-center gap-3 border-b border-border/60 bg-background/75 px-5 backdrop-blur-xl sm:px-8">
      <Button variant="ghost" size="icon" className="lg:hidden" onClick={onMenu} aria-label={t("Menu")}><Menu /></Button>
      {sites.length > 0 && site && (
        <Select value={site.id} onValueChange={switchSite}>
          <SelectTrigger className="h-9 w-auto min-w-44 max-w-64 gap-2 bg-card text-[13px] font-medium shadow-[0_0_0_1px_var(--border)]"><SelectValue /></SelectTrigger>
          <SelectContent>{sites.map((s) => <SelectItem key={s.id} value={s.id}>{s.name}</SelectItem>)}</SelectContent>
        </Select>
      )}
      {site?.url && (
        <a href={site.url} target="_blank" rel="noreferrer"
          className="hidden items-center gap-1.5 text-[13px] text-muted-foreground hover:text-foreground sm:inline-flex">
          <ExternalLink className="size-3.5" />{t("View site")}
        </a>
      )}
      <div className="ml-auto flex items-center gap-1">
        <RobotPill admin={session.role === "admin"} />
        <button type="button" onClick={onSearch} className="hidden h-9 items-center gap-8 rounded-lg bg-card px-3 text-xs text-muted-foreground shadow-[0_0_0_1px_var(--border)] transition hover:text-foreground sm:flex" aria-label={t("Search…")}>
          <span className="flex items-center gap-2"><Search className="size-3.5" />{t("Search…")}</span><kbd className="rounded-md bg-muted px-1.5 py-0.5 text-[10px] font-medium">⌘K</kbd>
        </button>
        <LanguagePicker className="hidden h-9 rounded-lg bg-card px-2.5 text-xs shadow-[0_0_0_1px_var(--border)] sm:block" />
        {site && site.perms?.includes("content") && <SiteInbox site={site} />}
        <Button variant="ghost" size="icon" aria-label={t("Theme")}
          onClick={() => { const next = !dark; setDark(next); setMode(next ? "dark" : "light"); }}>
          {dark ? <Sun /> : <Moon />}
        </Button>
        <DropdownMenu>
          <DropdownMenuTrigger asChild>
            <button className="rounded-full focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"><Avatar name={shownName(session)} src={myAvatarUrl(session)} size={32} /></button>
          </DropdownMenuTrigger>
          <DropdownMenuContent align="end" className="w-56">
            <DropdownMenuLabel>
              <div>{session.display_name || session.nickname || session.username}</div>
              <div className="text-xs font-normal text-muted-foreground">{session.nickname && session.display_name ? `${session.nickname} · ` : ""}@{session.username} · {session.role === "admin" ? t("Administrator") : t("Editor")}</div>
            </DropdownMenuLabel>
            <DropdownMenuSeparator />
            <DropdownMenuItem asChild><Link href={session.role === "admin" ? "/settings/" : "/cms/account/"}><SettingsIcon />{t("Account")}</Link></DropdownMenuItem>
            {session.role === "admin" && <DropdownMenuItem asChild><Link href="/"><Server />{t("Server dashboard")}</Link></DropdownMenuItem>}
            <DropdownMenuItem onSelect={logout} destructive><LogOut />{t("Log out")}</DropdownMenuItem>
          </DropdownMenuContent>
        </DropdownMenu>
      </div>
    </header>
  );
}

function Frame({ children }: { children: ReactNode }) {
  const [session, setSession] = useState<Session | null>(null);
  const [sites, setSites] = useState<CmsSite[] | null>(null);

  useEffect(() => {
    api<Session>("/session").then((s) => { rememberSession(s); setSession(s); }).catch(() => {
      if (viewingAs()) stopViewAs();  // the account previewed is gone: back to the administrator's own view
      else window.location.href = "/login/";
    });
    api<CmsSite[]>("/cms/sites").then(setSites).catch(() => setSites([]));
  }, []);

  // The static export renders this loading state. Nothing above it reads the URL (useSearchParams), so the page
  // has no client-only Suspense boundary: React hydrated one wrongly now and then (#418 on /cms).
  if (!session || sites === null) {
    return <div className="cms cms-page flex min-h-screen items-center justify-center"><Logo className="h-10 w-10 animate-pulse" /></div>;
  }
  return <Shell session={session} sites={sites}>{children}</Shell>;
}

/** The frame once the account and its sites are known: only ever rendered in the browser. */
function Shell({ session, sites, children }: { session: Session; sites: CmsSite[]; children: ReactNode }) {
  const t = useT();
  const params = useSearchParams();
  const [overview, setOverview] = useState<CmsOverview | null>(null);
  const [overviewKey, setOverviewKey] = useState(0);
  const [open, setOpen] = useState(false);
  const [palette, setPalette] = useState(false);
  const wanted = params.get("app");

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => { if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === "k") { e.preventDefault(); setPalette((p) => !p); } };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, []);

  const site = useMemo(() => {
    if (!sites.length) return null;
    let remembered: string | null = null;
    try { remembered = localStorage.getItem(SITE_KEY); } catch {}
    return sites.find((s) => s.id === wanted) ?? sites.find((s) => s.id === remembered) ?? sites[0];
  }, [sites, wanted]);

  useEffect(() => {
    if (!site) return setOverview(null);
    setOverview(null);
    api<CmsOverview>(`/cms/sites/${encodeURIComponent(site.id)}/overview`).then(setOverview).catch(() => setOverview({ pages: [], collections: [] }));
  }, [site, overviewKey]);

  const ctx: CmsContextValue = { session, sites, site, overview, reloadOverview: () => setOverviewKey((k) => k + 1) };
  return (
    <CmsContext.Provider value={ctx}>
      <div className="cms cms-page min-h-screen text-sm">
        <aside className="fixed inset-y-0 left-0 z-40 hidden w-60 lg:block"><Sidebar onNavigate={() => {}} /></aside>
        {open && (
          <div className="fixed inset-0 z-50 lg:hidden">
            <div className="absolute inset-0 bg-black/40 backdrop-blur-sm" onClick={() => setOpen(false)} />
            <aside className="absolute inset-y-0 left-0 w-64">
              <Sidebar onNavigate={() => setOpen(false)} />
              <Button variant="ghost" size="icon" className="absolute right-2 top-3" onClick={() => setOpen(false)} aria-label={t("Close")}><X /></Button>
            </aside>
          </div>
        )}
        <div className="lg:pl-60">
          {session.viewed_by && <ViewAsBanner name={session.username} />}
          <Topbar onMenu={() => setOpen(true)} onSearch={() => setPalette(true)} />
          <main className="mx-auto max-w-6xl px-5 py-10 sm:px-10">{children}</main>
        </div>
        <Palette open={palette} onClose={() => setPalette(false)} site={site} sites={sites} overview={overview} admin={session.role === "admin"} />
        <Toaster position="bottom-right" richColors closeButton />
      </div>
    </CmsContext.Provider>
  );
}

/** Shown while an administrator looks at the CMS through an editor's account. */
function ViewAsBanner({ name }: { name: string }) {
  const t = useT();
  return (
    <div className="flex flex-wrap items-center gap-3 bg-amber-400 px-5 py-2 text-[13px] text-amber-950 sm:px-8">
      <Eye className="size-4 shrink-0" />
      <span className="min-w-0 flex-1">{t("You see the CMS as {name} sees it. Read only: nothing can be changed from here.", { name })}</span>
      <button type="button" onClick={stopViewAs} className="rounded-md bg-amber-950 px-3 py-1 text-xs font-medium text-amber-50 hover:bg-amber-900">{t("Back to my view")}</button>
    </div>
  );
}

/** The CMS back-office frame: dark sidebar, top bar, content. Every /cms page renders inside it. */
export function CmsLayout({ children }: { children: ReactNode }) {
  return <Frame>{children}</Frame>;
}

export function PageTitle({ title, description, actions }: { title: ReactNode; description?: ReactNode; actions?: ReactNode }) {
  return (
    <div className="mb-8 flex flex-wrap items-end justify-between gap-4">
      <div className="min-w-0">
        <h1 className="truncate font-display text-[44px] font-normal leading-[1.05] tracking-[-0.02em]">{title}</h1>
        {description && <p className="mt-2 max-w-2xl text-[15px] leading-relaxed text-muted-foreground">{description}</p>}
      </div>
      {actions && <div className="flex items-center gap-2">{actions}</div>}
    </div>
  );
}

/** Shown when the account has no site yet. */
export function NoSite() {
  const t = useT();
  const { session } = useCms();
  return (
    <div className="rounded-lg border border-dashed p-10 text-center">
      <p className="font-medium">{t("No site yet")}</p>
      <p className="mt-1 text-sm text-muted-foreground">
        {session.role === "admin" ? t("Link an app to GitHub first.") : t("Your administrator has not given you access to a site yet.")}
      </p>
    </div>
  );
}
