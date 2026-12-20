"""Ready-made services deployed with Docker: a mail server, a Minecraft server, Uptime Kuma…

A service is an app with ``mode = "stack"``: no repository, a template from the catalog below and
the options filled in the dashboard (``apps.stack``, JSON), its generated passwords in the encrypted
``apps.env``. Deploying writes ``/srv/mas/stacks/<id>/docker-compose.yml`` from the template (a Python
dict dumped as YAML: option values only ever land in environment values, never in a shell) and runs
``docker compose up -d``; its data lives in ``/srv/mas/stacks/<id>/data``.

Websites (Uptime Kuma, n8n…) listen on 127.0.0.1 and nginx serves their domain with HTTPS, like any
app. Ports meant for the outside (Minecraft 25565, SMTP 25…) are published on every interface:
Docker opens them in the firewall by itself.
"""

from __future__ import annotations

import json
import copy
import logging
import re
import secrets
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import PurePosixPath

from mas.config import Config
from mas.db import Database
from mas.deploy import DOMAIN_RE, DeployError, ReleaseLog, allocate_port, app_paths, used_ports
from mas.dns import server_ips
from mas.envcrypt import decrypt_env, encrypt_env, load_fernet
from mas.host import Host
from mas.models import ServiceType

log = logging.getLogger(__name__)

ID_RE = re.compile(r"^[a-z][a-z0-9-]{1,23}$")
TEXT_RE = re.compile(r"^[^\x00-\x1f\x7f]*$")
# [registry[:port]/]name[:tag][@sha256:digest]
IMAGE_RE = re.compile(r"^([a-z0-9][a-z0-9.-]*:\d{1,5}/)?[a-z0-9][a-z0-9._/-]*(:[A-Za-z0-9._-]+)?(@sha256:[a-f0-9]{64})?$")
ENV_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
PORT_SPEC_RE = re.compile(r"^(\d{1,5}):(\d{1,5})(/(tcp|udp))?$")
MAILBOX_RE = re.compile(r"^[a-z0-9][a-z0-9._+-]{0,63}$")
RESERVED_PORTS = {22, 53, 80, 443, 7070}


class StackError(Exception):
    pass


@dataclass
class Ctx:
    """What a template needs to write its compose file."""
    id: str
    options: dict
    secrets: dict[str, str]
    data: str  # data folder, as Docker sees it (real path)
    files: str  # the same folder for Host reads (virtual path)
    web_port: int | None
    ports: dict[str, int]
    domain: str | None
    # /etc/localtime is a file here (Alpine has none without tzdata: Docker would make it a directory on the host)
    localtime: bool = True
    # The certificate folder of ``domain`` in /etc/letsencrypt/live (its own, or a wildcard one), if it exists
    cert: str | None = None


def cert_mounts(ctx: Ctx) -> list[str]:
    """The certificate of the service's own name, read-only, at /etc/letsencrypt/live/<domain>: never the whole of
    /etc/letsencrypt, which holds the private key of every site of the server and of the ACME account (a mail server
    faces the internet all day). Its archive folder comes along, the files of live/ being links into it."""
    if not ctx.domain or not ctx.cert:
        return []
    return [f"/etc/letsencrypt/live/{ctx.cert}:/etc/letsencrypt/live/{ctx.domain}:ro",
            f"/etc/letsencrypt/archive/{ctx.cert}:/etc/letsencrypt/archive/{ctx.cert}:ro"]


@dataclass
class Port:
    name: str
    container: int
    protocol: str = "tcp"
    label: str = ""
    fixed: bool = False  # SMTP must stay on 25: the outside world expects it


@dataclass
class Template:
    id: str
    name: str
    category: str  # games | mail | web | other
    description: str
    compose: Callable[[Ctx], dict]
    fields: list[dict] = field(default_factory=list)
    ports: list[Port] = field(default_factory=list)
    web: int | None = None  # container port served by nginx on the app's domain
    needs_domain: bool = False
    domain_label: str = "Domain"
    secrets: tuple[str, ...] = ()
    secret_lengths: dict[str, int] = field(default_factory=dict)  # characters at least (default 24)

    def new_secret(self, name: str) -> str:
        return secrets.token_urlsafe(max(18, (self.secret_lengths.get(name, 24) * 3 + 3) // 4))
    ram: Callable[[dict], int] = lambda o: 256
    owner: str | None = None  # uid:gid of the data folder, for images that do not run as root
    info: Callable[[Ctx, Host, str | None], dict] | None = None  # connection details, DNS records
    after: Callable[["StackManager", dict, Ctx, ReleaseLog], None] | None = None  # once the containers run
    actions: dict[str, dict] = field(default_factory=dict)
    image: str = ""
    # Images built on this server from a GitHub repository the Mas GitHub App can read (no registry, no token):
    # cloned into /srv/mas/stacks/<id>/src at the ref in the "version" option, then `docker compose build`.
    source: str | None = None

    def public(self) -> dict:
        return {"id": self.id, "name": self.name, "category": self.category, "description": self.description,
                "fields": self.fields, "needs_domain": self.needs_domain, "domain_label": self.domain_label,
                "web": self.web is not None, "image": self.image,
                "ports": [{"name": p.name, "container": p.container, "protocol": p.protocol, "label": p.label,
                           "fixed": p.fixed} for p in self.ports],
                "ram_mb": self.ram({f["key"]: f.get("default") for f in self.fields}),
                "actions": [{"id": k, "label": a["label"], "fields": a.get("fields", [])}
                            for k, a in self.actions.items()]}


# Docker keeps every line a container prints, forever: 3 files of 10 MB per container at most.
LOG_ROTATION = {"driver": "json-file", "options": {"max-size": "10m", "max-file": "3"}}


def _service(image: str, ctx: Ctx, web: int | None = None, **extra) -> dict:
    """One compose service: restarted on failure, its web port on 127.0.0.1 only, logs rotated."""
    ports = list(extra.pop("ports", []))
    if web and ctx.web_port:
        ports.insert(0, f"127.0.0.1:{ctx.web_port}:{web}")
    return {"image": image, "restart": "unless-stopped", "logging": copy.deepcopy(LOG_ROTATION), **extra,
            **({"ports": ports} if ports else {})}


# -- games --------------------------------------------------------------------------

MEMORY = ["1G", "2G", "3G", "4G", "6G", "8G"]


PLUGIN_TYPES = ("PAPER", "PURPUR", "SPIGOT", "BUKKIT", "FOLIA", "PUFFERFISH")  # plugins/ ; the others take mods/
SERVER_TYPES = ["PAPER", "PURPUR", "FOLIA", "SPIGOT", "VANILLA", "FABRIC", "QUILT", "FORGE", "NEOFORGE", "MODRINTH"]
URL_RE = re.compile(r"^https://[^\s,]{4,500}$")
SLUG_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._:@-]{0,80}$")  # Modrinth: slug, slug:version, datapack:slug…
FILE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+ ()-]{0,120}\.(jar|zip)$")


def addon_folder(server_type: str) -> str:
    """Where this kind of server loads its add-ons from."""
    return "plugins" if server_type in PLUGIN_TYPES else "mods"


def _words(text: str) -> list[str]:
    return [w for w in re.split(r"[\s,]+", text or "") if w]


def _minecraft(ctx: Ctx) -> dict:
    o = ctx.options
    # The heap starts small and grows up to the chosen memory; G1 gives unused memory back when the
    # server is quiet (MEMORY alone reserves all of it at start, players or not).
    env = {"EULA": "TRUE", "TYPE": o["server_type"], "VERSION": o["version"] or "LATEST",
           "INIT_MEMORY": "512M", "MAX_MEMORY": o["memory"],
           "JVM_XX_OPTS": "-XX:+UseG1GC -XX:G1PeriodicGCInterval=60000 -XX:+UseStringDeduplication",
           "DIFFICULTY": o["difficulty"], "MODE": o["mode"], "MAX_PLAYERS": str(o["max_players"]),
           "MOTD": o["motd"], "ONLINE_MODE": "TRUE" if o["online_mode"] else "FALSE",
           "VIEW_DISTANCE": str(o["view_distance"]), "ENABLE_RCON": "true",
           "RCON_PASSWORD": ctx.secrets.get("rcon", "")}
    if o.get("whitelist"):
        env.update(ENABLE_WHITELIST="TRUE", ENFORCE_WHITELIST="TRUE", WHITELIST=o["whitelist"])
    if o.get("ops"):
        env["OPS"] = o["ops"]
    if o.get("seed"):
        env["SEED"] = o["seed"]
    if o.get("modpack"):  # a Modrinth modpack: the image installs the loader and every mod itself
        env.update(TYPE="MODRINTH", MODRINTH_MODPACK=o["modpack"])
    if o.get("modrinth"):
        env["MODRINTH_PROJECTS"] = ",".join(_words(o["modrinth"]))
    if o.get("spiget"):
        env["SPIGET_RESOURCES"] = ",".join(_words(o["spiget"]))
    urls = ",".join(_words(o.get("urls", "")))
    if urls:
        env["PLUGINS" if addon_folder(o["server_type"]) == "plugins" else "MODS"] = urls
    if o.get("env"):  # last: anything the form does not cover (itzg/minecraft-server variables)
        env.update(dict(parse_env_lines(o["env"])))
    return {"services": {"minecraft": _service(
        "itzg/minecraft-server:latest", ctx, environment=env, tty=True, stdin_open=True,
        ports=[f"{ctx.ports['game']}:25565/tcp"], volumes=[f"{ctx.data}:/data"], stop_grace_period="60s")}}


SECRET_FLAGS = ("--password", "--token", "--registration-token", "-p")


def qualify_image(ref: str) -> str:
    """``louislam/uptime-kuma:1`` → ``docker.io/louislam/uptime-kuma:1``: Docker Hub said in full. Podman on Fedora and
    RHEL refuses a short name when no terminal can ask which registry to use ("short-name resolution enforced"),
    and Docker reads both the same. A name that already says its registry (``ghcr.io/…``, ``localhost:5000/…``)
    is kept."""
    ref = str(ref or "").strip()
    if not ref:
        return ref
    first, _, rest = ref.partition("/")
    if rest and ("." in first or ":" in first or first == "localhost"):
        return ref  # a registry is named
    return f"docker.io/{ref}" if rest else f"docker.io/library/{ref}"


def qualified_images(compose: dict) -> dict:
    """The compose file with every ``image`` in full (built services keep their local tag)."""
    for svc in (compose.get("services") or {}).values():
        if isinstance(svc, dict) and isinstance(svc.get("image"), str) and "build" not in svc:
            svc["image"] = qualify_image(svc["image"])
    return compose


def literal_dollars(value):
    """Every $ doubled: docker compose (run as root, with Mas's environment) would otherwise expand ${HOME} or
    $ANY_VARIABLE written in a value someone typed (a variable of a custom service, a server name...).
    No template of Mas relies on compose's interpolation."""
    if isinstance(value, str):
        return value.replace("$", "$$")
    if isinstance(value, dict):
        return {k: literal_dollars(v) for k, v in value.items()}
    if isinstance(value, list):
        return [literal_dollars(v) for v in value]
    return value


def _mc_folder(mgr: "StackManager", app: dict, ctx: Ctx) -> str:
    return addon_folder(ctx.options.get("server_type", "PAPER"))


