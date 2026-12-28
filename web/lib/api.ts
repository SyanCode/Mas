import { tr } from "@/lib/i18n";

export type Status = "running" | "stopped" | "errored" | "unknown";
export type ServiceType = "php" | "nextjs" | "node" | "python" | "static" | "unknown";
export const SERVICE_TYPES: ServiceType[] = ["php", "nextjs", "node", "python", "static", "unknown"];

export interface Commit {
  sha: string;
  subject: string | null;
  author: string | null;
  date: string | null;
}

/** Live state of a service (GET /services/{id}/runtime). */
export interface ServiceRuntime {
  process: { processes: number; threads: number; memory_mb: number; cpu_percent: number | null; started_at: string | null } | null;
  systemd: {
    unit: string; description: string | null; enabled: string | null; state: string | null; restarts: number | null;
    tasks: number | null; memory_mb: number | null; memory_peak_mb: number | null; cpu_seconds: number | null;
    started_at: string | null; unit_file: string | null;
  } | null;
  docker: {
    image: string | null; started_at: string | null; health: string | null; restarts: number | null;
    restart_policy: string | null; compose_project: string | null; memory_mb: number | null;
    memory_limit_mb: number | null; cpu_percent: number | null;
  } | null;
  ports: { port: number; address: string; public: boolean }[];
  links: { kind: "web" | "port" | "tunnel"; url: string; port?: number; command?: string }[];
  app: { id: string; name: string } | null;
}

export interface Service {
  id: string;
  name: string;
  /** The Mas app this service belongs to (its site, unit or folder). */
  app?: { id: string; name: string } | null;
  display_name: string | null;
  notes: string | null;
  domains: string[];
  type: ServiceType;
  type_source: "detected" | "manual";
  manager: string;
  path: string | null;
  port: number | null;
  pid: number | null;
  user: string | null;
  status: Status;
  ssl_expires: string | null;
  git_remote: string | null;
  git_branch: string | null;
  last_commit: Commit | null;
  unit: string | null;
  upstream: string | null;
  routes: string[];
  nginx_files: string[];
  https_redirect: boolean;
  cmdline: string | null;
  actions: string[];
  confirm_actions: string[];
  history?: HistoryEntry[];
}

export interface HistoryEntry {
  id: number;
  at: string;
  actor: string;
  service_id: string | null;
  action: string;
  command: string | null;
  ok: boolean;
  detail: string | null;
}

export interface Session {
  username: string;
  csrf: string;
  totp_enabled: boolean;
  role: "admin" | "editor" | "author" | "viewer";
  version: string;
  display_name?: string | null;
  nickname?: string | null;
  bio?: string | null;
  has_avatar?: boolean;
  avatar_v?: number;
  viewed_by?: string | null;  // "view as": the administrator previewing this account
}

// -- CMS ------------------------------------------------------------------------

export type CmsFieldType =
  | "text" | "textarea" | "markdown" | "number" | "boolean" | "select" | "url" | "email" | "date" | "color" | "image" | "list";

export interface CmsField {
  key: string;
  type: CmsFieldType;
  label: string;
  help: string;
  required: boolean;
  placeholder?: string;
  min?: number;
  max?: number;
  integer?: boolean;
  options?: { value: string; label: string }[];
  max_kb?: number;
  dir?: string;
  url?: string;
  fields?: CmsField[];
  min_items?: number;
  max_items?: number;
  item_label?: string;
}

export interface CmsPage {
  id: string;
  label: string;
  description: string;
  file: string;
  fields: CmsField[];
  values: Record<string, unknown>;
  sha: string | null;
}

/** A repository with a valid mas.cms.json: its client can edit it from the CMS. */
export interface CmsCompat {
  compatible: boolean;
  pages: number;
  collections: number;
  storage: ("git" | "supabase")[];
  error: string | null;
}

export type CmsEntrySummary = { slug: string } & Record<string, unknown>;

