"""Which ACME server certbot asks: Let's Encrypt by default, or the one set in config.toml.

```toml
[deploy]
acme_server = "https://ca.internal.example/acme/acme/directory"   # step-ca, ZeroSSL, Buypass, Pebble…
acme_eab_kid = "kid-from-the-provider"                             # External Account Binding, when the CA asks
acme_eab_hmac_key = "hmac-from-the-provider"
```

The HMAC key is a secret: it never appears in a command line (the deploy log shows those); certbot reads it from
``/etc/mas/acme.ini``, a file only root reads.
"""

from __future__ import annotations

import re
from urllib.parse import urlsplit

from mas.config import Config
from mas.host import Host

EAB_FILE = "/etc/mas/acme.ini"
EAB_RE = re.compile(r"^[A-Za-z0-9_=-]{1,256}$")


class AcmeError(ValueError):
    pass


def _settings(config: Config) -> tuple[str, str, str]:
    """(server, kid, key) of config.toml, checked: nothing in them can break out of a command or a Caddyfile."""
    server = (config.acme_server or "").strip()
    if server:
        parts = urlsplit(server)
        if parts.scheme != "https" or not parts.hostname or any(c.isspace() or c in '{}"#' for c in server):
            raise AcmeError("acme_server must be an https:// address (the directory of the ACME server)")
    kid, key = (config.acme_eab_kid or "").strip(), (config.acme_eab_hmac_key or "").strip()
    if (kid or key) and not (EAB_RE.fullmatch(kid) and EAB_RE.fullmatch(key)):
        raise AcmeError("acme_eab_kid and acme_eab_hmac_key: both, letters, digits, - _ =")
    return server, kid, key


def certbot_options(host: Host, config: Config) -> list[str]:
    """Options for ``certbot certonly`` (empty: Let's Encrypt, as before)."""
    out: list[str] = []
    server, kid, key = _settings(config)
    if server:
        out += ["--server", server]
    if kid or key:
        content = f"eab-kid = {kid}\neab-hmac-key = {key}\n"
        if host.read_text(EAB_FILE) != content:
            host.write_text(EAB_FILE, content, mode=0o600)
        out += ["--config", EAB_FILE]
    return out


CADDY_FILE = "/etc/caddy/mas-acme.conf"


def caddy_tls(host: Host, config: Config) -> tuple[str | None, bool]:
    """Behind Caddy (``mas front caddy``) Caddy gets the certificates itself: with an ``acme_server`` set, the sites
    of Mas import ``CADDY_FILE``, a ``tls`` block naming that server (and the account binding). The file is root's,
    readable by Caddy's group only: it holds the HMAC key. Once written it stays (sites import it), emptied to a
    comment when the server is unset: Caddy's own default again. Returns (the file to import or None, changed)."""
    server, kid, key = _settings(config)
    head = "# Written by Mas (mas.acme): the ACME server of config.toml. Changes are overwritten."
    if not server:
        if not host.exists(CADDY_FILE):
            return None, False
        content = f"{head}\n# none set: Caddy's own default\n"
    else:
        lines = [head, "tls {", "    issuer acme {", f"        dir {server}"]
        if kid:
            lines.append(f"        eab {kid} {key}")
        email = (config.letsencrypt_email or "").strip()
        if re.fullmatch(r"[^\s@{}\"#]+@[^\s@{}\"#]+", email):
            lines.append(f"        email {email}")
        content = "\n".join([*lines, "    }", "}"]) + "\n"
    if host.read_text(CADDY_FILE) == content:
        return CADDY_FILE, False
    ids = host.user_ids("caddy")
    host.give("/etc/caddy", "mas-acme.conf", 0, ids[1] if ids else 0, content.encode(), mode=0o640 if ids else 0o600)
    return CADDY_FILE, True