def _mc_console(mgr: "StackManager", app: dict, ctx: Ctx, values: dict) -> str:
    command = str(values.get("command", "")).strip().lstrip("/")
    if not command or len(command) > 300 or not TEXT_RE.fullmatch(command) or command.startswith("-"):
        # a leading "-" would be an option of rcon-cli (--host=elsewhere sends it the RCON password)
        raise StackError("command: one line, for example say hello or op Steve")
    return mgr.exec(app, "minecraft", ["rcon-cli", command]).strip() or "(no answer)"


def _mc_files(mgr: "StackManager", app: dict, ctx: Ctx, values: dict) -> str:
    import stat as stat_mod
    folder = f"{ctx.files}/{_mc_folder(mgr, app, ctx)}"
    # The server (and the plugins it runs) can put a link there: root never lists what it points to.
    shown = []
    if mgr.host.is_dir(folder) and not mgr.host.is_symlink(folder):
        for n in sorted(mgr.host.listdir(folder)):
            info = mgr.host.real(f"{folder}/{n}").lstat()
            if stat_mod.S_ISREG(info.st_mode):
                shown.append(f"{n}  ({info.st_size / 1048576:.1f} MB)")
    return "\n".join(shown) or f"No file in {_mc_folder(mgr, app, ctx)}/ yet."


def _mc_add_file(mgr: "StackManager", app: dict, ctx: Ctx, values: dict) -> str:
    url = str(values.get("url", "")).strip()
    if not URL_RE.fullmatch(url):
        raise StackError("link: a direct https:// link to a .jar file")
    name = str(values.get("name", "")).strip() or url.split("?")[0].rstrip("/").rsplit("/", 1)[-1]
    if not FILE_RE.fullmatch(name):
        raise StackError("file name: letters, digits and . _ + - ( ), ending with .jar or .zip")
    folder = _mc_folder(mgr, app, ctx)
    # The game server owns its files (and runs the plugins it loads): curl writes in a folder of root only, then
    # the file is moved in without following a link the container may have put in place of plugins/ or mods/.
    with tempfile.TemporaryDirectory(prefix="mas-mc-") as tmp:
        download = f"{tmp}/{name}"
        res = mgr.host.run(["curl", "-fsSL", "--proto", "=https", "--max-filesize", str(200 * 1048576),
                            "--max-time", "300", "-o", download, "--", url], timeout=330)
        if res is None or not res.ok:
            raise StackError(f"download failed: {((res.stderr if res else '') or 'curl missing').strip()[-200:]}")
        try:
            with open(download, "rb") as src:
                mgr.host.write_beneath(ctx.files, f"{ctx.files}/{folder}/{name}", src)
        except OSError as exc:
            raise StackError(f"cannot write {folder}/{name}: {exc.strerror or exc}") from None
    return f"{name} added to {folder}/. Restart the server to load it."


def _mc_remove_file(mgr: "StackManager", app: dict, ctx: Ctx, values: dict) -> str:
    name = str(values.get("name", "")).strip()
    folder = _mc_folder(mgr, app, ctx)
    if not FILE_RE.fullmatch(name) or not mgr.host.is_file(f"{ctx.files}/{folder}/{name}"):
        raise StackError(f"file name: not found in {folder}/")
    try:
        mgr.host.remove_beneath(ctx.files, f"{ctx.files}/{folder}/{name}")
    except OSError as exc:
        raise StackError(f"cannot remove {folder}/{name}: {exc.strerror or exc}") from None
    return f"{name} removed from {folder}/. Restart the server to unload it."


def _bedrock(ctx: Ctx) -> dict:
    o = ctx.options
    env = {"EULA": "TRUE", "VERSION": "LATEST", "SERVER_NAME": o["motd"], "GAMEMODE": o["mode"],
           "DIFFICULTY": o["difficulty"], "MAX_PLAYERS": str(o["max_players"]),
           "ONLINE_MODE": "true" if o["online_mode"] else "false"}
    if o.get("whitelist"):
        env.update(ALLOW_LIST="true", ALLOW_LIST_USERS=o["whitelist"])
    return {"services": {"bedrock": _service(
        "itzg/minecraft-bedrock-server:latest", ctx, environment=env, tty=True, stdin_open=True,
        ports=[f"{ctx.ports['game']}:19132/udp"], volumes=[f"{ctx.data}:/data"])}}


def _game_info(ctx: Ctx, host: Host, ip: str | None) -> dict:
    port = ctx.ports["game"]
    address = ctx.domain or ip or "<server address>"
    shown = address if port in (25565, 19132) else f"{address}:{port}"
    return {"rows": [{"label": "Server address", "value": shown, "copy": True}],
            "notes": [{"text": "Players add this address in Multiplayer → Add server.", "vars": {}}]}


GAME_FIELDS = [
    {"key": "motd", "label": "Server name", "type": "text", "default": "A Mas server", "max": 60},
    {"key": "mode", "label": "Game mode", "type": "select", "default": "survival",
     "options": ["survival", "creative", "adventure"]},
    {"key": "difficulty", "label": "Difficulty", "type": "select", "default": "normal",
     "options": ["peaceful", "easy", "normal", "hard"]},
    {"key": "max_players", "label": "Players at most", "type": "number", "default": 10, "min": 1, "max": 200},
    {"key": "online_mode", "label": "Only players with an official account", "type": "boolean", "default": True},
    {"key": "whitelist", "label": "Allowed players (empty: everyone)", "type": "text", "default": "", "max": 1000,
     "help": "Player names separated by commas"},
]
EULA = {"key": "eula", "label": "I accept the Minecraft EULA (minecraft.net/eula)", "type": "boolean",
        "default": False, "required": True}


# -- mail ---------------------------------------------------------------------------

def _mail(ctx: Ctx) -> dict:
    domain = ctx.options["mail_domain"]
    d = ctx.data
    env = {"SSL_TYPE": "letsencrypt", "ONE_DIR": "1", "PERMIT_DOCKER": "none", "SPOOF_PROTECTION": "1",
           "POSTMASTER_ADDRESS": f"postmaster@{domain}", "ENABLE_FAIL2BAN": "1", "ENABLE_CLAMAV": "0",
           "ENABLE_SPAMASSASSIN": "0", "ENABLE_RSPAMD": "0", "ENABLE_AMAVIS": "0", "ENABLE_OPENDKIM": "1",
           "ENABLE_OPENDMARC": "1", "ENABLE_POLICYD_SPF": "1"}
    return {"services": {"mailserver": _service(
        "ghcr.io/docker-mailserver/docker-mailserver:latest", ctx, hostname=ctx.domain, environment=env,
        cap_add=["NET_ADMIN"], stop_grace_period="1m",
        ports=[f"{ctx.ports[p]}:{c}" for p, c in (("smtp", 25), ("submissions", 465), ("submission", 587),
                                                  ("imaps", 993))],
        volumes=[f"{d}/mail-data:/var/mail", f"{d}/mail-state:/var/mail-state", f"{d}/mail-logs:/var/log/mail",
                 f"{d}/config:/tmp/docker-mailserver", *cert_mounts(ctx),
                 *(["/etc/localtime:/etc/localtime:ro"] if ctx.localtime else [])])}}


# -- SXN Mail: Postfix + Dovecot + Rspamd and its webmail / admin, one database ----------------

CONTAINER_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}$")
REF_RE = re.compile(r"^(?!-)(?!.*\.\.)[A-Za-z0-9._/-]{1,100}$")


def source_dir(data: str) -> str:
    """Where a template with a ``source`` repository is cloned: next to its data folder."""
    return f"{data.rsplit('/', 1)[0]}/src"


def _sxnmail_image(ctx: Ctx, part: str) -> str:
    return f"mas-{ctx.id}-{part}:local"


def _sxnmail(ctx: Ctx) -> dict:
    d, host = ctx.data, ctx.domain or "localhost"
    src = source_dir(d)
    live = f"/etc/letsencrypt/live/{host}"
    mail = _service(
        _sxnmail_image(ctx, "server"), ctx, build={"context": f"{src}/server"}, hostname=host, stop_grace_period="1m",
        cap_add=["NET_ADMIN"],  # fail2ban bans in the container's own firewall, nowhere else
        environment={"MAIL_HOSTNAME": host, "TLS_CERT": f"{live}/fullchain.pem", "TLS_KEY": f"{live}/privkey.pem",
                     "ADMIN_ADDRESS": ctx.options.get("admin", ""), "ADMIN_PASSWORD": ctx.secrets.get("admin_password", "")},
        ports=[f"{ctx.ports[p.name]}:{p.container}" for p in TEMPLATES["sxnmail"].ports],
        volumes=[f"{d}:/data", *cert_mounts(ctx)])
    # The webmail talks to the mail container over the stack's private network: TLS, not checked against
    # the public name (the certificate may still be the self-signed fallback while Let's Encrypt is pending).
    web = _service(
        _sxnmail_image(ctx, "web"), ctx, 3000, build={"context": src}, depends_on=["mail"],
        environment={"DATA_DIR": "/data", "MAIL_HOSTNAME": host, "IMAP_HOST": "mail", "IMAP_PORT": "993",
                     "IMAP_SECURITY": "tls", "SMTP_HOST": "mail", "SMTP_PORT": "465", "SMTP_SECURITY": "tls",
                     "MAIL_TLS_SERVERNAME": host, "MAIL_TLS_VERIFY": "false",
                     "SESSION_SECRET": ctx.secrets.get("session_secret", "")},
        volumes=[f"{d}:/data"])
    return {"services": {"mail": mail, "web": web}}


def _sxnmail_info(ctx: Ctx, host: Host, ip: str | None) -> dict:
    name = ctx.domain or "<server address>"
    return {"rows": [{"label": "Address", "value": f"https://{name}", "link": True},
                     {"label": "Administrator", "value": ctx.options.get("admin", ""), "copy": True},
                     {"label": "Password", "value": ctx.secrets.get("admin_password", ""), "secret": True},
                     {"label": "IMAP (mail apps)", "value": f"{name}:{ctx.ports.get('imaps', 993)} SSL", "copy": True},
                     {"label": "SMTP (mail apps)", "value": f"{name}:{ctx.ports.get('submissions', 465)} SSL", "copy": True}],
            "notes": [{"text": "Domains, mailboxes, shared mailboxes and the DNS records to create are managed on "
                               "https://{host}/admin.", "vars": {"host": name}},
                      {"text": "Ask your hosting provider for the reverse DNS (PTR) of {ip}: {host}. Without it, Gmail and "
                               "Outlook put your mail in spam.", "vars": {"ip": ip or "?", "host": name}}]}


def _sxnmail_after(mgr: "StackManager", app: dict, ctx: Ctx, rlog: ReleaseLog) -> None:
    mgr._wait(app, rlog, healthy=True)


def _poste_data(mgr: "StackManager", container: str) -> str:
    """Host folder mounted on /data in a poste.io container (the one named, or the only poste.io running)."""
    if container and not CONTAINER_RE.fullmatch(container):
        raise StackError("container: a Docker container name")
    if not container:
        res = mgr.host.run(["docker", "ps", "--filter", "ancestor=analogic/poste.io", "--format", "{{.Names}}"], timeout=30)
        names = [n for n in (res.stdout.split() if res is not None and res.ok else []) if n]
        if len(names) != 1:
            raise StackError(f"name the poste.io container ({len(names)} found)")
        container = names[0]
    res = mgr.host.run(["docker", "inspect", "--format", "{{json .Config.Image}} {{json .Mounts}}", container],
                       timeout=30)
    if res is None or not res.ok:
        raise StackError(f"no container named {container}")
    try:
        text = (res.stdout or "").strip()
        image, end = json.JSONDecoder().raw_decode(text)
        mounts = json.loads(text[end:])
    except (ValueError, IndexError):
        raise StackError(f"cannot read the container {container}") from None
    # Only a poste.io server: its data is copied into this mail server, so naming any other container (a database,
    # another site) must not copy that one's files.
    if not str(image).split("@")[0].split(":")[0].endswith("analogic/poste.io"):
        raise StackError(f"{container} is not a poste.io container (image {image})")
    for m in mounts or []:
        if m.get("Destination") == "/data" and m.get("Source"):
            return m["Source"]
    raise StackError(f"{container} has no /data folder")