export interface CmsCollection {
  id: string;
  label: string;
  description: string;
  item_label: string;
  storage: "git" | "supabase";
  dir: string | null;
  table: string | null;
  fields: CmsField[];
  title_field: string;
  sort_field: string | null;
  drafts: boolean;
  entries: CmsEntrySummary[];
  error: string | null;
}

export type CmsStatus = "published" | "draft" | "scheduled";

export interface CmsEntry {
  slug: string;
  values: Record<string, unknown>;
  sha: string | null;
  status?: CmsStatus;
  publish_at?: string | null;
}

export interface TrafficDay { day: string; requests: number; pageviews: number; visitors: number; converted?: number }
export interface TrafficReport {
  days: TrafficDay[];
  totals: { requests: number; pageviews: number; visitors: number } | null;
  top_pages: { path: string; views: number }[];
  countries?: { code: string; visitors: number }[];
  goals?: { goal: string; hits: number; visitors: number; rate: number }[];
  cdn?: { share: number; snippet: string } | null;
  sources?: { kind: string; name: string; visitors: number }[];
  devices?: Record<string, number>;
  browsers?: { name: string; visitors: number }[];
  funnel?: { step: string; visitors: number }[];
  goal_paths?: string[];
  funnel_steps?: string[];
  conversion?: { visitors: number; rate: number };
  geo?: boolean;
  attribution?: string;
}

export interface ComplianceFinding {
  id: string; level: "critical" | "warning" | "info" | "pass"; category: string; title: string; detail: string; fix: string;
  where: string; new?: boolean;
}
export interface ComplianceAudit {
  id: number; host: string; score: number; verdict: "ok" | "attention" | "blocking";
  counts: Record<"critical" | "warning" | "info" | "pass", number>; findings: ComplianceFinding[]; pages: string[];
  at: string; trigger: string; release_id: number | null; browser?: { used: boolean };
}
export interface ComplianceReport {
  latest: ComplianceAudit | null;
  history: { id: number; at: string; score: number; verdict: string; trigger: string; release_id: number | null }[];
  domain: string | null;
  manual: string[];
  browser?: boolean;
}

export interface UptimeReport {
  uptime: number | null; checks: number; avg_ms: number | null; p95_ms: number | null; up_now: boolean | null; last_check: string | null;
  days: { day: string; checks: number; uptime: number | null; ms: number | null }[];
  latency: { hour: string; ms: number; ok: boolean }[];
  incidents: { id: number; started: string; ended: string | null; reason: string | null }[];
  status_page: boolean;
}

export interface CmsChange { id: number; sha: string; at: string; actor: string; scope: string; summary: string; reverted: boolean; undoable: boolean }

export interface CmsActivity {
  id: number;
  at: string;
  actor: string;
  action: string;
  ok: boolean;
  detail: string | null;
  site: string | null;
  app_id: string | null;
}

export interface CmsDashboard {
  sites: (CmsSite & { visits: TrafficReport | null; scheduled: { cid: string; slug: string; publish_at: string }[]; compliance?: { score: number; verdict: string; at: string } | null })[];
  totals: { pageviews: number; visitors: number; requests: number };
  days: { day: string; pageviews: number; visitors: number }[];
  countries: { code: string; visitors: number }[];
  scheduled: number;
  activity: CmsActivity[];
  editors: number | null;
}

export interface CmsOverview {
  pages: { id: string; label: string }[];
  collections: {
    id: string; label: string; item_label: string; drafts: boolean; title_field: string;
    total: number; published: number; draft: number; scheduled: number;
    recent: CmsEntrySummary[]; error: string | null;
  }[];
}

export interface CmsMedia {
  items: { name: string; dir: string; value: string; size: number | null; used_in: string[] }[];
  folders: string[];
  max_kb: number;
  supabase: boolean;
}

