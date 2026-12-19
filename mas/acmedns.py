"""Wildcard certificates (``*.example.com``) through the DNS-01 challenge, with the DNS provider connected in Mas.

``mas cert wildcard example.com`` asks certbot for ``*.example.com`` and ``example.com`` under the name ``mas-wildcard-example.com``;
certbot calls ``mas acme-dns auth`` / ``cleanup`` (manual hooks it keeps in the renewal file, so renewals need no one).
The auth hook writes the TXT record ``_acme-challenge.example.com`` through the provider that hosts the zone, then
waits ``acme_dns_wait`` seconds (config.toml, ``[deploy]``) for the provider's name servers to have it.

Nothing is ever deleted at the provider (the OVH token Mas asks for has no delete right): a TXT record already
there is given the new value, a new one is made only when none can be reused. The values written during a run
are noted in ``STATE`` so that two challenges of one run never overwrite each other.

Apps then use the wildcard certificate for every name it covers (the domain and one label under it: the previews
``pr12.example.com``…) instead of asking Let's Encrypt for one each (50 a week per domain at most).
"""

from __future__ import annotations

import json
import os
import re
import sys
import time
from pathlib import Path

from mas.config import Config
from mas.host import Host

PREFIX = "mas-wildcard-"
STATE = "/run/mas/acme-dns.json"
STATE_TTL = 3600
DOMAIN_RE = re.compile(r"^(?=.{1,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z][a-z0-9-]{1,62}$")
VALIDATION_RE = re.compile(r"^[A-Za-z0-9_-]{20,128}$")  # base64url of a SHA-256


class AcmeDnsError(Exception):
    pass


def cert_name(domain: str) -> str:
    return PREFIX + domain


def mas_command() -> str:
    """The ``mas`` of this installation, for certbot to call at every renewal."""
    beside = Path(sys.executable).with_name("mas")
    return str(beside) if beside.exists() else "mas"


def certbot_argv(host: Host, config: Config, domain: str) -> list[str]:
    from mas.acme import certbot_options
    domain = domain.strip().lower().removeprefix("*.")
    if not DOMAIN_RE.fullmatch(domain):
        raise AcmeDnsError(f"invalid domain: {domain}")
    contact = ["-m", config.letsencrypt_email] if config.letsencrypt_email else ["--register-unsafely-without-email"]
    mas = mas_command()
    return ["certbot", "certonly", "--manual", "--preferred-challenges", "dns", "--non-interactive", "--agree-tos",
            *contact, *certbot_options(host, config), "--manual-auth-hook", f"{mas} acme-dns auth",
            "--manual-cleanup-hook", f"{mas} acme-dns cleanup", "--cert-name", cert_name(domain),
            "-d", f"*.{domain}", "-d", domain]


def zone_of(name: str, zones: list[str]) -> str | None:
    """The longest zone that ``name`` is in."""
    found = [z for z in zones if name == z or name.endswith("." + z)]
    return max(found, key=len) if found else None


def _state(host: Host) -> dict:
    try:
        data = json.loads(host.read_text(STATE, follow=False) or "{}")
    except ValueError:
        return {}
    now = time.time()
    return {k: v for k, v in data.items() if isinstance(v, dict) and now - float(v.get("at", 0)) < STATE_TTL} \
        if isinstance(data, dict) else {}


def _save(host: Host, state: dict) -> None:
    host.makedirs("/run/mas", mode=0o700)
    host.write_text(STATE, json.dumps(state), mode=0o600)


def _challenge(env: dict) -> tuple[str, str]:
    domain = (env.get("CERTBOT_DOMAIN") or "").strip().lower().removeprefix("*.")
    validation = (env.get("CERTBOT_VALIDATION") or "").strip()
    if not DOMAIN_RE.fullmatch(domain) or not VALIDATION_RE.fullmatch(validation):
        raise AcmeDnsError("run by certbot only (CERTBOT_DOMAIN and CERTBOT_VALIDATION)")
    return domain, validation