def _sxnmail_inspect(mgr: "StackManager", app: dict, ctx: Ctx, values: dict) -> str:
    """Read-only look at a poste.io data folder: databases, password formats, mailboxes, DKIM keys, Sieve.
    The folder is mounted read-only in a throwaway container; nothing is written anywhere."""
    source = _poste_data(mgr, str(values.get("container") or "").strip())
    image = _sxnmail_image(ctx, "server")
    res = mgr.host.run(["docker", "run", "--rm", "--network", "none", "-v", f"{source}:/migrate:ro",
                        "--entrypoint", "/opt/sxnmail/migrate.sh", image, "inspect"], timeout=600)
    if res is None:
        raise StackError("Docker is not installed on this server")
    if not res.ok:
        raise StackError(f"inspection failed: {(res.stderr or res.stdout).strip()[-500:]}")
    return f"poste.io data: {source}\n{res.stdout[-20000:]}"


def _sxnmail_import(mgr: "StackManager", app: dict, ctx: Ctx, values: dict) -> str:
    """Import a poste.io server: domains, mailboxes with their password hashes, mail (Maildir copied as it is: flags,
    UIDs), DKIM keys with their current selector, redirections and Sieve filters. poste.io's folder is mounted
    read-only: nothing is ever written there. A mailbox that already holds mail is only copied again with
    ``replace`` (the last sync before switching over: the SXN mailbox becomes an exact copy of poste.io's)."""
    source = _poste_data(mgr, str(values.get("container") or "").strip())
    replace = values.get("replace") is True
    image = _sxnmail_image(ctx, "server")
    res = mgr.host.run(["docker", "run", "--rm", "--network", "none", "-v", f"{source}:/migrate:ro",
                        "-v", f"{ctx.data}:/data", "-e", "DATA_DIR=/data", "--entrypoint", "/opt/sxnmail/migrate.sh",
                        image, "apply", *(["--replace"] if replace else [])], timeout=3600)
    if res is None:
        raise StackError("Docker is not installed on this server")
    if not res.ok:
        raise StackError(f"import failed: {(res.stderr or res.stdout).strip()[-1500:]}")
    return f"poste.io data: {source}\n{res.stdout[-20000:]}"


def compare_migration(poste: str, sxn: str) -> str:
    """Report of ``migrate.sh verify`` (what poste.io has, read-only) against ``doveadm mailbox status -A``
    (what SXN Mail's Dovecot reads): messages and UIDVALIDITY per folder, password hashes."""
    theirs: dict[tuple[str, str], tuple[str, str]] = {}
    passwords: dict[str, str] = {}
    for line in poste.splitlines():
        parts = line.split("\t")
        if parts[0] == "FOLDER" and len(parts) == 5:
            theirs[(parts[1], parts[2])] = (parts[3], parts[4])
        elif parts[0] == "PASSWORD" and len(parts) == 3:
            passwords[parts[1]] = parts[2]
    ours: dict[tuple[str, str], tuple[str, str]] = {}
    for line in sxn.splitlines():
        parts = line.split("\t")
        if len(parts) == 4 and parts[2].isdigit():
            ours[(parts[0].lower(), parts[1])] = (parts[2], parts[3])
    if not theirs:
        raise StackError("nothing read from poste.io")
    gaps, same, total = [], 0, 0
    for (box, folder), (count, validity) in sorted(theirs.items()):
        total += int(count)
        mine = ours.get((box, folder))
        if mine is None:
            gaps.append(f"   {box} {folder}: {count} at poste.io, missing in SXN Mail")
        elif mine[0] != count or (validity != "-" and mine[1] != validity):
            gaps.append(f"   {box} {folder}: poste.io {count} (UIDVALIDITY {validity}), "
                        f"SXN Mail {mine[0]} (UIDVALIDITY {mine[1]})")
        else:
            same += 1
    boxes = sorted({b for b, _ in theirs})
    copied = sum(int(c) for (b, _), (c, _) in ours.items() if b in boxes)
    bad_pw = sorted(b for b, state in passwords.items() if state != "same")
    out = [f"Mailboxes: {len(boxes)}; folders identical: {same} of {len(theirs)}; "
           f"messages: poste.io {total}, SXN Mail {copied}"]
    out += ["Differences (new mail at poste.io since the import shows here):", *gaps] if gaps else \
        ["Every folder has the same messages and UIDVALIDITY (mail apps keep their cache)."]
    out.append(f"Password hashes identical to poste.io: {len(passwords) - len(bad_pw)} of {len(passwords)}"
               + (f"; different or missing: {', '.join(bad_pw)}" if bad_pw else ""))
    return "\n".join(out)


def _sxnmail_verify(mgr: "StackManager", app: dict, ctx: Ctx, values: dict) -> str:
    """Compare the imported mailboxes with poste.io's: poste.io read-only, SXN Mail through its own Dovecot."""
    source = _poste_data(mgr, str(values.get("container") or "").strip())
    res = mgr.host.run(["docker", "run", "--rm", "--network", "none", "-v", f"{source}:/migrate:ro",
                        "-v", f"{ctx.data}:/data:ro", "-e", "DATA_DIR=/data", "--entrypoint", "/opt/sxnmail/migrate.sh",
                        _sxnmail_image(ctx, "server"), "verify"], timeout=900)
    if res is None:
        raise StackError("Docker is not installed on this server")
    if not res.ok:
        raise StackError(f"reading poste.io failed: {(res.stderr or res.stdout).strip()[-500:]}")
    sxn = mgr.exec(app, "mail", ["doveadm", "-f", "tab", "mailbox", "status", "-A", "messages uidvalidity", "*"])
    return compare_migration(res.stdout, sxn)


MAIL_RE = re.compile(r"[A-Za-z0-9._+-]{1,64}@[A-Za-z0-9.-]{1,253}\.[A-Za-z]{2,63}")


def _sxnmail_add_alias(mgr: "StackManager", app: dict, ctx: Ctx, values: dict) -> str:
    """Redirect an address of a domain of the server to another address (added only, nothing replaced)."""
    source, target = (str(values.get(k) or "").strip() for k in ("source", "destination"))
    if not MAIL_RE.fullmatch(source) or not MAIL_RE.fullmatch(target):
        raise StackError("source and destination: email addresses")
    return mgr.exec(app, "mail", ["/opt/sxnmail/check.sh", "alias", source, target])


def _sxnmail_smtp_test(mgr: "StackManager", app: dict, ctx: Ctx, values: dict) -> str:
    """Hand a test message to Postfix inside the container (port 25): which folder it reaches, its DKIM signature."""
    to = str(values.get("to") or "").strip()
    if not MAIL_RE.fullmatch(to):
        raise StackError("to: an email address of this server")
    return mgr.exec(app, "mail", ["/opt/sxnmail/check.sh", "smtp", to])


def dkim_record(text: str) -> str | None:
    """``mail._domainkey IN TXT ( "v=DKIM1; …" "p=…" )`` → the TXT value."""
    value = "".join(re.findall(r'"([^"]*)"', text)).strip()
    return value or None


def _mail_info(ctx: Ctx, host: Host, ip: str | None) -> dict:
    domain, hostname = ctx.options["mail_domain"], ctx.domain
    dkim = None
    folder = f"{ctx.files}/config/opendkim/keys/{domain}"
    # The folder is the container's: a link it plants there must not make root read another file (an app's .env).
    for name in host.listdir_beneath(ctx.files, folder):
        if name.endswith(".txt"):
            dkim = dkim_record(host.read_beneath(ctx.files, f"{folder}/{name}") or "")
            break
    return {
        "rows": [
            {"label": "Mailbox", "value": f"{ctx.options['mailbox']}@{domain}", "copy": True},
            {"label": "Password", "value": ctx.secrets.get("mailbox_password", ""), "secret": True},
            {"label": "Incoming (IMAP)", "value": f"{hostname}:993 (SSL/TLS)", "copy": True},
            {"label": "Outgoing (SMTP)", "value": f"{hostname}:465 (SSL/TLS) or 587 (STARTTLS)", "copy": True},
        ],
        "dns": [
            {"type": "A", "name": hostname, "value": ip or "<server IP>"},
            {"type": "MX", "name": domain, "value": f"10 {hostname}"},
            {"type": "TXT", "name": domain, "value": "v=spf1 mx -all"},
            {"type": "TXT", "name": f"mail._domainkey.{domain}", "value": dkim or "(created at the first start)"},
            {"type": "TXT", "name": f"_dmarc.{domain}",
             "value": f"v=DMARC1; p=quarantine; rua=mailto:postmaster@{domain}"},
        ],
        "notes": [
            {"text": "Ask your hosting provider for the reverse DNS (PTR) of {ip}: {host}. Without it, Gmail and "
                     "Outlook put your mail in spam.", "vars": {"ip": ip or "?", "host": hostname}},
            {"text": "Many providers block outgoing port 25 on new servers: open a ticket if mail does not leave.",
             "vars": {}},
        ],
    }


def _mail_after(mgr: "StackManager", app: dict, ctx: Ctx, rlog: ReleaseLog) -> None:
    domain = ctx.options["mail_domain"]
    if not mgr.host.exists(f"{ctx.files}/config/postfix-accounts.cf"):
        address = f"{ctx.options['mailbox']}@{domain}"
        rlog.line(f"creating the mailbox {address}")
        mgr.exec(app, "mailserver", ["setup", "email", "add", address, ctx.secrets["mailbox_password"]], retries=20,
                 label="setup email add")
    if not mgr.host.is_dir(f"{ctx.files}/config/opendkim/keys/{domain}"):
        rlog.line("creating the DKIM key")
        mgr.exec(app, "mailserver", ["setup", "config", "dkim", "domain", domain], retries=5)
        mgr.compose(app, ["restart"], rlog)
    mgr._wait(app, rlog, timeout=300, healthy=True)
    rlog.line("checking that the mailbox accepts its password")
    _mail_ready(mgr, app, f"{ctx.options['mailbox']}@{domain}", ctx.secrets["mailbox_password"])


def _mail_ready(mgr: "StackManager", app: dict, address: str, password: str) -> None:
    """docker-mailserver picks up new accounts a few seconds later: wait until Dovecot accepts it."""
    mgr.exec(app, "mailserver", ["doveadm", "auth", "test", address, password], retries=30, label="doveadm auth test")


def _mail_add(mgr: "StackManager", app: dict, ctx: Ctx, values: dict) -> str:
    local = str(values.get("name", "")).strip().lower()
    if not MAILBOX_RE.fullmatch(local):
        raise StackError("mailbox name: letters, digits, . _ + -")
    password = secrets.token_urlsafe(12)
    address = f"{local}@{ctx.options['mail_domain']}"
    mgr.exec(app, "mailserver", ["setup", "email", "add", address, password], label="setup email add")
    _mail_ready(mgr, app, address, password)
    return f"{address} created. Password: {password}"


# -- websites -----------------------------------------------------------------------