/** What an account may do on one site of the CMS ("publish" brings "content"). */
export type SitePerm = "content" | "publish" | "stats" | "seo" | "privacy";
export const SITE_PERMS: SitePerm[] = ["content", "publish", "stats", "seo", "privacy"];

export interface CmsSite {
  id: string;
  name: string;
  domain: string | null;
  url: string | null;
  perms: SitePerm[];
  last_release: { id: number; status: ReleaseStatus; trigger: string; message: string | null; created_at: string; finished_at: string | null } | null;
}

export interface CmsUser {
  id: number;
  username: string;
  role: "admin" | "editor" | "author" | "viewer";
  totp_enabled: boolean;
  created_at: string;
  apps: string[];
  access?: Record<string, SitePerm[]>;
  display_name?: string | null;
  nickname?: string | null;
  has_avatar?: boolean;
  avatar_v?: number;
}

export interface LogSource {
  name: string;
  lines: string[];
  error: string | null;
}

export interface ActionResult {
  ok: boolean;
  action: string;
  command: string[];
  output: string;
}

export interface Check {
  level: "error" | "warning" | "info";
  category: string;
  title: string;
  detail: string;
  fix: string | null;
  /** One-click fix applied by Mas (the browser only names it). */
  action: { id: string; label: string; confirm: string; danger: boolean } | null;
  target: string | null;
}

export type ReleaseStatus = "queued" | "building" | "live" | "failed" | "superseded";

export interface Release {
  id: number;
  app_id: string;
  sha: string | null;
  message: string | null;
  author: string | null;
  trigger: string;
  actor: string | null;
  status: ReleaseStatus;
  path: string | null;
  error: string | null;
  created_at: string;
  finished_at: string | null;
}

export interface App {
  id: string;
  source?: "github" | "gitlab";
  repo_url?: string | null;
  environment?: string;
  name: string;
  repo: string;
  branch: string;
  installation_id: number | null;
  domain: string | null;
  type: ServiceType;
  port: number | null;
  mode: "managed" | "adopted" | "stack";
  service_id: string | null;
  path: string | null;
  root_dir: string;
  /** Servers of the cluster running a copy (ids), and the copies that answered at the last deploy. */
  cluster?: number[];
  cluster_backends?: string[];
  build_command: string | null;
  start_command: string | null;
  auto_deploy: boolean;
  has_env: boolean;
  instances: number;
  instance_ports: number[];
  backends: string[];
  /** Ready-made service (mode "stack"): its template, options and published ports. */
  stack: { template: string; options: Record<string, unknown>; ports: Record<string, number> } | null;
  current_release: number | null;
  current: Release | null;
  /** Watched after its deploy until then (seconds): rolled back on its own if it crashes. */
  watch_until?: number | null;
  last_release: Release | null;
  releases?: Release[];
  /** Project (several repositories deployed together) the app belongs to. */
  project: string | null;
  /** Frozen app (auto_deploy off): the pushes recorded since, not built. */
  pending: { sha: string; message: string; author: string; commits: number; at: string } | null;
  /** Created by an agent: names of the variables a human must fill before the first build. */
  pending_env?: string[];
}

/** GET /deploy/freeze */
export interface FreezeState {
  frozen: boolean;
  frozen_apps: string[];
  waiting: string[];
}

export interface Folder {
  id: number;
  name: string;
  parent_id: number | null;
  color: string | null;
  position: number;
}

export interface FolderItem {
  kind: "app" | "service";
  item_id: string;
  folder_id: number;
}

/** One app of mas.project.json. */
export interface ProjectApp {
  id: string;
  repo: string;
  branch: string | null;
  domain: string | null;
  type: string | null;
  root_dir: string;
  build_command: string | null;
  start_command: string | null;
  env: Record<string, string>;
  depends_on: string[];
}

export interface ProjectManifest {
  name: string;
  id: string;
  env: Record<string, string>;
  apps: ProjectApp[];
}

export interface ProjectSource {
  repo: string;
  branch: string;
  installation_id: number;
}