def auth(host: Host, config: Config, db, env: dict | None = None, opener=None, sleep=time.sleep) -> str:
    """Write the challenge's TXT record; returns its name."""
    from mas.dns import zone_index
    from mas.dnsproviders import DnsError
    domain, validation = _challenge(env if env is not None else dict(os.environ))
    name = f"_acme-challenge.{domain}"
    index, errors = zone_index(host, config, db, opener)
    zone = zone_of(name, list(index))
    if zone is None:
        raise AcmeDnsError(f"no DNS provider connected in Mas hosts {domain}"
                           + (f" ({'; '.join(errors)})" if errors else ""))
    provider, sub = index[zone], name[: -len(zone) - 1]
    state = _state(host)
    mine = state.get(name, {}).get("values", [])
    # Values Mas wrote at this name before (kept across reboots): only those records are reused. A TXT written by
    # another tool (another ACME client, a check by hand) is left as it is, or its validation would fail.
    written_key = f"acme-dns:written:{name}"
    try:
        written = [v for v in json.loads(db.get_setting(written_key) or "[]") if isinstance(v, str)] if db else []
    except ValueError:
        written = []
    try:
        records = provider.records(zone, sub, ("TXT",))
        if not any(r["target"] == validation for r in records):
            free = next((r for r in records if r["target"] in written and r["target"] not in mine), None)
            if free is not None:
                provider.update(zone, sub, free, validation)
            else:
                provider.create(zone, sub, "TXT", validation)
            provider.commit(zone)
    except DnsError as exc:
        raise AcmeDnsError(f"{provider.label}: {exc}") from None
    if db is not None:
        db.set_setting(written_key, json.dumps([*[v for v in written if v != validation], validation][-20:]))
    state[name] = {"values": [*mine, validation], "at": time.time()}
    _save(host, state)
    sleep(max(0, int(config.acme_dns_wait)))
    return name


def cleanup(host: Host, env: dict | None = None) -> None:
    """The value is no longer needed: the record stays at the provider (reused next time)."""
    domain, validation = _challenge(env if env is not None else dict(os.environ))
    name = f"_acme-challenge.{domain}"
    state = _state(host)
    values = [v for v in state.get(name, {}).get("values", []) if v != validation]
    if values:
        state[name]["values"] = values
    else:
        state.pop(name, None)
    _save(host, state)


def wildcards(host: Host) -> dict[str, str]:
    """Wildcard lineages of Mas: domain -> certificate folder name."""
    out = {}
    for path in host.glob(f"/etc/letsencrypt/live/{PREFIX}*"):
        name = path.rsplit("/", 1)[-1]
        if host.exists(f"{path}/fullchain.pem"):
            out[name[len(PREFIX):]] = name
    return out


def covering(host: Host, names: list[str]) -> str | None:
    """The wildcard certificate (folder name) that covers every one of ``names``, if Mas has one."""
    found = wildcards(host)
    for domain, folder in found.items():
        if all(n == domain or (n.count(".") == domain.count(".") + 1 and n.endswith("." + domain)) for n in names):
            return folder
    return None


def issue(host: Host, config: Config, domain: str) -> tuple[bool, str]:
    """Run certbot for ``*.domain`` (as a unit of PID 1 on systemd: inside mas.service most of /etc is read-only)."""
    argv = certbot_argv(host, config, domain)
    if host.run(["systemctl", "is-system-running"]) is not None:
        argv = ["systemd-run", "--quiet", "--wait", "--pipe", "--collect", "--unit",
                f"mas-certbot-wildcard-{int(time.time())}", *argv]
    result = host.run(argv, timeout=max(0, int(config.acme_dns_wait)) * 4 + 600)
    out = ((result.stdout or "") + (result.stderr or "")).strip() if result else "certbot not found"
    return bool(result and result.returncode == 0), out[-2000:]


def listing(host: Host) -> list[dict]:
    """The wildcard certificates of Mas, with their names and end of validity."""
    from mas.health import _read_cert  # cryptography, loaded only here
    out = []
    for domain, folder in sorted(wildcards(host).items()):
        expires, names = _read_cert(host, f"/etc/letsencrypt/live/{folder}/fullchain.pem")
        out.append({"domain": domain, "names": names, "expires": expires.isoformat() if expires else None})
    return out