def _uptime_kuma(ctx: Ctx) -> dict:
    return {"services": {"uptime-kuma": _service("louislam/uptime-kuma:1", ctx, 3001,
                                                 volumes=[f"{ctx.data}:/app/data"])}}


def _vaultwarden(ctx: Ctx) -> dict:
    env = {"DOMAIN": f"https://{ctx.domain}", "SIGNUPS_ALLOWED": "true" if ctx.options["signups"] else "false",
           "ADMIN_TOKEN": ctx.secrets["admin_token"]}
    return {"services": {"vaultwarden": _service("vaultwarden/server:latest", ctx, 80, environment=env,
                                                 volumes=[f"{ctx.data}:/data"])}}


def _n8n(ctx: Ctx) -> dict:
    env = {"N8N_HOST": ctx.domain, "N8N_PROTOCOL": "https", "N8N_PORT": "5678",
           "WEBHOOK_URL": f"https://{ctx.domain}/", "GENERIC_TIMEZONE": ctx.options["timezone"],
           "TZ": ctx.options["timezone"]}
    return {"services": {"n8n": _service("docker.n8n.io/n8nio/n8n:latest", ctx, 5678, environment=env,
                                         volumes=[f"{ctx.data}:/home/node/.n8n"])}}


def _gitea(ctx: Ctx) -> dict:
    env = {"USER_UID": "1000", "USER_GID": "1000", "GITEA__server__DOMAIN": ctx.domain,
           "GITEA__server__ROOT_URL": f"https://{ctx.domain}/", "GITEA__server__DISABLE_SSH": "true",
           "GITEA__service__DISABLE_REGISTRATION": "false" if ctx.options["signups"] else "true",
           # No install page open to the first visitor: the settings are these, the administrator is made by Mas.
           "GITEA__security__INSTALL_LOCK": "true"}
    return {"services": {"gitea": _service("gitea/gitea:latest", ctx, 3000, environment=env,
                                           volumes=[f"{ctx.data}:/data"])}}


GITEA_ADMIN = "gitea-admin"  # "admin" is a name Gitea reserves


def _gitea_after(mgr: "StackManager", app: dict, ctx: Ctx, rlog: ReleaseLog) -> None:
    """Create the administrator once: with the install page locked, no visitor can make themselves one."""
    listed = mgr.exec(app, "gitea", ["gitea", "admin", "user", "list", "--admin"], retries=20, user="git")
    if len([line for line in listed.splitlines() if line.strip()]) > 1:
        return  # an administrator exists (made here, or on the install page of an older service)
    rlog.line(f"creating the administrator {GITEA_ADMIN}")
    mgr.exec(app, "gitea", ["gitea", "admin", "user", "create", "--admin", "--username", GITEA_ADMIN,
                            "--email", f"{GITEA_ADMIN}@{ctx.domain}", "--must-change-password=false",
                            "--password", ctx.secrets["admin_password"]], retries=3, label="gitea admin user create",
             user="git")


SETUP_OPEN_NOTE = {"text": "Open the address now and create the first account: until then, anyone who opens it can "
                           "make themselves the owner.", "vars": {}}


def _gitlab(ctx: Ctx) -> dict:
    """GitLab CE behind Mas's nginx (TLS there), tuned to run in about 2.5 GB: Puma in single mode, a small Sidekiq,
    no bundled Prometheus, Grafana or registry. Git over SSH on the port chosen for it."""
    ssh = ctx.ports.get("ssh", 2222)
    config = "; ".join([
        f"external_url 'https://{ctx.domain}'",
        "nginx['listen_port'] = 80", "nginx['listen_https'] = false",
        "nginx['proxy_set_headers'] = {'X-Forwarded-Proto' => 'https', 'X-Forwarded-Ssl' => 'on'}",
        "letsencrypt['enable'] = false", f"gitlab_rails['gitlab_shell_ssh_port'] = {ssh}",
        f"gitlab_rails['initial_root_password'] = '{ctx.secrets['root_password']}'",
        f"gitlab_rails['gitlab_signup_enabled'] = {'true' if ctx.options.get('signups') else 'false'}",
        "puma['worker_processes'] = 0", "sidekiq['concurrency'] = 5",
        "prometheus_monitoring['enable'] = false", "gitlab_rails['usage_ping_enabled'] = false",
        "registry['enable'] = false", "gitlab_kas['enable'] = false",
        "gitlab_rails['env'] = {'MALLOC_CONF' => 'dirty_decay_ms:1000,muzzy_decay_ms:1000'}",
        "gitaly['env'] = {'MALLOC_CONF' => 'dirty_decay_ms:1000,muzzy_decay_ms:1000'}",
    ])
    d = ctx.data
    return {"services": {"gitlab": _service(
        "gitlab/gitlab-ce:latest", ctx, 80, hostname=ctx.domain, shm_size="256m", stop_grace_period="2m",
        environment={"GITLAB_OMNIBUS_CONFIG": config}, ports=[f"{ssh}:22"],
        volumes=[f"{d}/config:/etc/gitlab", f"{d}/logs:/var/log/gitlab", f"{d}/opt:/var/opt/gitlab"])}}


GITLAB_TOKEN_RE = re.compile(r"glpat-[A-Za-z0-9_-]{20,}")


def _gitlab_connect(mgr: "StackManager", app: dict, ctx: Ctx, values: dict) -> str:
    """Create an access token for Mas on this GitLab (as root, api scope, one year) and connect Mas with it."""
    from mas import gitlab as gitlab_mod
    from mas.envcrypt import load_fernet
    token = "glpat-" + secrets.token_urlsafe(24).replace("-", "a").replace("_", "b")[:24]
    ruby = ("u = User.find_by_username('root'); "
            "t = u.personal_access_tokens.create!(scopes: ['api'], name: 'mas', expires_at: 365.days.from_now); "
            f"t.set_token('{token}'); t.save!; puts 'ok'")
    out = mgr.exec(app, "gitlab", ["gitlab-rails", "runner", ruby], retries=3, label="gitlab-rails runner")
    if "ok" not in out:
        raise StackError("GitLab did not create the token: is it started? (the first start takes a few minutes)")
    gitlab_mod.save(mgr.db, load_fernet(mgr.host, mgr.config.secret_key_path), f"https://{ctx.domain}", token)
    mgr.db.audit("stacks", "gitlab-connect", True, service_id=app["id"], detail=f"https://{ctx.domain}")
    return f"Mas is connected to https://{ctx.domain}: its projects can be deployed and mirrored (Settings → GitLab)."


RUNNER_TOKEN_RE = re.compile(r"^glrt-[A-Za-z0-9_-]{10,200}$")
RUNNER_IMAGE_RE = re.compile(r"^[a-z0-9][a-z0-9._/:@-]{0,199}$")


def _gitlab_runner(ctx: Ctx) -> dict:
    """GitLab Runner with the Docker executor: each CI job runs in a throw-away container of the host's Docker."""
    return {"services": {"runner": _service(
        "gitlab/gitlab-runner:latest", ctx, volumes=[f"{ctx.data}/config:/etc/gitlab-runner",
                                                     "/var/run/docker.sock:/var/run/docker.sock"])}}


def _runner_register(mgr: "StackManager", app: dict, ctx: Ctx, values: dict) -> str:
    """Register the runner on the GitLab connected to Mas (or with a glrt- token pasted from GitLab), then set how many
    jobs run at once."""
    from mas import gitlab as gitlab_mod
    from mas.envcrypt import load_fernet
    cfg = gitlab_mod.load(mgr.db, load_fernet(mgr.host, mgr.config.secret_key_path))
    if cfg is None:
        raise StackError("connect a GitLab first (Settings → GitLab)")
    token = str(values.get("token") or "").strip()
    if token and not RUNNER_TOKEN_RE.fullmatch(token):
        raise StackError("a runner token starts with glrt- (GitLab → Admin → CI/CD → Runners → New instance runner)")
    if not token:
        try:
            token = gitlab_mod.GitLab(cfg["url"], cfg["token"]).create_runner(f"mas {app['id']}")
        except gitlab_mod.GitLabError as exc:
            raise StackError(f"GitLab refused to create the runner ({exc}): Mas's token is not an administrator's. "
                             "Create an instance runner in GitLab and paste its glrt- token here") from None
    image = ctx.options.get("image") or "alpine:latest"
    if not RUNNER_IMAGE_RE.fullmatch(image):
        raise StackError("default image: a Docker image name such as node:22 or alpine:latest")
    mgr.exec(app, "runner", ["gitlab-runner", "register", "--non-interactive", "--url", cfg["url"], "--token", token,
                             "--executor", "docker", "--docker-image", image, "--description", f"mas {app['id']}"])
    path = f"{ctx.files}/config/config.toml"
    text = mgr.host.read_beneath(ctx.files, path) or ""  # the container's folder: no link followed
    jobs = max(1, min(int(ctx.options.get("concurrent") or 1), 8))
    text = re.sub(r"(?m)^concurrent\s*=\s*\d+", f"concurrent = {jobs}", text) if "concurrent" in text else f"concurrent = {jobs}\n" + text
    try:
        mgr.host.write_beneath(ctx.files, path, text)
    except OSError as exc:
        raise StackError(f"cannot write config.toml: {exc.strerror or exc}") from None
    mgr.db.audit("stacks", "gitlab-runner", True, service_id=app["id"], detail=cfg["url"])
    return f"The runner is registered on {cfg['url']} and runs {jobs} job(s) at a time."


def _runner_after(mgr: "StackManager", app: dict, ctx: Ctx, rlog: ReleaseLog) -> None:
    if "[[runners]]" in (mgr.host.read_beneath(ctx.files, f"{ctx.files}/config/config.toml") or ""):
        return  # registered already
    try:
        rlog.line(_runner_register(mgr, app, ctx, {}))
    except StackError as exc:  # no admin token: the person registers it with the action
        rlog.line(f"not registered yet: {exc}")


def _web_info(rows: Callable[[Ctx], list[dict]] | None = None, notes: list[dict] | None = None):
    def info(ctx: Ctx, host: Host, ip: str | None) -> dict:
        return {"rows": [{"label": "Address", "value": f"https://{ctx.domain}", "link": True},
                         *(rows(ctx) if rows else [])], "notes": list(notes or [])}
    return info


ENV_MASK = "***"


# Options that put code into a service (Minecraft mods and plugins) or open it to the internet (the published ports
# and the kept folder of any image): an API token or a read-only account never changes them.
CODE_OPTIONS = ("urls", "modrinth", "modpack", "spiget", "public_ports", "volume")


def redact(text: str, values: set[str]) -> str:
    """``text`` with each secret value replaced by ***, longest first (a value inside another goes too)."""
    for value in sorted((v for v in values if len(v) >= 4), key=len, reverse=True):
        text = text.replace(value, ENV_MASK)
    return text


def mask_env_text(text: str) -> str:
    """``KEY=value`` lines with every value replaced by ***: what a read-only account or an API token sees."""
    out = []
    for line in str(text or "").splitlines():
        key, sep, _ = line.partition("=")
        out.append(f"{key}={ENV_MASK}" if sep and not line.strip().startswith("#") else line)
    return "\n".join(out)


def masked_options(options: dict) -> dict:
    """Stack options without the values of their free-form environment (passwords, API keys)."""
    return {k: mask_env_text(v) if k == "env" and isinstance(v, str) else v for k, v in (options or {}).items()}