/** A project, or what importing a mas.project.json would do. */
export interface ProjectPlan {
  manifest: ProjectManifest;
  apps: (ProjectApp & { exists: boolean; problem: string | null; app: App | null })[];
  order: string[];
  file: string;
}

export interface Project extends ProjectPlan {
  id: string;
  name: string;
  source: ProjectSource | null;
  updated_at: string;
}

export interface StackField {
  key: string;
  label: string;
  type: "text" | "textarea" | "number" | "select" | "boolean";
  default?: string | number | boolean;
  options?: string[];
  help?: string;
  required?: boolean;
  min?: number;
  max?: number;
}

export interface StackTemplate {
  id: string;
  name: string;
  category: "games" | "mail" | "web" | "other";
  description: string;
  fields: StackField[];
  needs_domain: boolean;
  domain_label: string;
  web: boolean;
  image: string;
  ports: { name: string; container: number; protocol: string; label: string; fixed: boolean }[];
  ram_mb: number;
  actions: { id: string; label: string; fields: StackField[] }[];
}

export interface GitHubStatus {
  configured: boolean;
  app_id: number | null;
  slug: string | null;
  install_url?: string;
  webhook_url: string;
  installations: { id: number; account: string }[];
  error: string | null;
}

export interface Repo {
  full_name: string;
  default_branch: string;
  private: boolean;
  installation_id: number;
  owner: string;
  owner_type: "User" | "Organization";
  description: string;
  language: string | null;
  pushed_at: string | null;
  archived: boolean;
  source?: "github" | "gitlab";
}

export interface ProviderField {
  name: string;
  label: string;
  secret: boolean;
  options: string[];
}

export interface ProviderInfo {
  type: string;
  label: string;
  help: string;
  token_urls: Record<string, string>;
  fields: ProviderField[];
}

export interface DnsStatus {
  providers: { type: string; label: string; account: string | null }[];
  catalog: ProviderInfo[];
  ipv4: string | null;
  ipv6: string | null;
  suggested_ipv4: string | null;
}

export interface DnsZone {
  zone: string;
  provider: string;
  label: string;
}

export interface DnsCheck {
  domain: string;
  provider: string;
  records: { type: string; target: string }[];
  points_here: boolean;
  points_elsewhere: boolean;
  cname: boolean;
  used_by: string | null;
}

export class ApiError extends Error {
  constructor(public status: number, public detail: string) {
    super(detail);
  }
}

let csrf: string | null = null;

/** "View as": this tab shows the CMS as an editor sees it (the server answers with their rights, read only). */
const VIEW_AS_KEY = "mas-view-as";
export function viewingAs(): { id: number; name: string } | null {
  if (typeof window === "undefined") return null;
  try { return JSON.parse(sessionStorage.getItem(VIEW_AS_KEY) ?? "null"); } catch { return null; }
}
export function startViewAs(user: { id: number; username: string }) {
  try { sessionStorage.setItem(VIEW_AS_KEY, JSON.stringify({ id: user.id, name: user.username })); } catch {}
  window.location.href = "/cms/";
}
export function stopViewAs() {
  try { sessionStorage.removeItem(VIEW_AS_KEY); } catch {}
  window.location.href = "/cms/users/";
}

export function rememberSession(s: Session) {
  csrf = s.csrf;
}

// While the tab is hidden, reads wait until it is visible again, and the same read is sent only once: the pages that
// poll every few seconds cost nothing (no request, no work for Mas) in a tab nobody looks at.
const hiddenReads = new Map<string, Promise<unknown>>();

function whenVisible(): Promise<void> {
  return new Promise((resolve) => {
    const check = () => {
      if (document.hidden) return;
      document.removeEventListener("visibilitychange", check);
      resolve();
    };
    document.addEventListener("visibilitychange", check);
  });
}

