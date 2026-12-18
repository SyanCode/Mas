"""Routes of HAProxy and Traefik, read from their configuration (and from container labels), as the nginx collector
does for nginx. Read-only.

- HAProxy: ``/etc/haproxy/haproxy.cfg`` (and ``conf.d/*.cfg``): a frontend's ``acl … hdr(host) -i <domains>`` with
  its ``use_backend … if <acl>`` gives the domains of a backend, its first ``server`` the app behind them.
- Traefik, file provider: ``/etc/traefik/**/*.yml|yaml|toml``, ``http.routers.<r>.rule: Host(`a`)`` with the
  ``loadBalancer.servers[0].url`` of its service.
- Traefik and caddy-docker-proxy labels on containers (``traefik.http.routers.<r>.rule=Host(`a`)``, ``caddy=a``)
  give the domains of the container itself: see :func:`label_domains`.

Each route becomes an ``NginxSite`` with ``server`` set to "haproxy" or "traefik", so the correlator turns it into
the service of the app behind it.
"""

from __future__ import annotations

import re
import tomllib

from mas.collectors import ScanContext
from mas.collectors.nginx import NginxSite, Route, parse_target

HAPROXY_MAIN = "/etc/haproxy/haproxy.cfg"
TRAEFIK_DIRS = ("/etc/traefik",)
MAX_FILES = 100
_HOST_RULE = re.compile(r"Host(?:SNI)?\(\s*([^)]*)\)")
_QUOTED = re.compile(r"[`\"']([^`\"']+)[`\"']")
_DOMAIN = re.compile(r"^(?=.{1,253}$)(?:\*\.)?[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+$")


def _domains(values) -> list[str]:
    out = []
    for v in values:
        v = v.strip().lower().rstrip(".")
        if _DOMAIN.fullmatch(v) and not v.startswith("*."):
            out.append(v)
    return list(dict.fromkeys(out))


def rule_domains(rule: str) -> list[str]:
    """Domains of a Traefik rule: ``Host(`a.com`) || Host(`b.com`, `c.com`)``."""
    found = []
    for m in _HOST_RULE.finditer(rule or ""):
        found += _QUOTED.findall(m.group(1))
    return _domains(found)


def label_domains(labels: dict[str, str]) -> list[str]:
    """Domains a container announces to Traefik or caddy-docker-proxy through its labels."""
    if not labels:
        return []
    found: list[str] = []
    if labels.get("traefik.enable", "true").lower() != "false":
        for key, value in sorted(labels.items()):
            if key.startswith("traefik.http.routers.") and key.endswith(".rule"):
                found += rule_domains(value)
    for key, value in sorted(labels.items()):
        if key == "caddy" or re.fullmatch(r"caddy_\d+", key):
            found += _domains(re.split(r"[\s,]+", re.sub(r"^https?://", "", value or "")))
    return list(dict.fromkeys(found))


# -- HAProxy ---------------------------------------------------------------------------------------------------


def _sections(text: str) -> list[tuple[str, str, list[list[str]]]]:
    """(kind, name, lines as words) of a haproxy configuration."""
    out: list[tuple[str, str, list[list[str]]]] = []
    for raw in text.splitlines():
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        words = line.split()
        if words[0] in ("global", "defaults", "frontend", "backend", "listen", "resolvers", "userlist", "peers",
                        "cache", "program", "http-errors", "ring", "mailers"):
            out.append((words[0], words[1] if len(words) > 1 else "", []))
        elif out:
            out[-1][2].append(words)
    return out


_HOST_FETCH = re.compile(r"^(?:req\.)?hdr(?:_dom|_end|_beg|_reg)?\((?:host|Host)\)$|^req\.ssl_sni$|^ssl_fc_sni$")


def _acl_values(words: list[str]) -> list[str]:
    """Values of an ``acl`` (or inline condition) that tests the Host header or the SNI."""
    if not words or not _HOST_FETCH.match(words[0]):
        return []
    return [w for w in words[1:] if not w.startswith("-") and w not in ("dom", "str", "end", "beg", "}")]