def unmask_env_text(new: str, old: str) -> str:
    """A form sent back with *** keeps the stored value of that variable."""
    try:
        stored = dict(parse_env_lines(old or ""))
    except StackError:
        stored = {}
    out = []
    for line in str(new).splitlines():
        key, sep, value = line.partition("=")
        if sep and value.strip() == ENV_MASK and key.strip() in stored:
            line = f"{key.strip()}={stored[key.strip()]}"
        out.append(line)
    return "\n".join(out)


def parse_env_lines(text: str) -> list[tuple[str, str]]:
    out = []
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        key, sep, value = line.partition("=")
        if not sep or not ENV_KEY_RE.fullmatch(key.strip()):
            raise StackError(f"environment: {line[:40]!r} is not KEY=value")
        out.append((key.strip(), value.strip()))
    return out


def _custom(ctx: Ctx) -> dict:
    o = ctx.options
    ports = [s.strip() for s in o.get("public_ports", "").split(",") if s.strip()]
    volumes = [f"{ctx.data}:{o['volume']}"] if o.get("volume") else []
    extra = {"environment": dict(parse_env_lines(o.get("env", "")))} if o.get("env") else {}
    if volumes:
        extra["volumes"] = volumes
    return {"services": {"app": _service(o["image"], ctx, int(o.get("web_port") or 0) or None, ports=ports,
                                         **extra)}}


def _custom_info(ctx: Ctx, host: Host, ip: str | None) -> dict:
    rows = [{"label": "Address", "value": f"https://{ctx.domain}", "link": True}] if ctx.domain else []
    rows += [{"label": "Published port", "value": f"{ip or '<server IP>'}:{p}", "copy": True}
             for p in ctx.ports.values()]
    return {"rows": rows, "notes": []}


SIGNUPS = {"key": "signups", "label": "Anyone can create an account", "type": "boolean", "default": False,
           "help": "Create your own account first, then turn this off"}

TEMPLATES: dict[str, Template] = {t.id: t for t in (
    Template("minecraft", "Minecraft server (Java)", "games",
             "A Minecraft Java Edition server for you and your friends: Paper, Vanilla, Fabric or Forge.",
             _minecraft, image="itzg/minecraft-server",
             fields=[EULA,
                     {"key": "server_type", "label": "Server", "type": "select", "default": "PAPER",
                      "options": SERVER_TYPES,
                      "help": "Paper, Purpur, Folia, Spigot: plugins. Fabric, Quilt, Forge, NeoForge: mods. "
                              "Modrinth: a whole modpack."},
                     {"key": "version", "label": "Minecraft version", "type": "text", "default": "LATEST",
                      "max": 20, "help": "LATEST or a version such as 1.21.4"},
                     {"key": "memory", "label": "Memory", "type": "select", "default": "2G", "options": MEMORY},
                     *GAME_FIELDS,
                     {"key": "ops", "label": "Operators", "type": "text", "default": "", "max": 500,
                      "help": "Player names with every right, separated by commas"},
                     {"key": "seed", "label": "World seed", "type": "text", "default": "", "max": 60,
                      "help": "Only used when the world is created"},
                     {"key": "view_distance", "label": "View distance (chunks)", "type": "number", "default": 10,
                      "min": 3, "max": 32},
                     {"key": "modrinth", "label": "Mods and plugins from Modrinth", "type": "textarea",
                      "default": "", "max": 1000,
                      "help": "Project names (modrinth.com), separated by commas or lines: luckperms, "
                              "essentialsx, fabric-api, lithium. Downloaded and updated at each start."},
                     {"key": "spiget", "label": "Plugins from SpigotMC (resource numbers)", "type": "text",
                      "default": "", "max": 200,
                      "help": "The number at the end of a spigotmc.org resource link, separated by commas"},
                     {"key": "urls", "label": "Mods or plugins from a link", "type": "textarea", "default": "",
                      "max": 2000, "help": "Direct https links to .jar files, one per line"},
                     {"key": "modpack", "label": "Modrinth modpack", "type": "text", "default": "", "max": 120,
                      "help": "A modpack name or link from modrinth.com. Replaces the server type above."},
                     {"key": "env", "label": "Other settings", "type": "textarea", "default": "", "max": 3000,
                      "help": "KEY=value, one per line: any itzg/minecraft-server variable (RESOURCE_PACK, "
                              "SPAWN_PROTECTION, ALLOW_FLIGHT…)"}],
             ports=[Port("game", 25565, "tcp", "Players connect on")], secrets=("rcon",),
             ram=lambda o: int(str(o.get("memory") or "2G").rstrip("G")) * 1024 + 512, info=_game_info,
             actions={
                 "console": {"label": "Server console", "run": _mc_console,
                             "fields": [{"key": "command", "label": "Command", "type": "text", "max": 300,
                                         "help": "Without the /: say hello, op Steve, whitelist add Alex, list…"}]},
                 "files": {"label": "List mods and plugins", "run": _mc_files, "fields": []},
                 "add-file": {"label": "Add a mod or plugin", "run": _mc_add_file,
                              "fields": [{"key": "url", "label": "Link to the .jar file", "type": "text", "max": 500},
                                         {"key": "name", "label": "File name (optional)", "type": "text",
                                          "max": 120}]},
                 "remove-file": {"label": "Remove a mod or plugin", "run": _mc_remove_file,
                                 "fields": [{"key": "name", "label": "File name", "type": "text", "max": 120}]}}),
    Template("minecraft-bedrock", "Minecraft server (Bedrock)", "games",
             "For players on phones, consoles and Windows (Bedrock Edition).",
             _bedrock, image="itzg/minecraft-bedrock-server", fields=[EULA, *GAME_FIELDS],
             ports=[Port("game", 19132, "udp", "Players connect on")], ram=lambda o: 1024, info=_game_info),
    Template("mail", "Mail server", "mail",
             "Your own email addresses (contact@yourdomain…) read in any mail app: docker-mailserver, with "
             "anti-spoofing, DKIM, SPF and DMARC.",
             _mail, image="docker-mailserver", needs_domain=True, domain_label="Mail server address",
             fields=[{"key": "mail_domain", "label": "Email domain", "type": "text", "default": "",
                      "required": True, "max": 253, "help": "The part after @, for example example.com"},
                     {"key": "mailbox", "label": "First mailbox", "type": "text", "default": "contact",
                      "required": True, "max": 64, "help": "contact → contact@example.com"}],
             ports=[Port("smtp", 25, "tcp", "SMTP (receiving)", fixed=True),
                    Port("submissions", 465, "tcp", "SMTP SSL (sending)", fixed=True),
                    Port("submission", 587, "tcp", "SMTP STARTTLS (sending)", fixed=True),
                    Port("imaps", 993, "tcp", "IMAP SSL (reading)", fixed=True)],
             secrets=("mailbox_password",), ram=lambda o: 512, info=_mail_info, after=_mail_after,
             actions={"add-mailbox": {"label": "Add a mailbox", "run": _mail_add,
                                      "fields": [{"key": "name", "label": "Name before @", "type": "text"}]}}),
    Template("sxnmail", "SXN Mail", "mail",
             "A complete mail server with its own webmail and admin: Postfix, Dovecot and Rspamd, domains, "
             "mailboxes, aliases and mailboxes shared between people, each with their own password.",
             _sxnmail, image="", source="SyanCode/SXNMail", web=3000, needs_domain=True,
             domain_label="Mail server address",
             fields=[{"key": "admin", "label": "Administrator address", "type": "text", "default": "", "required": True,
                      "max": 254, "help": "The first mailbox, with access to the admin, for example you@example.com"},
                     {"key": "version", "label": "Version", "type": "text", "default": "main", "max": 100,
                      "help": "Branch, tag or commit of the SXNMail repository, built on this server"}],
             ports=[Port("smtp", 25, "tcp", "SMTP (receiving)"),
                    Port("submissions", 465, "tcp", "SMTP SSL (sending)"),
                    Port("submission", 587, "tcp", "SMTP STARTTLS (sending)"),
                    Port("imaps", 993, "tcp", "IMAP SSL (reading)"),
                    Port("sieve", 4190, "tcp", "ManageSieve (filters)")],
             secrets=("admin_password", "session_secret"), secret_lengths={"session_secret": 64}, ram=lambda o: 768, info=_sxnmail_info, after=_sxnmail_after,
             actions={"inspect-poste": {"label": "Inspect a poste.io server (read-only)", "run": _sxnmail_inspect,
                                        "fields": [{"key": "container", "label": "poste.io container (empty: found)",
                                                    "type": "text"}]},
                      "import-poste": {"label": "Import a poste.io server (poste.io is not changed)", "run": _sxnmail_import,
                                       "fields": [{"key": "container", "label": "poste.io container (empty: found)",
                                                   "type": "text"},
                                                  {"key": "replace", "label": "Copy again mailboxes that already hold mail",
                                                   "type": "boolean", "default": False,
                                                   "help": "Last sync before switching over: the mailboxes become exact "
                                                           "copies of poste.io's"}]},
                      "verify-poste": {"label": "Compare with poste.io (read-only)", "run": _sxnmail_verify,
                                       "fields": [{"key": "container", "label": "poste.io container (empty: found)",
                                                   "type": "text"}]},
                      "add-alias": {"label": "Redirect an address", "run": _sxnmail_add_alias,
                                    "fields": [{"key": "source", "label": "Address of this server", "type": "text"},
                                               {"key": "destination", "label": "Delivered to", "type": "text"}]},
                      "smtp-test": {"label": "Send a test message", "run": _sxnmail_smtp_test,
                                    "fields": [{"key": "to", "label": "To (a mailbox of this server)", "type": "text"}]}}),
    Template("uptime-kuma", "Uptime Kuma", "web",
             "Watches your sites and services and alerts you (email, Discord, Telegram…) when one is down.",
             _uptime_kuma, image="louislam/uptime-kuma", web=3001, needs_domain=True, ram=lambda o: 200,
             info=_web_info(notes=[SETUP_OPEN_NOTE])),
    Template("vaultwarden", "Vaultwarden", "web",
             "A password manager for you and your team, compatible with the Bitwarden apps.",
             _vaultwarden, image="vaultwarden/server", web=80, needs_domain=True, fields=[SIGNUPS],
             secrets=("admin_token",), ram=lambda o: 100,
             info=_web_info(lambda c: [{"label": "Admin page", "value": f"https://{c.domain}/admin", "link": True},
                                       {"label": "Admin token", "value": c.secrets.get("admin_token", ""),
                                        "secret": True}])),
    Template("n8n", "n8n", "web", "Automate tasks between your apps (like Zapier), with a visual editor.",
             _n8n, image="n8nio/n8n", web=5678, needs_domain=True, owner="1000:1000", ram=lambda o: 400,
             fields=[{"key": "timezone", "label": "Time zone", "type": "text", "default": "Europe/Paris", "max": 60}],
             info=_web_info(notes=[SETUP_OPEN_NOTE])),
    Template("gitea", "Gitea", "web", "Your own GitHub: Git repositories, issues and pull requests.",
             _gitea, image="gitea/gitea", web=3000, needs_domain=True, fields=[SIGNUPS], ram=lambda o: 250,
             secrets=("admin_password",), after=_gitea_after,
             info=_web_info(lambda c: [{"label": "User", "value": GITEA_ADMIN, "copy": True},
                                       {"label": "Password", "value": c.secrets.get("admin_password", ""),
                                        "secret": True}])),
    Template("gitlab", "GitLab", "web",
             "Your own GitLab: repositories, merge requests, CI. Mas deploys its projects, previews each merge "
             "request and can mirror your GitHub repositories into it. Needs about 3 GB of memory.",
             _gitlab, image="gitlab/gitlab-ce", web=80, needs_domain=True, fields=[SIGNUPS],
             ports=[Port("ssh", 22, "tcp", "Git over SSH")], secrets=("root_password",), ram=lambda o: 3072,
             info=_web_info(lambda c: [{"label": "User", "value": "root", "copy": True},
                                       {"label": "Password", "value": c.secrets.get("root_password", ""), "secret": True},
                                       {"label": "Git over SSH", "value": f"ssh://git@{c.domain}:{c.ports.get('ssh', 22)}",
                                        "copy": True}]),
             actions={"connect": {"label": "Connect Mas to this GitLab", "run": _gitlab_connect, "fields": []}}),
    Template("gitlab-runner", "GitLab Runner", "other",
             "Runs the CI pipelines of your GitLab on this server, each job in its own Docker container. Registered by "
             "itself on the GitLab connected to Mas.",
             _gitlab_runner, image="gitlab/gitlab-runner", ram=lambda o: 128 + 512 * int(o.get("concurrent") or 1),
             fields=[{"key": "concurrent", "label": "Jobs at the same time", "type": "number", "default": 1, "min": 1,
                      "max": 8, "help": "Each job is a container: more jobs, more memory and CPU"},
                     {"key": "image", "label": "Default image of the jobs", "type": "text", "default": "alpine:latest",
                      "max": 200, "help": "Used when .gitlab-ci.yml does not name one, for example node:22"}],
             after=_runner_after,
             actions={"register": {"label": "Register on GitLab", "run": _runner_register,
                                   "fields": [{"key": "token", "label": "Runner token (glrt-…, optional)", "type": "text",
                                               "max": 250, "help": "Only when Mas's GitLab token is not an administrator's"}]}}),
    Template("custom", "Any Docker image", "other",
             "Run an image from Docker Hub or another registry: its web port served on a domain and/or ports "
             "published as they are.",
             _custom, image="",
             fields=[{"key": "image", "label": "Image", "type": "text", "default": "", "required": True, "max": 200,
                      "help": "For example nginx:alpine or ghcr.io/owner/app:1.2"},
                     {"key": "web_port", "label": "Web port in the container (0: none)", "type": "number",
                      "default": 0, "min": 0, "max": 65535},
                     {"key": "public_ports", "label": "Published ports", "type": "text", "default": "", "max": 300,
                      "help": "host:container, comma separated, for example 25565:25565, 19132:19132/udp"},
                     {"key": "volume", "label": "Folder kept between updates (in the container)", "type": "text",
                      "default": "", "max": 200, "help": "For example /data"},
                     {"key": "env", "label": "Environment", "type": "textarea", "default": "", "max": 5000,
                      "help": "KEY=value, one per line"}],
             ram=lambda o: 256, info=_custom_info),
)}


