# Security policy

Mas runs as root and manages nginx, systemd, certificates and DNS records, so security
reports are taken seriously.

## Reporting a vulnerability

Please **do not open a public issue**. Use GitHub's private reporting instead:
**Security → Report a vulnerability** on this repository.

Include what you can: affected version (`mas --version`), steps to reproduce, impact. You will
get an answer as soon as possible; fixes are released with a note in the changelog once users
have had a chance to update.

## Supported versions

Mas is in beta: only the latest release receives security fixes.

## Scope

In scope: the API and dashboard, authentication (passwords, TOTP and recovery codes, sessions, CSRF, read-only accounts), CMS editor accounts and their permissions per site (and the read-only "view as" of an administrator), preview deployments, hosted files and their download links (`/d/<id>`), the backups of Mas and their S3 copy, the
deployment pipeline, the generated nginx/systemd configuration, the GitHub webhook, the DNS
provider integrations and the installer. The [security model](README.md#security-model)
describes what Mas is designed to protect against.

## Dependencies of the hosted apps

Mas checks the packages installed with each app against the public [OSV](https://osv.dev) database every day
and after each release (`mas deps`, the **Dependencies** page). Only package names and versions are
sent to `api.osv.dev`, never code, files or domains; development packages are not sent. Turn it off with
`mas deps --off` (only an administrator signed in, never an API token, can change it). A vulnerable package is
reported in Health and by the server alerts with the version to upgrade to.

Mas then upgrades it by itself (`mas deps --auto push`, the default; `pr` for a pull request, `off` to only be
told). The new lock file is computed with `npm --package-lock-only --ignore-scripts` as the user `nobody`, in a
temporary folder holding only `package.json` and `package-lock.json` (no `.npmrc`, no secret, no code of the app):
no package is installed and no package script runs at that step. The commit goes through the GitHub App on the
deployed branch, so it is built by the usual pipeline as the app's own user; a failed release is undone by a second
commit. Only security fixes inside the same major version are made. Changing this mode needs an administrator
signed in, never an API token. The vhosts Mas writes hide the nginx version and the `X-Powered-By` header,
but a framework can still print its version in its own files: keeping the packages up to date is the fix.

## The robot's skills

The robot's skills (`mas skills`, `mas/skills/*.md`) are plain text shipped with Mas: loading one reads a file of
Mas, never of a site, and the name must be one of the listed skills. `polish_report` only reads the text files of
an app's repository through the GitHub App (the same blocked paths as the robot: no `.env`, keys or `.github`) and
treats them as data. `install_skills` commits only those skill files, under `.claude/skills/`, and like every other
commit of the robot waits for a click in *Ask me* mode. The MCP tools `list_skills` and `get_skill` read nothing
else and need no write access.

## SEO engine (Google Search Console, Bing Webmaster Tools)

The key of the Google service account and the Bing API key are encrypted in the database like the registrar keys, never
shown again, and sent to Google and Bing only (fixed addresses, redirects refused; the `token_uri` of a pasted key file is
ignored). Bing takes its key in the address, so addresses never appear in error messages. Connecting an engine, connecting
or optimising a site (it writes a TXT or CNAME record at the registrar, always beside what is there) and adding a site
hosted elsewhere need an administrator signed in: API tokens and read-only accounts are refused. A write token may only
refresh a report and set the name and searches to follow. Accounts of a site see its figures, not the accounts behind
them. The service account needs no role in Google Cloud. Searches and page texts are data written by others: the robot
and MCP receive them marked as such. IndexNow (off by default) publishes a key file on the sites and sends the addresses
of changed public pages to `api.indexnow.org`; its key gives no access to anything.

## AI budget and questions

A question asked to the robot mascot runs with the read-only tools only: the model is never offered a tool that
commits, deploys, rolls back or restarts, and such a call is refused if it is attempted. The monthly token cap is
checked before every request to an AI provider; only an administrator signed in can change it (`/api/robot` refuses
API tokens).

## Economy mode

Economy mode (`/api/resources/auto`, `mas economy`) changes the memory limits and the sleep of every app, so only an
administrator signed in can turn it on or off: API tokens are refused. It only adds a limit to an app without one,
raises a limit an app is close to, or adds sleep to an app without visits; it never lowers or removes a value a
person set.

Capping a container (`PUT /api/containers/<name>/memory`, or the economy mode with `--shrink`) only runs
`docker update --memory` on a running container Mas lists, with a value between 64 MB and 64 GB; it is in the history.
Lowering a limit set by a person, or capping containers, happens only after an administrator ticked the agreement box.

## Auto-prompting

Improving a request sends the request, the answers to its questions and the list of the sites (id, domain, type,
repository name) to the AI account: no file, log, variable or secret. Its answer is read as JSON, cut to size, and only
shown: nothing starts until the administrator clicks. `/api/robot/refine` refuses API tokens.

## GitLab

The GitLab access token is kept encrypted with the key of the app variables, sent only to that GitLab's API, and to
git through `GIT_CONFIG_*` environment variables for that address only (never in a command line or a log). A GitLab
on the internet must be reached over https; plain http is accepted only for this machine or a private network.
Connecting asks the administrator's password; `/api/gitlab` refuses API tokens. The webhook checks GitLab's secret
token (constant-time compare) and refuses a replayed delivery. Merge requests from a fork never get a preview.
The copies of a GitLab app on other servers of the cluster receive this token for their clone, as copies of a GitHub
app receive a clone token: a cluster server is trusted like this one. Prefer a token limited to the projects Mas
deploys (a group access token) over a personal one.

The mail container of **SXN Mail** gets the `NET_ADMIN` capability: fail2ban in it bans addresses that fail to log in, in the container's own firewall (it cannot touch the server's). The local network and the Docker networks are never banned.

The **GitLab Runner** of the catalog gets the Docker socket of the server: it starts each CI job in a container of
its own, which means the pipelines of the projects it serves can start containers on this server. Register it only
on a GitLab whose projects you trust (your own), keep job containers unprivileged (the default), and use a separate
server for untrusted code. The nightly archive of a GitLab installed with the package holds `gitlab-secrets.json`: it
is written readable by root only and sent only to the remote storage you configured for Mas's backups.

## Mail filters

`/api/services/<id>/mail-filters` (and the MCP tools `mail_filters` / `set_mail_filters`) accept administrators and
API tokens: a read token sees the spam filter and the mailbox addresses (read from `postfix-accounts.cf` up to the
first `|`, so a password hash is never read out), a write token changes filters. Filters are rebuilt by Mas from
validated rules (three header fields, a text and a folder name without line breaks, quotes escaped) and can only
move mail to a folder: an agent cannot make a mailbox delete, forward or answer mail. Mas refuses to overwrite a
Sieve script it did not write, backs up the previous one, and records every change in the history.

## Other distributions and web servers

On SELinux systems the installer turns on `httpd_can_network_connect` (nginx may connect to local ports, the apps)
and labels `/srv/mas` as web content; on firewalld systems it opens the `http` and `https` services, and with ufw on, ports 80 and 443 (nothing else). Health's "Open ports 80 and 443" does the same later and opens nothing else either. Apache and
Caddy configurations are only read; their reload runs their own configuration test first (`apachectl configtest`,
`caddy validate`) and nothing is reloaded if it fails.

Behind Caddy or Apache (`mas front`), nginx listens on 127.0.0.1 only and trusts `X-Forwarded-For` (the visitor's
address) and `X-Forwarded-Proto` only from 127.0.0.1 and ::1, the front server. `mas.service` may write in
`/etc/caddy`, `/etc/apache2` and `/etc/httpd` for that (its own files only); switching is a root command.
`/api/front` refuses API tokens.

## Other systems (OpenRC, Podman, HAProxy, Traefik)

On OpenRC, the `systemctl <verb> <unit>` commands of Mas are translated to `rc-service <name> <verb>` /
`rc-update add|del <name> default` before they run, only for one unit with a safe name (letters, digits and `@._:-`,
never starting with a dash); anything else is left as it is and fails as it would without systemd. Actions on an
OpenRC service go through the same allow-list as systemd units. `/etc/init.d/mas` has no sandbox comparable to
`mas.service` (OpenRC offers none): the API still listens on 127.0.0.1 only. When only Podman is installed, `docker`
commands run as `podman` with the same arguments, and the Docker API is read from Podman's socket.

Apps deployed on OpenRC run from `/etc/init.d/mas-app-<id>[.<n>]` under `supervise-daemon`, as their own system user
(`mas-<id>`), with umask 027 and the memory limit as cgroup settings. OpenRC has none of the protections the systemd
unit adds (read-only `/usr` and `/etc`, private `/tmp` and devices, no new privileges, no capabilities): on such a
server, an app is isolated by its user only. The script sources the app's variables as root from
`/etc/mas/apps/<id>.env.sh` (mode 600), where every value is single-quoted and every name must be a plain shell name,
so a variable cannot run a command; the start command is expanded by the app's own shell, never by root's.

HAProxy and Traefik configurations and container labels are only read. A domain read from them must look like a
host name (letters, digits, dots and dashes) to be shown; a broken file is skipped. Without `ss`, listening ports are
read from `/proc/net` and their processes from the `socket:[inode]` links of `/proc/<pid>/fd` (at most 200,000 links
looked at). `GET /api/platform` is read-only and needs a signed-in session or a token.

## Review of December 2026

Found by an internal review and fixed:

- **On OpenRC (Alpine), an app variable could make the app run as root.** openrc-run sources the app's
  variables in its root shell, then reads its own settings from that same shell: a variable named
  `command_user=root:root` (for instance in a repository's `.env.example`, which Mas fills in by itself for an
  agent's API token with the "create" scope) replaced the app's user. The variables are now written as
  `_masenv_NAME` and only renamed inside the app's own shell, after it has dropped to the app's user. Apps
  deployed before this change keep the old file until their next deploy: the Health page names them
  (*Deploy these apps again* there, `sudo mas doctor --fix` or `sudo mas deploy --all`). A test runs the generated
  script in a real shell to check it.
- The Minecraft console passed a command starting with `-` to `rcon-cli` as an option (`--host=elsewhere`
  would send it the RCON password): refused.
- `docker compose` expanded `$VARIABLE` written in a value of a ready-made service (Mas's own environment could
  leak into a container): every `$` is now literal.
- The variables of an app copied from another server of the cluster were written without checking their names
  (every other way in checks them): a name holding a newline could add lines to the app's environment file.
  They are now checked on arrival and again when the file is written.
- A repository could make its "folder to serve" a symlink out of the release (`public -> /`): the deploy now
  refuses a folder that leads outside the release.
- Backups were rotated by count only (the 7 newest kept): a burst of manual backups, for instance by an agent
  with a write API token, pushed out every backup of the previous nights within minutes. Rotation of service,
  GitLab, Supabase and Mas backups now keeps the newest ones **and** the newest of each of the last days, so a burst
  cannot erase last week (Supabase dumps too). Backups of a CMS site made by hand were not limited at all
  (up to 80 MB each): past 60 per site, a new one is refused until old ones are deleted; the copy taken before
  a restore always goes through. Images uploaded in the site editor but never published waited a day with no
  limit on their number: now 200 per person and 1 GB for everyone. Images added to a site's media library are
  committed to its repository, where they stay in the history for good: a folder is now capped at 1000 images or
  500 MB, and a site at 300 additions a day. Rescan requests that arrive together now share one scan instead of queuing one each.
- **Behind Caddy or Apache (`mas front`), the visitor chose their own address.** The dashboard goes straight
  from the front server to Mas, which believes `X-Real-IP` from the web server's own connections, and Caddy and
  Apache passed on the header the visitor sent: a different made-up address for each attempt dodged the
  sign-in limits per address (without the header, every visitor shared one address, so one could lock the
  others out). The front server now sets `X-Real-IP` from the connection itself, and drops `CF-Connecting-IP`
  unless the connection comes from Cloudflare (nginx reads it when the Cloudflare snippet is installed: a
  visitor reaching the server directly could claim `127.0.0.1` and pass the local-only rules). Checked with real
  Caddy 2 and Apache 2.4. Files written before are named on the Health page; `sudo mas front caddy` (or
  `apache`) writes them again.
- **One app could read another's files.** Builds run with the app's variables (its secrets) and with umask 022,
  and every release folder was `0755`: the user of any other app on the server (or a compromised dependency in
  it) could read what a build left behind, such as a Next.js `.next` folder, prerendered pages or a config
  file. A release is now owned by its app's user and the group of nginx's workers (read from the `user` line of
  `nginx.conf`, else `www-data`, `nginx` or `http`), mode `0750`: nginx still serves its files, the other apps
  get *Permission denied* (checked with a real nginx). Every release of the app is closed at its next deploy.
  PHP apps now get a PHP-FPM pool of their own, running as their user, so their releases are closed too; only
  where the pool folder or nginx's user is unknown do they keep the server's shared pool and `0755` releases.
  PHP apps deployed before keep the shared pool until their next deploy.
  Their variables are not written in the pool file (every user can read it, and PHP-FPM expands `${...}` there)
  but in a PHP file of the app's home, mode `0600`, owned by the app's user, loaded before each request.
- **Remote copies and a stolen storage key**: whoever steals the S3 access key Mas holds could delete or
  overwrite every remote copy. Mas never deletes a copy (only unfinished multipart uploads), so its key needs
  no right to delete. *Test the storage* now also tries to delete its own test file and reads the bucket's
  versioning and Object Lock settings; when the key could erase the copies and the bucket keeps no previous
  version, Settings and the Health page say so and how to fix it (versioning with a rule removing old versions
  after some days, or Object Lock, and a key without the right to delete). Settings the key may not read stay
  unknown: no warning on a guess. Checked against a real S3 server (SeaweedFS, with and without versioning).
- **Public routes without an account**: each choice on a site's cookie banner (`/t/k`) added a proof to the
  consent log, kept 13 months, up to 120 a minute per address: a script could fill the database and drown the
  real proofs a regulator may ask for. An address now counts 30 choices a day at most, a site keeps 20,000 proofs
  a day (past that, choices are counted, not kept), and the pruning of old proofs uses an index instead of
  reading the whole log at every choice. Private previews read GitHub at every view, on the quota deploys need
  too: 120 views per address in 10 minutes, then 429.
- **Large request bodies**: uvicorn sets no limit, and a route that reads its body (or a JSON model) keeps it all
  in memory before any check. An agent of a cluster listens on its private address without nginx, so anyone on
  that network could send gigabytes before the join token was even checked. Mas now refuses bodies over 8 MB on
  an agent and 16 MB on the dashboard before any route runs (a chunked body is cut off as it passes the limit);
  the uploads that count their own bytes (hosted files, CMS images and backups, webhooks) keep their own limits.
  In the other direction, the dashboard's nginx refused everything over 2 MB, so a CMS backup, an image of the
  media library or a maintenance page above 2 MB failed with a bare "HTTP 413": those three routes now get
  their own limit in nginx (9, 81 and 16 MB), and the dashboard says the file is too large.
- A remote copy was never read back: a storage that lost or truncated it, a changed access key or a lost
  recovery key showed only on the day of a restore. Every week Mas downloads the last copy of its own backup,
  decrypts it and checks it as a restore would; a failure is an error on the Health page (and so a host alert).
  Checked against a real S3 server (SeaweedFS over TLS): signed upload, multipart upload, download, wrong key refused.
  The same weekly check also reads back one copy of a service backup (up to 2 GB, decrypted and read as it downloads with nothing written to disk, the service checked longest
  ago first): decrypted, the whole archive read and its `data/` folder present. Services whose copy is larger
  are named on the Health page, so the gap is visible. Only a signed-in administrator can start a check (never an
  API token or a read-only account), and only one runs at a time, so a copy is never downloaded twice at once.
- On a server without a time zone file (Alpine without `tzdata`), the mail server's mount of `/etc/localtime`
  made Docker create a **folder** there on the host: the container failed to start and installing a time zone
  failed after. The file is mounted only when it exists, and the Health page points out a folder left by Docker.
- **Projects and write tokens**: `POST /api/projects` and `PUT /api/projects/<id>` were open to a write token. A
  project file sets the variables, build and start commands of its apps and pulls existing apps in, so a token
  could add `NODE_OPTIONS` to any app (running its own code with that app's secrets) or create an app with any
  build command on any repository the GitHub App sees, past `/api/apps` and the allowed-repository list. Both
  routes now refuse tokens (syncing from the project's recorded repository stays open: that file is the
  repository's, like its code). `tests/test_api_tokens.py` keeps a list of routes refused inside their handler and
  checks each one really answers 403.
- **API tokens limited to some apps**: a token given to a CI job or to an agent working on one site reached the
  whole server (every app, every service, nginx). A token can now be limited to a list of apps (*Settings → Claude*,
  or `mas token create ci --write --app shop`): it then reaches only `/api/apps/<one of them>/…`, its own session, and
  a list of apps cut down to its own; every other route answers 403, and the MCP tools follow (`overview` shows only
  those apps). A limited token cannot have the create scope, and a limit that cannot be read closes everything
  rather than opening it. Unknown apps are refused when the token is created.
- **API tokens bound to addresses**: a token copied out of a CI log or a laptop worked from anywhere until it expired.
  A token can now be bound to up to 20 addresses or networks (`--ip 203.0.113.4`, `--ip 10.0.0.0/8`, or *Only from
  these addresses* in the dashboard): from anywhere else the API and `/mcp` answer 403. The address is the one Mas
  already trusts for its rate limits (`X-Real-IP` only from the web server's own connection), and a list that cannot
  be read refuses every address.
- **Forgotten API tokens**: a token made for a test or an old CI stayed valid for 90 days, or forever, with nobody
  using it. The Health page now names every valid token unused (or never used) for 60 days, and *Revoke these
  tokens* revokes them after a confirmation. Only an administrator signed in can do it: an API token cannot revoke
  tokens, there either.
- **Sessions you cannot see**: a browser left signed in (a shared computer, a stolen laptop) stayed signed in for
  up to 7 days, and only a password change signed it out, along with everything else. *Signed-in devices* now lists
  the account's sessions (address, browser, sign-in and last activity) and signs out one, or all but the current
  one; each sign-out is in the history. A session is named by 16 characters of the hash of its cookie, never by
  the cookie, and only its own account can sign it out. API tokens cannot reach these routes (`/api/account/`), and
  an administrator viewing the CMS as an editor does not see that editor's devices.
- An administrator without two-factor authentication is one leaked or reused password away from a root shell: the
  Health page now names such accounts.
- **A stolen password went unnoticed**: a sign-in with the right password (and code) looked like any other. With
  the server alerts on (*Settings → Server alerts*, "Tell me when an administrator signs in from a new device", on
  by default), a sign-in of an administrator from a network (/24, or /48 in IPv6) and a browser family never seen
  for that account is sent to the alert e-mails and webhook, with the address, the browser and what to do. The 30
  latest devices of each account are remembered; the very first sign-in of an account is only remembered. The
  message leaves in its own thread, so a slow mail server never delays a sign-in.
- **Restoring Mas while it ran**: `mas backup restore` swapped the database under the running service and deleted
  its `-wal` file; the old process kept writing its journal, which the next start could apply to the restored
  database. The restore now stops Mas first (systemd or OpenRC), and starts it again after, even when the restore
  fails; if Mas cannot be stopped, nothing is changed. It also refuses, before touching anything, a backup whose
  app variables cannot be decrypted with the key that would be in place (an old backup without its
  `secret.key`, a key replaced since: every app would lose its secrets) and a backup made by a newer Mas.
  `--force` restores anyway.
- Behind Caddy or Apache (`mas front`), the Health page only tested nginx: a Caddyfile or an Apache site broken by
  hand, or the front server stopped, showed nowhere until every site was down. It now tests the front server's
  configuration (`caddy validate`, `apachectl configtest`, checked against Caddy 2 and Apache 2.4), whether it
  runs, and whether it still holds ports 80/443; each is an error, so the server alerts send it too.
- The PHP-FPM pool of each app (its own user, its releases closed to other users) is now checked with the real
  packages on Fedora 41, Arch and openSUSE Leap 15.6 as well as Debian 13 and Alpine: Mas's own code found the pool
  folder and nginx's user and group, the worker ran as the app's user, and another system user was refused the
  release, the variables file and the sessions.
- **SELinux** (Fedora, RHEL): `/srv/mas` was labelled read-only for the web server once, at install. PHP-FPM, which
  runs in the web server's domain there, could not write the sessions of the app's own pool, and a file moved into
  a release from elsewhere kept a label nginx may not read (403). The installer now records a writable rule for
  the apps' own folders only (`/srv/mas/apps/*/.home`, `httpd_sys_rw_content_t`; the releases stay read-only to
  PHP, so a hole in an app cannot rewrite its code), and each deploy runs `restorecon` on the releases and labels
  the app's folder (with `chcon` where `semanage` is missing). Not checked on a machine with SELinux enforcing:
  containers share the host's kernel, which has none here.
- **Replayed GitHub pushes**: a captured delivery was refused by its `X-GitHub-Delivery` id, but GitHub signs the
  body only: the same delivery sent again without that header, or with another id, deployed again, and after a
  restart (the ids were kept in memory) any old push did. An old push replayed deploys an old commit: a rollback
  chosen by whoever captured it. Mas now also remembers the body of each delivery, and refuses a push whose
  `repository.pushed_at` (inside the signed body) is older than the last push seen for that branch, kept in the
  database. Two pushes to a branch delivered out of order no longer deploy the older one last either. GitLab signs
  nothing (a shared token): its deliveries are now remembered by body too, but whoever holds the token can forge any
  push, so keep it secret like a password.
- **One site's CMS could open another site's Supabase table**: the Supabase of a server is shared by its sites, and
  a CMS collection named its table in the repository's `mas.cms.json`, unchecked. A repository that named another
  site's table (`profiles`) had it changed and opened to everyone for reading the next time an administrator
  clicked *Create the table*, and that site's editors could change its rows through the CMS (with the server's
  service key). Mas now records which site each table was created for: a collection reaches only its own, a table
  that exists already is taken only once a person confirms it is this site's (never with an API token), and
  another site's is refused.
- **API tokens and the Supabase superuser**: `POST /api/apps/<id>/supabase` (connect an app, which writes the
  service key and the superuser password into its variables) and `POST /api/apps/<id>/database/import` (a dump
  run as superuser, from any address) were open to write tokens. A token that could deploy an app whose code its
  holder controls could read those secrets, which `/api/supabase/credentials` refuses to tokens. Both are now for
  a person signed in to the dashboard.
- **Security updates nobody installs**: Mas kept the apps up to date but said nothing about the system under them.
  Health now reports a server whose security updates are not automatic (and turns on unattended-upgrades or
  dnf-automatic, security updates only, in one click) and a server that still runs an older kernel than the one
  installed. Mas never restarts the server by itself.
- **A PHP app could become root**: at each deploy, Mas (root) ran `chown <app>:<app>` on `.home/php-sessions` and
  `.home/.mas-env.php`, in a folder the app's own user writes. `chown` follows links: an app (or whoever took
  over its PHP code) that replaced `php-sessions` by a link to `/etc` got `/etc` given to its user at the next
  deploy, then root. Every `chown` of Mas on an app's folders now changes a link itself (`-h`), never what it
  points to, and a link left in place of the sessions folder is replaced by a real folder.
- **Locking an administrator out**: five wrong passwords for a name blocked that account for 15 minutes from
  everywhere, so whoever knew an administrator's name could keep them out by trying again every 15 minutes. The
  account-wide limit now applies only to devices the account never signed in from; a known device (the same /24
  or /48 network and the same browser) has its own count of five, and the limit of ten tries per address stays.
- **A site backup reached the server's settings**: restoring a CMS backup deleted, then wrote back, every setting
  whose name ended with the site's id. A backup made elsewhere (uploaded) could thus point the site's GitLab mirror
  at another project, put the app to sleep or change its previews, and any restore wiped those settings. A backup
  now carries and restores only the site's own settings: cookie banner, goals, legal pages, redirects and sitemap,
  status page and the last SEO audit.
- **Shared files could fill the disk**: free space was checked when a share was announced, not when its bytes came.
  Two large shares announced one after the other each passed, and their uploads together ate the 1 GB Mas keeps
  free; a full disk stops the database of Mas and the apps. The upload now checks the room again before writing and
  every 64 MB as it writes, and stops with 507 (the partial file removed) before the reserve is reached.
- **A write token could swap the image of a custom service**: the variables it cannot read (`***`) and the data
  folder were kept, so an image of its choice received them. A caller who sees the variables masked can no longer
  change the image, nor make a service take over a site.
- **No app or service can take over the dashboard of Mas**: replacing a site refused nothing about Mas's own
  nginx files, so a service could take `mas.conf` and serve the dashboard's address (and collect the
  administrators' passwords). Mas's files (`mas.conf`, its maps, its apps) are now refused, for everyone.
- **Shared files**: `Range: bytes=1-` fetched all but one byte without using a download. A resumed download is now
  free only for an address that began a counted one in the last day, and for at most the file's size.
- **DNS rebinding** against the webhooks and the compliance, SEO and uptime checks: a name was checked by one
  DNS answer and connected to by another, so a name answering a public address first and `127.0.0.1` (or the
  cloud metadata address) right after reached this server's own services. The address the socket actually
  connected to is now checked too, and the connection is dropped when it is private (only the site address an
  administrator set may be private; a proxy set in the environment resolves names itself).
- **An editor could undo an administrator's backup restore** (Changes → Undo needs only the publish right): the
  undo rewrote every file of the restore, `mas.cms.json` included, and that file decides which files and folders
  editors may write, so an editor could bring back an older, wider structure. Undoing a backup restore or any
  change of `mas.cms.json` is now for administrators only (403 for editors and authors).
- A damaged backup (full disk, unreadable snapshot) could push the last good one out of the seven kept, and a
  failed night or remote copy reached nobody before the backup was three days old. Each archive is now read back
  before it counts, and both failures are errors on the Health page, which the host alerts send by mail or webhook.
- **The copies sent to the S3 storage left in clear**: the backup of Mas holds its secret key, its database and
  the GitHub App key, and the nightly backups of GitLab and of services (mailboxes…) went the same way, so whoever
  could read the bucket (the provider, a leaked access key, a bucket made public by mistake) could decrypt every
  secret. Every archive is now encrypted on the server before it leaves (AES-256-GCM in 1 MiB chunks, each bound
  to its position and an end mark, so a copy cut, reordered or extended is refused) with a random recovery key
  (`masbk1-…`), kept sealed by the secret key of Mas and shown only to an administrator (Settings, or
  `sudo mas backup key`; never to an API token or a read-only account; every display is audited). The Health
  page warns until it has been shown once. Copies made before this change are still in clear in the bucket:
  delete them there (the `.tar.gz` / `.tar` names without `.enc`).
- The dashboard moves to Next.js 15.5.31 (and semver 7.8.6): the advisories they fix (image optimizer, Edge
  runtime, server responses) do not reach Mas, whose dashboard is a static export served by nginx and the API,
  but `npm audit` is clean again.
- On a server without IPv6 the installer comments out the `listen [::]` lines of nginx's default server; it keeps
  its copies in `/var/backups/mas-nginx` (mode 700), never next to the file, since nginx loads every file of
  `sites-enabled` and would serve a backup copy.
- `mas backup restore` and `mas github-app setup` give the restart command of the server's init system
  (`rc-service mas restart` on OpenRC).
- A **write** API token could join an address it chose to the cluster (`POST /api/cluster/servers`) or copy an app to
  servers (`PUT /api/apps/<id>/cluster`); the state sent to cluster servers holds the app variables, the GitHub App
  key, password hashes and 2FA secrets. These routes, and `PUT /api/cluster/self`, now refuse API tokens.
- A write token could point the SMTP server elsewhere and have Mas log in there with the saved password: `/api/notify`
  and the notification settings of a site refuse tokens, and the saved password is dropped whenever the host, port,
  user or security of the server changes.
- A write token could set a build command that prints the environment (`PATCH /api/apps/<id>`, MCP `update_app`) and
  read the variables in the build log. Build and start commands, the repository and its source can no longer be
  changed with a token, `POST /api/apps` refuses tokens (agents use `/api/agent/apps`), and the release log replaces
  every value of the app's variables (8 characters or more and not a plain word, or 16 and more) with `***`.
- A crafted CMS backup could carry site rules or a maintenance state that wrote arbitrary nginx directives. Uploading
  and restoring backups refuse tokens, and both settings are checked again every time they are read (an invalid one
  is ignored).
- Notification webhooks could reach this server's network or the cloud metadata address, also through a redirect:
  an address that resolves to a private, loopback or link-local address is refused when it is saved and again when it
  is called, and redirects are not followed.
- A write token could change the public addresses DNS records are created with (`/api/dns/settings`), give an editor
  access to a site (`/api/apps/<id>/cms/editors`) or have previews copy the production variables: all three are now
  refused to tokens. Every route a write token can reach is listed in `tests/test_api_tokens.py`: a new one fails the
  tests until it is classified.
- Supabase Studio's access list refused only `0.0.0.0/0`: networks wider than /8 (IPv4) or /32 (IPv6) are refused (the allowed addresses of previews too).
- Folders a container owns (a game server's `/data`, a mail server's configuration and mailboxes, a GitLab runner's
  configuration) could hold a symbolic link that turned a write of root into a write anywhere: a plugin of a
  Minecraft server replacing `plugins/` by a link to `/etc/logrotate.d`, or a link left in place of the temporary
  file of a mail filter pointing at `/etc/ld.so.preload`. Mas now opens every folder below the container's own with
  `O_NOFOLLOW`, creates its temporary files with `O_EXCL | O_NOFOLLOW` (everywhere, not only there), downloads into
  a folder of root only and refuses a mailbox folder that goes through a link.
- The free-form environment of ready-made services (*Environment*, *Other settings*) reached read-only accounts and
  read tokens through `GET /api/apps` and the service page: they now see `NAME=***`. A form sent back with `***`
  keeps the stored value.
- A public share limited to N downloads counted only ranges starting with `bytes=0-`: a suffix range, several ranges
  or `bytes=00-` served the whole file for free. Only one range starting after the first byte (a resumed download)
  is now free.
- Found by testing on a real Alpine: the OpenRC script of an app replaced OpenRC's own `PATH` (it could not start),
  and Alpine includes `/etc/nginx/conf.d` outside the `http` block. The installer moves that top-level include to
  `/etc/nginx/main.d` and includes `conf.d` in `http`, like on the other distributions.
- The robot put the ids it was given into API paths as they were: `../../apps/x/deploy?` as an app id reached
  another route than the tool's, past its approval and even in a run that only answers a question. App and service
  ids are now plain names (no `/`, `?`, `#`, `%`). The pages and sources of the site statistics (what visitors
  asked for) reach it marked as untrusted, like logs and repository files.
- The compliance audit followed any link named like a legal page, and every redirect: a CMS editor could make root
  fetch `http://127.0.0.1:…` or the cloud metadata. A link or a redirect to another host than the audited one must
  now lead to a public address, and only `http(s)` is fetched (uptime checks and the SEO audit share that fetcher).
- The SXN Mail import read the `/data` folder of whatever container it was given: only an `analogic/poste.io`
  container is accepted now.
- The browser audit ran Chromium as root without its sandbox, on the site's scripts and those it includes. It now
  runs in a process of `nobody` (`setpriv`), with Chromium's sandbox when the kernel allows unprivileged user
  namespaces (without it otherwise, still not root), and every request to a private address other than the audited
  site's own is aborted.
- Known and kept: drafts-only CMS writers can add an image (a commit). A cluster sends its whole state, secrets
  included, to the servers it drives, and a server trusts whoever holds its join token as its primary: on plain
  `http://`, that token and the state cross the private network in clear, so use https, or an encrypted private
  network (WireGuard, Tailscale) rather than a shared VPC you do not trust.

- A process on the server itself (an app, under its own user) could send `X-Real-IP` to `127.0.0.1:7070` and spread
  its login, token or share-password attempts over made-up addresses. The header is now believed only when the local
  connection belongs to root or to a web server's user (www-data, nginx, http, caddy, apache…), read from the `uid`
  column of `/proc/net/tcp`; any other connection is counted under its own loopback address.
- Off-site copies (S3): the storage is not trusted. Mas follows no redirect it answers (a signed request is never
  replayed to another host), reads at most 4 MB of any answer that is not a download, and checks that the copy it
  reads back is the one it sent (the date inside the archive matches its name): a storage that hands back an older
  copy under a newer name is refused.
- Ready-made services: the backups of a removed service are moved aside (`<id>.removed-<date>`, nothing deleted)
  when a new service is created under the same name, so a new image never restores and reads the old data. Forwarding
  a mail address (`add-alias`), importing poste.io mailboxes and connecting a GitLab as Mas's own are done in the
  dashboard, never with an API token. The Minecraft plugin list never follows a link the server put in its folder.
  The GitLab runner service, which reaches the Docker socket, is created and registered in the dashboard only (no
  API token).
- Review of the deploys, webhooks and AI paths (December 2026):
  - nginx no longer follows a link in a release to a file of another user (`disable_symlinks if_not_owner`): a
    repository cannot serve another app's code or `config.php` through a symlink.
  - Adopted folders: Mas refuses to build a folder that belongs to root (the repository's scripts would run as root),
    and the code host's token never reaches the folder's user: root fetches into a clean folder of its own, the user
    fetches from it with no token.
  - GitLab: each project's webhook has its own secret (derived from Mas's), so a project's secret only sends that
    project's events. A hook of an older Mas is given its own secret at its first delivery (that one is refused).
  - API tokens can no longer change an app's branch, nor set build or start commands when creating an app (they run
    with the variables a person types in later). The MCP client refuses ids holding `..`, `?`, `#`, `%` or spaces,
    so an injected id cannot turn one route into another.
  - The robot never writes what the build or the tools run (`package.json`, lock files, `*.config.js`, `scripts/`,
    requirements, CI files, shell scripts…), and the person who allows a commit sees the diff. Known and kept: in
    `auto` mode the robot still changes the site's own code, which the build runs with the app's variables; keep
    `ask` mode for a site whose variables hold secrets that matter.
  - Build logs hide every value of a variable named like a secret (`*PASSWORD*`, `*TOKEN*`, `*KEY*`…), however short.
  - Health: root signing in over SSH with a password is reported; the one-click fix (only offered when root has an
    SSH key) writes `PermitRootLogin prohibit-password` in `sshd_config.d`, checked by `sshd -t` and `sshd -T`.
- PHP sites left in the server's shared PHP-FPM pool run as the user (www-data, apache…) whose group reads every
  other site's release: the Health page now reports them (deploy again, or install a packaged php-fpm), the release
  log says so, and Remi's PHP (`/etc/opt/remi/php*/`) is now a known layout, so its sites get a pool of their own.
- Review of the public routes (December 2026):
  - Every rate limit counts an IPv6 address under its /64 (one machine usually holds the whole /64): a script can no
    longer pick a fresh address for each try.
  - A share link locks for an hour after 50 wrong passwords from any addresses together; new share passwords need
    8 characters.
  - A drafts-only author can no longer add an image to the live site (it is committed to the deployed branch): adding
    an image needs the publish right, like removing one.
  - The SEO audit only follows the sitemap's https links on the default port: a sitemap cannot make the server fetch
    its own ports.
  - Goal beacons: past 50,000 visitors per site, goal and day, a new visitor only counts as a hit.
  - Known and kept: the consent log records what browsers send; a script can add made-up choices to it (30 per
    address — per /64 for IPv6 — and day, 20,000 per site and day). It proves the banner worked, not each choice.
- Review of the installer, the self-update and the restore (December 2026):
  - The source tree root runs (`/opt/mas/src`) belongs to root whoever cloned it: the installer extracts it with
    `--no-same-owner`, then `chown -R root:root` and `chmod -R go-w`. Before, an install from a user's clone left that
    user owning the code and the dashboard root serves.
  - The dashboard is built by `nobody` (`setpriv`) in a copy of `web/`, at install and at each update: the install
    scripts of npm packages never run as root. Only the static `out/` comes back, owned by root.
  - The installer's `nginx -t` output goes to a `mktemp` file, not a fixed path of `/tmp`.
  - The installer sets `umask 022` and runs Python with `-I`: run from a user's clone, it never imports that
    folder's code as root, and nothing it installs is writable by others.
  - Restoring a backup keeps this server's `[paths]` in `config.toml`: an archive never decides where root takes the
    code, the venv or the dashboard from.
  - Known and kept: `mas.service` may write `/etc/systemd/system` and `/root` (it installs units and timers and reads
    users' folders for adopted apps): its sandbox limits mistakes, it does not contain a compromised Mas. OpenRC has
    no sandbox. Node.js downloaded by the installer is checked against nodejs.org's SHA-256 list (same host, no GPG).
  - **The shared Supabase handed its master keys to every site**: connecting a site wrote the `service_role` key and
    the `postgres` connection string into its environment, so code of one site (a dependency, a collaborator) could
    read and change every other site's tables. They are now written only for a site whose code reads those names
    (found in its repository); the URL and anon key are still written. A token can no longer queue a connect through
    `POST /api/supabase`, and nothing is queued when the install does not start.
  - **A dev-database import could drop another site's tables**: "replace them" dropped any table of the same name.
    A table recorded for another site is now refused; while other sites use the same Supabase, so is a table with
    no known owner and a function, view or type that already exists (their RLS policies may call it). Imported
    tables are recorded for the importing site, and tables left without row level security are named after the
    import (the public anon key reads and writes them).
  - **One database role per site**: a site connected to the shared Supabase now gets its own login role
    (`mas_<id>`: no superuser, no `BYPASSRLS`, created by `supabase_admin`). Its migrations, `seed.sql`, dev imports
    and `DATABASE_URL` use it, so it owns its tables and cannot read, change or drop another site's, nor replace
    their functions. `postgres` is a member of each role, so the CMS and Studio still manage those tables. The
    role's password goes through a 0600 file, never psql's command line, with statement logging off for that
    session (the image logs DDL). Deleting a site drops its role and keeps its tables. Sites connected before keep
    full rights until an administrator switches them (their recorded tables are then handed to the role); storage
    policies and the realtime publication still need full rights, and the switch is refused to API tokens.
  - **A service key per site**: a site with its own role gets, under the service key names its code reads, a JWT
    whose `role` is that role (`authenticator` may switch to it). PostgREST then acts as the owner of the site's
    tables, past their RLS, and is refused every other site's table (checked on PostgREST 12 with the Supabase
    image). GoTrue user administration and Storage only accept `service_role`: an administrator can give a site
    the full key (a confirmation says it reaches every site's tables); tokens cannot.
  - **Limits that remain**: one GoTrue serves every site (a user of site A holds an `authenticated` token valid on
    site B, so `to authenticated using (true)` policies are open to every site's users); a site given the full
    key reaches every site's tables.
  - **A driven server could write into the primary's nginx**: the private address and the ports another server
    answered went unchecked into the `upstream` block of a load-balanced app, so a compromised copy server could
    add an nginx `server` or an `access_log` anywhere (root on the primary). Addresses are now checked like
    typed ones, ports must be integers, and the upstream template accepts nothing but `host:port`.
  - **Cluster calls followed redirects** with the join token in `Authorization` (urllib keeps it, even to another
    host): redirects are refused.
  - **The cluster state went to every server**: every app variable, the GitHub App key, the password hashes and
    2FA secrets. An administrator now chooses which servers can take over; the others receive nothing and what
    they had is erased. A server no longer receives its own join token. Still true: a standby server holds every
    secret.
  - **Calls between servers went in clear** to agents (`http://` on the private network): the bearer join token
    and every secret of the state could be read by anyone on that network, and the token replayed. Calls are now
    sealed (`mas/clusterseal.py`): an HMAC over the method, path, epoch header, time (±5 min), a single-use nonce
    and the body, with keys derived from the token's SHA-256, which the driven server already stores; request
    and answer bodies are encrypted (Fernet). The token never travels. A driven server refuses a token as a
    bearer once it has been used sealed, and the primary never falls back to a bearer for a server that answered
    sealed once; a server not yet updated still gets a bearer, so the first contact with an old server is the
    only one a man in the middle could downgrade.
  - **Visitors of a hosted site could swell the statistics**: a random user agent and `utm_source` per request
    made a new visitor and a new source each time. A day keeps 200 sources, countries and devices (the rest is
    summed under "other") and 200,000 visitor hashes (past that they are counted, not remembered).
  - **Consent proofs from many /64s**: the cookie banner endpoint also counts per /24 (IPv4) and /48 (IPv6),
    1,000 choices a day, so one provider block cannot fill a site's daily proofs.
  - **NAT64 and IPv4-compatible IPv6 addresses** (`64:ff9b::7f00:1`, `::127.0.0.1`) passed the webhook guard as
    public: they are now checked as the IPv4 address they carry.
  - **A write token could create and build an app** through a project: `POST /api/projects/<id>/export` committed
    `mas.project.json` to any branch its holder chose, and `.../sync` then created the apps that file listed, with
    their own repository and build command. Both are now refused to tokens, like saving a project.
  - **DNS through a token**: a write token could replace any record of the connected zones (the dashboard's own name,
    mail) or write `_acme-challenge`, and a token limited to one app could repoint any name of a zone to this
    server through `POST /api/apps/<id>/domain`. Tokens now add records only: replacing one and certificate
    challenges need the dashboard.
  - **Maintenance pages through a token**: an imported page (any HTML and script) is served on the domain of every
    site put in maintenance; importing one is refused to tokens.
  - **X-Real-IP from a connection already closed** was believed (its owner could not be checked): a local user
    could reset the connection right after sending a forged address, and get failed logins counted against an
    administrator's address. Only a connection still owned by the web server is believed now.
  - **CMS backup restore wrote any file of the repository**: a crafted zip (an administrator talked into uploading
    "the backup of your site") could commit a `package.json`, a CI file or a Dockerfile, run at the next deploy.
    A restore now puts back only the schema, its page files, the entries of its collections and real images of its
    media folders, as the repository's schema decides; everything else is listed as skipped.
  - **Media library deleted any file of an image folder** (`index.html`, `CNAME`, `_redirects` when images are kept
    at the root): it deletes images only now.
  - **Legal pages in any folder**: an editor could write them into `src/pages` of a generator that lets raw HTML
    through. The folder is chosen by an administrator (and remembered); profile values are escaped in the pages.
  - **Upload staging**: one account could take the whole 1 GB waiting room (200 × 8 MB); each one is limited to an
    eighth of it. Page files of a schema can no longer be project files (`package.json`, `tsconfig*.json`…).
  - **psql commands in a migration**: Mas ran a repository's migrations and seed with `psql -f`, so a line like
    `\c "host=127.0.0.1 user=supabase_admin"` reconnected as the Supabase superuser (the image trusts its loopback)
    and `\!` ran a shell in the database container, defeating the per-site role. The SQL is now sent inside one
    `EXECUTE` of a dollar-quoted string with a random tag: psql reads it as a string, the server as SQL.
  - **Migration files through a link or a FIFO**: they are read without following links and must be regular files
    inside the release (a link to a root-only file printed it in the error); `package.json` too, and every file
    root reads is refused unless regular, so a FIFO cannot hold the deploy lock forever.
  - **Previews ran a pull request's migrations** on the database shared with production, as its owner, before any
    review: previews skip migrations now.
  - **`mas.project.json` pushed to one repository set the variables of apps built from others** (NODE_OPTIONS, an
    npm registry…): their code then ran with their own secrets. A push no longer changes the variables of apps from
    other repositories, nor the shared ones when there are such apps; a sync from the dashboard does.
  - **nginx checked links only inside the served folder**: a PHP app could replace that folder with a link to `/`
    once deployed and have nginx serve other apps' releases and `/etc`. The check now starts at the release, so the
    served folder itself is checked (verified with nginx 1.22: 200 before, 404 after).
  - **Importing a dev database ran its dump through psql as written**: a crafted source database can put psql
    commands in pg_dump's output (CVE-2025-8714; the Supabase image's pg_dump predates the fix). The dump is now
    sealed like the migrations (data as INSERTs), checked against a real Supabase Postgres.
  - **MCP with two Authorization headers**: the endpoint checked the last one (administrators only) while the tools
    used the first, so a viewer's token rode on an administrator's. A request with more than one is refused.
  - **Text a pusher writes reached an agent unlabelled**: commit messages, authors, deploy errors, command lines and
    audit details now come under an `untrusted_text` key in the MCP tools, and the instructions say never to
    follow it.
  - **Off-site endpoint** (defence in depth, administrators only): this server's loopback and link-local addresses
    (cloud metadata) are refused; a NAS on the local network is still accepted.
  - **A write API token could repoint an app's repository**: choosing a GitLab mirror or moving an app to GitLab
    (which changes the repository it deploys from, and copies its private code into the chosen project) is now
    done in the dashboard only, like the other repository fields.
  - **A write API token could create a mailbox** on a mail server stack and read its password (hostmaster@ or
    admin@ validate TLS certificates and receive password resets): mailboxes are now created by a person, like
    aliases.
  - Known limit: a cluster join token is stored as its SHA-256, which also keys the signed calls; reading a
    server's `mas.db` lets one drive that server, as reading its `secret.key` already does. Protect backups.
  - **Replays just after a restart**: the GitHub and GitLab webhook deliveries and the nonces of signed cluster
    calls were remembered in memory only, so a captured one could be sent again right after Mas restarted. They
    are now kept in the database (a week for webhooks, ten minutes for cluster calls).
  - **A write API token could take a domain name over through DNS**: `POST /api/dns/records` let it replace any
    A/AAAA record, and `POST /api/dns/record` let it add an AAAA beside an A served elsewhere (IPv6 visitors and a
    certificate authority checking over IPv6 then reach the token holder) or a verification TXT on a used name.
    A token now writes only names that have no record yet, A/AAAA only to this server's IPs, never with overwrite.
  - **The robot in automatic mode could be steered by what it reads**: page texts and CMS fields (editors), visited
    paths and logs (any visitor) and build output reach it as data; in automatic mode it could then commit code that
    runs with the app's variables or in visitors' browsers, and deploy it. Automatic runs (and the autopilot) now
    commit only texts, styles, data and pictures alone; code and markup, and the health fixes that cut something off,
    wait for an administrator. The approval preview marks every part it does not show, the autopilot hands the
    advisor's proposals to the robot as quoted data, the robot cannot read `wp-config.php`, `database.yml`,
    `appsettings*.json` and similar files, and the token of a run on one site is limited to that site.
  - **Secrets the robot read went to the AI provider and into the run's history** (and so into backups): a config
    file with a password, a database URL, an API key in build output. They are now hidden (`mas/redact.py`: known
    token formats, private keys, passwords in URLs, values of names such as `PASSWORD` or `API_KEY`) before the text
    leaves Mas or is stored, and a commit carrying the placeholder back is refused, so no file loses its value.
    The same hiding now applies to every request Mas sends to an AI provider (advisor snapshots, Claude fixes,
    questions), in `AiPool.ask`.
  - **The dashboard build could copy root's files into the public dashboard**: `npm ci` and the build run as
    `nobody`, but root copied their output following links, so a dependency's script linking `out/k.txt` to
    `/etc/mas/secret.key` would have published it at the next update. The output is now copied file by file, opened
    without following links, and only regular files owned by the build's user are taken.
  - **A restored `config.toml` could move root's paths**: the `[paths]` table was only taken out when written as a
    plain `[paths]` header (`paths.src = …`, an inline table or `["paths"]` went through), and `deploy.apps_dir` /
    `github.private_key_path` were not covered. The restored file is now parsed and these keys always keep this
    server's values; a config that cannot be read keeps the current one.
  - **An older off-site copy renamed as the newest** is now flagged by `mas backup restore` (its name and its
    manifest must agree), as the weekly check already did; `--force` restores it anyway.
  - **The off-site recovery key could never be replaced**: *Replace the key* (`mas backup key --rotate`) makes a new
    one for the next copies; Mas keeps the earlier keys sealed to read the earlier copies back.
  - `mas backup create --output DIR` writes its temporary file under a fresh name (O_EXCL), never through a link.
  - **PHP pools are confined to their app**: each pool has `security.limit_extensions = .php`, an `open_basedir`
    limited to the app's folder and the PHP libraries, and its own temporary folder. A script the web server's user
    drops in `/tmp` and sends to an app's socket is refused (checked with php-fpm 8.2).
  - **The consent log cannot be switched off by a flood of addresses**: when its rate limiter is full it forgets the
    oldest address instead of refusing everyone.
  - **Visitor statistics keep their daily cap when they are recounted** from the logs.
  - **A preview of a bot's pull request (Dependabot and the like) never receives the app's variables**, even when
    previews are set to copy them.
  - **Importing a dev database into the shared Supabase** takes a fresh backup before dropping anything, never drops
    with `CASCADE` (another site's view or foreign key stops the import instead of disappearing), and counts adopted
    apps as possible users of the database. A deleted site's tables are no longer handed to a later app of the
    same id.
  - **Deleting Supabase with its data** takes a last backup first and needs a person signed in: an API token can
    neither purge it nor widen who reaches Supabase Studio. The app id `supabase` is reserved (its nginx site
    has the same name).
  - **CMS**: keys a list item's schema does not declare are kept from the stored item, never taken from the request;
    an image field only accepts an upload or what it already held, not a text typed in another field; links
    such as `/contact` in generated schemas are checked as links; undoing an image upload is refused while the
    image is used; a `mas.cms.json` with a value of the wrong type gives a clear error instead of a 500.
  - **Images saved with a CMS page or entry** count against the same caps as the media library (images and MB per
    folder, additions per day): a loop of draft saves can no longer bloat the repository's history.
  - **Log files a user chose are read with care**: PM2 reports its log paths from a command run as the app's
    user, so Mas reads them only when they are regular files of that user, never through a symbolic link (before,
    a link to `/etc/mas/secret.key` showed the key in the service's logs). Every log file is opened without
    following a final link.
  - **Process command lines hide their secrets** (`--requirepass x`, `--token=x`, `-Dapp.password=x`) before any
    page, read-only account, token or AI tool sees them.
  - **The browser audit goes through a guard proxy**: Chromium connects only through a local proxy that resolves
    each name once, checks the address and connects to that address. A redirect, a WebSocket or a name that
    changes address (DNS rebinding) can no longer reach this server's services or the cloud metadata; QUIC,
    WebRTC and service workers are off during the audit.
  - **Git details of a service** (branch, commit, remote) are read only from the `.git` of the folder's owner: a
    `.git` link, or a `gitdir:` line pointing to another owner's repository (root's included), is ignored.
  - **The dashboard's pages no longer allow every inline script**: Mas lists the SHA-256 of the inline scripts of the
    build it serves in `script-src` (read again after each update), so a script injected into a page (stored
    text rendered as HTML, a compromised dependency writing one) is refused by the browser. The cookie banner
    preview passes its settings in an attribute instead of an inline script. Checked with Chromium on every
    page of the dashboard: no page broken, an injected script blocked.
  - **Sign-in limits can no longer lock everyone out**: a flood of failed sign-ins from many addresses makes the limiter
    forget the oldest addresses instead of refusing every new one (the administrator included); a provider-sized
    network (IPv4 /24, IPv6 /48) has its own limit. Attempts are counted before the password is checked, so
    parallel requests cannot all slip past the limit.
  - **The second factor has an attempt limit on signed-in routes too** (replace the authenticator, new recovery
    codes, turn 2FA off, create an API token): a stolen session and password cannot try the six digits until one
    fits.
  - **A password change revokes the account's API tokens**, and turning 2FA off (or an administrator resetting it)
    signs out the other sessions and revokes the tokens: a token minted by whoever knew the old secrets does not
    outlive them.
  - **X-Real-IP trust is no longer cached for accepted connections**: a local user reusing the port of nginx's
    closed connection could have set its own address.
  - **API tokens can no longer**: point an app at other backends (its visitors would reach the server named there),
    adopt a service (it picks the branch built with the folder owner's rights), or change an app's type, folder or
    domain (a server app turned static would publish its build, where frameworks inline private variables).
    Backends can never be this server, a link-local or the metadata address.
  - **An adopted app whose folder became a symbolic link is not deployed**: its user could have pointed it at another
    site's checkout, reset and built with that site's rights.
  - **An API token can no longer write a wildcard DNS record** (`*`, `*.www`) nor `_acme-challenge` at any level: a
    wildcard covers the challenge name, so its CNAME target could have obtained certificates for the whole zone
    (the dashboard and mail included) through DNS-01.
  - **Fetching a site (compliance, SEO, uptime) exempts only the configured origin**: a redirect to the same name
    on another port or scheme is checked like any other host, so a site whose DNS points at this server cannot
    make root read its local services.
  - **Files root makes in an app's `.home` are given, never chowned by path**: the PHP sessions and temporary
    folders and `.mas-env.php` are created through descriptors opened without following links, then handed to
    the app's user with `fchown`, so a link or hard link the app leaves there never makes root change another file.
  - **The secret key is never replaced**: `/etc/mas/secret.key` is made once, when it does not exist (written to a
    temporary file, flushed to disk, then linked to its name, so it is never seen empty and two processes keep one
    key). A key that cannot be read, is empty or damaged stops the operation with an error instead of being
    replaced by a new one, which would have made every stored secret unreadable.
  - **A restore never deletes the copy an earlier restore kept**: a service's `data.before-restore` and Mas's
    `<file>.before-restore` are renamed with their date when a new restore needs the name.
  - **Removing a site keeps a certificate anything else names**: Apache and Caddy sites, every nginx file and the
    services that pick a certificate by host name (the mail server) count; an API token never deletes a certificate.
    Two files with one name moved aside by the same removal no longer overwrite each other.
  - **Off-site copies**: every address of the endpoint is checked when it is saved, and the address really reached
    is checked again on each connection, before TLS: a later DNS answer cannot send the signed requests to this
    server or the metadata service. A decrypted archive is always 0600 and never written through a hard link.
  - **Smaller fixes**: backup rotation reads the date Mas added, not a date-like part of a service's name; a
    read-only account no longer starts a full-disk `du`; `mas replace` refuses a remote that would be read as an
    ssh option; the country database stops at 300 MiB once unpacked; the Claude Code sign-in runs in a private home
    deleted when it ends.
  - **Browser audit proxy**: the audited site is exempt from the private-address check only on its own web ports
    (80, 443 and the port of its address), and only at the address its name had when the audit began: a page that
    points its name at 127.0.0.1 (a TTL of 0) or asks for another port (:7070, :5432) is refused like any host.
  - **Risky health fixes need a person**: deleting a certificate, restarting nginx, refusing root's SSH password
    and revoking tokens are refused to API tokens (and so to the MCP agent and scripts); the dashboard applies them.
    Restarting nginx stops only the host's own nginx run by root and its workers, never one inside a container
    or one an app user runs.
  - **Dependency audit**: lock files are read without following links, and a lock file of an unexpected shape
    skips that file instead of stopping the audit of every app.
  - **Visitor hashes** of the statistics and goals are keyed with a random secret of the day kept in `/run/mas`
    (memory, never in a backup) and forgotten after two days: the database alone no longer lets anyone try every
    address to find who visited.
  - **Smaller fixes**: AI providers' redirects are never followed (the key is never sent again elsewhere);
    `config.toml` keeps a section's other keys when Mas sets one and is never written over when it does not parse;
    an app named like the start of another (`shop`, `shop-api`) is no longer mistaken for it.
  - **OpenRC apps get `no_new_privs`** where OpenRC passes it to supervise-daemon (checked on Alpine with OpenRC
    0.64: the app runs with `NoNewPrivs: 1`): no setuid program (su, sudo, ping) gives an app more rights. An older
    OpenRC, which would refuse the option and never start the app, does not get it.
  - **Let's Encrypt's limits are respected** (nginx and the Apache front): when it refuses a certificate for a reason a retry cannot change (a
    name its policy forbids, a rate limit reached), Mas does not ask again at the end of that deploy nor for an hour,
    so failed attempts never use up the 5 failed validations an hour a name is allowed.
  - **The real answer of Let's Encrypt is shown on Debian 12**: certbot 2.1 on Python 3.11 prints "AttributeError:
    can't set attribute" for every error of the ACME server; Mas reads the real one (only about the requested name)
    in certbot's own log, shows it in the deploy log, and holds a refusal a retry cannot change. Checked on Debian 12
    behind Apache with a real refusal of Let's Encrypt.
  - **Another ACME server** (`acme_server` in `config.toml`) must be an `https://` address; its External Account
    Binding HMAC key is written to `/etc/mas/acme.ini` (0600) and handed to certbot with `--config`, so it never
    appears on a command line, in `ps` or in a deploy log.
  - **Behind Caddy, the ACME server and its HMAC key** go to `/etc/caddy/mas-acme.conf`, written without following a
    link, owned by root, mode 0640 for Caddy's group (0600 without a `caddy` user), and imported by the sites of Mas:
    the key is never in a site file. `acme_server` may not hold spaces, quotes, braces or `#`, so it cannot open a
    new Caddyfile directive (for example an `import` of another file).
  - **One upload at a time per shared file**: a second upload of the same share while the first runs is refused
    (409) instead of writing into the same temporary file, which could have turned a mixed, damaged file into the
    one offered for download.
  - **Mail filters: the copy kept before a change follows no link.** The mailbox folders belong to the mail
    container; the earlier script is now read and its copy written without following any link below the mounted
    folder, and the copy is root's alone (0600). A script swapped for a link to `/etc/shadow` between the checks and
    the copy no longer brings that file into the mailbox, and no write goes through a planted link.
  - **Certificates renewed on every system, and served once renewed.** Where the distribution ships no running
    renewal timer (Fedora, RHEL, Arch leave `certbot-renew.timer` off; openSUSE and Alpine have none), certificates
    expired after 90 days; Mas now turns the timer on or renews itself, and a deploy hook reloads the web server
    after each renewal (certbot alone left nginx serving the old certificate). The hook is a fixed script written by
    Mas, mode 0755 in root's `/etc/letsencrypt`.
  - **Wildcard certificates without a delete right.** `mas cert wildcard` answers DNS-01 through the connected DNS
    provider by updating the `_acme-challenge` TXT records (or making one when none can be reused), never deleting:
    the provider token keeps its smallest rights. The hooks accept only what certbot gives (a domain name and a
    base64url token, checked), so nothing from the environment reaches the provider's API unchecked; the values of
    a run are noted in `/run/mas/acme-dns.json` (root, mode 0600) so that two challenges of one name never
    overwrite each other.
  - **A GitLab Runner is put on the server by a person.** The runner holds the Docker socket of the server (root
    here) and runs the CI jobs of the project it is registered to. An API token could create one and register it
    with a `glrt-` token of its holder's own GitLab project, then run anything on the server through a pipeline.
    Creating a GitLab Runner service and its "Register on GitLab" action are now refused to API tokens (MCP
    included): they are done in the dashboard.
  - **A mail server sees its own certificate only.** The mail servers of the catalog (docker-mailserver, SXN Mail)
    mounted all of `/etc/letsencrypt` read-only: the private key of every site of the server and the key of the Let's
    Encrypt account, in a container that faces the internet all day. They now mount `live/<their name>` and its
    archive folder only (a wildcard certificate that covers the name is mounted at that name), nothing when there is
    no certificate yet (Docker would make an empty folder where certbot must create it). Renewals still reach the
    container. A service written before shows a warning on the Health page until it is deployed again.
  - **Databases open to the internet are reported.** The Health page now flags PostgreSQL, MySQL / MariaDB, Redis,
    MongoDB, Elasticsearch, Memcached, CouchDB, InfluxDB, etcd and the Docker API (2375) when they listen on every
    address or on a public one (loopback and private networks are fine), on any system. It says when the port is
    published by Docker, which ufw and firewalld do not filter, and how to bind it to 127.0.0.1. Those with no
    password by default (Redis, MongoDB, the Docker API…) are errors.
  - **A wildcard certificate is never offered for deletion.** The Health page counted a certificate as used only when
    nginx served one of its exact names: a `*.example.com` certificate not yet served by nginx, or used by a mail
    server only, showed "not used" with a Delete button. Sites under a wildcard now count as uses, and the wildcard
    certificates of Mas (`mas-wildcard-*`) are always kept, so the fix cannot be applied to them.
  - **An app no longer sees the other processes.** The systemd service of each app adds `ProtectProc=invisible`
    (the processes of the other apps and of Mas are out of sight in `/proc`: their command lines, which can carry
    a password, and their files), `ProtectHostname`, `RestrictRealtime` and `SystemCallArchitectures=native`.
    Checked on Debian 12: the app sees one process instead of 21, `/proc/cpuinfo` still readable (Node's
    `os.cpus()`). `RestrictNamespaces` and `ProcSubset=pid` are left out on purpose (Chromium's sandbox, Node).
    Apps deployed before are listed on the Health page (info) with a "Deploy these apps again" button.
  - **HTTPS for an unknown name is refused without a certificate.** A scan of the server's IP on port 443
    (no SNI, or a name nginx does not serve) used to get the certificate of the first site, revealing its
    domains. Mas adds `/etc/nginx/conf.d/mas-default-tls.conf`, a `default_server` with
    `ssl_reject_handshake on` (TLS alert "unrecognized name"), at startup. Only when nginx already listens on
    443, is 1.19.4 or newer, is not behind Caddy or Apache, and no other `default_server` exists on 443 (yours
    stays untouched). Checked on Debian 12 with `openssl s_client`.
  - **Baseline security headers on deployed apps.** Every vhost Mas writes sends `X-Content-Type-Options: nosniff`
    and `Referrer-Policy: strict-origin-when-cross-origin` when the app sends neither (nginx maps on
    `$upstream_http_…`: an app's own value is kept, never doubled). The compliance audit no longer reports them
    missing on apps deployed by Mas. Existing apps get them at their next deploy. Checked with nginx 1.31.
  - **X-Real-IP could be believed from a local user posing as root.** Mas believes `X-Real-IP` only from a
    connection owned by root or the web server's user, read in `/proc/net/tcp`. It took the first line with the
    client's port, and the kernel lists every TIME_WAIT socket as root's: a local user (an app) could leave one on a
    port, bind it again, connect to Mas and choose their address, escaping the login and token limits and a token's
    address allowlist (reproduced: one try in three as `nobody`). Only a live connection whose other end is Mas
    itself counts now, and two owners for one port mean "not trusted".
  - **Recovering an account from the CLI now revokes its API tokens.** `sudo mas user passwd`, `mas user 2fa` and
    `mas user 2fa-reset` signed out the sessions but left the account's API tokens working, unlike the dashboard:
    a token minted by someone who stole the password kept deploying after the owner took the account back. They
    revoke every API token of the account now (counted in the output and the audit log).
  - **`/api/github/database` checks the repository, branch and folder** like the other GitHub routes, so a viewer
    cannot steer Mas's GitHub token to other API paths (`../`, `?`).
  - **A container could make Mas read a root-only file through its own data folder.** The mail service's DKIM row
    read `config/opendkim/keys/<domain>/*.txt` in the container's folder as root, following links: a link planted
    there (by the container, or by an image run earlier under the same service name and deleted without purge)
    showed the double-quoted values of any file, such as another app's variables, to whoever could read the
    service, API tokens included. Files in a container's folder (DKIM key, GitLab runner `config.toml`, Dovecot
    setting) are now read through `read_beneath`: no link followed, the file itself included.
  - **Legal pages keep the profile as text.** The legal notice, privacy and cookie pages Mas writes into a site
    escaped HTML in the company details but not Markdown: a CMS editor could type `[ACME](javascript:…)` and
    publish a link running script on the site (with renderers that keep every link scheme). Markdown syntax is
    escaped too now.
  - **Reading a project's `.git` follows no link.** The commit shown for a detected service is read as root in a
    folder its owner controls: `HEAD`, refs, `packed-refs`, `config` and objects are read without following links,
    and `ref: ../..` is refused.
  - **What an API token may write in DNS.** Tokens can create new A, AAAA, CNAME and TXT names (never replace one,
    never `_acme-challenge` or a wildcard). A new TXT can be a DKIM selector (`sel._domainkey`) or a provider's
    domain proof: give the DNS write right only to tokens trusted with the domain's mail and verifications.
  - **HTTP/3 refuses unknown names too.** Where nginx has the HTTP/3 module, Mas's default HTTPS server also holds
    the QUIC socket of port 443 (`ssl_reject_handshake`), so a scan over QUIC gets no certificate either (checked
    with an HTTP/3 client on nginx 1.31, and on a Debian 13 server installed by `install.sh` with nginx 1.26:
    the deployed app answers over HTTP/3 with its headers, unknown names and no name are refused over QUIC and TCP). Opening UDP 443 in the
    firewall is offered on the Health page, never done without a click.
  - **The audit log has a retention.** Failed sign-ins are logged, and bots spread over many addresses (the limits
    are per address and per network) could grow the database for ever. Lines older than `audit_days` (`[server]`,
    365 by default, `0` keeps everything) are removed once a day, in small batches.
  - **TLS session tickets off on the apps' sites.** nginx turns tickets on by default with a key that changes only
    when it restarts: whoever stole it could decrypt every recorded session since. The sites of apps now resume
    sessions through a shared cache (`ssl_session_cache shared:MasApps:10m`, `ssl_session_tickets off`), as the
    dashboard already did (Mozilla "intermediate"). Checked: resumed sessions, no ticket. Apps get it at their next
    deploy.
  - **HSTS behind Caddy or Apache too.** nginx sends `Strict-Transport-Security` for the apps it serves itself, but
    the Caddy and Apache sites Mas writes in front of nginx did not. They do now, only when the app sends none of
    its own (Caddy `header ?…`, Apache `Header setifempty` without `always`, whose table does not see the app's
    header and sent it twice). Checked with Caddy 2.11 and Apache 2.4. Written again at each app's next deploy.
  - **Proxied apps' releases are closed to nginx's user too.** Every release got nginx's group (0750), though nginx
    only reads the files of static sites, PHP and Next.js static exports: anything running as `www-data` (an
    adopted site, a PHP site of the shared pool, its build hooks) could read the source and build of every Node,
    Next.js and Python app, with what their builds left. Their releases are the app user's alone now (checked on
    Debian 13: `www-data` gets "Permission denied", the site still answers); the group is given only where nginx
    serves the files, after the build for a static export. Apps deployed before are closed once when Mas
    starts after the update, without waiting for their next deploy.
  - **App names that are routes.** A token limited to an app called `freeze`, `deploy-all` or `adopt` reached the
    routes of that name, which act on every app. These names are reserved now, and such routes are never an app's
    own for a limited token.
  - **Robot in auto mode and tool settings.** An auto run could commit `project.json`, `angular.json`,
    `nodemon.json`, `.mcp.json` or a `*.config.json`, which the build or the tools run. The robot never writes them
    now, and in auto mode a `.json` at the root of the repository waits for a person.
  - **Dependency updates.** The lock file npm writes (as `nobody`) is read back by root without following links and
    only when it is a regular file.
  - **Tokens sent to copy servers.** A server building a copy of an app received the token Mas holds: the GitLab
    personal token, or a GitHub token for every repository of the installation. It now receives a token for that
    repository only, read only, revoked once the copies are built (a GitLab project access token, which GitLab.com
    offers on paid plans and self-managed GitLab on every plan; without one, the copies are skipped and the deploy
    log says why).
  - **GitLab webhook renewal.** A delivery signed with the old shared secret made Mas re-create the hook at the
    address of the request's `Host` header. Mas now only renews the secret of the project's existing Mas hooks,
    at the address they already have. The GitLab token is no longer sent where a redirect points.
  - **Cluster answers.** A sealed answer now carries, sealed with it, the nonce of its request: an older answer
    recorded on the private network cannot be sent back in place of a new one. What a server says about itself is
    checked for shape, so a server taken over cannot break the overview, the failover or the GitLab page.
  - **Database backups and restores (data loss).** Two Supabase backups at once (the nightly one and a click, or
    the safety dump of a restore) wrote the same file in the container. Backups and restores now run one at a time,
    each dump has its own path and name, and a dump `pg_restore` cannot list is never kept nor counted by the
    rotation. A restore runs in a single transaction: one that stops halfway leaves the current database whole.
    It runs as the image's superuser, keeping owners and grants: as `postgres` it always stopped on the image's
    event triggers (checked on `supabase/postgres:15.8`).
    Importing a dev database with "replace them" drops the old tables in the same transaction as the load, so a
    failed import leaves them in place.
  - **Off-site copies.** A multipart upload S3 answered with an error in a 200 body was counted as sent; the answer
    and the size the storage holds are checked now. Copies made before a key rotation are read back with the
    older key instead of being reported unreadable.
  - **CMS.** A site editor could fill the server's disk through a Supabase collection (every image saved goes to
    Storage and stays there); Supabase images now count in the site's daily image caps, in number and in bytes.
    A flood of visitor addresses no longer stops the cookie-consent proofs and goals of every site (their
    limiters make room instead of closing). Links starting with `//` or `/\` (off-site while looking local) are
    refused, and CMS images are sent with `nosniff`.
  - **CMS staging room.** The authors of one site cannot take more than a quarter of the room for images waiting to
    be published, so they cannot block the other sites; the room is counted and taken in one step. The Markdown
    preview of the editor does not load images of other sites (the dashboard's CSP already blocked them).
  - **MCP and DNS.** Site statistics reach an AI client with visitors' paths, referrers and utm values reduced to
    inert names (no spaces or sentences), so a crafted request cannot carry instructions to the model. A name that
    holds only MX, NS, SRV or CAA records counts as taken for an API token, the `www` of an apex is added by a
    token only where it has no record, and a token limited to some apps writes no DNS record on the registrar's
    zones when it links a domain.
  - **Robot approvals.** An approval is bound to the exact call the person saw (a click meant for a call that timed
    out cannot approve the next one). What is approved is shown whole: a change too large to show is sent back to be
    split, two names of one file and names with invisible or direction characters are refused, and such characters
    are made visible in the content. In auto mode, rolling back a release, restarting a service, and Markdown,
    XML or style files that bring markup or remote content in (script, frame, handler, `@import`) wait for a
    person. Release logs, uptime incidents, DNS records and failed service output reach the model marked as data.
    A file whose read had secrets hidden is changed by line, never rewritten whole (which would drop them);
    `…_PASS` names and `Password=` in connection strings are hidden too. A refused call is not asked again, and an
    answer runs at most 10 tool calls. A run also stops at its own budget of tokens (3 million input-token
    equivalents), long before the monthly cap.
  - **Compliance and SEO audits stay on web ports and in time**: a page or redirect that points the audit (or its
    headless browser) at another host on a port other than 80/443 is refused, so it cannot reach services the
    firewall hides but the server itself can reach (Redis, Elasticsearch, admin panels). A fetch gives up after
    25 seconds overall, even when the site sends one byte at a time, and a site has one SEO audit at a time.
  - **The Supabase service key never follows a redirect**: urllib sends every header again to where a redirect
    points, so a Supabase address that answered with a redirect would have handed the service key to another
    host. Mas now stops at the redirect. Its answers, those of cluster peers, of a self-hosted GitLab and of an AI service are read with a size cap, so a
    peer that has been taken over cannot fill the main server's memory.
  - **A backup cut short is never a backup**: Mas's own backups, the CMS ones and those of ready-made services are
    written under a hidden temporary name, flushed to disk, and only then given their real name. A full disk or a
    restart of Mas in the middle leaves no half-written file in the list, never pushes a good backup out of the
    ones kept, and the partial file is removed.
  - **Turning off the automatic rollback is a person's choice**: `/api/deploy-watch` is out of reach of API tokens
    (an agent fed a malicious log line cannot switch the safety net off before a bad deploy).
  - **An administrator's password reset revokes the account's API tokens**, as a change of one's own password and
    `mas user passwd` already did: a token made by whoever knew the old password does not outlive it.
  - **No trailing newline through a validator**: in Python, `^…$` with `match()` also accepts a value ending in
    `\n`. The validators of GitLab project paths, variable names written to OpenRC's environment file, share ids,
    backup and skill names now use `fullmatch()`, so a newline can never reach a file or a command line.
  - **Wildcard certificates leave other tools' DNS challenges alone**: the certbot hook of Mas reuses a TXT record at
    `_acme-challenge` only when Mas wrote its value before (remembered across reboots); a record another ACME
    client or a person put there is never overwritten, so their validation does not fail.
  - **No more join token in clear, even for old servers**: a server answering "invalid cluster token" to a signed
    call got the token as a bearer, so anyone able to answer that (a man in the middle on `http://`, a server at
    a reused address) received the root of every key. The fallback is gone on both sides: a server must run a Mas
    with signed calls, and the primary says so instead of sending the token.
  - **The primary's epoch is required and may not leap**: a signed call without `X-Mas-Primary` is refused, and an
    epoch more than 10 ahead of the latest one seen too, so one bad call cannot lock the real primary out forever.
  - **The state a primary sends is checked like the dashboard's input** before it is stored and again at
    promotion: app ids, repositories, branches, domains and aliases, commands, folder to serve, variables, account
    names and roles, server addresses, GitHub App, Let's Encrypt e-mail. A primary that was taken over can no
    longer slip a second line into a unit or an nginx site through `mas agent promote`.
  - **A server cannot take the address of another**: the Servers page follows a server whose private address
    changed (audited), but refuses an address that is this server's or another server's, where its copies'
    traffic would go.
  - **What a server says about itself is whitelisted**: known fields only, texts made printable and capped
    (names went to logs as they came), GitLab addresses `http(s)://` only.
  - **The GitHub token lent to the other servers for a build is revoked when this server's build fails**, not
    left to expire within the hour.
  - **The robot's auto mode holds more files for a person**: pip follows `-r` into any `.txt`, so files under a
    `requirements*/` or `constraints*/` folder, `constraints*.txt`, and any `.txt` change that adds `-r`, `-c`,
    `--index-url`, `--extra-index-url`, `-e`, `git+` or URL lines wait for a person (text a visitor wrote could
    otherwise point the build at another package index). The instructions files of coding agents (`CLAUDE.md`,
    `AGENTS.md`, `GEMINI.md`, `.cursorrules`, `.windsurfrules`, `.clinerules`, `copilot-instructions.md`) are never
    written by the robot. Pictures, media and links of raw HTML loaded from another site, Markdown pictures from
    another site, `<style>` and `image-set()` with a remote address are held like scripts.
  - **Previews of bots' pull requests are off by default**: a Dependabot or Renovate pull request brings packages
    nobody here wrote, whose install scripts would run on the server with no click. *Also for pull requests opened
    by bots* turns them on per app; they still never get the app's variables.
  - **Scheduled jobs** run as the app's user with its variables, like its build command: an API token can list them
    but not set or run them, and their output is kept with the variables' values hidden.
  - **Trust in updates**: `mas self-update` and the dashboard's *Update* install what the official repository and
    PyPI serve (TLS verified), as root. Whoever controls that repository, or a maintainer account of a dependency,
    controls the next update; releases are not signed yet. The main server of a cluster can ask the others to update
    (`POST /api/cluster/update`, signed call, never an API token): each fetches the official repository by itself, and
    the call carries nothing about what to install.
  - **API tokens no longer write mail authentication records nor CNAMEs to other hosts**: a token could add
    `x._domainkey` (a DKIM key: mail signed as the domain passes DKIM and DMARC), a missing `_dmarc`, or
    `login CNAME attacker.net` (the name, its certificates and the parent's cookies handed to that host), on any
    name without records. Tokens now point a CNAME at a name of a connected zone only, and DKIM, DMARC, MTA-STS and
    TLS-RPT records are written by a person with `sudo mas dns set`. The MCP tool `update_app` only freezes or
    unfreezes an app (the API always refused the domain and folder to tokens).
  - **Known limits of the public visitor endpoints**: the site of a consent proof and of a conversion is taken
    from the `Origin` header, which a script can set: forged proofs and goals are possible within the caps (30 a
    day per address, 1,000 per network, 20,000 proofs per site and day), and past the daily cap the day's genuine
    proofs are only counted. Markdown fields of the CMS keep raw HTML (editors are trusted with their site's
    content); whether it runs depends on the site's renderer.
  - **Kept folders** (files an app writes, kept across deploys): the folder belongs to the app's user, the folders
    above it in `shared/` to root, so the app cannot plant a link root would follow; a repository whose path to the
    folder leads outside the release is refused; the link in the release belongs to the app's user, as nginx's
    `disable_symlinks if_not_owner` requires (checked with a real nginx: a root-owned link is refused). Chosen by a
    person only (403 to API tokens).
  - **Backups of the kept folders**: written by root under `<db dir>/backups/apps/` (mode 700), under a temporary
    name renamed once whole; owners stored by number, links stored as links (never followed). A restore reads the
    whole archive back first and refuses any entry outside `data/`, unpacks into a fresh folder of the app, then
    swaps it in (the current folder kept aside, never deleted) and gives the kept folders back to the app's user
    (`chown -R -h`, so a link inside is not followed). A restore is a person's decision (403 to API tokens); backing
    up and checking are open to write tokens. The remote copies are encrypted like the other backups.
  - **Hardening of December 2026 (audit of the health fixes, nginx templates, front mode, maintenance pages,
    notifications and dependency upgrades)**: webhooks also refuse a local NAT64 gateway (`64:ff9b:1::/48`) and
    6to4 addresses (`2002::/16`) that embed an internal IPv4 address, which Python 3.11 counts as public. An API token
    cannot put an imported maintenance page (an admin's HTML and scripts) on a site, nor run *Free disk space* (it
    deletes old system logs). Known limit: when Mas reaches the internet through an HTTPS proxy (`HTTPS_PROXY`), the
    proxy resolves the webhook's name, so the address actually reached is not checked again after the one checked
    when the URL was saved; keep internal networks out of the proxy's reach.
  - **GitLab mirror** (audit of December 2026): it used to force-push and prune every branch and tag into the
    project, every half hour, even one that already held other code. Now a project holding code needs a person's
    confirmation (409 first), the project another app deploys from is refused, a branch GitHub rewrote or deleted
    keeps its GitLab version under `mas-kept/`, and tags are never forced nor removed: a force push on a compromised
    GitHub account no longer erases the copy.
  - **App variables and root (fixed December 2026, high)**: the app's variables used to be in the environment of
    the root process that runs `runuser` for its builds and scheduled jobs. A repository suggesting
    `PATH=bin:/usr/bin` (with its own `bin/runuser`) or `LD_PRELOAD=./x.so` ran its code as root (reproduced, then
    fixed). Root processes now always get Mas's own `PATH` and no loader, shell or interpreter start-up variable
    (`LD_*`, `GCONV_PATH`, `NODE_OPTIONS`, `PYTHON*`…); those the app sets are applied after the switch to its user
    (`runuser -u mas-<app> -- env K=V …`), so the app still gets them.
  - **Kept folders against the app's own files**: root reads them through folder descriptors without following a
    link (`os.fwalk`, `O_NOFOLLOW`, `O_NONBLOCK`): a file swapped for a link to `/etc/shadow` during the nightly
    copy is never read, a FIFO cannot hang Mas, a file of another user hard-linked in is left out. The folders
    above a kept folder are opened one by one from `shared/` without following links and given back to root
    through their descriptor, at each deploy and restore. A backup with a hard link outside itself or a device file
    is refused before any unpacking.
  - **GitLab mirror**: a GitHub branch named `mas-kept/…` is ignored (it would replace a kept copy); removed
    branches go first, so `a` becoming `a/b` on GitHub no longer stops the sync. Opening a service's ports in the
    firewall is a person's decision (403 to API tokens): the rule outlives the service.
  - **Firewall, iptables**: plain iptables rules are read (`iptables -S`, in order, following user chains; rules
    limited to some addresses or interfaces are not counted) and a port is opened with one `ACCEPT` rule for that
    port and protocol at the top of `INPUT` (IPv4 and IPv6), never by changing the policy. The rules are saved
    through the system's own way (`netfilter-persistent save`, `rc-service iptables save`, or `iptables-save` into a
    new file moved over `/etc/sysconfig/iptables` / `/etc/iptables/rules.v4`). Ports a container engine publishes
    are not reported as blocked: Docker and Podman forward them ahead of the host firewall (bind a service to
    `127.0.0.1` to keep it private).
  - **Cluster after a promotion**: the promoted server deletes its own join tokens (nobody drives a primary)
    and gives every other server a new one only it knows (`POST /api/cluster/tokens/rotate`, sealed; the old
    token stops at the first call signed with the new one, so a lost answer locks no one out). The former
    primary, which held all the old tokens, can no longer drive any server, whatever epoch it claims.
    `sudo mas agent rotate-tokens` does it again for a server that did not answer. The primary also refuses
    a successful answer that is not sealed: someone on the private network cannot make up a server's address,
    ports or "live" state to send an app's visitors elsewhere.
  - **Mas backups in a shared folder** (`mas backup create -o`): only regular files written by Mas's own user
    are listed and rotated, and a backup stamped in the future never pushes out the one just written.
  - **Dev database import**: the password of the pasted connection string goes to `psql` / `pg_dump` in
    `PGPASSWORD`, never on their command line (which every local user can read with `ps`).
  - **CMS**: a drafts-only author cannot add new images (they are committed to the live site at once); they
    pick one already in the library, or an editor adds it.
  - **Supabase Studio** no longer answers 10.0.0.0/8 and 172.16.0.0/12 by default: a cloud load balancer, or a
    proxy running in Docker, reaches the server from them and would make every visitor look local. Add such
    a network on the Databases page when it is really yours.
  - **Supabase service key of a site**: it names a key role of the site (`mas_<id>_k<random>`, no login, a member
    of the site's role) instead of the site's role itself. *New key* on the app's Database card makes another and
    drops the old role: every copy of the old key (a leaked `.env`, a former collaborator) stops at once.
    Deleting the site drops its key role, so an app later given the same id never brings an old key back.
    Sites connected by an older Mas keep their key until their next connection or *New key*.
  - **Dashboard build user**: the dashboard is built by `mas_build`, a system user of its own (no home, no shell),
    made at the first build, instead of `nobody`, which other daemons and the browser audit's Chromium share: a
    process of theirs could otherwise rewrite the build while it runs and put script in the dashboard. What the
    build leaves running is killed before root copies the output. No app user can be named `mas_build` (an
    app's is `mas-<id>`). Where no user can be made, `nobody` is used as before.
  - **Deleting an app or a service** without *delete the files* sets its folder aside
    (`/srv/mas/apps/<id>.removed-<date>`, `/srv/mas/stacks/<id>.removed-<date>`): nothing is deleted, and an app or
    service later given the same name starts empty. Before, a token could delete a password manager or the mail
    server, then create a service of its own under that name, with any image, mounting the old data. Deleting
    the files for good is refused to API tokens.
  - **Ready-made services and tokens**: a token (or a read-only account) cannot change a service's variables,
    which it sees as `***` (a `NODE_OPTIONS` added next to them would print them in the logs), nor the version
    a service built from its source runs, nor create SXN Mail. The version of such a service is a branch, a
    tag or a commit id, never another ref such as a pull request's head.
  - **The robot** in automatic mode waits for a person before committing Markdown with front matter in a
    language (`---js`): gray-matter runs it at build time.
  - **GitLab connection**: a failed token creation no longer echoes the new token in its error, the audit log
    or the history.
  - **Restoring a service's backup** reads the whole archive first, as *Verify* does: one with an entry outside
    `data/`, a link to go through or a device never reaches `tar` as root, and the service is not stopped for it.
  - **nftables** rules are only read (`nft -j list ruleset`), never written: they are the person's own file.
  - **Sign-in limits**: the password and code asked again inside a session (password change, 2FA, API tokens)
    have their own counts: a sign-in typed with the name `session-password:1` no longer locks the owner out of
    them. An existing account's failed sign-ins from a device it never used are also counted where no flood of
    made-up names can push them out.
  - **Pages anyone can reach**:
    - the address `//other.site/index.txt` on the dashboard no longer sends the browser to another site (an open
      redirect a phishing mail could have used);
    - nginx now lets Mas's own Content-Security-Policy through (the dashboard's script hashes, the sandbox of
      shared files, previews and imported maintenance pages) and adds its own only to answers that carry none:
      a script in an imported maintenance page, opened at its own address, cannot act as the signed-in person;
    - a shared file's download limit counts a `Range` sent with an `If-Range`, which gets the whole file;
    - a flood of addresses no longer closes every CMS preview link, and one /24 or /48 network keeps at most 200
      consent proofs a day per site (the choices past that are still counted).
  - **Passkeys** (`mas/webauthn.py`): adding one costs the password and the 2FA code; the device must check its user
    (UV flag), so a passkey is two factors on its own. The rp id and origin are the dashboard's address as the
    browser reached it and are stored with the key; a challenge is single-use, bound to its purpose and account,
    and lasts five minutes; a counter that goes back is refused. Passkeys never reach API tokens, and a password
    change or reset removes them.
  - **CMS**: a number field refuses `NaN` and `Infinity` (no JSON: a draft could have broken the site's build),
    and an editor's or author's saves are limited to 60 per site in ten minutes (each one is a commit and a
    deployment).
  - **CMS preview links** carry the account that made them: removed from the site, or deleted, its links stop
    working (links made before this version still last until they expire or are revoked).
  - **Unattended install**: the first admin's password comes from a file through stdin (`--admin-password-file`,
    `mas user create --password-stdin`), never from a command line or an environment variable that `ps` or
    `/proc/<pid>/environ` would show; the installer reminds to delete the file and to turn on 2FA, which Health
    also asks for.
  - **Ready-made services**: a service name is checked before anything touches the disk (a name such as
    `../../x` could rename a folder outside the backups); Gitea starts with its install page locked and Mas
    creates its administrator, n8n and Uptime Kuma tell to create the first account right away; API tokens and
    read-only accounts cannot change Minecraft mods, plugins or modpacks, a custom image's published ports or kept
    folder, nor add a file; the logs shown and kept on a failed start hide the service's secrets and variables.
  - **Restores without data loss**: `mas backup restore` writes every file next to its place and copies the
    current ones aside before swapping any, and puts back what was swapped if a swap fails; it refuses while any
    other process has the database open (Mas started by hand, a timeout of the service manager). A service or an
    app that cannot be stopped is not restored (its container would keep writing the folder put aside), and a
    restored service is recreated so that it mounts the restored folder. SQLite databases of PHP and static sites
    are copied through SQLite's backup API (opened through their folder's descriptor, then checked to be the
    file that was looked at: one swapped for a link to Mas's own database is copied as it is, never read through
    SQLite). A hard link in a backup made through one of its own links is refused. `mas` is a reserved name for
    apps and services: their backups would be named as Mas's own in the off-site copy.
  - **Self-update**: an update fetched over plain `http://` or `git://` is refused (what is fetched runs as root);
    a lock next to the database lets one update run at a time, from the dashboard or a shell; the dashboard is
    built before the virtual environment is replaced, the database is copied to `mas.db.before-update` before the
    restart, and if a step fails or the new version does not answer on its port within 90 seconds, the previous
    source, dashboard and service files are put back and Mas is restarted on them.
  - **Full disk**: a build log that cannot be written (or passes 50 MB) stops being written instead of breaking
    the deploy's own error handling, so a failed release is always marked failed and its folder removed; a
    command whose output cannot be handled is killed and waited for; any error after the switch of `current`
    (a full disk included) rolls back to the previous release; service and app backups refuse to start (before
    stopping anything) when the disk lacks the size of the last copy and a half plus 1 GB, the off-site copy
    when it lacks the archive's size plus 1 GB; build caches in an app's home over 1 GB are emptied by the app's
    own user; the dashboard vhost, `mas.service`, the OpenRC script and the logrotate file are written to a
    temporary file then renamed.
  - **What read-only accounts and API tokens see**: the logs of any detected service (a container, a systemd unit)
    hide the variables of every app and ready-made service and anything shaped like a secret, `NAME=value` in the
    middle of a line included; the list of CMS editor accounts of a site is the administrators' only; looking at
    the Servers page never writes a peer's new address (an administrator's look does); the token and read-only
    checks use the path the router uses, never one cut at an encoded `?` or `#`.
  - **Sign-in, again**: where to go after signing in (`?next=`) is read by the browser's own URL parser and kept
    only on this site (`/\evil.example` or a tab after the slash led elsewhere); the code fields take recovery
    codes as well as the 6 digits; every request for a passkey sign-in challenge is counted (30 per 5 minutes per
    address, 120 per network) and the challenges of a passkey being added are kept apart, so a flood cannot
    make passkey sign-in fail; a known device's count of wrong passwords is keyed by the account's id, out of
    reach of any name typed in the form; sign-up is also limited per network, and a sign-up code has 10
    characters at least.
  - **GitLab merge request previews**: a merge request hook names whoever caused the event, the author only by
    its id; when they differ (a person editing the title of Renovate's merge request) the author is unknown and
    taken as a bot, so its preview never gets the app's variables (nor exists when bot previews are off). nginx
    lets GitLab payloads through up to 25 MB, as GitHub's.
  - **Webhook flooding**: the public GitHub and GitLab webhook routes refuse a request without a signature before
    reading its body, refuse for ten minutes an address that sent 20 invalid signatures, and read at most six bodies
    at once (others get a 503 with `Retry-After`, which GitHub and GitLab retry), so a stranger cannot make Mas hold
    gigabytes of unsigned payloads.
  - **Small bodies on public routes**: the routes anyone can reach without an account (goals `/t/e`, cookie choices
    `/t/k`, sign-in, sign-up, share passwords `/d/…`) take bodies of 64 KB at most, chunked or not, instead of the
    dashboard's 16 MB; a chunked body cut off by the limit now always gets a 413, never a server error.
  - **Scheduled jobs**: read-only accounts and API tokens see a job's command and output with inline keys hidden
    (`Authorization: Bearer …`, `NAME=value`); the owner still sees the command to edit it. `Bearer` tokens are now
    hidden everywhere Mas hides secrets, and a value already hidden is never hidden twice (which cut the marker and
    could leave the end of the line misleading).
  - **Cluster calls checked before their body**: a sealed call between servers whose key is unknown or whose time
    is more than five minutes off is refused before Mas reads its body (up to 6 MB), so a stranger on the private
    network cannot make a server hold large requests.
  - **Mas backups checked before unpacking**: reading a backup of Mas (to restore it, or to check a remote copy)
    adds up what it unpacks into first, and refuses an archive over 8 GB or one that would leave less than 512 MB
    free, so a crafted small archive cannot fill the disk.
  - **Adopted folders keep their untracked files**: before updating an adopted checkout in place (a deploy or a
    rollback), Mas compares the files git does not track (ignored ones included) with the files of the commit; when
    the commit would bring one of the same name (a local config, an upload), the deploy is refused with the list
    instead of `git reset --hard` overwriting it.
  - **One app per domain**: creating an app or changing its domain is refused at once when another app of Mas
    already answers to that name or to the www alias it would take, instead of failing at the next deploy after a
    build (or two apps waiting for the same name, the first deployed taking the other's visitors).
  - **No hidden characters in the sources**: a test refuses any invisible or text-direction character written as
    such in the code (a line that reads differently from what runs, the "Trojan Source" trick); the few the code
    needs are written as `\u` escapes.
  - **No secret in a failed container command**: podman-compose prints a whole command when it fails; Mas now hides
    in every such error the service's secrets, the value after `--password` or `--token` and GitLab tokens, whether
    or not the command was labelled (before, a mailbox password could reach the release log on Podman).
  - **A failed rollback is reported as an outage**: when a deploy fails its health check, Mas checks the previous
    release answers again after the rollback; if it does not, the deploy error says the site is down, instead of
    reporting a plain failed deploy.
  - **Conversion beacon limited per network**: `/t/e` (public, cross-origin) now also counts per /24 or /48, like
    the cookie banner; one sender rotating IPv6 addresses can no longer turn it into an endless stream of database
    writes that slows the dashboard.
  - **Release logs masked for read-only accounts and API tokens**: a build can print a secret Mas did not know
    (a Bearer token, a connection string, a private key); the release log and its live stream now hide those for
    them, as the output of scheduled jobs already was (every line of a private key in the stream too).
    Administrators still read the log as written.
  - **A sweep test guards every read route**: `tests/test_secret_sweep.py` plants app variables, the SMTP password,
    the GitLab token, the signup code, the secrets of three ready-made services (a mail server among them), the Supabase keys and those of the remote backup copy,
    then calls every GET route as a read-only account and with read and
    write API tokens; a new route that returns one of them to those callers fails the suite.
  - **Remote fixes stay narrow**: the primary may ask another server of the cluster to apply a health fix only
    through a signed call (`POST /api/cluster/fix`), and only the fixes an API token may apply too; that server
    refuses any other action and checks that the problem is still present. The route of the primary
    (`/api/cluster/servers/{id}/fix`) is for administrators in the dashboard, never a read-only account or a token.
  - **Apps on sysvinit (Devuan)**: each instance runs as the app's own user through `start-stop-daemon --chuid`,
    with `setpriv --no-new-privs` (no setuid program gives it more rights), its variables single-quoted and prefixed
    as on OpenRC (none can change the root script's own). The pid file is believed only for a process whose last
    argument names the service, so a reused pid is never signalled. There is no sandbox or memory limit there: use a
    systemd distribution for apps you do not trust.
  - **No copy of a service script in /etc/init.d**: the copy Mas keeps before changing an app's init script goes to
    `/etc/mas/backups/init.d` (0600), never next to it, where it would be one more service carrying the same name (on
    sysvinit, stopping it stopped the app). Copies an older Mas left there move at the next deploy, and only
    `mas-app-<id>.<n>` counts as an instance.
  - **`systemctl enable/disable --now` outside systemd**: on OpenRC and sysvinit the service is now also started or
    stopped; before, an instance removed by a scale down kept running on its port.
  - **No log read through a hard link**: Mas (root) shows a log file only when it has a single link, as it already
    refused a symbolic link. Where `fs.protected_hardlinks` is off (Alpine, Devuan without systemd), a service's user
    could otherwise link `/etc/shadow` into its log folder and have it shown in the dashboard. Health reports that
    setting off and turns it on with `fs.protected_symlinks` (`/etc/sysctl.d/60-mas-protect-links.conf`).
  - **nginx logs read as they grow** (site statistics, cluster traffic) open only a regular file with a single link,
    never through a symbolic link and never blocking: on Alpine, `/var/log/nginx` belongs to nginx's user, who could
    otherwise plant a link to another file or a FIFO that hangs Mas.
  - **Kept folders linked through descriptors**: the new release belongs to the app's user, whose live release keeps
    running during a deploy and could swap one of its folders for a link after Mas checked it. Removing the
    repository's copy of a kept folder and making its link now go through each folder's descriptor (`O_NOFOLLOW`,
    `rmtree` with `dir_fd`), from the release folder down (its parent `releases/` is root's): root never removes or
    links anything outside the release.
  - **Apps on runit (Void Linux)**: the `run` script of an instance runs as root only to set up its log file and
    variables (sourced single-quoted and prefixed, as on OpenRC and sysvinit), then `chpst` runs the app as its own
    user with no new privileges (`setpriv`). The copy of a changed `run` script is kept in `/etc/mas/backups/sv`
    (root's only), not in the service folder, which goes away with the app. runit sets no cgroup: no memory limit
    and none of systemd's sandbox; Health says so.
  - **Whole app stopped on runit**: runsv sends TERM to the app's first process only, so the processes it started
    (npm, a shell) kept running under the app's user after a stop or a restart, one more at each restart. The app now
    leads its own process group (`chpst -P`) and the service's `control/t` ends the whole group.
  - **Apps on dinit**: the service file of an instance (`/etc/dinit.d/mas-app-*`) only names its run script, kept in
    `/etc/mas/dinit` (root's only, 0700); the script sets up the log file and variables as root, then `setpriv`
    runs the app as its own user with no new privileges. Copies of changed files go to `/etc/mas/backups`, never next
    to them (every file of `/etc/dinit.d` is a service), and a removed instance's boot link goes with it: dinit would
    not load its boot service with a link to a missing service.
  - **Leftovers of a killed app**: before an app starts again on runit or dinit, the processes left in its previous
    process group are killed, only those running as the app's own user (`pkill -g <group> -u <user>`).
  - **Logs rotated by Mas**: where logrotate does not cover them, Mas rotates the logs of nginx and its own. On some
    systems the nginx user owns `/var/log/nginx`: a link there is moved or removed as a link, never followed, and
    only regular files are read (opened without following links) to be compressed or copied.
  - **No build in /tmp**: the dashboard is built by `mas_build` in a folder next to the source, not in `/tmp`.
  - **Image of a custom service**: checked as `[registry[:port]/]name[:tag][@sha256:digest]`; a looser check written
    for the GitLab runner had replaced it by mistake.
  - **Audit log off the database**: `audit_syslog = true` copies each audit line to the system log (one JSON line,
    `mas-audit`, facility `auth`); forwarded off the server, it survives someone who takes over Mas or root and
    rewrites the database. A system log that cannot be written never stops the action being recorded.
  - **Servers found on the local network** (`mas/lan.py`, `mas/pairing.py`): Mas answers a UDP question on port 7071 and
    opens port 7070 on its private addresses only. That door serves the pairing and the signed calls between servers,
    nothing else: cookies are dropped, the dashboard is not there. Turn it off with `sudo mas cluster hide`. Pairing
    needs an administrator on both sides and a six-digit code derived from both keys, committed before they are shown:
    someone in between cannot make the two codes match. A server accepted this way can run code on the one that accepted.
  - **Takeover**: off by default. The state a standby server receives now also holds the registrar accounts and scheduled
    jobs. A server takes over only after three minutes of silence, three confirmations, a working network of its own and
    no other server still hearing the main one. With two servers there is no real quorum: a cut between them that
    leaves both online can still give two main servers until they see each other again; the older one then steps down.
  - **Virtual IP**: never taken while another device answers on it. An API token with write access may only set the first
    one (`POST /api/floating-address`), on a free address of the server's own network; changing or removing it, and every
    other route of the cluster (pairing, takeover, maintenance), refuses tokens.
  - **Spreading apps**: a write token may spread apps (`POST /api/balance`) and bring them back, but not choose the servers
    nor override a verdict: only apps the rules of `mas/balance.py` find safe, only on servers a person joined, and an app
    with variables only on a server allowed to take over, which holds every secret already. Choosing the servers by hand
    (`PUT /api/apps/<id>/cluster`) still refuses tokens. The code is read as text, links are not followed.
  - **Helpers** (`mas.json`, `mas/helpers.py`): the file names a command that runs on the other servers, as the user of that
    app there and never as root. Whoever can push to the repository already chooses what the app runs. The helper gets a
    secret made for this and two addresses, never the variables of the app, so a write token may turn helpers on or off
    (`PUT /api/apps/<id>/helpers`); no route returns the secret. The file is read without following links, and the memory
    it asks for is capped at half of the main server and three quarters of the others.
  - **Mail records through a token** (`POST /api/dns/mail`, `mas/maildns.py`): a write token may point the mail of a domain
    to this server's own SXN Mail, replacing the records of another provider when asked to. It chooses no value: the
    MX is the address of the mail server, the DKIM key the one it signs with, and the domain must already have a
    mailbox there, added by a person. A token limited to some apps never reaches it, and any other DKIM, DMARC or MX
    record is still refused to tokens. At OVHcloud, records of the types SPF, DKIM and DMARC now count as the TXT
    records they are: an SPF there was not seen, and a second one could be added beside it.
  - **Builds** (GitHub Actions jobs, `mas/builds.py`, `mas/buildhost.py`): off by default. A job runs the code of its
    repository and of every dependency it installs, so each one gets a throw-away container without the Docker socket nor
    `--privileged`, with limits on memory, CPU and processes, and a network of its own: packets to the server, to private
    networks, to other containers and to a cloud's metadata address are dropped (iptables). When the rules cannot be put
    in place no build starts, and a running one is stopped if they go and cannot come back. It is still a container, which
    shares the kernel of the server, and it reaches the internet: turn on repositories you trust, on a spare server if
    you can (uncheck the main one). Names are resolved by 1.1.1.1 and 9.9.9.9, as the router is out of reach.
    - Private repositories only, checked when one is turned on, at each event and before each build. With "Run workflows
      from fork pull requests" on, whoever may read the repository can run code: leave that GitHub setting off.
    - Choosing repositories, limits, packages and servers refuses API tokens; a write token may cancel a job or try
      again one that never started. Between servers the calls are signed and encrypted like the others.
    - *Administration: write* on the GitHub App can delete repositories; GitHub asks it to register a runner. New GitHub
      Apps do not ask for it. Mas takes a token limited to that permission and that repository for each runner and
      revokes it at once; the token used everywhere else is asked without it. The App's private key could still ask for
      it: it is readable by root only, and a server allowed to take over has it.
    - A cache volume is shared by the builds of one repository: a branch someone may push to can leave files there that a
      later release build uses. Turn the cache off where release builds must not trust other branches.