export async function api<T>(path: string, init: { method?: string; body?: unknown } = {}): Promise<T> {
  if ((init.method ?? "GET") === "GET" && typeof document !== "undefined" && document.hidden) {
    let waiting = hiddenReads.get(path);
    if (!waiting) {
      waiting = whenVisible().then(() => {
        hiddenReads.delete(path);
        return request<T>(path, init);
      });
      hiddenReads.set(path, waiting);
    }
    return waiting as Promise<T>;
  }
  return request<T>(path, init);
}

async function request<T>(path: string, init: { method?: string; body?: unknown } = {}): Promise<T> {
  const method = init.method ?? "GET";
  const headers: Record<string, string> = { Accept: "application/json" };
  if (init.body !== undefined) headers["Content-Type"] = "application/json";
  if (method !== "GET" && csrf) headers["X-CSRF-Token"] = csrf;
  const as = viewingAs();
  if (as) headers["X-Mas-View-As"] = String(as.id);

  const res = await fetch(`/api${path}`, {
    method,
    headers,
    body: init.body === undefined ? undefined : JSON.stringify(init.body),
    credentials: "same-origin",
    cache: "no-store",
  });
  const data = await res.json().catch(() => ({}));
  if (!res.ok) {
    const detail = typeof data.detail === "string" ? data.detail : `HTTP ${res.status}`;
    if (res.status === 401 && path !== "/login" && typeof window !== "undefined") {
      const next = encodeURIComponent(window.location.pathname + window.location.search);
      window.location.href = `/login/?next=${next}`;
    }
    throw new ApiError(res.status, detail);
  }
  return data as T;
}

/** POST a file as the raw request body (CMS image uploads). */
export async function uploadFile<T>(path: string, file: Blob): Promise<T> {
  const headers: Record<string, string> = { Accept: "application/json", "Content-Type": file.type || "application/octet-stream" };
  if (csrf) headers["X-CSRF-Token"] = csrf;
  const as = viewingAs();
  if (as) headers["X-Mas-View-As"] = String(as.id);  // refused by the server: a preview changes nothing
  const res = await fetch(`/api${path}`, { method: "POST", headers, body: file, credentials: "same-origin", cache: "no-store" });
  const data = await res.json().catch(() => ({}));
  if (!res.ok) {
    const fallback = res.status === 413 ? tr("This file is too large to be sent.") : `HTTP ${res.status}`;
    throw new ApiError(res.status, typeof data.detail === "string" ? data.detail : fallback);
  }
  return data as T;
}

/** PUT a file as the raw request body with progress (hosted files); the browser streams it from disk. */
export function putFile<T>(path: string, file: Blob, onProgress: (done: number) => void): Promise<T> {
  return new Promise((resolve, reject) => {
    const xhr = new XMLHttpRequest();
    xhr.open("PUT", `/api${path}`);
    xhr.setRequestHeader("Accept", "application/json");
    xhr.setRequestHeader("Content-Type", "application/octet-stream");
    if (csrf) xhr.setRequestHeader("X-CSRF-Token", csrf);
    xhr.upload.onprogress = (e) => onProgress(e.loaded);
    xhr.onerror = () => reject(new ApiError(0, "Upload interrupted"));
    xhr.onload = () => {
      let data: { detail?: unknown } = {};
      try { data = JSON.parse(xhr.responseText); } catch { /* not JSON */ }
      if (xhr.status >= 200 && xhr.status < 300) resolve(data as T);
      else reject(new ApiError(xhr.status, typeof data.detail === "string" ? data.detail : `HTTP ${xhr.status}`));
    };
    xhr.send(file);
  });
}

export function githubUrl(remote: string | null): string | null {
  if (!remote) return null;
  const m = remote.match(/github\.com[:/]([^/]+\/[^/]+?)(?:\.git)?$/);
  return m ? `https://github.com/${m[1]}` : null;
}

export function daysUntil(iso: string): number {
  return Math.floor((new Date(iso).getTime() - Date.now()) / 86_400_000);
}