def check_options(template: Template, raw: dict, previous: dict | None = None) -> dict:
    """Values of the template's fields, checked; unknown keys are dropped."""
    out = {}
    for f in template.fields:
        value = raw.get(f["key"], (previous or {}).get(f["key"], f.get("default")))
        label, kind = f["label"], f["type"]
        if kind == "boolean":
            value = bool(value)
            if f.get("required") and not value:
                raise StackError(f"{label}: required")
        elif kind == "number":
            if isinstance(value, bool) or not isinstance(value, (int, float)) or value != int(value):
                raise StackError(f"{label}: a whole number")
            value = int(value)
            if not f.get("min", value) <= value <= f.get("max", value):
                raise StackError(f"{label}: between {f.get('min')} and {f.get('max')}")
        elif kind == "select":
            if value not in f["options"]:
                raise StackError(f"{label}: one of {', '.join(f['options'])}")
        else:
            value = str(value or "").strip()
            if len(value) > f.get("max", 200) or (kind == "text" and not TEXT_RE.fullmatch(value)):
                raise StackError(f"{label}: too long or forbidden characters")
            if f.get("required") and not value:
                raise StackError(f"{label}: required")
        out[f["key"]] = value
    if template.id == "minecraft":
        for key in ("modrinth", "modpack"):
            if any(not SLUG_RE.fullmatch(w) and not URL_RE.fullmatch(w) for w in _words(out[key])):
                raise StackError(f"{key}: names from modrinth.com, separated by commas")
        if len(_words(out["modpack"])) > 1:
            raise StackError("Modrinth modpack: only one")
        if any(not w.isdigit() for w in _words(out["spiget"])):
            raise StackError("SpigotMC resources: numbers separated by commas")
        if any(not URL_RE.fullmatch(w) for w in _words(out["urls"])):
            raise StackError("Mods or plugins from a link: https:// links, one per line")
        parse_env_lines(out["env"])
    if template.id == "mail":
        out["mail_domain"], out["mailbox"] = out["mail_domain"].lower(), out["mailbox"].lower()
        if not DOMAIN_RE.fullmatch(out["mail_domain"]):
            raise StackError(f"Email domain: {out['mail_domain']} is not a domain")
        if not MAILBOX_RE.fullmatch(out["mailbox"]):
            raise StackError("First mailbox: letters, digits, . _ + -")
    if template.id == "sxnmail":
        out["admin"] = out["admin"].lower()
        local, _, dom = out["admin"].partition("@")
        if not MAILBOX_RE.fullmatch(local) or not DOMAIN_RE.fullmatch(dom):
            raise StackError(f"Administrator address: {out['admin']} is not an address")
        out["version"] = out["version"] or "main"
        if not REF_RE.fullmatch(out["version"]):
            raise StackError("Version: a branch, tag or commit such as main")
    if template.id == "custom":
        if not IMAGE_RE.fullmatch(out["image"]):
            raise StackError(f"Image: {out['image']!r} is not an image name")
        parse_env_lines(out["env"])
        for spec in (s.strip() for s in out["public_ports"].split(",") if s.strip()):
            m = PORT_SPEC_RE.fullmatch(spec)
            if not m or not 0 < int(m.group(1)) < 65536 or not 0 < int(m.group(2)) < 65536:
                raise StackError(f"Published ports: {spec!r} is not host:container")
        if out["volume"] and not re.fullmatch(r"/[A-Za-z0-9._/-]*", out["volume"]):
            raise StackError("Folder: an absolute path such as /data")
    return out


ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")


def compose_states(output: str) -> list[tuple[str, str, str]]:
    """(service, state, health) of each container in ``compose ps --format json``, whichever tool wrote it.

    Docker Compose writes one object per line, with Service, State and Health. podman-compose (``podman compose``
    on Fedora and RHEL) writes ``podman ps``: one array over many lines, the service in a label, the name in Names,
    the health only in Status ("Up 3 seconds (healthy)")."""
    text = (output or "").strip()
    try:
        parsed = [json.loads(text)] if text else []
    except ValueError:  # one object per line
        parsed = []
        for line in text.splitlines():
            try:
                parsed.append(json.loads(line))
            except ValueError:
                continue
    states = []
    for items in parsed:
        for c in items if isinstance(items, list) else [items]:
            if not isinstance(c, dict):
                continue
            labels = c.get("Labels") if isinstance(c.get("Labels"), dict) else {}
            names = c.get("Names") if isinstance(c.get("Names"), list) else []
            name = c.get("Service") or labels.get("com.docker.compose.service") or c.get("Name") or \
                (names[0] if names else "")
            health = c.get("Health") or ""
            if not health:
                found = re.search(r"\((healthy|unhealthy|starting|health: starting)\)", str(c.get("Status") or ""))
                health = (found.group(1).replace("health: ", "") if found else "")
            states.append((str(name), str(c.get("State") or "").lower(), str(health)))
    return states