def parse_haproxy(files: list[tuple[str, str]]) -> list[NginxSite]:
    sections = [s for _, text in files for s in _sections(text)]
    path_of = {}
    for path, text in files:
        for kind, name, _ in _sections(text):
            path_of.setdefault((kind, name), path)
    servers: dict[str, str] = {}
    for kind, name, lines in sections:
        if kind in ("backend", "listen"):
            for words in lines:
                if words[0] == "server" and len(words) >= 3:
                    servers.setdefault(name, words[2])
                    break
    sites: list[NginxSite] = []
    for kind, name, lines in sections:
        if kind not in ("frontend", "listen"):
            continue
        ports, ssl, acls, uses, default = [], False, {}, [], None
        cert = None
        for words in lines:
            key = words[0]
            if key == "bind" and len(words) > 1:
                port = words[1].rsplit(":", 1)[-1]
                if port.isdigit():
                    ports.append(int(port))
                if "ssl" in words:
                    ssl = True
                    if "crt" in words and words.index("crt") + 1 < len(words):
                        cert = words[words.index("crt") + 1]
            elif key == "acl" and len(words) >= 3:
                acls.setdefault(words[1], []).extend(_acl_values(words[2:]))
            elif key == "use_backend" and len(words) >= 2:
                cond = words[2:]
                values: list[str] = []
                if cond and cond[0] == "if":
                    rest = cond[1:]
                    if rest and rest[0] == "{":
                        values += _acl_values(rest[1:])
                    else:
                        for word in rest:
                            if not word.startswith("!"):
                                values += acls.get(word, [])
                uses.append((words[1], values))
            elif key == "default_backend" and len(words) >= 2:
                default = words[1]
        entries = [(b, v, True) for b, v in uses]  # use_backend: a site only when it names hosts
        if kind == "listen" and name in servers:
            entries.append((name, [], False))
        if default:
            entries.append((default, [], False))
        file = path_of.get((kind, name), HAPROXY_MAIN)
        for backend, values, needs_names in entries:
            names = _domains(values)
            if backend not in servers or (needs_names and not names):
                continue
            site = NginxSite(names=names, files=[file], ports=sorted(set(ports)) or [80], ssl=ssl,
                             ssl_certificate=cert if cert and cert.endswith((".pem", ".crt")) else None,
                             server="haproxy")
            site.proxy.append(Route("/", parse_target(servers[backend], {}, 80)))
            sites.append(site)
    # One site per backend and set of names (a default_backend also named by use_backend is the same app).
    out: dict[tuple, NginxSite] = {}
    for s in sites:
        key = (s.proxy[0].target.raw, tuple(s.names))
        out.setdefault(key, s)
    named = {s.proxy[0].target.raw for s in out.values() if s.names}
    return [s for s in out.values() if s.names or s.proxy[0].target.raw not in named]


def collect_haproxy(ctx: ScanContext) -> list[NginxSite]:
    files = []
    for path in [HAPROXY_MAIN, *ctx.host.glob("/etc/haproxy/conf.d/*.cfg")][:MAX_FILES]:
        text = ctx.host.read_text(path)
        if text is not None:
            files.append((path, text))
    if not files:
        return []
    return parse_haproxy(files)


# -- Traefik (file provider) -----------------------------------------------------------------------------------


def _load(path: str, text: str) -> dict:
    try:
        if path.endswith(".toml"):
            return tomllib.loads(text)
        import yaml
        data = yaml.safe_load(text)
        return data if isinstance(data, dict) else {}
    except Exception:  # a broken file of Traefik must not break the scan
        return {}


def parse_traefik(files: list[tuple[str, str]]) -> list[NginxSite]:
    sites = []
    for path, text in files:
        http = (_load(path, text) or {}).get("http") or {}
        if not isinstance(http, dict):
            continue
        routers, services = http.get("routers") or {}, http.get("services") or {}
        if not isinstance(routers, dict) or not isinstance(services, dict):
            continue
        for router in routers.values():
            if not isinstance(router, dict):
                continue
            names = rule_domains(str(router.get("rule") or ""))
            service = services.get(str(router.get("service") or "").split("@")[0]) or {}
            servers = ((service.get("loadBalancer") or {}).get("servers") or []) if isinstance(service, dict) else []
            url = servers[0].get("url") if servers and isinstance(servers[0], dict) else None
            if not names or not isinstance(url, str):
                continue
            tls = router.get("tls") is not None
            site = NginxSite(names=names, files=[path], ports=[443 if tls else 80], ssl=tls, server="traefik")
            site.proxy.append(Route("/", parse_target(url, {}, 80)))
            sites.append(site)
    return sites


def collect_traefik(ctx: ScanContext) -> list[NginxSite]:
    paths: list[str] = []
    for base in TRAEFIK_DIRS:
        for pattern in ("*.yml", "*.yaml", "*.toml", "*/*.yml", "*/*.yaml", "*/*.toml"):
            paths += ctx.host.glob(f"{base}/{pattern}")
    files = []
    for path in sorted(set(paths))[:MAX_FILES]:
        text = ctx.host.read_text(path, 1024 * 1024)
        if text:
            files.append((path, text))
    return parse_traefik(files)
