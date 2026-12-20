"use client";

import { useEffect, useState } from "react";
import { Badge, CopyCode } from "@/components/ui";
import { api } from "@/lib/api";
import { useT } from "@/lib/i18n";

type Feature = { key: string; ok: boolean; detail: string; fix: string | null };
export type Platform = {
  os_name: string; os_version: string; family: string; package_manager: string | null; init: string;
  arch: string | null; container_engine: string | null; container_socket: string | null; web_servers: string[];
  firewall: string | null; mac: string | null; cgroup: string | null; features: Feature[]; supported: boolean;
};

/** What this server is and which features of Mas work on it (GET /api/platform), on the Health page. */
export function PlatformCard() {
  const t = useT();
  const [info, setInfo] = useState<Platform | null>(null);
  const [open, setOpen] = useState(false);

  useEffect(() => { api<Platform>("/platform").then(setInfo).catch(() => setInfo(null)); }, []);
  if (!info) return null;

  const label: Record<string, string> = {
    discovery: t("Discovery"), init: t("Services"), deploy: t("Deployments"), nginx: t("Web server"),
    containers: t("Containers"), resources: t("Resources"), certificates: t("Certificates"),
    selinux: "SELinux", firewall: t("Firewall"), proxies: t("Other proxies"), https: "HTTPS",
  };
  const text = (f: Feature): string => {
    switch (f.key) {
      case "discovery": return t("Sites, ports, processes and containers are read on every Linux system.");
      case "init": return f.ok ? t("{init}: services listed, started, stopped and enabled at boot.", { init: info.init })
        : t("No supported init system found (systemd, OpenRC, runit, dinit or sysvinit).");
      case "deploy": return !f.ok ? t("Deploying apps needs systemd, OpenRC, runit, dinit or sysvinit. Discovery and health checks work.")
        : info.init === "sysvinit" ? t("Apps from GitHub and GitLab run from init scripts that start them again after a crash, as their own user, without systemd's sandbox or a memory limit.")
        : info.init === "dinit" ? t("Apps from GitHub and GitLab run as dinit services that start them again after a crash, as their own user, without systemd's sandbox or a memory limit.")
        : info.init === "runit" ? t("Apps from GitHub and GitLab run as runit services that start them again after a crash, as their own user, without systemd's sandbox or a memory limit.")
        : info.init === "openrc" ? t("Apps from GitHub and GitLab run under supervise-daemon, as their own user, without systemd's sandbox.")
        : t("Apps from GitHub and GitLab run as hardened systemd units.");
      case "nginx": return f.ok ? t("nginx serves the sites Mas creates.") : t("nginx is not installed.");
      case "containers": return f.ok ? t("{engine} through {socket}.", { engine: info.container_engine ?? "Docker", socket: info.container_socket ?? "" })
        : t("No Docker or Podman: ready-made services and Supabase are off.");
      case "resources": return f.ok ? t("Memory and CPU of every service (cgroup v2).") : t("cgroup v1: only Mas apps are measured.");
      case "certificates": return f.ok ? t("HTTPS certificates are obtained and renewed.") : t("certbot is not installed.");
      case "https": return f.detail.startsWith("HTTP/3")
        ? t("HTTP/3 (QUIC) next to HTTP/2. HTTPS for an unknown name is refused without showing a certificate.")
        : t("HTTPS for an unknown name is refused without showing a certificate.");
      case "selinux": return t("SELinux enforcing: nginx may reach the apps and read /srv/mas.");
      case "firewall": return t("Firewall: {name}. Open the ports of ready-made services there too.", { name: info.firewall ?? "" });
      case "proxies": return t("HAProxy and Traefik routes are read: the apps behind them get their domains.");
      default: return f.detail;
    }
  };
  const missing = info.features.filter((f) => !f.ok).length;

  return (
    <section className="glass animate-fade-up rounded-2xl p-5">
      <button className="flex w-full flex-wrap items-center gap-2 text-left" onClick={() => setOpen((o) => !o)} aria-expanded={open}>
        <span className="font-medium">{t("This server")}</span>
        <span className="text-sm text-zinc-500">{info.os_name}{info.arch ? ` · ${info.arch}` : ""}</span>
        <Badge tone="sky">{info.init}</Badge>
        {info.container_engine && <Badge tone="violet">{info.container_engine}</Badge>}
        {info.web_servers.map((w) => <Badge key={w} tone="zinc">{w}</Badge>)}
        <span className="ml-auto text-xs text-zinc-500">
          {missing ? t("{n} feature(s) unavailable", { n: missing }) : t("Every feature works here")} {open ? "▴" : "▾"}
        </span>
      </button>
      {open && (
        <ul className="mt-4 space-y-2">
          {info.features.map((f) => (
            <li key={f.key} className="text-sm">
              <span className={f.ok ? "text-emerald-600 dark:text-emerald-400" : "text-amber-600 dark:text-amber-400"}>{f.ok ? "✓" : "✗"}</span>{" "}
              <span className="font-medium">{label[f.key] ?? f.key}</span>
              <span className="text-zinc-600 dark:text-zinc-400"> · {text(f)}</span>
              {!f.ok && f.fix && <div className="mt-1 ml-5"><CopyCode text={f.fix} /></div>}
            </li>
          ))}
          <li className="pt-1 text-xs text-zinc-500">
            {t("Packages: {pm} · firewall: {fw} · cgroup: {cg}", { pm: info.package_manager ?? "?", fw: info.firewall ?? t("none"), cg: info.cgroup ?? "?" })}
          </li>
        </ul>
      )}
    </section>
  );
}
