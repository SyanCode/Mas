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


def certbot_options(host: Host, config: Config) -> list[str]:
    """Options for ``certbot certonly`` (empty: Let's Encrypt, as before)."""
    out: list[str] = []
    server = (config.acme_server or "").strip()
    if server:
        parts = urlsplit(server)
        if parts.scheme != "https" or not parts.hostname or any(c.isspace() for c in server):
            raise AcmeError("acme_server must be an https:// address (the directory of the ACME server)")
        out += ["--server", server]
    kid, key = (config.acme_eab_kid or "").strip(), (config.acme_eab_hmac_key or "").strip()
    if kid or key:
        if not (EAB_RE.fullmatch(kid) and EAB_RE.fullmatch(key)):
            raise AcmeError("acme_eab_kid and acme_eab_hmac_key: both, letters, digits, - _ =")
        content = f"eab-kid = {kid}\neab-hmac-key = {key}\n"
        if host.read_text(EAB_FILE) != content:
            host.write_text(EAB_FILE, content, mode=0o600)
        out += ["--config", EAB_FILE]
    return out