/** Personal API token (GET /tokens): never its value, shown once at creation. */
export interface ApiToken {
  id: number;
  name: string;
  scope: "read" | "write" | "create";
  apps?: string[] | null;  // limited to these apps; null: every app and the whole server
  ips?: string[] | null;  // usable only from these addresses or networks; null: anywhere
  last_ip?: string | null;  // address of the latest use
  username: string;
  created_at: string;
  expires_at: number | null;
  last_used: string | null;
}

export function timeAgo(iso: string): string {
  const s = Math.round((Date.now() - new Date(iso).getTime()) / 1000);
  if (s < 60) return tr("{n}s ago", { n: Math.max(s, 0) });
  if (s < 3600) return tr("{n} min ago", { n: Math.floor(s / 60) });
  if (s < 86400) return tr("{n} h ago", { n: Math.floor(s / 3600) });
  return tr("{n} d ago", { n: Math.floor(s / 86400) });
}

// -- search engines (redirects, robots.txt, sitemap, SEO look) --------------------------

export interface SeoIssue { id: string; level: "error" | "warn" | "info"; title: string; fix: string; vars?: Record<string, string | number> }
export interface SeoPageResult { url: string; status: number; title: string; description?: string; issues: SeoIssue[]; suggestions?: { title?: string; description?: string } }
export interface SeoAudit {
  domain: string; reachable: boolean; score: number; site: SeoIssue[]; pages: SeoPageResult[]; at?: number;
  counts?: { error: number; warn: number; info: number };
}
export interface SiteRulesConfig {
  redirects: { from: string; to: string; code: 301 | 302 }[];
  robots: { enabled: boolean; text: string };
  sitemap: { enabled: boolean; pages: string[]; collections: Record<string, string> };
  one_host: boolean;
}
export interface SeoState {
  domain: string | null;
  rules: (Partial<SiteRulesConfig> & { supported: boolean; default_robots: string; aliases?: string[] }) | null;
  audit: SeoAudit | null;
  collections: { id: string; label: string }[];
}

// -- updating Mas ----------------------------------------------------------------------

export interface UpdateStatus {
  version: string; on_disk: string | null; restart_pending: boolean; branch: string | null; sha: string | null;
  busy: boolean; behind: number; commits: { sha: string; message: string; date: string }[];
  latest_version: string | null; unknown: boolean; checked_at: number | null; error: string | null; note?: string;
  servers?: string[]; servers_behind?: string[];
}
export interface UpdateProgress { state: "idle" | "running" | "done" | "failed"; log: string; from?: string }

/** A proposal written by the Claude advisor (GET /advisor). */
export interface Suggestion {
  id: number;
  created_at: number;
  severity: "info" | "warning" | "critical";
  title: string;
  detail: string;
  target: string;
  status: "new" | "working" | "done" | "failed" | "dismissed";
  run_id?: number | null;
  attempts?: number;
  result?: string | null;
}

/** Autopilot: the robot applies the proposals by itself and closes them. */
export interface Autopilot {
  enabled: boolean;
  max_per_day: number;
  paused: string;
  started_today: number;
  working: number | null;
  applied: number;
  batch: boolean;  // "apply everything" is running
  left: number;  // proposals still to apply
  limited_until: number | null;  // every AI account is at its usage limit until then
  next_try: number | null;  // a failed proposal is tried again at that time
  blocked: { reason: "paused" | "no_account" | "ai_disabled" | "robot_busy" | "cap"; detail: string } | null;  // why nothing starts
  error: string;  // the last error of the background loop, if any
  current: { id: number; title: string; since: number | null; last_step: string } | null;  // what the robot is doing now
}

/** The advisor: schedule and proposals (the accounts are in AiAccount). */
export interface AdvisorState {
  connected: boolean;
  interval: "off" | "daily" | "weekly";
  last_run: number | null;
  error: string;
  new: number;
  suggestions: Suggestion[];
  autopilot: Autopilot;
}