class StackManager:
    def __init__(self, host: Host, config: Config, db: Database, deployer, opener=None) -> None:
        self.host, self.config, self.db, self.deployer = host, config, db, deployer
        self.opener = opener  # tests: fake registrar API
        self.root = str(PurePosixPath(config.apps_dir).parent / "stacks")
        deployer.mode_handlers["stack"] = self.deploy
        deployer.remove_handlers["stack"] = self.remove

    # -- state -------------------------------------------------------------------------

    @staticmethod
    def template_of(app: dict) -> tuple[Template, dict]:
        spec = json.loads(app.get("stack") or "{}")
        template = TEMPLATES.get(spec.get("template"))
        if template is None:
            raise StackError(f"unknown service template {spec.get('template')!r}")
        return template, spec

    def dir(self, app_id: str) -> str:
        return f"{self.root}/{app_id}"

    def ctx(self, app: dict) -> Ctx:
        _, spec = self.template_of(app)
        env = decrypt_env(load_fernet(self.host, self.config.secret_key_path), app["env"])
        files = f"{self.dir(app['id'])}/data"
        return Ctx(app["id"], spec.get("options", {}), env, str(self.host.real(files)), files, app["port"],
                   {k: int(v) for k, v in spec.get("ports", {}).items()}, app["domain"],
                   self.host.is_file("/etc/localtime"), self._cert(app["domain"]))

    def _cert(self, domain: str | None) -> str | None:
        """Its certificate folder, both halves present (a missing source would be made an empty folder by Docker, and
        certbot then refuses to create the certificate there)."""
        if not domain:
            return None
        find = getattr(self.deployer, "cert_folder", None)
        folder = find(domain) if find else (domain if self.host.exists(f"/etc/letsencrypt/live/{domain}/fullchain.pem")
                                            else None)
        if folder and self.host.is_dir(f"/etc/letsencrypt/archive/{folder}"):
            return folder
        return None

    def _cmd(self, app: dict, args: list[str]) -> list[str]:
        folder = self.dir(app["id"])
        # No --project-directory: compose takes the folder of the file anyway, and podman-compose (the provider of
        # `podman compose` on Fedora and RHEL) does not know the option, so every service failed there.
        return ["docker", "compose", "-p", f"mas-{app['id']}",
                "-f", str(self.host.real(f"{folder}/docker-compose.yml")), *args]

    def compose(self, app: dict, args: list[str], rlog: ReleaseLog | None = None, timeout: float = 900) -> str:
        lines: list[str] = []

        def out(line: str) -> None:
            line = ANSI.sub("", line)  # colours (podman-compose has no --no-color; compose colours a terminal only)
            lines.append(line)
            if rlog:
                rlog.line(line)
        rc = self.host.stream(self._cmd(app, args), out, timeout=timeout)
        if rc is None:
            raise StackError("Docker is not installed on this server (with its compose plugin)")
        if rc != 0:
            raise StackError(f"docker compose {args[0]} failed" + (f": {' '.join(lines)[-500:]}" if lines else ""))
        return "\n".join(lines)

    def exec(self, app: dict, service: str, args: list[str], retries: int = 1, label: str | None = None,
             user: str | None = None) -> str:
        """``label`` names the command in errors instead of its arguments (one holding a secret)."""
        argv = self._cmd(app, ["exec", "-T", *(["-u", user] if user else []), service, *args])
        last = ""
        for attempt in range(retries):
            res = self.host.run(argv, timeout=120)
            if res is not None and res.ok:
                return res.stdout
            last = (res.stderr or res.stdout).strip()[-300:] if res is not None else "docker missing"
            if attempt < retries - 1:
                time.sleep(3)
        # What failed may echo the command (podman-compose prints it whole on any error): no secret of it in the
        # error, the release log, the audit log or the history. The service's secrets, the value after --password
        # or --token, the last argument of a labelled command, and anything shaped like a GitLab token.
        hidden = set(self.secret_values(app))
        hidden |= {args[i + 1] for i, a in enumerate(args[:-1]) if a in SECRET_FLAGS}
        if label:
            hidden.add(args[-1])
        for value in sorted((v for v in hidden if v and len(v) >= 4), key=len, reverse=True):
            last = last.replace(value, "…")
        last = GITLAB_TOKEN_RE.sub("glpat-…", last)
        raise StackError(f"{label or ' '.join(args[:3])} failed: {last}")

    # -- creating ----------------------------------------------------------------------

    def _udp_ports(self) -> set[int]:
        res = self.host.run(["ss", "-ulnH"])
        found = set()
        for line in (res.stdout.splitlines() if res is not None and res.ok else []):
            parts = line.split()
            if len(parts) >= 4 and parts[3].rsplit(":", 1)[-1].isdigit():
                found.add(int(parts[3].rsplit(":", 1)[-1]))
        return found

    def _stack_ports(self) -> set[int]:
        return {int(v) for a in self.db.list_apps() if a["mode"] == "stack"
                for v in json.loads(a.get("stack") or "{}").get("ports", {}).values()}

    def check_ports(self, template: Template, wanted: dict, options: dict, own: set[int] = frozenset()) -> dict:
        busy = (used_ports(self.host, self.db) | self._udp_ports() | self._stack_ports()) - set(own)
        out: dict[str, int] = {}
        for p in template.ports:
            port = p.container if p.fixed else int(wanted.get(p.name) or p.container)
            if not 0 < port < 65536 or port in RESERVED_PORTS:
                raise StackError(f"{p.label or p.name}: port {port} cannot be used")
            if port in busy:
                raise StackError(f"port {port} is already used on this server")
            out[p.name] = port
        if template.id == "custom":
            for spec in (s.strip() for s in options.get("public_ports", "").split(",") if s.strip()):
                port = int(PORT_SPEC_RE.fullmatch(spec).group(1))
                if port in RESERVED_PORTS or port in busy:
                    raise StackError(f"port {port} is already used on this server")
                out[f"custom-{port}"] = port
        return out

    def create(self, template_id: str, app_id: str, options: dict, ports: dict, domain: str | None,
               actor: str) -> dict:
        template = TEMPLATES.get(template_id)
        if template is None:
            raise StackError(f"unknown service {template_id!r}")
        if not ID_RE.fullmatch(app_id):
            raise StackError("name: 2-24 characters, lowercase letters, digits and -, starting with a letter")
        from mas.deploy import RESERVED_APP_IDS, set_aside
        if app_id in RESERVED_APP_IDS:
            raise StackError(f"the name {app_id} is reserved by Mas")
        if self.db.get_app(app_id):
            raise StackError(f"{app_id} already exists")
        set_aside(self.host, self.dir(app_id))  # left by a service removed before Mas set them aside: never reused
        domain = (domain or "").strip().lower() or None
        if domain and not DOMAIN_RE.fullmatch(domain):
            raise StackError(f"invalid domain: {domain}")
        if template.needs_domain and not domain:
            raise StackError(f"{template.domain_label}: required")
        if domain and any(a["domain"] == domain for a in self.db.list_apps()):
            raise StackError(f"{domain} is already used by another app")
        checked = check_options(template, options)
        published = self.check_ports(template, ports, checked)
        web = template.web or (int(checked.get("web_port") or 0) if template.id == "custom" else None)
        port = allocate_port(self.host, self.config, self.db) if web else None
        env = {name: template.new_secret(name) for name in template.secrets}
        fernet = load_fernet(self.host, self.config.secret_key_path)
        self.db.create_app(app_id, name=template.name, repo="", branch="", installation_id=None, domain=domain,
                           type=(ServiceType.NODE if web else ServiceType.UNKNOWN).value, port=port, mode="stack",
                           env=encrypt_env(fernet, env) if env else None, auto_deploy=0,
                           stack=json.dumps({"template": template.id, "options": checked, "ports": published}))
        self.db.audit(actor, "stack-create", True, service_id=app_id,
                      detail=f"{template.id} → {domain or 'no domain'}")
        return {"id": app_id, "release_id": self.deployer.enqueue(app_id, "create", actor)}

    def update(self, app_id: str, options: dict, ports: dict, actor: str, domain: str | None = None,
               replace_service: str | None = None, masked: bool = False) -> int:
        """``masked``: the caller sees the environment as *** (an API token): it may not change the image the
        service runs, which keeps that environment and the data, nor make it take over a site."""
        app = self.db.get_app(app_id)
        template, spec = self.template_of(app)
        if isinstance(options.get("env"), str):
            options = {**options, "env": unmask_env_text(options["env"], (spec.get("options") or {}).get("env", ""))}
        checked = check_options(template, options, spec.get("options"))
        stored = spec.get("options") or {}
        if masked and template.id == "custom" and checked["image"] != stored.get("image"):
            raise StackError("the image of a service keeps its variables and data: change it from the dashboard")
        if masked and template.source and checked.get("version") != stored.get("version"):
            # the code built and run as the service, with its data, its secrets and the certificate it mounts
            raise StackError("the version of a service built from its source is changed from the dashboard")
        if masked and "env" in checked and checked["env"] != stored.get("env", checked["env"]):
            # a variable added next to the masked ones (NODE_OPTIONS, BROWSER...) could print them all in the logs
            raise StackError("the variables of a service are changed from the dashboard")
        for key in CODE_OPTIONS:
            if masked and checked.get(key, "") != stored.get(key, checked.get(key, "")):
                # a mod, a plugin or a modpack runs inside the service, with its secrets, and can print them
                raise StackError("the mods, plugins and published ports of a service are changed from the dashboard")
        if masked and (replace_service or "").strip():
            raise StackError("taking over a site is done from the dashboard")
        own = {int(v) for v in spec.get("ports", {}).values()}
        published = self.check_ports(template, {**spec.get("ports", {}), **ports}, checked, own)
        moved = self._new_domain(app, (domain or "").strip().lower() or None, (replace_service or "").strip() or None)
        self.db.update_app(app_id, stack=json.dumps({**spec, "options": checked, "ports": published}), **moved)
        detail = ", ".join(sorted(options)) or "ports"
        if moved:
            detail += f"; address {app['domain'] or 'none'} → {moved['domain']}"
            if moved.get("replaces"):
                detail += f" (replaces {replace_service})"
        self.db.audit(actor, "stack-edit", True, service_id=app_id, detail=detail)
        return self.deployer.enqueue(app_id, "manual", actor)

    def _new_domain(self, app: dict, domain: str | None, replace_service: str | None) -> dict:
        """Columns to change when a service moves to another address. With ``replace_service``, it takes over the
        names of a site nginx already serves (like an app replacing a site): that site keeps serving until the
        containers run, then leaves nginx in the same reload; if the service does not answer, it comes back."""
        from mas.deploy import domain_conflict, replacement_plan, vhost_paths

        others = [a for a in self.db.list_apps() if a["id"] != app["id"]]
        if replace_service:
            svc = self.deployer.find_service(replace_service)
            if svc is None:
                raise StackError(f"unknown service {replace_service}")
            try:
                name, aliases, files = replacement_plan(self.host, svc, others)
            except DeployError as exc:
                raise StackError(str(exc)) from None
            if domain and domain != name and domain not in aliases:
                raise StackError(f"{replace_service} serves {', '.join([name, *aliases])}, not {domain}")
            return {"domain": name, "aliases": json.dumps(aliases) if aliases else None,
                    "replaces": json.dumps({"service_id": replace_service, "files": files})}
        if not domain or domain == app["domain"]:
            return {}
        if not DOMAIN_RE.fullmatch(domain):
            raise StackError(f"invalid domain: {domain}")
        if any(domain in ([a["domain"]] if a.get("domain") else []) + json.loads(a.get("aliases") or "[]")
               for a in others):
            raise StackError(f"{domain} is already used by another app")
        served = domain_conflict(self.host, domain, set(vhost_paths(app["id"])))
        if served:
            raise StackError(f"{domain} is already served by nginx ({served}): name that site in replace_service "
                             "to take it over")
        return {"domain": domain, "aliases": None, "replaces": None}

    # -- deploying (Deployer hook) -------------------------------------------------------

    DOVECOT_MARK = "# Written by Mas: this server has no IPv6, so Dovecot listens on IPv4 only.\n"

    def _mail_ipv6(self, ctx: Ctx, rlog: ReleaseLog) -> None:
        """Without IPv6 (ipv6.disable=1, some VPS and containers) Dovecot's default ``listen = *, ::`` fails and
        nobody can read their mail. docker-mailserver adds config/dovecot.cf to Dovecot's configuration: Mas writes
        it then, and takes it back when IPv6 returns, never touching one the administrator wrote."""
        path = f"{ctx.data}/config/dovecot.cf"
        current = self.host.read_beneath(ctx.data, path)
        if current is not None and not current.startswith(self.DOVECOT_MARK):
            return  # the administrator's own
        try:
            if self.host.exists("/proc/net/if_inet6"):
                if current is not None:
                    self.host.remove_beneath(ctx.data, path)
            elif current != self.DOVECOT_MARK + "listen = *\n":
                rlog.line("no IPv6 on this server: Dovecot listens on IPv4 only")
                self.host.write_beneath(ctx.data, path, self.DOVECOT_MARK + "listen = *\n")
        except OSError as exc:
            raise DeployError(f"cannot write {path}: {exc.strerror or exc}") from None

    def deploy(self, app: dict, release: dict, rlog: ReleaseLog) -> None:
        import yaml  # pyyaml

        template, _ = self.template_of(app)
        app = self._missing_secrets(app, template)
        ctx = self.ctx(app)
        folder = self.dir(app["id"])
        paths = app_paths(self.config, app["id"])
        website = bool(app["port"])
        first = not self.host.exists(f"{folder}/docker-compose.yml")
        rlog.step(f"{template.name}: {app['id']}")
        if app["domain"]:  # the address answers and has its certificate before the service starts
            rlog.step(f"Preparing {app['domain']}")
            self._point_dns(app["domain"], rlog)
            if app.get("replaces"):  # the replaced site keeps serving: only the certificate is prepared
                if not self.deployer._has_cert(app["domain"]):
                    self.deployer._ensure_certificate(app, rlog)
            else:
                page = "deploying" if first or not website else None
                self.deployer._install_vhost(app, ServiceType.NODE, paths, rlog, page)
                if not self.deployer._has_cert(app["domain"]) and self.deployer._ensure_certificate(app, rlog):
                    self.deployer._install_vhost(app, ServiceType.NODE, paths, rlog, page)

        for d in (self.root, folder, ctx.files):
            self.host.makedirs(d)
        self.host.real(self.root).chmod(0o700)  # Docker mounts data as root: nobody else needs to look
        self.host.real(ctx.files).chmod(0o755)  # readable by images that do not run as root (nginx…)
        if template.owner:
            self.host.run(["chown", "-R", template.owner, ctx.data])
        content = (f"# Generated by Mas ({template.id}). Changes are overwritten on the next deploy.\n"
                   + yaml.safe_dump(literal_dollars(qualified_images(template.compose(ctx))), sort_keys=False))
        self.host.write_text(f"{folder}/docker-compose.yml", content, mode=0o600)
        if template.id == "mail":
            self._mail_ipv6(ctx, rlog)
        try:
            if template.source:
                self._fetch_source(template, ctx, rlog)
                rlog.step("Building the images on this server")
                self.compose(app, ["build", "--pull"], rlog, timeout=1800)
            else:
                rlog.step("Pulling the image")
                self.compose(app, ["pull"], rlog)
            rlog.step("Starting")
            self.compose(app, ["up", "-d", "--remove-orphans"], rlog)
            self._wait(app, rlog)
            if template.after:
                template.after(self, app, ctx, rlog)
        except StackError as exc:
            raise DeployError(str(exc)) from None
        if app["domain"] and app.get("replaces"):
            handed = self.deployer._hand_over(app, ServiceType.NODE, paths, rlog)  # one reload, no gap
            try:
                if website:
                    self.deployer._health(app, ServiceType.NODE, folder, rlog)
            except DeployError:
                self.deployer._give_back(app, handed, rlog)
                raise
            replaced = json.loads(app["replaces"])["service_id"]
            self.db.update_app(app["id"], replaces=None)
            app = {**app, "replaces": None}
            self.db.audit("deploy", "replace", True, replaced, detail=f"now served by {app['id']}")
            rlog.line(f"{replaced} is replaced by this service; its files stay where they were")
            if not website:
                self.deployer._install_vhost(app, ServiceType.NODE, paths, rlog, page="service")
            if self.deployer._ensure_certificate(app, rlog):  # retry if it failed while preparing
                self.deployer._install_vhost(app, ServiceType.NODE, paths, rlog,
                                             page=None if website else "service")
        elif app["domain"]:
            rlog.step("nginx")
            if website:
                self.deployer._install_vhost(app, ServiceType.NODE, paths, rlog)
                self.deployer._health(app, ServiceType.NODE, folder, rlog)
            else:
                self.deployer._install_vhost(app, ServiceType.NODE, paths, rlog, page="service")
        if template.info:
            for row in template.info(ctx, self.host, server_ips(self.db, self.config)[0]).get("rows", []):
                if not row.get("secret"):
                    rlog.line(f"{row['label']}: {row['value']}")
        self.deployer._mark_live(app, release["id"], None)

    def _point_dns(self, domain: str, rlog: ReleaseLog) -> None:
        """Like create_app: a name that does not point here yet, in a zone of a connected registrar, gets its
        A/AAAA records. Only added, never replaced (a name pointing elsewhere or a CNAME is left alone).
        Never blocking: without a registrar the human creates the records (stack_info, domain_status)."""
        from mas.dns import zone_index
        from mas.dnsproviders import DnsConflict, DnsError, point_domain

        ipv4, ipv6 = server_ips(self.db, self.config)
        if not ipv4 or ipv4 in self.deployer.resolver(domain):
            return
        try:
            index, _errors = zone_index(self.host, self.config, self.db, self.opener)
        except Exception as exc:  # noqa: BLE001 - a registrar that does not answer must not stop the deploy
            rlog.line(f"DNS: registrars not reachable ({exc}); create the records by hand")
            return
        zones = [z for z in index if domain == z or domain.endswith("." + z)]
        if not zones:
            rlog.line(f"DNS: no connected registrar manages {domain}: create its A record ({ipv4}) by hand")
            return
        zone = max(zones, key=len)
        provider = index[zone]
        try:
            result = point_domain(provider, zone, domain[: -len(zone)].rstrip("."), ipv4, ipv6, overwrite=False)
        except (DnsConflict, DnsError) as exc:
            rlog.line(f"DNS: {domain} left as it is at {provider.label}: {exc}")
            return
        rlog.line(f"DNS ({provider.label}): {'; '.join(result['changes']) or 'nothing to change'}")

    def _fetch_source(self, template: Template, ctx: Ctx, rlog: ReleaseLog) -> None:
        """Clone the template's repository at the "version" ref with a short-lived token of the GitHub App."""
        from mas.deploy import clone_env, clone_url

        ref = ctx.options.get("version") or "main"
        if not REF_RE.fullmatch(ref):
            raise StackError(f"invalid version: {ref}")
        gh = self.deployer.github()
        if gh is None:
            raise StackError("GitHub App not configured (Settings → GitHub)")
        try:
            installation = gh.installation_for(template.source)
        except Exception as exc:  # noqa: BLE001 - the App cannot see the repository
            raise StackError(f"the GitHub App cannot read {template.source}: {exc}") from None
        src = source_dir(ctx.files)
        real = str(self.host.real(src))
        rlog.step(f"Fetching {template.source}@{ref}")
        self.host.remove(src)
        env = clone_env(gh, gh.token(installation))
        url = clone_url(gh, template.source)
        run = self.deployer._cmd
        if run(rlog, ["git", "clone", "--depth", "1", "--branch", ref, url, real], env=env, timeout=600,
               check=False) != 0:  # a commit is not a branch or a tag: fetch it by its id
            if not re.fullmatch(r"[0-9a-f]{7,40}", ref):  # never another ref, such as a pull request's head
                raise StackError(f"{ref} is neither a branch nor a tag nor a commit of {template.source}")
            self.host.remove(src)
            run(rlog, ["git", "init", "-q", real], check=True)
            if run(rlog, ["git", "-C", real, "fetch", "--depth", "1", url, ref], env=env, timeout=600, check=False) != 0:
                raise StackError(f"could not fetch {template.source}@{ref}")
            run(rlog, ["git", "-C", real, "checkout", "-q", "FETCH_HEAD"], check=True)
        head = self.host.run(["git", "-C", real, "rev-parse", "--short", "HEAD"])
        rlog.line(f"{template.source} at {head.stdout.strip() if head is not None and head.ok else ref}")

    def _missing_secrets(self, app: dict, template: Template) -> dict:
        """A service created before its template needed a secret (Minecraft's RCON password) gets it now; one
        shorter than the template now asks for (SXN Mail's session key: 32 characters at least) is replaced."""
        fernet = load_fernet(self.host, self.config.secret_key_path)
        env = decrypt_env(fernet, app["env"])
        missing = [n for n in template.secrets
                   if n not in env or len(env[n]) < template.secret_lengths.get(n, 0)]
        if not missing:
            return app
        env.update({n: template.new_secret(n) for n in missing})
        self.db.update_app(app["id"], env=encrypt_env(fernet, env))
        return self.db.get_app(app["id"])

    def states(self, app: dict) -> list[tuple[str, str, str]]:
        """(service, state, health) of every container of the service, stopped ones included."""
        res = self.host.run(self._cmd(app, ["ps", "--all", "--format", "json"]), timeout=30)
        if res is not None and not res.ok:  # podman-compose has no --all: its ps lists stopped containers anyway
            res = self.host.run(self._cmd(app, ["ps", "--format", "json"]), timeout=30)
        return compose_states(res.stdout if res is not None and res.ok else "")

    def _wait(self, app: dict, rlog: ReleaseLog, timeout: float = 180, healthy: bool = False) -> None:
        """Every container running; with ``healthy``, its health check passed too (a check still
        starting is fine otherwise: some images need their setup first)."""
        rlog.step("Waiting for the containers")
        deadline = time.monotonic() + timeout
        while True:
            states = self.states(app)
            ok = ("", "healthy") if healthy else ("", "healthy", "starting")
            if states and all(s == "running" and h in ok for _, s, h in states):
                rlog.line(", ".join(f"{n}: running" for n, _, _ in states))
                return
            dead = [n for n, s, _ in states if s in ("exited", "dead")]
            if dead:
                logs = redact(self.compose(app, ["logs", "--tail", "40"]), self.secret_values(app))
                raise DeployError(f"{', '.join(dead)} stopped right after starting:\n{logs[-1500:]}")
            if time.monotonic() >= deadline:
                raise DeployError("the containers did not start in time: "
                                  + (", ".join(f"{n} {s} {h}".strip() for n, s, h in states) or "none"))
            time.sleep(3)

    def remove(self, app: dict, purge: bool) -> list[str]:
        done = []
        if self.host.exists(f"{self.dir(app['id'])}/docker-compose.yml"):
            try:
                self.compose(app, ["down", "--remove-orphans"], timeout=300)
                done.append("containers removed")
            except StackError as exc:
                done.append(f"warning: {exc}")
        if purge:
            self.host.remove(self.dir(app["id"]))
            done.append(f"removed {self.dir(app['id'])} (data included)")
        else:
            from mas.deploy import set_aside
            aside = set_aside(self.host, self.dir(app["id"]))
            if aside:
                done.append(f"its data is kept in {aside}")
        return done

    # -- dashboard -----------------------------------------------------------------------

    def info(self, app_id: str) -> dict:
        app = self.db.get_app(app_id)
        template, spec = self.template_of(app)
        details = template.info(self.ctx(app), self.host, server_ips(self.db, self.config)[0]) \
            if template.info else {}
        return {"template": template.public(), "options": spec.get("options", {}), "ports": spec.get("ports", {}),
                "folder": self.dir(app_id), "rows": [], "dns": [], "notes": [], **details}

    def control(self, app_id: str, op: str) -> str:
        if op not in ("start", "stop", "restart"):
            raise StackError("unknown action")
        return self.compose(self.db.get_app(app_id), [op], timeout=300)

    def secret_values(self, app: dict) -> set[str]:
        """The generated secrets and the free-form variables of a service: never shown in its logs."""
        try:
            ctx = self.ctx(app)
            env = dict(parse_env_lines(str((ctx.options or {}).get("env") or "")))
        except (StackError, KeyError, ValueError):
            return set()
        return {str(v) for v in [*ctx.secrets.values(), *env.values()] if v}

    def logs(self, app_id: str, lines: int = 200) -> str:
        app = self.db.get_app(app_id)
        # a plugin, an image or a misconfigured service may print its environment: the logs reach read-only
        # accounts and API tokens, which never see the variables themselves
        return redact(self.compose(app, ["logs", "--tail", str(lines)], timeout=60),
                      self.secret_values(app))

    def action(self, app_id: str, action: str, values: dict) -> str:
        app = self.db.get_app(app_id)
        template, _ = self.template_of(app)
        if action not in template.actions:
            raise StackError("unknown action")
        return template.actions[action]["run"](self, app, self.ctx(app), values)


