<div align="center">

**English** · [Français](README.fr.md) · [Español](README.es.md) · [Deutsch](README.de.md)

# Mas

**Your server, mapped and deployed.**
Self-hosted dashboard that adopts what already runs on your Linux server (Debian, Ubuntu, Fedora, RHEL, Arch, openSUSE,
Alpine, Gentoo, Devuan, Void, Artix, Chimera; nginx, Apache, Caddy, HAProxy, Traefik; Docker or Podman), deploys from GitHub on every push,
runs ready-made services and spreads your apps over several servers.

![status: beta](https://img.shields.io/badge/status-beta-8b5cf6)
![license: MIT](https://img.shields.io/badge/license-MIT-0ea5e9)
![python 3.11+](https://img.shields.io/badge/python-3.11%2B-22c55e)
![Linux: systemd or OpenRC](https://img.shields.io/badge/Linux-systemd%20%7C%20OpenRC-f59e0b)
![Docker or Podman](https://img.shields.io/badge/containers-Docker%20%7C%20Podman-0ea5e9)

![Mas dashboard: an app with its production deployment and live build log](docs/app.jpg)

</div>

**Mas maps the server you already have.** Point it at a Debian + nginx box that has been
running for years, with a mix of PHP sites, Node apps under PM2, a few systemd units and a
Docker container or two, and it tells you what is running, where, for which domain, under
which user and from which git repository. Nothing gets reinstalled or broken.

You then manage those services from the `mas` CLI or from a web dashboard protected by a
password and two-factor authentication, keep an eye on certificates and nginx, link domains
from your registrar (OVH, Cloudflare, Gandi, Hetzner, DigitalOcean, Porkbun) and deploy
projects from GitHub on every push, Vercel-style, on the same machine. When one server is not
enough, other servers join as agents and run copies of your apps behind the same load balancer.

## At a glance

| | |
|---|---|
| 🔎 **Discovery** | nginx, Apache, Caddy, HAProxy and Traefik routes, ports, `/proc`, systemd or OpenRC, PM2 and Docker or Podman read into one list of services: domain, user, folder, git repository. Read-only, no AI. |
| 🐧 **Any Linux** | Debian, Ubuntu, Fedora, RHEL and rebuilds, Arch, openSUSE, Alpine, Gentoo, Devuan (sysvinit), Void (runit), Artix (runit, OpenRC or dinit), Chimera Linux (dinit); `mas platform` (and the Health page) says what works on this machine and how to get what is missing. |
| 🚀 **Deploy from GitHub** | Atomic releases on every push, generated systemd unit and nginx vhost, Let's Encrypt, health check, automatic rollback, live build logs. |
| 🌐 **Domains** | DNS records created at OVH, Cloudflare, Gandi, Hetzner, DigitalOcean or Porkbun, then HTTPS. |
| 🗄️ **Supabase** | The official stack self-hosted in one click, apps connected from their repository, migrations at deploy. |
| 📦 **Ready-made services** | Mail server, Minecraft, Uptime Kuma, Vaultwarden, n8n, Gitea or any Docker image, with nightly backups. |
| ✏️ **CMS** | A WordPress-style back-office for your clients: dashboard with stats, articles with drafts and scheduling, media library, history. Every save is a commit and a deploy. |
| 📊 **Traffic** | Requests, page views and visitors per day for every site, from the nginx logs, without cookies. |
| 🧠 **Resources** | Memory and CPU of everything on one page; memory limits, sleep when idle, instances that follow the traffic, advice applied in one click. |
| 🛠️ **Operations** | Health checks with fixes, restart every service identical, maintenance pages, redeploy everything. |
| 🖧 **Cluster** | Agents without a dashboard, copies of apps on several servers, live map, automatic failover, promotion. |

## Contents

- [Why another one?](#why-another-one) · [Installation](#installation) · [CLI](#cli) · [Dashboard](#dashboard)
- [Deploying from GitHub](#deploying-from-github) · [Domains](#domains-ovh-cloudflare-gandi-hetzner-digitalocean-porkbun) ·
  [Supabase](#self-hosted-supabase) · [Ready-made services](#ready-made-services) · [CMS](#cms-for-your-clients)
- [Running the server](#running-the-server): [resources](#resources), [traffic](#traffic-statistics),
  [maintenance](#maintenance-mode), [restart everything](#restart-everything-identical), [health checks](#health-checks)
- [Several servers](#several-servers-cluster) · [How detection works](#how-detection-works) ·
  [Security model](#security-model) · [Development](#development) · [Roadmap](#roadmap)

> [!WARNING]
> **Beta.** Mas runs as root and edits nginx, systemd and DNS. Every change is backed up and
> validated (`nginx -t`) and discovery is read-only, but try it on a server you can restore
> first, and read the [security model](#security-model). Feedback and issues are very welcome.

## Why another one?

Coolify, Dokploy and CapRover are great, but they want a clean server: everything has to
run in their containers, behind their proxy. If your server already hosts ten sites
configured by hand, adopting one of them means migrating everything.

Mas starts from the other end:

|                         | Coolify / Dokploy / CapRover | Mas                                   |
|-------------------------|------------------------------|---------------------------------------|
| Starting point          | Fresh server                 | Your existing server                  |
| Reverse proxy           | Traefik / Caddy (theirs)     | Your nginx, your vhosts               |
| Runtimes                | Docker only                  | PHP-FPM, systemd, PM2, Docker, static |
| Existing apps           | Re-deploy them               | Detected and adopted in place         |
| Detection               | n/a                          | Deterministic parsing, no AI          |
| Idle apps               | Always running               | Can sleep and wake on the next visit  |

Every detection is deterministic: config file parsing, `/proc`, `ss`, `systemctl`, `pm2 jlist`
and the Docker socket. No AI model is involved in discovery, which needs no external API
(only the optional GitHub and DNS-provider integrations talk to their own APIs).

## Installation

On the server, as root: Debian 12+ / Ubuntu 22.04+, Fedora, RHEL / Rocky / AlmaLinux 9+, Arch or openSUSE with
systemd, Alpine 3.19+ with OpenRC (`apk add bash` first), Gentoo (OpenRC or systemd), Devuan (sysvinit), Void Linux (runit; `xbps-install -S bash` first on a minimal image) Artix (runit, OpenRC or dinit) or Chimera Linux (dinit; `apk add bash` first). The installer finds the distribution and the init system
and uses its package manager (apt, dnf with EPEL on RHEL (Amazon Linux 2023 needs none), pacman, zypper, apk, emerge with Gentoo's binary packages where they fit, nginx built with the `realip` module), a Python 3.11+ (installed when the system one is older, as on Ubuntu 22.04), a Node.js 20+ (the nodejs:22 or :20 stream on RHEL 9 and its rebuilds, nodejs22 on Amazon Linux 2023, else the official build from nodejs.org checked against its SHA-256 list, as on Ubuntu 22.04), and its nginx layout: `sites-available` /
`sites-enabled` on Debian and Ubuntu, `conf.d` elsewhere (added to `nginx.conf` when it is not included, as on Arch; on Alpine, whose `conf.d` is included
outside `http`, that top-level include moves to `/etc/nginx/main.d`).
With SELinux (Fedora, RHEL) it lets nginx reach the apps and read `/srv/mas`, lets PHP-FPM write each app's own folder (sessions), and installs `semanage` when missing; every deploy puts the labels of the release back (`restorecon`), so a file built or moved in from elsewhere never answers 403. With firewalld, or ufw when it is on, it opens HTTP and HTTPS; Health reports a firewall (firewalld, ufw, plain iptables rules such as the RHEL/CentOS final REJECT, or nftables) that blocks port 80 or 443 later (one click opens them again, except with nftables, whose rules stay the person's own file: Health shows the rule to add; with iptables the rules are saved where the system reloads them at boot: `netfilter-persistent`, `/etc/sysconfig/iptables`, `/etc/iptables/rules.v4` or OpenRC's iptables service, and Mas says so when there is nowhere to save them). Health also lists the copies earlier restores kept that are over 30 days old (one click deletes them, from the dashboard only; the latest copy of each service stays), and reports a disk 90% full, with less than 2 GB left (the apps' folder included; under 1 GB deploys are refused) or out of inodes (one click frees what can be made again: logs older than 30 days, the package cache of apt, dnf, zypper, pacman or apk, untagged Docker/Podman images and build cache); Resources → *What takes room on the disk* measures the disk on demand (`du`, three levels down, the biggest folders first, each named when Mas knows it: a site's releases, a service's data, Docker, logs, package caches), and root signing in over SSH with a password (one click keeps root's SSH key and refuses the password, only when root has a key, after `sshd -t` approves the change).
On a server without IPv6 (`ipv6.disable=1`, some containers) it comments out the `listen [::]` lines of the distribution's
default server, which would stop nginx from starting at all (copies in `/var/backups/mas-nginx`).
The mail server then gets a `dovecot.cf` with `listen = *` (Dovecot's default `[::]` fails the same way); Mas takes it
back when IPv6 returns and never touches one you wrote. The end-to-end tests of the ready-made services (any image, a website from the
catalog, the mail server, Supabase) were run on real Docker, on Debian-like and Alpine (OpenRC) hosts.
On OpenRC, Mas runs from `/etc/init.d/mas` (log in `/var/log/mas.log`) and drives services with `rc-service` /
`rc-update`; apps run under `supervise-daemon`, without systemd's sandbox (see *Other systems*). Without a terminal,
create the first account with `sudo mas user create admin` then run the installer again.

```console
$ git clone https://github.com/SyanCode/Mas.git /opt/mas-install
$ cd /opt/mas-install
$ sudo ./deploy/install.sh --domain mas.example.com --email you@example.com
```

Without `--domain` the dashboard stays private (SSH tunnel, see below). Updates:
`sudo mas self-update` (git pull, reinstall, rebuild, restart).

The installer is idempotent and asks for two things:

1. **The admin password, then 2FA**: a QR code is printed in the terminal; scan it with
   Google Authenticator, Aegis, 1Password, Bitwarden… and type the 6-digit code.
2. **The dashboard domain** (e.g. `mas.example.com`, its DNS must point to the server). Mas gets
   a Let's Encrypt certificate and installs an HTTPS vhost. Leave it empty to keep the dashboard
   private and reach it through an SSH tunnel:
   `ssh -L 7070:127.0.0.1:7070 you@server`, then open http://localhost:7070.

Non-interactive: `sudo ./deploy/install.sh --domain mas.example.com --email you@example.com`. Without a terminal
(cloud-init, Ansible), add `--admin <name> --admin-password-file <file>`: the first line of the file becomes the
password, read through stdin (never on a command line), and 2FA is set up afterwards (`sudo mas user 2fa <name>` or
Settings); delete the file. The same exists on its own: `mas user create <name> --password-stdin`.
The installer was run end to end in containers of Fedora 45, Arch, openSUSE Leap 16.1 and Gentoo (packages, nginx
with `realip` and HTTP/2, the Python package, the dashboard build, the admin account).

What gets installed: `/opt/mas/src` (source), `/opt/mas/venv`, `/etc/mas/config.toml`,
`/var/lib/mas/mas.db`, `mas.service`, `/etc/nginx/sites-available/mas.conf` and `/usr/local/bin/mas`.

### Updating

```console
$ sudo mas self-update                       # follow the published branch (git checkout)
$ sudo mas self-update --from mas.tar.gz     # from a `git archive` tarball
```

It updates the source, reinstalls, rebuilds the dashboard and restarts `mas.service`. A git
checkout is moved to `origin/<branch>` even if that branch was force-pushed; it refuses to touch a
checkout with local changes. An archive install keeps the previous source as
`/opt/mas/src.mas-bak-<date>`.

When a newer version is published, every `sudo mas …` command starts with a one-line reminder to
run `sudo mas self-update` (checked against GitHub at most every 6 hours, 2 s timeout, silent when
offline; `MAS_NO_UPDATE_CHECK=1` turns it off).

**From the dashboard.** An administrator sees a banner when the official repository is ahead (and *Settings → Updates* has a *Check now* button): it lists the new commits, then runs `mas self-update` in its own systemd unit (`mas-self-update`, output in `/var/lib/mas/update.log`) so the update survives the restart of Mas (on OpenRC, a detached process in its own session). The update also refreshes the dashboard's nginx site, `mas.service` or `/etc/init.d/mas` (OpenRC, previous copy kept in `/etc/mas`, never in `/etc/init.d` where every file is a service). The dashboard follows the log and reloads when it is done. On the main server of a cluster, the button updates every server: the others first, one at a time, each with its own `mas self-update`; if one fails (it then puts its previous version back), everything stops and the main server keeps the version that works. A server with a Mas older than this feature has to be updated by hand once. `sudo mas self-update` in a terminal updates that server only. API tokens cannot start an update.

## CLI

```console
$ sudo mas scan                 # table of every detected service (--json available)
$ sudo mas logs blog.example.com -n 200
$ sudo mas restart api          # asks for confirmation (-y to skip)
$ sudo mas start|stop|reload <service>
$ sudo mas nginx reload         # nginx -t first, reload only if valid
$ sudo mas history              # who did what, when, with what result
$ sudo mas platform [--json]    # distribution, init, containers, web servers, and which features work here

$ sudo mas user create [name]   # password + 2FA QR code (--role viewer: read-only account, --password-stdin: no terminal)
$ sudo mas user 2fa [name]      # set up / replace the authenticator app
$ sudo mas user 2fa-reset [name]  # lost phone: disable 2FA (root only)
$ sudo mas user passwd [name]        # also signs out every session and revokes the account's API tokens
$ sudo mas user profile [name] --name "Jane Doe" --nickname jane   # full name, nickname, about

$ sudo mas token create claude [--write|--create] [--days 90] [--app shop] [--ip 203.0.113.4]  # API token for scripts / AI agents (shown once)
$ sudo mas token list
$ sudo mas token revoke <id>

$ sudo mas backup create [-o DIR] [--keep 7]  # database, secret key, config, GitHub App key
$ sudo mas backup list
$ sudo mas backup restore <file>  # checked first; Mas stopped, files kept as *.before-restore, Mas started again (systemd or OpenRC)
$ sudo mas backup key             # recovery key of the encrypted S3 copies: write it down off the server
$ sudo mas backup key --rotate    # a new key for the next copies (earlier copies keep theirs)
$ sudo mas backup restore <file>.enc [--key masbk1-…]  # restore a copy downloaded from the storage
$ mas backup decrypt <file>.enc -o <file>  # decrypt a copy (backup of Mas, GitLab or a service)
$ sudo mas backup verify-remote   # download the last S3 copy, decrypt and check it
$ sudo mas backup kept <app> [--now | --restore NAME]  # the backups of an app's kept folders

$ sudo mas builds                     # GitHub Actions jobs run on the servers: the latest ones
$ sudo mas jobs <app> [--run NAME]  # scheduled jobs of an app: schedule, next run, last result; --run runs one now
$ sudo mas cluster find|requests|accept <code>|open|hide|show  # servers of the local network, see "Several servers"
$ sudo mas cluster vip [ADDRESS] [--suggest | --remove]  # virtual IP the router's port forwards point at
$ sudo mas front caddy|apache|off  # nginx behind Caddy or Apache, which keep ports 80/443 and HTTPS
$ sudo mas economy on|off [--shrink]  # economy mode: memory limits and sleep of quiet apps, applied by themselves
$ mas seo                       # the websites in Google and Bing: score, indexed pages, clicks, things to do
$ mas seo show my-site --refresh   # position for each search it aims at, and what to do first
$ mas skills                    # the robot's skills (SEO checklist, not vibecoded, design, copy…)
$ mas skills show seo-checklist
$ mas skills export ~/my-site   # as Claude Code skills: ~/my-site/.claude/skills/*/SKILL.md
```

API tokens (`Authorization: Bearer mas_pat_…`) are read-only unless created with `--write`,
expire after 90 days by default, and act as the account they belong to. They never reach account,
user, invite or token routes, nor environment variables and credentials. Their actions appear in
the history as `admin (token claude)`. With `--app` (repeatable, or *Reach → Only some apps* in the
dashboard) a token only reaches those apps: no other app, no service, no server setting. With `--ip`
(an address or a CIDR network, repeatable) it only works from there, on the API and on `/mcp`.
The Health page warns about tokens unused for 60 days (or never used) and revokes them in one click. Each token shows
the address it was last used from (Settings → Claude, `mas token list`): a use from somewhere unexpected stands out.

**Signed-in devices** (Settings, and the account page of the CMS) lists every browser signed in to your
account, with its address and when it was last seen: sign one out, or every one but this. The Health page
also names administrator accounts without two-factor authentication. With the server alerts on, an
administrator signing in from a new device (a network and a browser never seen for that account) is announced
by e-mail and webhook.

### Claude (MCP)

**Settings → Claude → Connect Claude** creates a token (your password and 2FA code are asked) and
turns on the `/mcp` endpoint of the dashboard, then shows the command to run on your computer:

```console
$ claude mcp add --transport http mas https://mas.example.com/mcp --header "Authorization: Bearer mas_pat_…"
```

Claude Code (or any [MCP](https://modelcontextprotocol.io) client) then gets 47 tools: `overview`
(what runs, what needs attention), services, logs, runtime, usage, health checks, history, apps and
build logs, the DNS zones and records (`dns_zones`, `dns_records`), the GitHub Actions jobs run here (`builds`), what Google and Bing know of a site (`search_report`); and with a write token, service actions, `nginx_reload`, `deploy_app`, `rollback_app`,
`update_app`, `set_search_targets`, `apply_health_fix`, `set_dns_record`, `set_mail_dns`, `set_floating_address` (the first [virtual IP](#several-servers-cluster) of the server; `floating_address` reads it), `set_helpers` and `set_app_resources` (see *Share heavy work* below), `balance_apps` and `balance_stop` (apps on [several servers](#several-servers-cluster), after `balance_plan`), `cancel_build`, `set_mail_filters` (see *Mail filters* below) and the ready-made services
(`list_stack_templates`, `create_stack`, `stack_info`, `update_stack`, `stack_logs`, `stack_control`, `stack_action`); with a create token, `plan_app` and `create_app`; and the robot's skills
(`list_skills`, `get_skill`: the SEO checklist, not-vibecoded design and copy…) for any token. Each tool is a call to this API with the token, so the
whitelists, `nginx -t`, automatic rollbacks and the audit log apply. Logs reach the model marked
as untrusted data. The endpoint is off by default and answers 404 while off. Mas itself contains
no AI: `/mcp` is only a protocol in front of the API.

### Mail filters

For a docker-mailserver container (one made from the catalog or one Mas found on the server),
`GET /api/services/<id>/mail-filters` and the MCP tool `mail_filters` show which spam filter runs and the
filters of each mailbox; `PUT /api/services/<id>/mail-filters/<address>` and `set_mail_filters` move mail marked
as spam to Junk and sort mail into folders by sender, recipient or subject. Mas writes one Sieve script per
mailbox from validated rules, to the container's config folder (kept across restarts) and to the mailbox itself
when it exists (applied at the next delivery, no restart). Rules only move mail: nothing is deleted, forwarded
or answered. A script Mas did not write (by hand, or a webmail's filters) is never overwritten, and the previous
script is backed up before each change.

### AI accounts, advisor and robot

**Advisor** (menu) and **Settings → AI accounts**. Off until an account is connected.

- **Accounts.** **Connect Claude** drives the official Claude Code sign-in on the server (Mas installs the tool if
  Node.js is there): open the link, sign in to Claude, paste the short code, and the account is added with your Claude
  subscription. Or add a token by hand (`claude setup-token`), an
  Anthropic API key, an OpenAI key (Codex / GPT models, Responses API) or any OpenAI-compatible provider (Gemini, Mistral,
  OpenRouter, DeepSeek, a local Ollama: give its base URL). The list is **ordered**: Mas uses the first account, and when
  it reaches its limit (rate or usage limit, no credit) the next one takes over, even in the middle of a task; the first one
  is used again once it resets. A refused key is switched off. Keys are encrypted, never shown again, and adding one asks
  for your password. A ChatGPT subscription cannot be used through a key: Codex needs an OpenAI API key. Claude requests use
  prompt caching (the tools, the instructions and the conversation so far), so each step of the robot costs less and
  answers sooner. Each robot run records its tokens (input, written to and read from the cache,
  output): **Previous runs** shows them per run and for the last 30 days.
- **Advisor.** Every day or week the AI reads a summary of statuses (services, health checks, resource advice, apps,
  compliance and SEO scores: no logs, variables or credentials) and writes proposals, sites first (GDPR, SEO, style,
  mobile), then the server. Each can be marked done, dismissed, or handed to the robot.
- **Robot.** Give it a goal ("make the site GDPR compliant", "improve its SEO", "add a FAQ and round the buttons", or one
  of the presets, or a scheduled maintenance round). It audits the site, reads its repository, commits the changes,
  deploys through Mas and audits again, with every step shown live. *Ask me* mode waits for your click before each commit,
  deployment and fix; *fully automatic* commits texts, styles, data and pictures and deploys alone, while a change of
  code or markup, and a fix that cuts something off, still waits for a click (the robot reads pages, statistics and logs
  that visitors and editors write, which could try to steer it); Mas still runs `nginx -t`, health-checks the release
  and rolls back by itself. The robot has no shell and no secret: it works through about twenty tools with a short-lived token of its own
  (deleted when the run ends) that cannot reach accounts, tokens or environment variables, only the repositories of your
  apps, and never `.env`, keys or CI workflows. Audit texts and files are treated as data, never as instructions.
  Secrets in what it reads (passwords in config files or URLs, API keys, private keys) are hidden before the text
  reaches the AI provider or the run's history, and a change that would put the placeholder back is refused.
- **Mascot.** The robot lives on the edge of every page (and of the desktop view) as a small robot whose face and
  antenna show what it does: ready, working, waiting for your go-ahead, done, failed, asleep when the monthly budget is
  spent. Drag it up, down or to the other side; hide it to a small tab. Click it to **ask** a question about the server
  or a site (a read-only run: the robot looks with its tools and answers, it has no tool that changes anything), or
  **Do it** to hand it a task with your usual autonomy; follow the run, allow or refuse a change and stop it from there.

  ![The robot mascot](docs/mascot.png)
- **Monthly token budget** (Robot page): the tokens of the month for every AI use (robot, advisor, questions), and an
  optional cap. When it is spent nothing more is sent: the robot and the autopilot stop until next month (cache reads
  count for a tenth, as they are billed). Only an administrator signed in changes it, never an API token.
- **Formatted answers**: the robot's reports, the mascot's answers and the advisor's results show the Markdown
  Claude writes (headings, bold, lists, code, tables, links); raw HTML is shown as text and only web links are kept.
- **Auto-prompting** (on by default, the box under *Start*): before a task starts, Claude reads the request with
  the list of your sites and the skills. When an answer only you can give would change the result (which site, the
  scope, facts it cannot know), it asks one to three short questions with suggested answers (or type your own), then
  writes a precise goal: the site, what to do, the skills to load, the audits before and after, what must not change
  and when it is done. You can edit it, start it, or start your request as typed. Questions to the mascot and the
  presets start directly.
- **SEO engine** (dashboard → SEO, websites only: services, APIs and private tools are left out). Connect **Google Search
  Console** (key of a Google Cloud service account) and **Bing Webmaster Tools** (API key), then *Optimize everything* on
  a site: Mas writes robots.txt and the sitemap when the site has none, leads `www` and the bare name to one address,
  keeps the app awake for search robots, proves the domain with a DNS record (written at the connected registrar, or
  given to you), adds the site and sends its sitemap. Every day it reads which pages are indexed and why others are not,
  the clicks, the searches and the **position for the name and the searches you aim at**, and lists what to do first; a
  page that leaves the index is announced by e-mail. Sites hosted elsewhere can be followed too. **IndexNow** (optional)
  tells Bing and others which pages changed after each deployment. Google offers no way for a program to request the
  indexing of an ordinary page: Mas links to the button of Search Console. Clients with the SEO permission see their
  figures in the CMS. For Claude: the robot's and MCP's `search_report`, and the skills `local-seo` and `brand-seo`.
- **Skills.** The robot does not only change things, it knows how to do them well. Its prompt lists written skills
  (`mas skills`): the **22-point SEO checklist**, **not vibecoded** (the design, copy and code signs of a generated site
  and what to do instead), design craft, copywriting, accessibility, performance (Core Web Vitals), code quality and a
  launch checklist. It loads the ones a goal needs (`load_skill`) and follows them. `seo_report` maps the audit on the
  22 points (ok, to fix, or for a person), and `polish_report` reads the repository for placeholders, template
  leftovers, buzzword copy, invented numbers, emoji icons, dead links, debug code and a missing favicon, 404 page or
  social image. Presets **Not vibecoded** and **Ready to launch** use them. `install_skills` (or
  `mas skills export DIR`) puts the same skills in a project as Claude Code skills (`.claude/skills/*/SKILL.md`), and
  the MCP tools `list_skills` / `get_skill` give them to Claude Code connected to Mas.

### Creating an app from MCP

An agent can also set up a new project, without ever touching a secret. Give it a token with
**Read, act and create apps** (`mas token create claude --create`), then list the repositories it may
use in **Settings → Claude** (`Owner/Repo`, or `Owner/*` for a whole account; empty, the default: no
creation). Then:

```text
plan_app(repo="SyanCode/Indiepolis", branch="main", app_id="indiepolis", domain="indiepolis.com")
  → type node (start script), build npm ci && npm run build; variables SIGNING_SECRET, ADMIN_KEY and
    SMTP_PASS required, the others with their default; domain free at OVH
create_app(repo="SyanCode/Indiepolis", branch="main", app_id="indiepolis", domain="indiepolis.com")
  → app created, waiting for SIGNING_SECRET, ADMIN_KEY, SMTP_PASS; A records of indiepolis.com and www added
```

You fill the three secrets in **Apps → indiepolis → Variables**; saving them starts the first deploy.
The agent then deploys with `deploy_app`.

- `plan_app` changes nothing: GitHub App access, detected type and default commands, the variables of
  `.env.example` (names, description, required or not, default or not: never a value), the state of the
  domain and every conflict.
- `create_app` validates like the dashboard and only fills **non-secret** defaults from `.env.example`.
  A variable without a usable value, or whose name looks secret (`PASS`, `TOKEN`, `SECRET`, `KEY`) even
  with a value in the file, waits for a human: until then nothing is built, and `deploy_app`, pushes and
  *Redeploy all* skip the app with the names of the missing variables.
- **DNS**: through a connected registrar, records are added, never deleted; for an app, a name that
  points elsewhere, a CNAME, a domain used by another app or served by another nginx site is refused.
  `set_dns_record` writes one A, AAAA, CNAME or TXT record with no app (a mail server name, a verification)
  on a name that has no record yet, A/AAAA to this server's IPs only, a CNAME to a name of a connected zone
  only; DKIM, DMARC, MTA-STS and TLS-RPT records (who may send mail as the domain), a name that already has
  records and any replacement (`overwrite`) are set by a person (`sudo mas dns set`).
  `set_mail_dns` points the mail of a domain to this server's SXN Mail (MX, SPF, DKIM, DMARC): the values come
  from the mail server, never from the caller, and the domain needs a mailbox there first.
  Without a connected registrar, `create_app` returns the records to create (like Vercel) and
  `domain_status` checks them; the certificate comes with the first deploy once the name resolves.
- Never through MCP: secrets, deleting an app, a domain or a DNS record, adopting or replacing an
  existing site. At most 5 apps per hour per token; every attempt is in the history.

`<service>` is the id shown by `mas scan` (usually the domain), or any unambiguous part of it.

| Manager        | Actions                        | Command                                           |
|----------------|--------------------------------|---------------------------------------------------|
| `systemd`      | start, stop, restart, reload   | `systemctl <action> <unit>`                       |
| `pm2`          | start, stop, restart, reload   | `runuser -u <owner> -- pm2 <action> <app>`        |
| `docker`       | start, stop, restart           | Docker API `POST /containers/<id>/<action>`       |
| `php-fpm`      | reload, restart                | `systemctl <action> php*-fpm.service`             |
| `nginx-static` | reload                         | `nginx -t && systemctl reload nginx`              |

## Dashboard

![Overview: every service detected on the server](docs/overview.jpg)

Press <kbd>⌘K</kbd> / <kbd>Ctrl</kbd>+<kbd>K</kbd> anywhere to jump to a service, an app or a page.

**Desktop view** (the *Desktop view* button in the header, <kbd>Alt</kbd>+<kbd>Shift</kbd>+<kbd>D</kbd>, or `/desktop/`; *Classic view* in the menu bar, the same shortcut or the user menu switches back): the dashboard as an operating system. Every page is an
app in a draggable, resizable window (maximize with a double click, snap to a half of the screen or to the top edge,
minimize to the dock), with a dock, a menu bar (clock, search, robot status, notifications from the health checks),
live widgets (CPU, memory, disk, services, health, recent activity) and your open windows restored at the next visit.
On a phone every window is full screen. *Classic view* in the logo menu goes back; the choice is kept in the browser.
The pages are the same ones, shown in same-origin frames (`X-Frame-Options: SAMEORIGIN`: other sites still cannot frame Mas).

The dashboard speaks **English, French, Spanish and German**: the browser language is used by
default, and the picker in the user menu (and on the sign-in page) remembers your choice. The
English text is the key (`t("Deploy Supabase")`), translations live in `web/locales/<lang>.json`,
and `tests/test_i18n.py` fails if a text has no translation. Adding a language is one JSON file
plus one line in `web/lib/i18n.tsx`.

| Page | What it shows |
|---|---|
| **Overview** | every detected service: status, domains, type, manager, port, SSL expiry (orange under 14 days), GitHub repository, the Mas app it belongs to; filters and search; **Restart everything**, **Reload nginx** |
| **Service** | details, live memory / CPU / uptime / ports and links, logs, actions (with confirmation), traffic of its site, history, display name and notes, **Replace with a Mas app** |
| **Apps** | apps deployed from GitHub and services of the catalog; **Redeploy all**, **Maintenance** |
| **App** | deployments with live build logs, rollback, domain, traffic, resources, load balancing, maintenance, database, CMS, environment variables |
| **Databases** | the self-hosted Supabase: parts, memory per container, Studio access, backups |
| **Resources** | memory and CPU of everything on the server, limits, sleep, instances, advice |
| **Servers** | the cluster: this server, the other ones, join tokens, live map of the requests |
| **Health** | certificate, certbot, nginx and DNS checks, with the fixes |
| **Activity** | the audit log: who did what, when, with what result |
| **Settings** | 2FA, passkeys, password, GitHub App, DNS providers, people (CMS editors and invitations) |

Light and dark theme (follows the system by default).

## Deploying from GitHub

### 1. Connect GitHub (once)

In **Settings → GitHub**, click **Create GitHub App** (optionally for an organization). GitHub
shows the App to create; confirm, and GitHub sends its credentials back to Mas through the
[manifest flow](https://docs.github.com/en/apps/sharing-github-apps/registering-a-github-app-from-a-manifest):
App ID, private key (stored in `/etc/mas/github-app.pem`, `0600`) and webhook secret (stored in
`/etc/mas/config.toml`, `0600`). Then click **Install** and choose the repositories Mas may read.

The App is private and asks for: **Contents: read and write** (write is only used by the CMS, to
commit content edits), **Metadata: read**, **Pull requests: read**, and the **push** and
**pull_request** webhook events. Optionally **Checks: write**: the compliance audit of the CMS is then
posted as a check on the published commit. An App created before the CMS has Contents read-only: change it
to *Read and write* in the App settings on GitHub, then accept the new permissions on the
installation.

<details>
<summary>Creating the App by hand instead</summary>

1. github.com → Settings → Developer settings → GitHub Apps → **New GitHub App**.
2. Homepage URL: `https://<your dashboard>`; Webhook URL: `https://<your dashboard>/api/github/webhook`;
   Webhook secret: a long random string.
3. Permissions: Contents read and write, Metadata read-only, Pull requests read-only. Events: Push, Pull request.
4. "Only on this account", create, then **Generate a private key** (downloads a `.pem`).
5. On the server: `sudo mas github setup` (asks for the App ID, slug, `.pem` path and secret), then
   `sudo systemctl restart mas`, and install the App on your repositories.
</details>

### 2. Create an app

**Apps → New app**: pick a repository and a branch. Mas detects the type (Next.js, Node, Python,
static, PHP) from the repository; set an optional domain and environment variables (stored
encrypted with a key in `/etc/mas/secret.key`). Create: the first deployment starts and its log
streams live in the dashboard.

Every push to the branch then deploys automatically:

1. `git clone` of the pushed commit into `/srv/mas/apps/<app>/releases/<sha>/` (the installation
   token is passed to git through the environment, never on the command line or in logs)
2. build as the dedicated user `mas-<app>` (`npm ci && npm run build`, a Python venv +
   `pip install`, `composer install`, or your own build command)
3. atomic switch of the `current` symlink (a Next.js app built with `output: 'export'` has no
   server: Mas serves its `out/` folder with nginx and skips the systemd unit)
4. `mas-app-<app>.service` (generated systemd unit, non-root user, `NoNewPrivileges`,
   `ProtectSystem`, `ProtectHome`, app listening on `127.0.0.1:<port>`) restarted
5. nginx vhost generated from a template (backup, `nginx -t`, reload; refused if another vhost
   already serves the domain)
6. `certbot certonly --nginx` if the domain has no certificate yet, then HTTPS vhost
7. HTTP health check; **if it fails, the previous release is put back automatically**
8. For the next ten minutes Mas keeps watching a Node, Next.js or Python app: if systemd restarts it three times
   (on OpenRC: a new process takes its port three times), its service fails, or it stops answering three checks in a row, the previous release comes back on its own and
   the site's notifications and the server alerts say so (Settings → Watch after a deploy, or `mas deploy-watch off`, turns this off;
   the app's page shows how long it stays watched)

The last 5 good releases are kept; **Rollback** puts any of them back in one click (`mas rollback <app>`). A failed
build never takes the place of one, its folder is removed at once, and a deploy is refused while less than 1 GB is
free on the disk, before anything is written.

**Another certificate authority.** Certificates come from Let's Encrypt unless `config.toml` names another ACME
server: an internal step-ca, ZeroSSL, Buypass… With External Account Binding when the authority asks for it (the HMAC
key goes to certbot through `/etc/mas/acme.ini`, readable by root only, never on a command line or in a deploy log):

```toml
[deploy]
acme_server = "https://ca.internal.example/acme/acme/directory"
acme_eab_kid = "kid-from-the-provider"
acme_eab_hmac_key = "hmac-from-the-provider"
```

**Logs rotated on every system.** The installer adds logrotate where the distribution does not bring it (Arch,
Alpine), turns on `logrotate.timer` when it is off (Arch), and on Alpine installs and starts crond (its daily folder runs
logrotate; minimal images lack its service script). Checked on Alpine: logrotate installed, crond started and enabled.

**Renewals on every system.** Debian and Ubuntu renew with `certbot.timer`; Fedora, RHEL and Arch ship
`certbot-renew.timer` but leave it off (or not started until the next boot): Mas turns it on with the first certificate.
openSUSE and Alpine ship no renewal at all: there Mas runs `certbot renew` itself twice a day (through `systemd-run`
on systemd) and the Health page reports a failed run. On every system a certbot deploy hook
(`/etc/letsencrypt/renewal-hooks/deploy/50-mas-reload`) reloads nginx, Apache or httpd after a renewal, with
systemd or OpenRC: certbot itself reloads nothing once the new certificate is written, so nginx kept serving the old
one. Checked on Debian 12 and Alpine (the hook reloads nginx), Fedora 41 (the timer found, started, the warning gone)
and Alpine (Mas's own run, its failure reported).

Renewals go back to the same server (certbot keeps it in the renewal file), and the Health page's renewal test asks
that server too (`certbot renew --dry-run` alone would ask Let's Encrypt's test server). Checked on Debian 12 through nginx with step-ca
(a certificate obtained, then the Health page's renewal test passing) and with Pebble, the test server of Let's
Encrypt, with External Account Binding required (obtained, renewed, test-renewed).

Behind Caddy (`mas front caddy`) Caddy asks that server itself: each site of Mas imports `/etc/caddy/mas-acme.conf`,
a `tls { issuer acme { dir …; eab …; email … } }` block readable by root and Caddy's group only, and Caddy reloads
when the server changes. Unset, the file stays empty and Caddy is back to its own default. Checked with Caddy 2.6 on
Debian 12: a certificate from step-ca; with Pebble the account binding and the challenges pass, but Caddy 2.6 cannot
read the date-form `Retry-After` of recent Pebble versions (newer Caddy versions can).

**Security headers.** Apps deployed by Mas send `X-Content-Type-Options: nosniff` and a `Referrer-Policy` unless they
set their own.

**HTTP/3.** Where nginx has the HTTP/3 module (Debian 13, Fedora, RHEL 10, Alpine, Arch; not Debian 12 or Ubuntu 24.04), the
sites and the dashboard also answer over QUIC and tell browsers so (`Alt-Svc`); a browser that cannot reach UDP 443
stays on HTTP/2. Apps get it at their next deploy. If ufw, firewalld, iptables or nftables blocks UDP 443, the Health page says so
and opens it in one click.

**Unknown names on HTTPS.** A connection on port 443 for a name the server does not host (an IP scan) is refused
without showing any site's certificate (`ssl_reject_handshake`, nginx 1.19.4 or newer), unless you already have a
`default_server` on 443.

**Wildcard certificate.** Settings → Domains → Wildcard certificates (or `mas cert wildcard example.com`) gets `*.example.com` and `example.com` through the DNS-01
challenge, with the DNS provider connected in Mas (`mas dns connect`). Every app whose names it covers (one label
under the domain, such as the previews `pr12.example.com`) then serves it at its next deploy instead of asking Let's
Encrypt for a certificate of its own: a preview has HTTPS at once, and the limit of 50 certificates a week per domain
no longer counts them. certbot keeps the hooks (`mas acme-dns auth|cleanup`) and renews it by itself. Nothing is
deleted at the provider (the OVH token of Mas has no delete right): the `_acme-challenge` TXT records are given the
new value, made only when there are none to reuse, and stay between renewals. `acme_dns_wait` (`[deploy]`,
60 seconds) is the time given to the provider's name servers. Checked with certbot 2.1 on Debian 12 against Pebble,
its DNS answered by pebble-challtestsrv: obtained, then renewed on the same two records.

**What your app receives.** Mas assigns each instance a loopback port and writes it into the unit as
`Environment="PORT=<port>"` (plus `HOST`, `HOSTNAME`, `NODE_ENV=production`). Extra instances
(`mas-app-<app>.2.service`, …) each get their own port. Listen on `process.env.PORT`, bound to
`127.0.0.1`. Do not set `PORT` in the app's environment variables: the environment file is read
after the unit and wins, so a different value makes the health check fail.
The health check is a `GET /` on `http://127.0.0.1:<port>/`; any answer below 500 passes, so a `200` on `/` or `/health` is fine.
For a Node app the default is `npm ci && npm run build`, then the `start` script (`npm start`).

**Environment variables.** When you pick a repository, Mas reads `.env.example` (or `.env.sample`) at its
root, as text only: nothing from the repository is executed. `KEY=value` lines become fields of the
form; a commented `# KEY=value` line is an optional variable; the comments above a variable describe
it. Empty values and placeholders (`change-me`, `<...>`) are required: the app cannot be created until
they are filled in. Keys containing `PASS`, `TOKEN`, `SECRET` or `KEY` get a masked field.
`PORT`, `HOST`, `HOSTNAME` and `NODE_ENV` are skipped, because Mas sets them in the systemd unit (Mas
warns if you define one yourself). Values are stored encrypted, as before (`/etc/mas/secret.key`).

### Domains (OVH, Cloudflare, Gandi, Hetzner, DigitalOcean, Porkbun)

Mas can create the DNS records itself. In **Settings → Domains**:

1. Set this server's **public IP** (Mas suggests the address your existing domains point to).
2. Connect one or more registrars. Each card links to the provider's token page and lists the
   exact rights to give (read zones, create/update records; Mas never deletes a record). Keys are
   verified with the provider, then stored encrypted.

| Provider | Credentials |
|----------|-------------|
| OVHcloud | application key + secret + consumer key (token page with pre-filled rights) |
| Cloudflare | API token, template “Edit zone DNS” (records are created DNS-only, grey cloud) |
| Gandi | Personal access token (LiveDNS) |
| Hetzner DNS | API token |
| DigitalOcean | API token with the `domain` scope |
| Porkbun | API key + secret (enable API access on each domain) |

Namecheap is not supported: its API needs a whitelisted IP and rewrites the whole zone on every change.

Then, on an app (or in *New app*), pick one of your domains and a sub-domain (the app name by
default). Mas checks the name live (free, already pointing here, pointing elsewhere, CNAME,
already used), creates the `A` (and `AAAA`) record, waits until it resolves, then deploys with the
nginx site and the HTTPS certificate. A record pointing elsewhere is only replaced after an explicit
confirmation; a CNAME is never touched.

Records with no app (a server name for the reverse DNS, SPF, DKIM, DMARC, a verification TXT):
`GET /api/dns/records?zone=…&subdomain=…` reads the A, AAAA, CNAME and TXT records of a name and
`POST /api/dns/record` `{zone, subdomain, type, target, overwrite}` writes one (A/AAAA without a target:
this server's IP); also the MCP tools `dns_zones`, `dns_records` and `set_dns_record`, and on the server
`sudo mas dns set <zone> <name> <type> [value] [--overwrite]` (`@` for the zone itself), the way to write mail
authentication records, which API tokens never write by hand.

All the mail records of a domain at once (MX, SPF, DKIM, DMARC), for a domain that has a mailbox on this server's SXN
Mail: `POST /api/dns/mail` `{app_id, domain, replace}` or the MCP tool `set_mail_dns`. Mas reads the values from the
mail server. Records of another provider are listed first and only changed with `replace` (OVHcloud, Gandi and Hetzner).

CLI: `mas dns connect <provider>`, `mas dns ip <ipv4> [--ipv6 …]`, `mas dns zones`, `mas dns set …`, `mas cert wildcard <domain>`,
`mas domain <app> <sub.example.com> [--overwrite | --no-dns]`.

### Self-hosted Supabase

**Databases → Deploy Supabase** installs the official Supabase docker stack (Postgres, Auth,
REST, Realtime, Storage, Studio) on the server:

- every published port is bound to `127.0.0.1` (Docker would otherwise bypass the firewall);
- only the public API (`/rest`, `/auth`, `/realtime`, `/storage`, `/functions`, `/graphql`) is
  published through nginx, on the domain you pick (DNS record created like for apps), with HTTPS;
- **Studio stays private**: on the Supabase domain it only answers the local network (192.168.x.x and
  IPv6 local addresses; not 10.x or 172.16–31.x, where cloud load balancers and proxies in Docker come from) and the
  addresses you allow (Databases page), behind its login; otherwise through the SSH tunnel Mas shows;
- secrets (Postgres password, JWT secret, `anon` / `service_role` keys) are generated by Mas and
  stored encrypted;
- a `pg_dump` runs every day, the last 7 are kept in `/var/lib/mas/backups/supabase`. From
  **Databases → Backups**, you can restore a dump; Mas checks the archive, saves the current
  database first, and attempts to recover from that safety dump if the restore fails.

One instance per server (every connected app shares its database); the stack needs Docker with
the compose plugin. Each connected site gets **its own Postgres role** (`mas_<id>`): its migrations,
seed, imports and `DATABASE_URL` use it, so it owns its tables and cannot touch another site's. The
`service_role` key and the Postgres URL are written only for code that reads them, and a site with its
own role gets a **service key limited to its tables** (a JWT naming its role: past RLS on its tables,
nothing elsewhere). User administration (`auth.admin`) and Storage need the full key, one click away. Migrations that add
storage policies or use the realtime publication need **full rights** (app page → Database).

**What to install.** Pick what your apps need, Mas suggests the choice that fits the free memory:

| Choice | What apps can do | ≈ RAM |
|---|---|---|
| **Essential** | database, user accounts, API | 400 MB |
| **Recommended** | + file uploads, live updates, admin dashboard | 880 MB |
| **Complete** | + image resizing, server functions, logs, many connections | 1.8 GB |

**Customize** shows the parts one by one, and the Databases page changes them later
(`docker compose up -d --remove-orphans`, data volumes are kept):

| Part | Supabase name | Recommended | ≈ RAM |
|---|---|---|---|
| Database, user accounts and API (always on) | Postgres, Auth, REST, Kong | on | 400 MB |
| Admin dashboard (private, start/stop on demand) | Studio + pg-meta | on | 250 MB |
| Live updates | Realtime | on | 150 MB |
| File uploads | Storage | on | 80 MB |
| Image resizing | imgproxy | off | 60 MB |
| Server functions | Edge Functions | off | 150 MB |
| Logs and statistics | Logflare + Vector | off | 600 MB |
| Many connections | Supavisor (off: Postgres is published directly on `127.0.0.1`) | off | 150 MB |

#### Connecting an app

The **Database** card of an app reads its repository and adapts to it:

- **It finds out the app uses Supabase** from its libraries (`@supabase/supabase-js`,
  `@supabase/ssr`, `supabase` for Python…), its example env file or a `supabase/` folder. When the
  server has no Supabase yet, **Create the database and connect** installs it and connects the app
  as soon as it runs. In **Apps → New app**, a Supabase app is connected before its first build.
- **Connect the database** writes the URL and keys under the names the code reads: the usual ones
  (`SUPABASE_URL`, `NEXT_PUBLIC_SUPABASE_URL`, `SUPABASE_ANON_KEY`, `SUPABASE_SERVICE_ROLE_KEY`,
  `DATABASE_URL`…), the framework ones (`VITE_…`, `PUBLIC_…` for Astro and SvelteKit, `EXPO_PUBLIC_…`)
  and every Supabase variable of its `.env.example`. A secret (service_role key, Postgres URL) is
  never written to a variable the browser can read (`NEXT_PUBLIC_`, `VITE_`…): Mas lists it instead.
- **The repository describes its database** with the layout of the Supabase CLI:
  `supabase/migrations/<timestamp>_<name>.sql` and `supabase/seed.sql`. On every deploy of a
  connected app, Mas runs the new migrations before the build, in order, each in one transaction,
  and records them in `supabase_migrations.schema_migrations` like `supabase db push`. If one
  fails, the deploy stops and the site stays on its current version. The seed is loaded once,
  when you tick it while connecting. The card lists the migrations, applied or pending.
  A migration file is plain SQL run as one block: `BEGIN`/`COMMIT`, `VACUUM`, `CREATE INDEX CONCURRENTLY` and
  psql's backslash commands are refused. Previews of pull requests never run migrations: they run once merged.
- **Import my dev database** copies the `public` schema of a supabase.com project (tables,
  functions, policies, with or without the rows) and connects the app. Paste the *Session pooler*
  connection string (project → **Connect**); it is passed to `pg_dump` in the environment, never
  on a command line, and not kept. Tables that already exist here are refused unless you tick
  *replace them*. Mas runs a `pg_dump` as recent as the source server. Not copied: users
  (`auth`), files (Storage) and triggers on `auth.users`.

An app connected to another Supabase project (its `SUPABASE_URL` points elsewhere) is left alone.

The services that stay are tuned for a small server: Postgres `shared_buffers=64MB` and smaller
work memory, one Kong worker with a 32 MB cache, a capped Node.js heap for Studio, Storage and
pg-meta. The unmodified upstream file is kept as `docker-compose.original.yml`; the page shows
the memory actually used by each container.

Restore a backup: `docker cp <file> supabase-db:/tmp/r.dump && docker exec supabase-db pg_restore
-U postgres -d postgres --clean /tmp/r.dump`.

### Ready-made services

**Apps → Deploy a service** runs ready-made servers with Docker, no repository needed: pick one, fill
a short form, Mas writes `/srv/mas/stacks/<name>/docker-compose.yml`, opens the ports, gets the
certificate of its address and shows how to use it.

| Service | What you get |
|---|---|
| **Minecraft server (Java)** | Paper, Purpur, Folia, Spigot, Vanilla, Fabric, Quilt, Forge, NeoForge or a Modrinth modpack; version, memory, game mode, allowed players, operators, seed. **Mods and plugins**: Modrinth names, SpigotMC resources or direct `.jar` links in the settings, any other `itzg/minecraft-server` variable under *Other settings*; a **server console** (RCON) and *add / list / remove a mod or plugin* actions on the service page. A **Mods and plugins** card searches Modrinth and SpigotMC (filtered by server type and version): pick what you want, then *Apply and reload* restarts the server once |
| **Minecraft server (Bedrock)** | for phones, consoles and Windows (UDP 19132) |
| **Mail server** | docker-mailserver: your `@yourdomain` mailboxes in any mail app (IMAP 993, SMTP 465/587), DKIM key created, the DNS records to add (A, MX, SPF, DKIM, DMARC) listed with their values, **Add a mailbox** in one click |
| **Uptime Kuma**, **Vaultwarden**, **n8n**, **Gitea** | served on their own domain with HTTPS; Gitea's install page is locked and Mas creates its administrator (`gitea-admin`, password on the service page) |
| **Any Docker image** | an image, its web port on a domain and/or ports published as they are, its environment and a kept folder |

- A service can move to another address (`update_stack` with `domain`). When nginx already serves that
  name, naming the site (`replace_service`) takes it over like an app does: the old site keeps serving
  until the containers run, then leaves nginx in the same reload (its files are kept) and comes back if
  the service does not answer.
- Detected Docker containers can be kept from starting again with Docker (`disable`: restart policy `no`; `enable`: `unless-stopped`), like systemd services at boot.
- When the address is in a zone of a connected registrar (Settings → Domains), Mas adds its A/AAAA
  records at deploy time, like for apps: only added, never replacing a record that points elsewhere.
- Web pages listen on `127.0.0.1` and nginx serves them with HTTPS. Ports meant for the outside
  (25565, 25, 993…) are published by Docker on every interface, which opens them in the firewall;
  Mas refuses a port another service already uses.
- Passwords (first mailbox, Vaultwarden admin token) are generated and kept encrypted; the
  service's page shows them on demand, with the address to connect to.
- The service's page has **Start / Stop / Restart**, its logs, and its settings: saving them
  redeploys it. **Redeploy** also pulls the latest image. Data stays in `/srv/mas/stacks/<name>/data`
  across updates; removing the service keeps it unless you tick *also delete its data*.
- **Backups**: every night between 3 and 5 a.m. (server time), Mas stops the service, copies its
  `data` folder to `/var/lib/mas/backups/stacks/<name>/<name>-<date>.tar.gz` and starts it again
  (a Minecraft world or a mailbox copied while written could not be restored). The last 7 are kept
  (`stacks_keep_backups` in `[deploy]`), and they outlive the service. **Back up now** and
  **Restore** are on the service's page; a restore puts the current data aside in
  `data.before-restore` first. Each nightly backup is **read back** right after it is made, and **Check**
  does the same for any backup: every byte decompressed (gzip checksum and length), every entry inside `data/`,
  without stopping the service. A backup that cannot be restored is an error on the Health page.
- Minecraft servers start with a 512 MB heap that grows up to the memory you chose, and give it back
  when nobody plays.
- For mail, ask your hosting provider for the reverse DNS (PTR) of the server and check that it does
  not block outgoing port 25.

New services are a template in `mas/stacks.py` (a compose file built from the form); after changing
the catalog, run `python -m mas.stacks > web/lib/stackTexts.ts` so its texts get translated.

### CMS for your clients

Host client sites with Mas and let each client edit their own content (texts, images, articles),
without giving them access to the server or the code. The site keeps its design: the repository
declares what can be edited in **`mas.cms.json`**, the client fills forms in the dashboard, and Mas
writes the values, as a commit on the deployed branch (which redeploys the site) or, for collections
stored in Supabase, as table rows online at once.

**→ The full reference is [docs/cms.md](docs/cms.md)**: pages, collections (articles, news…),
field types, git or Supabase storage, how the site reads its content, and a checklist.

```json
{
  "$schema": "https://raw.githubusercontent.com/SyanCode/Mas/main/schema/mas.cms.schema.json",
  "pages": [{ "id": "home", "label": "Home page", "file": "content/home.json",
              "fields": [{ "key": "title", "type": "text", "max": 80, "required": true },
                         { "key": "hero", "type": "image" }] }],
  "collections": [{ "id": "articles", "label": "Articles", "dir": "content/articles",
                    "fields": [{ "key": "title" }, { "key": "date", "type": "date" },
                               { "key": "body", "type": "markdown" }] }]
}
```

**Making a site Mas compatible.** With Claude Code, install the plugin of this repository once,
then ask for it in plain words in the site's project:

```
/plugin marketplace add SyanCode/Mas
/plugin install mas-cms@mas

Rends ce site compatible Mas
```

Claude moves the editable content into JSON files, writes `mas.cms.json`, wires the site to it
without touching its design and checks the result with the plugin's `check.py`. By hand: follow the
[checklist](docs/cms.md#making-a-site-compatible-checklist), and start `mas.cms.json` with the
`$schema` line above for completion in your editor. The **CMS** card of an app can also write
`mas.cms.json` from the JSON files already in the repository.

In **Apps → New app**, a repository with a valid `mas.cms.json` shows a **Mas compatible** badge (or
*invalid mas.cms.json* with the reason when hovered). Then:

1. Give your client an account, in **Settings → People**, one of three ways:
   - **Invitation link** (simplest): pick the sites, send the link. It works once, for 7 days,
     even when sign-up is closed; the client chooses a username and a password and lands on
     their site. The secret stays in the URL fragment (not HTTP logs or referrers); only a hash
     is stored, and pending links can be revoked.
   - **Open sign-up**: anyone can create an account at `/signup/`, optionally only with an
     invitation code you set. A new account sees nothing until you give it a site. Sign-ups are
     limited to 5 per hour per address and written to the audit log.
   - **New editor**: you choose the username, Mas generates a password shown once.

   **Permissions per site.** The invitation link, and **Sites** on each editor, set for every site
   what the person may do: *Statistics only* (visits and availability, nothing can be changed:
   for a client who just follows the figures), *Author* (drafts only), *Editor* (everything), or
   one by one: `content` (read and write drafts, media), `publish` (put online, delete, undo;
   brings `content`), `stats`, `seo`, `privacy` (compliance, legal pages, cookie banner). The
   server checks each route against them; the menu only shows what is allowed. The app page has
   the same switch in its **CMS** card, which also checks the schema (and, for Supabase
   collections, creates the table).

   **View as this person** (CMS → Users, or Settings → People) opens the CMS in that tab as the
   editor sees it: the server answers with their account and permissions, and refuses every change
   (read only). Only an administrator's own session can do it, never an API token; a banner brings
   you back to your view.
2. The client signs in to the same address and lands straight in the CMS, whatever their permissions
   (editor, drafts only, statistics only…): any server page they open (`/`, `/apps/`, the desktop
   view) sends them back to it, and **Account** (profile, password, 2FA) is a CMS page. Every other
   API route answers `403` for an editor. An administrator reaches both: **Server dashboard** in the
   CMS, **CMS** in the server menu.

What keeps the site safe: the schema is always read from the repository (never from the browser);
only the declared fields of the declared files (or tables) are written, and keys the schema does not
know are kept untouched; values are checked server-side (length, type, allowed choices, links
limited to `https://`, `/`, `#`, `mailto:` and `tel:`, no control characters); `.git/`, `.github/`
and `mas.cms.json` itself cannot be targeted; images are checked by their content (PNG, JPEG, GIF,
WebP, AVIF; no SVG) and get a fresh file name. Each save is a single commit (`cms(home): … Edited
by <editor>`) on top of the version the editor opened: if someone changed it meanwhile, the editor
is asked to reload instead of overwriting. Undo a change with `git revert` or roll back the
deployment in Mas. Supabase collections are written with the service_role key, which never leaves
Mas; the site reads them with its anon key (row level security: read only).

### Load balancing

The **Load balancing** card of a Node.js, Next.js or Python app spreads its traffic:

- **Instances on this server**: Mas runs the app N times (`mas-app-<id>.service`,
  `mas-app-<id>.2.service`…, each on its own loopback port) to use every CPU core. A redeploy
  restarts them one at a time and checks each one before the next, so the site never goes down;
  if an instance does not come back, the release is rolled back.
- **Servers of the cluster**: copies built by Mas on the agents you tick (see
  [Several servers](#several-servers-cluster)).
- **Other servers**: `host:port` of copies of the app you run elsewhere, typically over a
  private network. They are added to the same pool.

With more than one backend the vhost gets an nginx `upstream` (`least_conn`): a backend that
fails twice is skipped for 10 s, and a request that hits a restarting or dead backend is retried
on the next one. Spreading requests means the app must not keep state in memory or on local disk
(sessions, uploads, caches): use the database or Supabase storage. Static and PHP sites are
served by nginx directly and need none of this.

### Kept folders

Each deploy starts from a fresh clone, and old releases are deleted after a while: files an app writes in its own
folder (uploads in `public/uploads`, a SQLite database in `data/`, Django's `media/`) would be lost. **Kept folders**
on the app's page lists the folders to keep, one per line. Each one lives in `<apps_dir>/<app>/shared/<folder>`
and every new release gets a link to it, before the build; the first time, what the repository has at that place is
its starting content. The folder belongs to the app's user (and nginx's group for static and PHP sites, which serve
files from it); the folders above it are root's, so nothing the app writes can send the deploy elsewhere, and a
repository whose folder leads outside the release (a link) is refused. Taking a folder off the list stops the
linking at the next deploy and deletes nothing. Folders made by the build (`node_modules`, `.next`, `vendor`,
`dist`…) cannot be kept. Kept folders are per server (copies on other servers of a cluster have their own).

They are backed up every night between 3 and 5 a.m. once the app is deployed (`<db dir>/backups/apps/<app>/`, the
last 7 kept, each one read back at once, sent to the remote storage when it is set). The app keeps running during
the copy, unless a SQLite database is among its files: then it is stopped for the few seconds of the copy, since a
database copied while written may not open again. **Backups of the kept folders**, under the list, backs up, checks
and restores; a restore stops the app, keeps the current folder in `shared.before-restore`, gives the files back to
the app's user and starts it again (a person only: API tokens get 403). From a shell: `mas backup kept <app>`
(`--now`, `--restore NAME`). Removing the app keeps its backups aside (`<app>.removed-<date>`).

### Scheduled jobs

An app's page has **Scheduled jobs**: commands run on a schedule, like cron (`0 3 * * *`, `*/15 * * * *`,
`@hourly`, `@daily`…, in the server's time), for example `npm run cron` or `.venv/bin/python manage.py
clearsessions`. Each one runs as the app's own user, in its live release, with its variables (`PORT`, `MAS_APP` and
`MAS_JOB` too), with a time limit (30 minutes by default). Mas runs them from its own clock, the same way on systemd
and OpenRC: nothing is written to crontabs or timer units. A job still running when its next turn comes is skipped
(and the skip is shown); the last 30 runs keep the end of their output, with the app's variables hidden; a failure
is sent to the site's notifications (event *Deployment failed*). *Run now* starts one at once; `mas jobs <app>`
lists them and `--run` runs one in the terminal, and agents read them with the MCP tool `scheduled_jobs`. A job whose
last three runs failed is an error on the Health page (so the server alerts send it once). Jobs are set by a person:
an API token can read them but not change or run them.

### While a site deploys

On a first deployment the domain answers immediately with a **“Deploying…” page** (nginx placeholder
vhost) and gets its certificate **before** the build, so visitors never land on another site's
vhost (the `421 Misdirected Request` you would otherwise get over HTTP/2). The real site replaces
it once the health check passes; if the first deployment fails, a “not available yet” page stays.
Proxied apps also show the page during the second or two of a restart instead of a 502.

### Replacing a detected site with an app

A site Mas detected (a PHP folder, a static site, a PM2 app…) can be replaced by a Mas app built from
its repository, **without interruption**: the app is built and checked next to the old site, then
the old nginx files leave and the app's vhost arrives in the same reload. If the first deployment
fails, the old site stays as it was. The service page offers **Replace with a Mas app**; removing
the app later puts the old site back.

### GitLab

**Settings → GitLab** connects a GitLab (your own or gitlab.com) next to GitHub. Mas finds by itself a GitLab running
on this server (the Omnibus package or a `gitlab/gitlab-ce|ee` container, with its address) or on another server of
the cluster; **Use it** fills the form, and an access token with the `api` scope connects it (kept encrypted, your
password is asked). No GitLab yet: **GitLab** in the service catalog runs one (about 3 GB of memory: Puma in single
mode, a small Sidekiq, no bundled Prometheus), and its **Connect Mas to this GitLab** action creates the token and
connects it, nothing to copy.

- **Deploy from GitLab**: *New app* lists the GitLab projects next to the GitHub repositories (`group/subgroup/project`
  works). Mas adds the webhook to the project; each push deploys like a GitHub push, and the robot, the previews and
  the copies on the other servers of the cluster work the same.
- **Merge request previews**: with previews on, each merge request gets its own copy at `pr<N>.<domain>`, updated at
  each push, commented on the merge request and removed when it is merged or closed. Merge requests from a fork are
  ignored: their code never runs here.
- **CMS**: the content of a site deployed from GitLab is edited in the CMS like a GitHub one (pages, articles,
  media, history, backups); the token needs the Developer role on the project.
- **Deploy status on the commit**: every release posts *Mas deploy* on its commit, a commit status on GitLab (shown
  in the merge request next to the pipelines) or a check on GitHub (with *Checks: write*): live at which address, or
  why it failed.
- **Mirror**: on an app deployed from GitHub, **GitLab mirror** copies every branch and tag of its repository into a
  GitLab project (created private if missing) after each push and every half hour: GitLab CI and reviews work on it,
  and the code also lives outside GitHub. Nothing on the GitLab is lost: a branch rewritten (force push) or deleted
  on GitHub keeps its GitLab version as `mas-kept/<branch>/<date>`, and tags are added, never moved nor deleted. A
  project that already holds code is used only after a confirmation, and never the project another app deploys from.

- **Move an app to GitLab**: on a mirrored app, *Deploy from GitLab instead* copies the repository one last time,
  checks that GitLab has the commit that is live and makes the app follow GitLab (webhook added). Nothing is rebuilt
  and the site stays up; the previews of GitHub pull requests are removed, the GitHub repository is not touched.
- **CI on this server**: **GitLab Runner** in the catalog runs the pipelines, each job in its own Docker container
  (1 to 8 at a time, a default image). It registers itself on the connected GitLab when Mas's token is an
  administrator's; otherwise paste a `glrt-` token in its *Register on GitLab* action.
- **Backups**: a GitLab of the catalog is backed up every night with the other services; a GitLab installed with
  the package can be backed up every night too (*Back up the GitLab of this server every night*: `gitlab-backup`
  with `gitlab-secrets.json` and `gitlab.rb`, GitLab keeps running, the 3 latest kept). Both, and every nightly
  service backup, are sent to the remote storage of Mas's backups when it is set up, in 64 MB parts (S3 multipart)
  so their size does not matter.
- **Vulnerable dependencies** of apps deployed from GitLab are upgraded like GitHub ones (commit or merge request).

### GitHub Actions on your servers

GitHub counts the minutes of its runners on private repositories. The **Builds** page runs those jobs on the servers of
Mas instead; the workflow, its logs and the releases it publishes stay on GitHub.

1. Give the GitHub App two repository permissions (*Administration: read and write*, *Actions: read-only*) and the
   *Workflow job* event; the page links to the right place and says what is missing. Without the event, jobs are found
   within a minute.
2. Turn builds on, then choose the repositories. **Private ones only**: on a public repository a pull request could run
   anyone's code on your server, and GitHub builds it for free. A repository that becomes public is turned off.
3. In the workflow, change one line: `runs-on: [self-hosted, mas]` (any server), `[self-hosted, mas, arm64]` or
   `[self-hosted, mas-<server name>]`. The page gives whole files for Node.js, Android, Tauri and Go that build on a tag
   and publish a release.

- Each job gets a new Ubuntu container with GitHub's own runner, compilers, git, `gh` and Python (add Ubuntu packages on
  the page), removed when it ends. The image is made at the first build and again every week.
- **Limits**: 4 GB of memory, half of the CPUs, one job at a time per server and 60 minutes by default. A job waits
  until a server has that memory free, and says why it waits. The other servers of the cluster build before the main one.
- **Cache**: npm, Gradle, pip, Yarn, Go and the `setup-*` actions keep their downloads per repository (`$MAS_CACHE` for
  yours). Caches are dropped first when the disk gets short.
- **Not supported**: jobs needing Docker (`container:`, `services:`, Docker actions), Windows and macOS runners, Podman.
  Artifacts and `actions/cache` still count in GitHub's storage; files of a release do not.
- After a takeover of the cluster, set the page up again on the new main server.

`sudo mas builds` lists the latest jobs; Claude has `builds` and `cancel_build`.

### Behind Caddy or Apache

On a server where Caddy or Apache already holds ports 80 and 443, `sudo mas front caddy` (or `sudo mas front apache`,
`--port 8088` by default) keeps them there:

- every site of Mas (apps, services of the catalog, previews, Supabase) gets a small site on the front server sending
  its names to nginx, which now listens on `127.0.0.1:8088` only, without TLS; the dashboard goes straight to Mas;
- HTTPS is the front server's: Caddy gets its certificates by itself (from the `acme_server` of `config.toml` when
  one is set), Apache through certbot's apache plugin;
- everything Mas does in nginx keeps working (maintenance, redirects, sitemaps, sleep and wake-up, statistics with the
  real visitor address from `X-Forwarded-For`), and the apps get the visitor's scheme in `X-Forwarded-Proto`;
- Mas writes only its own files (`/etc/caddy/mas/*.caddy`, imported once from the Caddyfile, or `mas-*.conf` in
  Apache's sites folder), each checked by `caddy validate` / `apachectl configtest` before the reload and put back
  if refused; a name already served by a site of the front server that is not Mas's is refused;
- it refuses while nginx still serves other sites on 80/443 (move them first); the welcome page a distribution's
  nginx package enables (Debian/Ubuntu `sites-enabled/default`, Alpine's `http.d/default.conf`) is taken out by
  itself, its file kept. Before anything moves, Apache's modules (proxy, proxy_http, proxy_wstunnel, headers, ssl)
  are enabled where the distribution ships them off (`a2enmod` on Debian, Ubuntu and openSUSE; on Arch, whose
  sites live in `/etc/httpd/conf/conf.d` and whose proxy modules are commented out, a `00-mas-modules.conf` loads
  the missing ones; on Alpine, sites go to `/etc/apache2/conf.d`, checked with `httpd -t`, and the proxy modules
  come with `apk add apache2-proxy`), and a sample site must pass the front server's check.
  `sudo mas front off` gives nginx the web ports back (stop the front server, or move its own sites, so nginx can
  listen there). On Fedora / RHEL / Rocky the welcome server block of `nginx.conf` is commented out (the file
  before is kept beside it). Checked on Debian 12 with Caddy 2.6 and Apache 2.4, on Rocky Linux 9 with httpd 2.4, and on Arch and
  Alpine with Apache 2.4 (modules loaded, the sample accepted, a site served through Apache) and with Caddy (the
  import added to their Caddyfile, `caddy validate` accepting it, a site served through Caddy).
- the Health page watches the front server as it watches nginx: an error when it is stopped, when it no longer
  listens on 80/443, or when its configuration test fails (someone edited the Caddyfile or an Apache site by hand:
  it still runs, but its next reload or restart would take every site down).

### Other systems

`sudo mas platform` (or the *This server* card at the top of the Health page) shows the distribution, the init
system, the container engine, the web servers, the firewall, SELinux / AppArmor and the cgroup version, then each
feature of Mas with ✓ or ✗ and the command that brings what is missing.

- **OpenRC** (Alpine, Gentoo, Artix): started services are listed with their command, user, folder, pid and log file
  (`output_log` of their script, `/var/log/<name>.log`, or their lines of `/var/log/messages`), and can be started,
  stopped, restarted, reloaded, enabled or disabled at boot. Reloads of nginx, Apache and Caddy go through
  `rc-service`. Every kind of app deploys: Node, Next.js and Python apps get an `/etc/init.d/mas-app-<id>` script
  run by `supervise-daemon` (restarted when they stop, output in `/var/log/mas/mas-app-<id>.log`, memory limit through
  `rc_cgroup_settings`), as their own user but without systemd's sandbox.
- **runit** (Void, Artix): running services are read from their `supervise/` folder (pid, state, log file) and driven
  with `sv` (start, stop, restart, reload); enabled means linked in `/var/service`. Node, Next.js and Python apps get a
  folder `/etc/sv/mas-app-<id>` whose `run` script runs them as their own user through `chpst` (no new privileges),
  restarted by runsv when they stop, output in `/var/log/mas/mas-app-<id>.log`; no memory limit (no cgroup).
- **Logs on OpenRC**: `/var/log/mas.log` and the apps' `/var/log/mas/*.log` rotate weekly (`/etc/logrotate.d/mas`,
  4 weeks kept). Where logrotate is missing or has no rule for them (Chimera Linux), Mas rotates them itself (past
  20 MB, 4 kept) and the logs of nginx once a day (14 kept, `nginx -s reopen`). On every system, Mas's own shared logs keep one older copy past 10 MB, and the build logs of the
  newest 100 deploys of each app stay in History.
- **Podman**: its Docker-compatible socket (`systemctl enable --now podman.socket`) is used like Docker's, and the
  `docker` commands of Mas run as `podman` when Docker is not installed (`podman compose` for ready-made services).
  Podman has no daemon to start containers after a reboot: Health reports when `podman-restart.service` would
  leave the ready-made services down, and one click turns it on for `unless-stopped` containers too.
- **No `ss`** (BusyBox, minimal images): listening ports and unix sockets are read from `/proc/net`.
- **HAProxy and Traefik** in front: their routes are read (HAProxy `acl … hdr(host)` + `use_backend`, Traefik's file
  provider), and containers labelled for Traefik or caddy-docker-proxy get their domains.

### Redeploy all

**Apps → Redeploy all** queues a deployment of the latest commit of every app from GitHub; they run
one after the other (services of the catalog are not touched).

### Adopting an existing service

A detected service whose folder is a GitHub checkout (for example a PM2 or systemd app) shows
**Connect to GitHub** on its page. Mas first previews the repository, branch, service folder and
future deployment effects; nothing changes until you confirm. It then deploys **in place**, without
reinstalling anything:
`git fetch` + `git reset --hard` in its folder (as the folder owner, refused if there are local
uncommitted changes), build, restart through its current manager, health check, and
`git reset` back to the previous commit if it fails.

### CLI

```console
$ sudo mas apps                    # apps, live release, last deploy
$ sudo mas deploy <app>            # deploy now, logs printed live
$ sudo mas releases <app>
$ sudo mas rollback <app> [release]
$ sudo mas deploy-watch [on|off]   # roll back on its own an app that crashes in the minutes after a deploy
$ sudo mas github status
```

Pull-request preview deployments are not implemented yet; the data model (an `environment`
per app) is ready for them.

## Running the server

### Resources

The **Resources** page shows what uses the memory and the CPU of the server, everything at once,
refreshed every 10 seconds: one row per Mas app (all its instances), per compose project (services
of the catalog, Supabase, your own compose files), per other system service, Mas itself and the user
sessions, sorted by memory, with the CPU of each. It reads the cgroups of systemd
(`memory.current` without the inactive file cache, `cpu.stat`), so measuring the whole server
costs almost nothing.

Each Node.js, Next.js or Python app has a **Resources** card (also editable from that page):

- **Memory limit**: written in its units (`MemoryHigh` at 90 %, `MemoryMax`); Node apps get a
  matching `--max-old-space-size`. An app that leaks slows down and restarts alone instead of taking
  the memory of the others.
- **Sleep when idle**: after N minutes without a request the app is stopped and uses nothing. The
  next visitor wakes it up through Mas and sees a short "starting" page meanwhile.
- **Instances follow the traffic**: between a minimum and a maximum, one more instance per 600
  requests a minute or when the CPU stays above 70 %, one less after 10 quiet minutes. Instances are
  started and stopped without a rebuild.
- **Advice** from what the app really uses: a limit to set, a limit that is too tight, an app that
  could sleep, instances that could follow the traffic, `output: "standalone"` for Next.js, a
  Minecraft container that reserves all its memory. **Apply** applies one, **Apply all advice**
  every one of them.
- **Economy mode** (top of the Resources page, or `mas economy on`): every two hours Mas applies the safe advice by
  itself. An app without a memory limit gets one (twice what it uses), an app close to its limit gets more, and an app
  that had no visit at three looks in a row (about six hours) sleeps after 30 quiet minutes and wakes up at the next
  visit. A value set by a person is never lowered or removed; every change is in the history. With your agreement
  (the box under it, or `mas economy on --shrink`) it also lowers a limit far above what an app uses (four times its
  peak or more, to twice its peak) and caps a Docker container of the server that uses more than 512 MB without a
  limit (`docker update`, at once, no restart).
- **Containers** of the server get advice too: a heavy one without a memory limit (one click caps it), and ClamAV
  inside a mail server, about a gigabyte on its own (`ENABLE_CLAMAV=0` when the mails need no virus scan).
- **Next.js `output: "standalone"`** is started by itself: after the build Mas copies `.next/static` and `public/`
  next to the standalone server and runs `node .next/standalone/server.js` instead of `next start` (about half the
  memory, no full `node_modules` loaded).

Mas keeps its own footprint small: the MCP library is loaded only once `/mcp` is turned on and called, the QR-code
and HTTP-client libraries only when needed, freed memory is given back to the system every ten minutes
(`malloc_trim`), requests are not written to the journal one by one (the dashboard polls every few seconds), a
warning of the scan is logged once instead of at every scan, and a dashboard tab in the background sends no
request until it is visible again. Each thread keeps its database connection (a query costs about nine times less
CPU than opening SQLite every time), with a small page cache and at most 12 background threads, and the advice of
an app (which runs `systemctl`) is computed at most once a minute however often a page asks for it.

The uptime checks of Mas are not visits: they no longer keep an app set to sleep awake, and an app asleep on purpose
is not opened (that would wake it up).

### Traffic statistics

The page of every app and every site of the server has a **Traffic** card: requests, page views and
visitors per day (7 to 365 days) and the most viewed pages. They are counted from the nginx access
logs, incrementally, without cookies or scripts: no IP address is kept, robots, images and scripts
are left out of page views, and a visitor is counted once per day. Sites without an access log of
their own are counted from `/var/log/nginx/mas-hosts.access.log`, which Mas adds for them (each line
starts with the site name).

### Maintenance mode

**Apps → Maintenance** (or the **Maintenance** card of an app) puts a site on hold: visitors get a
page of your choice with a `503` and `Retry-After` (search engines come back later), the addresses
you allow still see the real site, and the app keeps running. A maintenance can end by itself at a
set time, and every site can go into maintenance (or come back) at once.

- **Pages** are written by Mas from a title, a message, a return time and a color, or **imported**:
  one HTML file, or a ZIP of a folder with an `index.html` and its images, styles and fonts. Mas adds
  a `<base>` so that relative links work from any URL of the site. Every page has a preview and can
  be used on every site.
- Turning it on never rewrites the vhost: Mas writes a `geo` and a `map` in
  `/etc/nginx/conf.d/mas-maintenance.conf` and a snippet the vhost includes, tests with `nginx -t`
  and reloads; the page and ACME challenges always pass.
- It applies to the sites whose nginx configuration Mas writes (apps and services with a domain).

### Restart everything, identical

**Overview → Restart everything** restarts every running service exactly as it was, after showing
the list (you can untick some). Containers are restarted in place through the Docker API, never
recreated: same container, image, variables, volumes and ports. Units restart with
`systemctl restart`, PM2 apps with `pm2 restart`, then the Mas apps one instance at a time with a
health check, and nginx is reloaded last after `nginx -t`. Inside a compose project, the containers
the others depend on go first. Mas compares the configuration of each service before and after and
reports *identical* or what changed; what was stopped stays stopped. Mas itself, nginx, Docker and
SSH are left alone.

### Health checks

`mas doctor` (CLI) and the **Health** page check, read-only:

| Check | Why it matters |
|-------|----------------|
| Broken certbot lineage (`live/*/cert.pem` not a symlink), renewal config without files | certbot skips or fails on it at every run |
| Expired / expiring certificates | renewal is failing somewhere |
| Certificates used by no enabled vhost | leftovers that make `certbot renew` fail |
| `standalone` renewals with `systemctl stop nginx` hooks | every renewal takes all sites down, and may leave nginx stopped |
| Missing webroot, inactive `certbot.timer` / `certbot-renew.timer` | renewals cannot succeed |
| The logs of nginx never rotated (no logrotate, no rule for `/var/log/nginx`, `logrotate.timer` off as on Arch, crond not running on Alpine) | one log per app grows until the disk is full |
| No reload hook after a renewal; Mas's own renewal failing (systems with no timer) | nginx serves the old certificate until it expires; the certificates are not renewed |
| nginx running outside systemd | `systemctl reload` does nothing, restarts fail with "address already in use" |
| vhost pointing to a missing certificate, `nginx -t` failing | the next reload breaks every site |
| Domains not resolving, or resolving to another server | site moved elsewhere: its vhost/certificate here are dead weight |
| Packages of an app with a known vulnerability (`mas deps`) | scanners read framework versions (Next.js writes its own in the pages) and target outdated sites |
| Processes killed by the kernel for lack of memory in the last 24 hours (kernel journal, else `dmesg`, else the kernel's counter: Alpine and OpenRC too) | a site or the database restarts at random; told apart: the whole server full, or an app at its own memory limit |

Each problem comes with an explanation and, when safe, the command that fixes it. Mas never
applies these fixes by itself: the Health page has a button for the ones it can apply, and
`sudo mas doctor --fix` applies all the safe ones at once after a confirmation (`--yes` to skip it, for a
script), then checks again. The risky ones (deleting a certificate, restarting nginx) are only listed:
a person decides on the Health page. The fixes cover certificates and their renewal, nginx under systemd, a swap file on a small
server, `/etc/localtime` left as a folder by Docker, apps to deploy again after a security update, a firewall
(firewalld, ufw, iptables, nftables) that blocks ports 80 or 443, and security updates that are not automatic (unattended-upgrades on
Debian and Ubuntu, dnf-automatic on Fedora, RHEL and Amazon Linux, os-update with security patches only and no restart
of its own on openSUSE, a nightly `apk upgrade` run by crond on Alpine; Arch, a rolling release, is left to its
owner), and a clock no time service keeps on time
(two-factor codes and certificates depend on it). Health also says when the server runs an older
kernel than the one installed (a restart is needed); it never restarts the server itself.

## Several servers (cluster)

The **Servers** page turns several Mas servers into one cluster, driven from one dashboard.

**On the same local network, nothing to copy**: install Mas on the new server. The Servers page of the first one finds
it (`sudo mas cluster find` does too); **Add** shows a six-digit code, and the new server shows the same code on its own
page, or with `sudo mas cluster requests`. Accept there (`sudo mas cluster accept 123456`) only if both match: it is what
proves nobody sits between them. The apps can then be spread over both at once. If the new server is not found, its
firewall hides it: `sudo mas cluster open` there. `sudo mas cluster hide` (or `discoverable = false` under `[cluster]` in
`/etc/mas/config.toml`) stops a server from answering.

**Elsewhere (VPC, WireGuard, Tailscale), or for a server without a dashboard**, with a join token:

1. On each other server, install Mas, then make it an **agent**: no dashboard, it only answers the
   calls of the primary server on its private address (a VPC, WireGuard or Tailscale network, never
   a public one).

   ```console
   $ sudo mas agent init --address 10.0.0.2      # prints the join token, shown once
   $ sudo mas agent token                        # another token later
   ```

2. On the primary: **Servers → Add a server** with `http://10.0.0.2:7070` and the token. Tokens are
   stored hashed, give the right to deploy code on that server, and can be revoked.
3. On an app's **Load balancing** card, tick the servers it should run on. Every deploy builds the
   same commit on each of them (with a short-lived clone token from the primary's GitHub App), and
   nginx on the primary spreads the requests over every copy that answers.

**Or let Mas choose** (from Claude: `balance_plan`, then `balance_apps`). Fixed rules, no AI, read the code and the settings of
each app and give a verdict: `ok` (spread), `review` (a person decides: payments, files written, sessions in memory, timers)
or `keep` (one server: a bot, a local database or kept folder, no domain, a server that only listens on `127.0.0.1`). Only
the `ok` ones are spread, on servers with enough free memory and CPU, at the version already online, and each server gets
visits in proportion to its free cores. These shares follow the load: Mas looks every 5 minutes and rewrites them (nginx
only, no app is deployed or restarted) when a server's part moves by 10 points or more; `balance_plan` also gives the
requests each server really answered in the last 15 minutes. An app with variables only goes to a server that **Can take over**. The rules can
miss a pattern: read the plan first. The box *Run my apps on both servers*, when adding one, follows the same verdicts.

**Share heavy work without copying the app.** An app that keeps its data on its server (SQLite, uploads) stays on one,
but can send its heavy work (transcoding, transcription…) to the others. Put a `mas.json` at the root of its code:

```json
{
  "memory_mb": 3072,
  "always_on": true,
  "helper": {"build": "sh scripts/build_helper.sh", "start": ".venv/bin/python -m app.helper", "memory_mb": 6144}
}
```

After each deploy, Mas builds the *helper* on every other server that answers, at the same commit; it does so too when a
server joins or comes back, tries a failed one again after 30 minutes, and removes it with the app. Nothing to set up: the
app gets `MAS_HELPER_TOKEN`; the helper gets the same one, `MAS_MAIN_URL` and `MAS_MAIN_ADDRESS` (the main server on the
private network), and asks the app for work. It listens on `$HOST:$PORT` for the health check. It never receives the
variables of the app. `memory_mb` raises the memory limit of the app if it has a lower one (half of the server at most),
and `always_on` turns its sleep off; both apply once, when the file changes, so a value you choose later stays. The card
*Helpers on the other servers*, or `helpers` and `set_helpers` from Claude, show them and turn them off.

- **Live map**: which server runs which copy, and the requests of the last minute per backend.
- **Auto-fill**: a server silent for 2 minutes has its copies rebuilt on another available server.
- **If the primary is lost**: the primary keeps sending its state (apps, settings, encrypted) to the
  agents. On one of them, `sudo mas agent promote` makes it the primary: its copies become the apps,
  the other apps are built there, and it drives the remaining servers. Point the domains to it; if
  the former primary comes back, the others refuse its orders (each promotion raises an epoch).
  The state holds every secret: untick **Can take over** on a server you trust less and it receives
  nothing (what it had is erased). Calls between servers are signed and encrypted with keys derived from
  the join token, which itself never travels: a plain `http://` private network does not expose them.
  Every server of a cluster must run a Mas with signed calls: an older one is refused, update it first.
- **Automatic takeover** (off until you turn it on): when the main server is silent for 3 minutes, the server that
  receives its state checks that its own network works and that no other server still hears it, then becomes the main
  one, takes the virtual IP and builds the missing apps. Count about 4 minutes, so a reboot longer than that triggers it.
- **Virtual IP**, for servers behind one box or router: `sudo mas cluster vip --suggest`, then
  `sudo mas cluster vip 192.168.1.250` (or the Servers page, or Claude). The server keeps its own address and answers on
  both. Choose an address outside the range the router gives out (DHCP). Once it answers, move the router's port
  forwards to it, one at a time: from then on they follow the main server by themselves. Do not run keepalived beside it.
- **Maintenance** of one or several servers: Mas moves their load to the others first. When too few would be left, or they
  would be too loaded, it refuses and gives the order in which to stop them.
- **Not replicated**: databases, uploads, kept folders, mail, Supabase and Docker services live on one server only. An app
  that keeps data on its server is not started elsewhere by itself (it would run on empty data); keep backups off the
  server for those.
- `sudo mas agent leave` turns an agent back into a normal Mas with its dashboard.
- `sudo mas agent rotate-tokens`, on the primary, gives every server it drives a new join token (a promotion does it already; run it again for a server that was down then).

## How detection works

```
nginx vhost ──proxy_pass──▶ port ──ss──▶ PID ──/proc──▶ cgroup → manager (systemd / pm2 / docker)
                                                 └────▶ cwd    → project folder → type, git
nginx vhost ──fastcgi_pass + root──▶ PHP-FPM site
nginx vhost ──root only──▶ static site
listening port / pm2 app / container / unit without vhost ──▶ "no domain" service
```

| Collector       | Source                                                                 |
|-----------------|------------------------------------------------------------------------|
| `nginx`         | `/etc/nginx/sites-enabled/*`, `conf.d/*.conf`, `http.d/*.conf`, includes, upstreams, certificates |
| `apache`, `caddy` | `apache2.conf` / `httpd.conf` and their includes, the `Caddyfile` and its imports |
| `haproxy`       | `/etc/haproxy/haproxy.cfg` and `conf.d/*.cfg`: `acl … hdr(host)` + `use_backend` → domains, first `server` → app |
| `traefik`       | file provider (`/etc/traefik/**/*.yml|toml`), and `traefik.http.routers.*.rule` / `caddy` labels of containers |
| `ports`         | `ss -tlnpH` (TCP) and `ss -xlnpH` (unix sockets); without `ss`, `/proc/net/{tcp,tcp6,unix}` and `/proc/<pid>/fd` |
| `processes`     | `/proc/<pid>/{status,cmdline,cwd,cgroup,environ}`                      |
| `systemd`       | `systemctl list-units` / `systemctl show`, OS units filtered out       |
| `openrc`        | `rc-status --servicelist`, `/etc/init.d/<name>` (command, user, folder, logs), pid files, `openrc.<name>` cgroups |
| `pm2`           | `pm2 jlist` for every user with a `~/.pm2` (only if its daemon is running) |
| `docker`        | `/var/run/docker.sock`, `/run/docker.sock` or Podman's `/run/podman/podman.sock` (skipped cleanly if absent) |

Certbot's "80 → 443" redirect blocks and `www.` redirects are merged with the HTTPS block of the
same site. Git metadata (remote, branch, last commit) is read directly from `.git/`, with any
credentials embedded in the remote URL stripped.

Service types are decided by ordered rules: `fastcgi_pass` or `.php` files → **php**,
`package.json` with `next` → **nextjs**, `package.json` → **node**,
`requirements.txt` / `pyproject.toml` → **python**, `root` without proxy → **static**,
otherwise **unknown**. A label set by hand in the dashboard always wins.

### Configuration

`/etc/mas/config.toml`:

```toml
[server]
port = 7070           # always bound to 127.0.0.1
session_hours = 12    # idle timeout (sessions also expire after 7 days)
scan_interval = 60    # background scan, seconds
audit_days = 365      # audit log kept this long (0: for ever)
audit_syslog = false  # true: each audit line also goes to the system log (journalctl -t mas-audit), to forward off the server

[scan]
extra_exclude_units = ["my-backup-agent"]  # added to the built-in OS list
hide_os_daemons = true  # hide units with no port and only system paths in their command
```

## Security model

- **Network**: the API listens on `127.0.0.1:7070` only (`mas serve` refuses anything else).
  The public entry point is the nginx vhost: HTTPS only, HSTS, `X-Frame-Options: SAMEORIGIN`, CSP,
  `client_max_body_size 2m` (9 MB for CMS images, 81 MB for CMS backups, 16 MB for maintenance pages). Mas
  itself refuses bodies over 16 MB (8 MB on a cluster agent) before any route reads them.
- **Authentication**: administrator accounts are created on the server (`mas user create`), never
  from the web. CMS editor accounts are created by an administrator in the dashboard and can only
  reach the CMS routes of the sites they were given. Passwords are hashed with argon2id. **TOTP 2FA** (RFC 6238, 30 s, ±1 step), and
  each code is accepted only once (replay protection). Five failed logins per account or ten per
  IP in 15 minutes trigger a temporary block (HTTP 429). Rate-limit state is capped at 10,000 keys
  per limiter to prevent memory exhaustion through unique usernames or addresses. The visitor's address (`X-Real-IP`) is believed
  only from a connection of the web server's user or root (`/proc/net/tcp`), so an app on the server cannot fake it. Logins are written
  to the audit log.
- **Passkeys** (WebAuthn): **Settings → Passkeys** (or **Account** in the CMS) adds one, with the password and
  the 2FA code; it then signs in alone with the device's fingerprint, face or PIN (the device must check its
  user). A passkey only answers the dashboard's own address, so a look-alike site cannot use it; a challenge works
  once, a key whose counter goes back (a copy) is refused. A password change, `mas user passwd`, `mas user
  2fa-reset` and an administrator's reset remove them.
- **Sessions**: random 256-bit token in a `HttpOnly`, `Secure`, `SameSite=Strict` cookie; only
  its SHA-256 is stored. 12 h idle timeout, 7 days maximum. Changing the password or the 2FA
  device signs out every other session.
- **CSRF**: every mutating request needs the per-session `X-CSRF-Token` header, and a foreign
  `Origin` is rejected.
- **API tokens**: `mas_pat_` + 256 random bits, only their SHA-256 is stored; created from the
  server only (`mas token create`), read-only by default, expiring, revocable at once. Sent as a
  bearer header (never a cookie), so CSRF does not apply. Wrong tokens are rate limited per IP.
  Account, user, invite and token routes, environment variables and credentials refuse them, and so do the routes
  that would send secrets to an address the token picks (joining a cluster server, copying an app to servers, the SMTP
  server, a site's notification targets), CMS backup uploads and restores, and changes to build or start commands.
- **Agents (MCP)**: creating an app needs a `create` token and a repository in the allowed list
  (empty by default). Agents never read nor write a variable value; apps they create wait for the
  secrets a human fills in the dashboard. DNS records are never deleted, and replaced only with an explicit `overwrite`.
- **Recovery codes**: ten single-use codes are given when 2FA is enabled; only their SHA-256 is stored, a
  code is spent when used, and replacing the set (or turning 2FA off) invalidates the old ones. They go through
  the same rate limits as the app's code. `sudo mas user 2fa-reset` stays the last resort for root.
- **Autopilot** (off by default): proposals are written by an AI from a summary of your server and applied by the robot, so
  a hostile text in a site could in theory steer them. The robot keeps its limits (no shell, no secret, the repositories of
  the apps only, a token that dies with the run; the server tools only exist in runs not tied to a site and are limited to
  Mas's own predefined health fixes and restart/reload of a service, never stop, delete or a command), one at a time, an optional daily cap, and Mas still tests
  nginx, health-checks every release and rolls back; three failures in a row pause it. Every run is in the history.
- **Profiles**: the picture is a PNG, JPEG or WebP found from its first bytes (never an SVG), at most 300 KB,
  served with `nosniff` and a sandboxing CSP, only to its owner and to administrators; tokens never reach it.
- **Read-only accounts** (`mas user create --role viewer`): the whole dashboard to look at, every change refused,
  and the same forbidden routes as API tokens (accounts, tokens, environment variables, credentials, server alerts,
  backups). The passwords and tokens a service shows (mail box, Vaultwarden admin) are hidden from them and from
  API tokens. No CMS access unless sites are given.
- **Preview deployments**: off by default; pull requests from forks never run; production variables are not copied (never for a bot's pull request, such as Dependabot)
  unless the owner ticks it; only the listed IP addresses can open a preview (403 for the others, `noindex`); at
  most 5 live per app.
- **Backups of Mas** hold the database and the keys that decrypt the secrets: `0600`, never downloadable from the
  dashboard; the optional S3 copy keeps its secret key encrypted, never sends it back to the browser, and only ever
  receives archives encrypted on the server with a recovery key the administrator writes down.
- **Deployments**: the GitHub webhook is rejected unless its `X-Hub-Signature-256` HMAC is valid,
  before the payload is even parsed. Apps run as their own non-root user, listen on loopback, and
  get their secrets from a `0600` environment file; secrets are encrypted at rest in the database.
  Build commands you configure run as that unprivileged user. Generated files are backed up
  before being replaced and nginx is only reloaded after a successful `nginx -t`.
- **Hardening from the security review**: build/start commands are single-line (no systemd
  directive injection), the served folder cannot leave the release (`..` refused), GitHub paths
  and refs are validated and URL-encoded, each webhook delivery is accepted once, replacing the 2FA
  device requires a current code, password checks inside a session are rate-limited, the session
  cookie is `__Host-` prefixed, `Permissions-Policy` and `Cross-Origin-Opener-Policy` headers are
  set, and app units run with no capabilities (`CapabilityBoundingSet=`), `PrivateDevices`,
  `ProtectKernel*`, `RestrictSUIDSGID`.
- **Actions**: strict allow-list `(manager, action) → argv`, built from identifiers found by
  the scan (re-validated with regexes), executed without a shell. Stop and restart ask for
  confirmation. Every action, with its command and output, is written to the audit log.
- **nginx**: Mas only reloads after a successful `nginx -t`. The installer backs up any file it
  replaces (`<file>.mas-bak-<timestamp>`) and restores it if `nginx -t` fails.
- **Read-only discovery**: scans never write. The test suite hashes the whole fixture tree
  before and after a scan and allow-lists every command executed. `pm2 jlist` is only called
  when the user's daemon is already running (it would otherwise start one), and as that user.
- **Secrets** found along the way (credentials in git remotes, PM2 environment variables) are
  neither stored nor displayed. The database (`/var/lib/mas/mas.db`) is `0600`, root only.
- **Cluster**: join tokens are random, stored hashed and revocable; servers talk over the private
  network only; the state sent to the agents is encrypted, and a promoted server's epoch makes the
  others refuse a former primary.
- **Maintenance pages** are public files (every visitor of a site in maintenance gets them): the
  dashboard previews them in a sandboxed frame without scripts; imported ZIPs cannot write outside
  their folder or add hidden files.
- **Lost phone**: `sudo mas user 2fa-reset` on the server. Root on the server is the
  recovery path.
- **Why the agent runs as root**: it must read `/proc` for every user, `ss -p` and the Docker
  socket, and restart services. `mas.service` reduces the blast radius with
  `NoNewPrivileges=yes`, `ProtectSystem=full`, `PrivateTmp=yes`, `PrivateDevices=yes`,
  `ProtectClock=yes`, `ProtectHostname=yes`, `ProtectKernel*`, and a restricted set of address
  families (`AF_UNIX`, IPv4/IPv6 and netlink) needed by its local API, integrations and scanner. It
  also uses
  `ReadWritePaths=` limited to `/var/lib/mas /srv/mas /etc/nginx /etc/mas /etc/systemd/system
  /etc/letsencrypt`.

## Beta: known limitations

- Mas deploys its apps through nginx. Sites served by **Apache** or **Caddy** are detected (domains, the app behind a
  `ProxyPass` / `reverse_proxy`, PHP-FPM, files, certificates and logs) and reloaded after their configuration test.
  When one of them must keep ports 80/443, `sudo mas front caddy` (or `apache`) puts nginx behind it: see
  *Behind Caddy or Apache*.
- Distributions other than Debian/Ubuntu are installed by the same script but tested less. On OpenRC (Alpine), apps run
  without systemd's sandbox (read-only system, private `/tmp`…; only `no_new_privs` is set, where OpenRC knows it,
  so no setuid program gives an app more rights), and Mas itself is not sandboxed like `mas.service`
  (what it hands to `systemd-run` elsewhere, such as the dashboard update or a swap file, runs directly there). runit, s6 and WSL without systemd are
  not supported.
- Administrator accounts are created on the server; a lost phone and lost recovery codes need
  `sudo mas user 2fa-reset` on the server.
- DNS providers other than OVH and Cloudflare are implemented from their API documentation and
  not yet battle-tested: please report issues.
- The dashboard CSP keeps `'unsafe-inline'` for styles (React's inline styles); scripts are limited to the inline
  ones of the build, listed by their SHA-256.
- Resources and traffic need cgroup v2 (Debian 11+): on older systems only Mas apps are measured.

## Development

```console
$ python -m venv .venv && .venv/bin/pip install -e ".[dev]"
$ .venv/bin/pytest
$ cd web && npm ci && npm run build      # dashboard → web/out
```

The tests don't need a real server. `tests/fixtures/server.py` builds a fake Debian tree (nginx
configs, `/proc`, `ss` and `systemctl` outputs, a PM2 jlist, Docker API responses), and
`FixtureHost` serves it to the collectors. You can run the whole app against it:

```console
$ python tests/fixtures/server.py /tmp/mas-demo
$ mas --fixture /tmp/mas-demo --db /tmp/mas-demo.db user create admin
$ mas --fixture /tmp/mas-demo --db /tmp/mas-demo.db serve --insecure-cookie
```

Want to help? Read [CONTRIBUTING.md](CONTRIBUTING.md) and the [code of conduct](CODE_OF_CONDUCT.md). The state of
accessibility, and how to report a barrier, is in [ACCESSIBILITY.md](ACCESSIBILITY.md).

## Roadmap

- [x] **Phase 1: detection.** Collectors, correlation, type detection, `mas scan [--json]`.
- [x] **Phase 2: dashboard and management.** API, 2FA, background scan, logs, allow-listed
      actions, labels, audit log, `install.sh`, `mas.service`, `mas self-update`.
- [x] **Phase 2.5: health checks.** Certificates, certbot renewal, nginx, DNS (`mas doctor`, `mas doctor --fix` for the safe fixes).
- [x] **Phase 3: deploy from GitHub.** GitHub App (manifest flow), signed webhooks, atomic
      releases, generated systemd unit and nginx vhost, certbot, health check with automatic
      rollback, 5 releases kept, live build logs (SSE), adoption of detected services.
- [x] **Load balancing on one server**: several instances per app, outside backends, rolling restarts.
- [x] **Services, Supabase and CMS**: ready-made services with backups, self-hosted Supabase, a CMS
      for clients, traffic statistics, dashboard in four languages.
- [x] **Cluster**: agents, copies of apps on several servers, live map, auto-fill, promotion.
- [x] **Resources and operations**: Resources page, memory limits, sleep when idle, autoscaling,
      advice, restart everything identical, maintenance mode.
- [x] **2FA recovery codes**: ten single-use codes at enrolment, regenerated from Settings.
- [x] **Backup of Mas itself**: `mas backup create|list|restore`, one automatic backup every night (the Health page and `mas doctor` warn when none is recent), optionally copied to any S3-compatible storage (Settings → Backup of Mas), encrypted on the server first (AES-256-GCM, `<name>.enc`) with a recovery key the administrator writes down (`mas backup key`; the Health page reminds until it has been shown), replaced when it may be known by someone else (*Replace the key*, `mas backup key --rotate`: the next copies use the new one, Mas still reads the earlier ones back). Once a week (and with *Check the last copy* or `sudo mas backup verify-remote`) the last copy is downloaded back, decrypted and checked like a restore, along with one service backup in turn (up to 2 GB, decrypted and read as it downloads, nothing written to disk; larger ones are named on the Health page); a copy that does not read back is an error on the Health page. Each backup is read back (database integrity, manifest) before it replaces an older one, and a failed night or a copy that did not reach the storage is an error on the Health page, so the host alerts send it the same night.
- [x] **Server alerts**: disk nearly full, certificate expired, nginx broken, a running service that stopped: one e-mail / webhook when it appears, one when it is fixed; a problem must last two looks (10 minutes) to be announced or called fixed, so a service that blinks sends nothing (Settings → Server alerts). Mails are sent as HTML too (plain text kept): one card per problem with what to do, server name, time, disk, load, memory and services; site mails (down, deploy failed with release, commit, duration and the end of the build log, compliance, weekly report) carry the same facts and a button to the site. Every value is escaped.
- [x] **Vulnerable dependencies**: every day and a minute after each release, Mas reads the lock files of each app (`package-lock.json`, `composer.lock`, `poetry.lock`, `uv.lock`, pinned `requirements.txt`; development packages left out) and asks the public [OSV](https://osv.dev) database which installed versions have a published advisory. Each one becomes a Health check with the version to upgrade to (an error for a direct dependency or a high / critical advisory, so server alerts send it once), is given to the advisor so the robot can upgrade it, and is shown on the **Dependencies** page (menu Server, a red banner on the overview and a card on the page of each app) and listed by `mas deps` (`--check` asks now, `--off` stops it; the **Dependencies** page). Only package names and versions leave the server. Generated vhosts also stop announcing software versions (`server_tokens off`, no `X-Powered-By`). They compress text (HTML, CSS, JavaScript, JSON, SVG, fonts) with gzip the same way on every system, whatever the distribution's `nginx.conf` sets: checked with nginx on Debian 12, Fedora 41 (whose nginx.conf compresses nothing) and Alpine. JavaScript modules (`.mjs`, such as the worker of pdf.js) and `.webmanifest` files get their type where the distribution's `mime.types` lacks it (Debian 12 and Alpine served them as `application/octet-stream`, which browsers refuse to run): Mas keeps a completed copy in `/etc/nginx/mas-mime.types`, the package's file is never changed. On nginx 1.25.1 and later (Alpine, Fedora, Arch) the sites and the dashboard use `http2 on;` instead of the deprecated `listen … http2`, which made every `nginx -t` print a warning per site; older nginx (Debian 12) keeps the form it understands. The update of the dashboard's site also drops the `[::]` listens on a server without IPv6, as the installer does (before, nginx refused it and the old file stayed).
- [x] **Automatic upgrade of vulnerable dependencies** (on by default, `mas deps --auto push|pr|off`, the **Dependencies** page): for an app linked to GitHub, Mas computes the new `package-lock.json` (or bumps the pin in `requirements.txt`) in a throw-away folder as `nobody` with `npm --package-lock-only --ignore-scripts` (nothing installed, no package script runs), checks that every vulnerable version is gone, and commits it on the deployed branch, which deploys it. If that release fails (build or health check; the previous release keeps serving), Mas puts the files back in a second commit and does not retry that upgrade for a week. `pr` opens a pull request instead. Only fixes inside the same major version; a major upgrade, Composer packages and unfixed advisories are left to a person or the robot. `mas deps APP --update` or *Upgrade now* runs it at once; the site notifications tell about each upgrade (event "updates").
- [x] **Preview deployments**: opt-in per app, one copy per pull request at `pr<N>.<domain>` (same-repo PRs only, no secrets copied unless asked, only the allowed IP addresses can open them, removed when the PR closes, or within 30 minutes if the webhook was missed).
- [x] **Apply the advisor's proposals in one click**: *Apply everything* (Advisor → Proposals) analyses when nothing waits, then the robot applies every proposal in a row (on your sites, or on the server with Mas's own health fixes and service restarts), deploys it and closes it with its report or says what a person must do, as far as the AI accounts' usage limit allows and resuming by itself when it resets; an option applies new proposals as they come; failures are retried once, three in a row pause it.
- [x] **Profiles**: full name, nickname, short presentation and picture for every account (Settings → Profile; the picture is cropped and shrunk in the browser, checked on the server, never an SVG).
- [x] **Read-only accounts**: `mas user create --role viewer` or Settings → People; the whole dashboard to look at, no change, no secret.

- [x] **File hosting** (Files page): upload a big file, get a link `https://<mas domain>/d/<id>` anyone can open without an account, with an optional password (argon2, rate limited; `curl -u :PASSWORD` works), an expiry date and a download limit; the file is streamed to disk (any size, up to the free space minus 1 GB), served only as a download with resume, and deleted when the link ends. Administrators only, never through an API token. Files are not part of `mas backup`.
- [x] **nginx behind Caddy or Apache** (`mas front`): the front server keeps 80/443 and HTTPS, every site of Mas gets its own small site there, checked and reverted on refusal.
- [x] **More distributions, Apache and Caddy**: Fedora, RHEL/Rocky/Alma, Amazon Linux 2023, Arch and openSUSE besides Debian/Ubuntu, installed and deployed end to end on Fedora 41, Rocky Linux 9, Amazon Linux 2023, Ubuntu 22.04 and 24.04 and openSUSE Leap 15.6; on Arch (Python 3.14, Node 26) installed, started and the test suite passing (packages, Python, nginx `conf.d` layout, PHP-FPM sockets, SELinux, firewalld); sites of Apache and Caddy detected and reloaded safely; Health warns when they hold the web ports.
- [x] **A PHP-FPM pool per PHP app**: each PHP app runs as its own user in its own pool (`pm = ondemand`, 5 workers, sessions in its own folder, its variables seen by `getenv()`, `$_ENV` and `$_SERVER` through a file only its user reads, loaded with `auto_prepend_file`), reached by nginx through a socket only nginx's group opens; its releases are then closed to the other apps like every other type. Pools are written where each distribution keeps them (Debian/Ubuntu `/etc/php/<v>/fpm/pool.d`, Fedora/RHEL `/etc/php-fpm.d`, Arch `/etc/php/php-fpm.d`, openSUSE `/etc/php8/fpm/php-fpm.d`, Alpine `/etc/php83/php-fpm.d`, Remi's PHP on RHEL/Rocky/Alma `/etc/opt/remi/php83/php-fpm.d`), checked with `php-fpm -t` before the reload, removed with the app. The nginx side no longer needs Debian's `snippets/fastcgi-php.conf` (PHP apps failed `nginx -t` elsewhere), uses the real release path (OPcache never serves the previous one) and passes `PATH_INFO`. A PHP-FPM installed but never started is started and enabled at boot (a reload did nothing, and the deploy waited for a socket that never came). A PHP site still in the server's shared pool (unknown layout, or deployed before) is a warning on the Health page. Checked with real nginx and PHP-FPM on Debian 13, Alpine, Fedora 41, Arch and openSUSE Leap 15.6: the worker runs as the app's user, `PATH_INFO`, sessions and variables reach PHP, and another user cannot read the release, the variables or the sessions.
- [x] **Sleep that works, lighter Mas**: the uptime checks no longer keep sleeping apps awake (they never fell asleep before), database connections reused per thread, fewer threads, advice cached.
- [x] **GitLab Runner, backups and moving apps**: a runner from the catalog registered by itself, nightly GitLab backups (catalog or package) sent off the server in parts, vulnerable dependencies of GitLab apps upgraded, and an app moved from GitHub to GitLab without a rebuild.
- [x] **GitLab CMS and deploy statuses**: the CMS edits sites deployed from GitLab; each release reports *Mas deploy* (live address or the error) on its commit, in GitLab merge requests and GitHub checks.
- [x] **GitLab**: a GitLab of the server or the cluster found by itself, or one created from the catalog and connected in one click; apps deployed from GitLab (push webhook, robot, cluster copies), merge request previews, and GitHub repositories mirrored into GitLab.
- [x] **Auto-prompting and container advice**: a vague request gets questions and becomes a precise goal before the robot starts; limits far too wide and heavy containers without a limit get advice, applied by the economy mode once you agree (`--shrink`); ClamAV in a mail server is pointed at.
- [x] **Lighter Mas and apps**: economy mode (`mas economy on`), Next.js standalone builds started by themselves, the MCP library loaded on demand (about 20 MB and half the start time saved), freed memory returned to the system, no journal line per request, no polling from background tabs; a question to the mascot runs beside a task (read-only), tested in a real browser.
- [x] **Robot mascot and token budget**: a robot docked on the side of the screen (drag, other side, hide) shows the robot's state and answers questions read-only or takes a task; a monthly token cap stops every AI use when it is spent, with the month's tokens by source on the Robot page.
- [x] **SEO engine**: Google Search Console and Bing Webmaster Tools connected from the dashboard, domain proof through DNS, sitemaps sent, index state of each page, searches and positions followed every day, advice in order of effect, one-click optimisation, IndexNow after deployments, sites hosted elsewhere, `mas seo`, MCP `search_report`, skills `local-seo` and `brand-seo`.
- [x] **Robot skills**: the robot loads written know-how when a goal needs it (22-point SEO checklist, not vibecoded, design craft, copywriting, accessibility, performance, code quality, launch checklist); the SEO audit now checks structured data, breadcrumbs, heading order, broken links, orphan pages, thin and JavaScript-only pages, clean URLs, image sizes and blocking scripts and reports the 22 points; `polish_report` finds the signs of a generated, unfinished project; presets *Not vibecoded* and *Ready to launch*; the skills also go to Claude Code (`mas skills export`, MCP `get_skill`, the robot's `install_skills`).
- [x] **SXN Mail**: a ready-made mail server built for Mas (Postfix, Dovecot, Rspamd) with its own webmail and admin: domains with the DNS records to create, mailboxes, aliases, mailboxes shared between people who each keep their own password, an activity log; plus a read-only inspection of an existing poste.io server and its import (domains, mailboxes with their current passwords, mail with flags and UIDs, DKIM keys with their selector, redirections, Sieve filters), poste.io itself left untouched (stop it, then *Do not start at boot* on its container so a reboot does not give it the mail ports back); a read-only comparison (messages and UIDVALIDITY per folder, password hashes) and a test message through Postfix, Rspamd and Sieve check the result. Its images are built on the server from the SXNMail repository through the GitHub App: no registry, no token to create.
- [x] **Mail filters**: spam to Junk and folders by sender, recipient or subject for docker-mailserver mailboxes, from the API and MCP (`mail_filters`, `set_mail_filters`), applied without a restart, never over a script Mas did not write.
- [x] **DNS without an app**: read and write A, AAAA, CNAME and TXT records on any connected zone from the API and MCP (`dns_zones`, `dns_records`, `set_dns_record`), `_dmarc` / `_domainkey` names from the server (`mas dns set`); TXT values kept side by side, one SPF / DMARC / DKIM per name, nothing deleted.
- [x] **Mail records of an SXN Mail domain**: MX, SPF, DKIM and DMARC written in one call (`set_mail_dns`).
- [x] **Other systems**: OpenRC (Alpine, Gentoo, Artix) besides systemd: services detected, driven and logged, `systemctl` commands of Mas translated to `rc-service` / `rc-update`, Alpine installer with `/etc/init.d/mas`; Node, Next.js and Python apps deployed there under `supervise-daemon`; checked end to end on a real Alpine (install, deployment of two instances, nginx) and on a Fedora with systemd (install, sandboxed deployment, backup and restore); the dashboard update, swap files and the Claude Code install run there without `systemd-run`; log formats in `conf.d/00-mas-maps.conf`, read before the sites on every conf.d layout; no `[::]` listen on a server without IPv6; Podman besides Docker (its Docker-compatible socket and CLI); listening ports read from `/proc/net` when `ss` is missing; HAProxy and Traefik routes (file provider and container labels) give their apps a domain; `mas platform`, `GET /api/platform` and a *This server* card on the Health page say what works on the machine and how to get the rest.
- [x] **Security review (December 2026)**: an API token can no longer join a server to the cluster or copy an app to one (both send secrets), change the SMTP server or a site's notification targets, upload or restore a CMS backup, change build or start commands (they run with the app's variables) or create an app outside `/api/agent/apps`; build logs hide the app's variables; restored site rules and maintenance states are checked again before reaching nginx; webhooks never reach a private address nor follow a redirect; `X-Real-IP` is believed only from the web server's own connection; the SMTP password is dropped when the server changes; Supabase Studio and previews refuse networks wider than /8; root never follows a symbolic link planted in a container's folder (game plugins, mail filters, runner configuration); read-only accounts and read tokens see the environment of ready-made services as `NAME=***`; a range request that serves the whole shared file uses up a download. The robot only takes plain app and service ids; the compliance audit, uptime checks and the SEO audit never follow a link or redirect to a private address; the SXN Mail import only reads a poste.io container. The browser audit runs Chromium as `nobody`, sandboxed when the kernel allows it, and away from private addresses.
- [x] **Kept folders**: uploads, SQLite databases and media survive deploys and the cleanup of old releases (per app, linked into each release, served by nginx through its owner check).
- [x] **Backups of the kept folders**: every night, read back, sent offsite, restored from the dashboard or `mas backup kept` (the app is stopped only for a SQLite database).
- [x] **Firewall and ready-made services**: Docker and Podman publish ports ahead of the host firewall, so a service is only reported when Docker is told not to manage iptables (`"iptables": false`): then the Health page names a service whose published ports ufw, firewalld or iptables blocks and opens exactly those ports in one click.
- [x] **iptables**: servers with plain iptables rules (RHEL/CentOS, minimal VPS images) get the same firewall checks and one-click fixes as ufw and firewalld, saved for the next boot.
- [x] **nftables**: a native nftables ruleset (Debian 12+, Arch) is read (policies, sets, ranges, jumps, connection states) and Health names the ports it blocks with the rule to add; rules written by iptables-nft are read through `iptables -S`. Nothing is reported when a rule is not understood.
- [x] **Clock on OpenRC**: Health reports an Alpine/OpenRC server where no time service starts at boot (two-factor codes and certificates fail when the clock drifts) and turns on chronyd or busybox's ntpd in one click.
- [x] **Arch upgrades**: Arch gets its fixes only with a full `pacman -Syu`, which nothing should run unattended: Health says when the last one (read from pacman's log) is a month old.
- [x] **Public pages hardened**: no open redirect on the dashboard, Mas's own Content-Security-Policy reaches the browser through nginx (sandboxed shared files and maintenance pages), share limits and consent proofs that a script cannot bypass or flood.
- [x] **Passkeys**: sign in to the dashboard and the CMS with a fingerprint, a face or a security key (WebAuthn, phishing-proof), on top of the password and TOTP.
- [x] **Gentoo**: the installer supports it (emerge, binary packages where they fit, OpenRC or systemd), checked on a real Gentoo stage3; Health says when `@world` was not updated for a month.
- [x] **Unattended install**: `--admin-password-file` (cloud-init, Ansible) and `mas user create --password-stdin`; the installer checked in Fedora, Arch, openSUSE and Gentoo containers.
- [x] **Safer ready-made services**: a service name can never point outside its folder, Gitea starts without an open install page, tokens cannot add Minecraft code, published ports or kept folders, and service logs hide the service's secrets.
- [x] **Safer restores**: restoring Mas writes every file before swapping any (a full disk changes nothing) and refuses while another process holds its database; a service or app that does not stop is neither copied nor restored; PHP sites' SQLite databases are copied through SQLite's backup API, never half-written.
- [x] **Self-update with rollback**: one update at a time (dashboard or shell), the dashboard built before anything the running Mas uses is replaced, the database copied first, and the previous version put back by itself when a step fails or the new version does not answer; never fetched over plain http or git:// Checked for real on Alpine (OpenRC): a broken release is rolled back and the previous one answers again.
- [x] **Full-disk safe**: a deploy that fills the disk is still marked failed, its folder removed and `current` rolled back; build logs are capped at 50 MB; nightly copies and off-site uploads refuse to start without room; build caches over 1 GB are emptied; old copies of restored kept folders are on Health; service files written whole or not at all.
- [x] **Earlier disk warnings**: Health and the server alerts watch every disk that matters (system, `/var`, apps, services, Mas's data, Docker and Podman storage), warn under 2 GB free whatever the percent and when inodes run out; Health says when the server alerts reach nobody; the cleanup also removes container images unused for a week.
- [x] **Webhooks that hold under a flood**: unsigned GitHub and GitLab deliveries are refused before their body is read, an address sending bad signatures is paused, and only a few bodies are read at once.
- [x] **Small bodies on public routes**: goals, cookie choices, sign-in, sign-up and share passwords accept 64 KB at most, so strangers cannot make Mas hold large requests.
- [x] **Scheduled jobs that never skip a minute**: a late clock tick still starts the jobs of the minutes it missed (up to 10), each once; read-only accounts and API tokens see job commands and outputs without inline keys.
- [x] **Adopted folders keep their local files**: a deploy or rollback of an adopted checkout stops, with the list, when the commit would overwrite a file git does not track (a local config, an upload).
- [x] **One app per domain**: a domain (or www alias) another app already uses is refused when the app is created or edited, with the name of that app.
- [x] **Ready-made services on Podman alone**: on Fedora and RHEL, where `podman compose` runs podman-compose, services and Supabase now deploy, report their containers, show their logs and back up (no `--project-directory`, `--all` or `--no-color` it does not know; its JSON read as such; image names written in full, `docker.io/…`, which Podman needs without a terminal). Checked on Fedora 41 with Podman 5.6 and podman-compose 1.4: any image (web and published ports, update, backup and restore, removal) and a catalog website.
- [x] **A rollback says whether the site is back**: after a failed health check, Mas restarts the previous release and checks it answers; the release log says "the previous release answers again", or the error says the site is down when it does not. Checked end to end with a Node app (two releases, then a broken one) on Fedora 41 with systemd and on Alpine 3.20 with OpenRC.
- [x] **Alpine without the installer**: Mas recognises the stock Alpine nginx layout (`http.d`, no `conf.d`) and, on its first deploy, makes nginx.conf read `conf.d` inside `http {}`, moving the top-level snippets Alpine kept there to `main.d` (as the installer does). The previous nginx.conf is kept, and everything is put back if `nginx -t` refuses the change. Checked on Alpine 3.20 with nginx 1.26.
- [x] **Health of every server on the Servers page**: each server of a cluster reports how many errors and warnings its health checks find, with the titles of the errors, refreshed in the background every ten minutes (a probe never waits for the checks).
- [x] **Fixes on another server from the Servers page**: the problems of a server of the cluster that have a safe one-click fix (swap, log rotation, certificate renewal, firewall for the web ports, automatic updates…) can be fixed from the primary. The call is signed, and the server checks again that the problem is there before fixing it. Dangerous fixes (deleting a certificate, SSH, disk cleanup, opening service ports) stay at that server.
- [x] **Servers without systemd as init**: on sysvinit (Devuan), runit or in a container, Mas runs its commands itself instead of through `systemd-run` (which cannot work there), renews certificates itself (an installed `certbot.timer` never fires without systemd), and starts its own update in the background. Checked with a real two-server cluster in containers: health summary of the agent on the primary, and a fix applied from the primary.
- [x] **Devuan (sysvinit)**: `install.sh` installs Mas there (an `/etc/init.d/mas` that starts it again after a crash, cron for the log rotation and the daily security updates); Mas manages the server's services with `service` and `update-rc.d` (nginx, PHP-FPM…), checks the automatic security updates (cron must run the daily apt job, and the one-click fix installs it), and deploys static sites, PHP and Node, Next.js and Python apps: each instance is an `/etc/init.d/mas-app-*` script whose loop runs the app as its own user (no new privileges) and starts it again 3 seconds after it stops, with its boot links. No cgroup there: no memory limit, a Node app only gets its heap limit. Checked on Devuan 5 with sysvinit as PID 1: install, a Node app with two instances, a crash, a scale down and its removal.
- [x] **Servers without IPv6**: on a Debian or Ubuntu where IPv6 is off, the nginx package fails to install (its default site listens on `[::]:80`); `install.sh` takes that line out and finishes the installation.
- [x] **Services of Devuan in the dashboard**: on sysvinit, every `/etc/init.d` service whose pid file names a live process (the apps Mas deploys included) is a service of its own, not an unknown process: start, stop, restart, at boot or not (`service` / `update-rc.d`), and its log file (or its lines of `/var/log/syslog`). Nothing is run to find them, only files are read.
- [x] **Links to other users' files**: Health warns when `fs.protected_hardlinks` or `fs.protected_symlinks` is off (the kernel's default, which systemd turns on but Alpine or Devuan may not) and turns both on in one click, now and at boot; Mas never shows a log file that has another hard link.
- [x] **Void Linux (runit)**: `install.sh` installs Mas there (`xbps`, an `/etc/sv/mas` service that runsv starts again after a crash, cronie for the log rotation; run `xbps-install -S bash` first on a minimal image). Mas drives the server's services with `sv` and their link in `/var/service` (nginx, PHP-FPM…), lists every running runit service in the dashboard from `supervise/` (logs, restart, enable, disable; nothing is run to find them), and deploys apps: each instance is a folder `/etc/sv/mas-app-*` whose `run` script runs the app as its own user through `chpst`, with no new privileges. No cgroup there: no memory limit, a Node app only gets its heap limit. Checked on a real Void Linux: install, a Node app with two instances, a crash, a scale down and its removal.
- [x] **`mas logs <name>` with several instances**: the instance named whole is taken, instead of "ambiguous" next to `<name>.2`.
- [x] **Void stays up to date**: Health warns when a Void server has not been fully upgraded for a month (it is rolling and nothing upgrades it by itself), from the install dates of its packages, and gives the command.
- [x] **runit stops the whole app**: an app on runit leads a process group of its own and `sv stop` / `sv restart` end all of it (`control/t`), so a process the app started (`npm start`, a shell) never stays behind holding its port.
- [x] **Artix (runit or OpenRC)**: `install.sh` recognises Artix as an Arch system without systemd and adds the service packages its init needs (`nginx-runit`, `cronie-runit`… or their `-openrc` versions), starts cronie for the daily log rotation, and links Mas's services where Artix's runsvdir looks (`/run/runit/service`). Checked on Artix with runit: install, a Node app with two instances, a crash, a scale down and its removal.
- [x] **dinit (Artix, Chimera Linux)**: Mas drives the server's services with `dinitctl` (a changed service file is read again before a restart; nginx reloads with a HUP signal), lists every dinit service that runs a process in the dashboard (logs, restart, enable, disable), and deploys apps as dinit services: `/etc/dinit.d/mas-app-*` runs a script kept in `/etc/mas/dinit` (root's only) that runs the app as its own user through `setpriv`, with no new privileges, started again after a crash. `install.sh` installs Mas on Artix with dinit (`nginx-dinit`, `cronie-dinit`, an `/etc/dinit.d/mas` service). Checked on Artix with dinit as PID 1: install, a Node app with two instances, a crash, two redeploys, a scale down and its removal.
- [x] **Apps that leave processes behind**: on runit and dinit, an app whose own process was killed (out of memory, `kill -9`) could leave the processes it started (`npm start` → `node`) holding its port, and never start again; its next start now ends what is left of its previous process group first.
- [x] **Chimera Linux**: `install.sh` installs Mas on Chimera (dinit, apk 3, musl and a BSD userland): it adds the few tools Mas needs from GNU and util-linux (`ss`, `pgrep`, `setpriv`, `runuser`, GNU sed, `libgcc_s` for the compiler of Next.js), and apps deploy as dinit services as on Artix. Checked on a real Chimera: install, a Node app with two instances, a crash, a scale down and its removal.
- [x] **Logs rotated without logrotate**: where no logrotate rule covers them (Chimera ships no logrotate, minimal images leave it out), Mas rotates the logs of nginx itself once a day as the usual rule would (`.1`, then `.2.gz`…, 14 kept, then `nginx -s reopen`), and Mas's own and the apps' logs past 20 MB (4 kept). Health says so instead of warning. A removed app's dinit service is also unloaded, not left listed as stopped.
- [x] **Dashboard built on servers with a `noexec` /tmp**: the dashboard is built next to the source (`/opt/mas`) rather than in `/tmp`, which hardened servers mount `noexec`.
- [x] **Audit log in the system log**: from Settings (Audit log in the system log), or for good with `audit_syslog = true` in `[server]` of `/etc/mas/config.toml` (then restart Mas; the dashboard cannot turn it off then), each line of the audit log also goes to the system log as one JSON line tagged `mas-audit` (facility `auth`): `journalctl -t mas-audit`, or forwarded to a SIEM by rsyslog, syslog-ng or systemd-journal-upload, where whoever takes over Mas can no longer change it.
- [x] **Only websites are asked for legal pages**: an address that answers JSON or another non-HTML type, or 401/403 (an API, a webhook, a private tool), is no longer audited as a public website (no legal notice, privacy policy or cookie findings). The autopilot never writes a legal notice, a privacy policy or terms itself: they name the real publisher, so they stay proposals for a person. A certificate in use that expires within 7 days is now an error, sent once by the server alerts.
- [x] **Revocable Supabase keys**: a site's service key can be replaced from its Database card; the old one stops working at once, and a deleted site's key never comes back with a new app of the same id.
- [x] **Deleted apps and services set aside**: their folder is kept as `<id>.removed-<date>`, never handed to a new app or service of the same name; deleting the data for good is a person's decision. A month later the Health page lists them, with a button to delete them.
- [x] **Scheduled jobs**: cron-like commands per app, run as the app in its live release with its variables, never twice at a time, with their recent output and a notification on failure, the same on systemd and OpenRC (`mas jobs`).
- [x] **Desktop view**: the dashboard as an OS (windows, dock, menu bar, live widgets, notifications, snapping, restored session); `/desktop/`, kept per browser.
- [x] **Cluster without a token**: the servers of the local network that run Mas are found by themselves and added with a six-digit code; automatic takeover when the main server is lost, virtual IP for the port forwards of a box, planned maintenance with a safe order to stop servers.
- [x] **Apps spread by themselves**: fixed rules tell which apps can run on several servers, and the visits follow the free CPU of each (`balance_plan`, `balance_apps`), looked at again every 5 minutes.
- [x] **Heavy work on every server**: an app that must stay on one server declares a helper in its `mas.json`; Mas runs it on the others by itself and shares a secret between them (`helpers`, `set_helpers`).
- [x] **GitHub Actions on your servers**: jobs of private repositories with `runs-on: [self-hosted, mas]` run in throw-away containers on the servers of the cluster, without GitHub's minutes (`mas builds`, `builds`, `cancel_build`).

## License

MIT