/** A Claude / Codex / compatible account of the pool (never its key). */
export interface AiAccount {
  id: number;
  name: string;
  provider: "anthropic" | "openai" | "openai_compat";
  model: string;
  base_url: string;
  kind: "claude-code" | "api" | null;
  hint: string;
  enabled: boolean;
  priority: number;
  limited_until: number | null;
  error: string;
  last_used: number | null;
  uses: number;
}
export interface AiAccounts {
  accounts: AiAccount[];
  providers: Record<string, { label: string; model: string }>;
}

export interface RobotStep { at: number; kind: "say" | "tool" | "result" | "ask" | "approved" | "denied" | "end"; text: string; account?: string }
export interface RobotRun {
  id: number;
  goal: string;
  app_id: string;
  autonomy: "ask" | "auto" | "read";
  status: "running" | "waiting" | "done" | "failed" | "stopped";
  steps: RobotStep[] | number;
  pending: { tool: string; app_id: string; detail: string; changes?: string; nonce?: string } | null;
  summary: string;
  usage?: RobotUsage | null;
  created_at: number;
  finished_at: number | null;
}
export interface RobotUsage {
  input: number;
  cache_write: number;
  cache_read: number;
  output: number;
  calls?: number;
  runs?: number;
}
export interface RobotState {
  schedule: "off" | "daily" | "weekly";
  autonomy: "ask" | "auto";
  refine?: boolean;
  presets: string[];
  skills?: { name: string; description: string }[];
  usage_30d?: RobotUsage;
  budget?: { month: string; cap: number; weighted: number; total: RobotUsage; by_source: Record<string, RobotUsage> };
  active: number | null;
  runs: RobotRun[];
}

// -- SEO engine: Google Search Console, Bing Webmaster Tools -----------------------------

export type SeoEngineId = "google" | "bing";
export interface SeoLink {
  state: "ok" | "pending"; property?: string; sitemap?: string | null; sitemap_error?: string; detail?: string;
  written?: boolean; record?: { type: string; name: string; value: string };
}
export interface SeoTotals { clicks: number; impressions: number; ctr: number; position: number }
export interface SeoQuery { query: string; clicks: number; impressions: number; position: number }
export interface SeoIndexed { url: string; indexed: boolean | null; coverage: string; crawled?: string | null; link: string }
export interface SeoGoogle {
  from?: string; to?: string; totals?: SeoTotals; previous?: SeoTotals; queries?: SeoQuery[]; index?: SeoIndexed[];
  days?: { date: string; clicks: number; impressions: number }[]; error?: string;
}
export interface SeoBing { totals?: { clicks: number; impressions: number }; queries?: SeoQuery[]; index?: { pages?: number; errors?: number }; error?: string }
type SeoPlace = { impressions: number; clicks: number; position: number | null } | null;
export interface SeoSite {
  key: string; name: string; domain: string; external: boolean; enabled: boolean; skipped: string; brand: string; targets: string[];
  engines: Record<SeoEngineId, SeoLink | null>; data: { google?: SeoGoogle; bing?: SeoBing }; at: number | null; score: number | null;
  status: Record<SeoEngineId, unknown>; positions: { kind: "brand" | "target"; query: string; google: SeoPlace; bing: SeoPlace }[];
  advice: (SeoIssue & { link?: string })[];
}
export interface SeoRow {
  key: string; name: string; domain: string; external: boolean; enabled: boolean; skipped: string;
  engines: Record<SeoEngineId, string | null>; score: number | null; at: number | null; clicks: number | null; impressions: number | null;
  bing_clicks: number | null; indexed: number | null; inspected: number; todo: number;
}
export interface SeoOverview {
  engines: { google: { email: string; owner: string; project: string } | null; bing: { connected: boolean } | null; indexnow: boolean };
  sites: SeoRow[];
}