# -- dashboard texts ---------------------------------------------------------------------


def ui_texts() -> list[str]:
    """Every English text the catalog shows, for web/lib/stackTexts.ts (translations)."""
    out: list[str] = []
    for t in TEMPLATES.values():
        out += [t.name, t.description, t.domain_label]
        for f in t.fields + [f for a in t.actions.values() for f in a.get("fields", [])]:
            out += [f["label"], f.get("help", "")]
        out += [p.label for p in t.ports] + [a["label"] for a in t.actions.values()]
        if t.info:
            options = {f["key"]: f.get("default") or "x" for f in t.fields}
            sample = Ctx("x", options, {}, "/x", "/x", None, {p.name: p.container for p in t.ports}, "example.com")
            info = t.info(sample, _NoFiles(), None)
            out += [r["label"] for r in info.get("rows", [])] + [n["text"] for n in info.get("notes", [])]
    return list(dict.fromkeys(x for x in out if x))


class _NoFiles:
    """Host stand-in for ui_texts(): no file exists."""

    def is_dir(self, path: str) -> bool:
        return False

    def exists(self, path: str) -> bool:
        return False

    def listdir_beneath(self, base: str, path: str) -> list[str]:
        return []


if __name__ == "__main__":  # python -m mas.stacks > web/lib/stackTexts.ts
    print("// Generated by `python -m mas.stacks > web/lib/stackTexts.ts`: the texts of the service catalog,\n"
          "// sent by the API in English, listed here so they get translated. Do not edit by hand.\n"
          'import { msg } from "@/lib/i18n";\n\nexport const STACK_TEXTS = [')
    for text in ui_texts():
        print(f"  msg({json.dumps(text, ensure_ascii=False)}),")
    print("];")
