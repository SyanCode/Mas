"""Mail filters of a docker-mailserver container: spam to Junk, and mail sorted by sender, recipient or subject.

Mas writes one Sieve script per mailbox, always built from validated rules (never from text written by hand), and
marked so that Mas never overwrites a script it did not write. The script goes to the container's config folder
(docker-mailserver copies it to the mailbox when the container starts, so it survives a restart) and, when the
mailbox exists already, to the mailbox itself, where Dovecot picks it up at the next delivery: no restart needed.

Rules only move mail to a folder. Nothing here deletes, forwards or answers a message.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any

from mas.host import Host
from mas.models import Manager, Service

CONFIG_MOUNT = "/tmp/docker-mailserver"
MAIL_MOUNT = "/var/mail"
MARKER = "# Managed by Mas: change these filters in Mas, not here."
RULES_PREFIX = "# mas-rules: "
FIELDS = ("from", "to", "subject")
MAX_RULES = 50
MAX_TEXT = 200
MAX_FOLDER = 100
ADDRESS_RE = re.compile(r"[a-z0-9._%+-]{1,64}@[a-z0-9.-]{1,253}\.[a-z]{2,63}")
CONTAINER_RE = re.compile(r"[0-9a-f]{12,64}")
CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")
SPAM_TESTS = ('header :is "X-Spam-Flag" "YES"', 'header :contains "X-Spam" "Yes"',
              'header :contains "subject" "*****SPAM*****"')


class MailFilterError(Exception):
    pass


@dataclass
class MailServer:
    container_id: str
    image: str
    config_dir: str
    mail_dir: str | None
    env: dict[str, str] = field(default_factory=dict)

    @property
    def spam_engine(self) -> str | None:
        if self.env.get("ENABLE_RSPAMD") == "1":
            return "rspamd"
        if self.env.get("ENABLE_SPAMASSASSIN") == "1":
            return "spamassassin"
        return None


def inspect(host: Host, svc: Service) -> MailServer:
    """The docker-mailserver behind a detected service, or MailFilterError saying why not."""
    if svc.manager != Manager.DOCKER or not svc.container_id:
        raise MailFilterError("not a Docker container")
    if not CONTAINER_RE.fullmatch(svc.container_id):
        raise MailFilterError("unexpected container id")
    try:
        info = host.docker_get(f"/containers/{svc.container_id}/json")
    except (OSError, ValueError) as exc:
        raise MailFilterError(f"Docker API unavailable ({exc})") from None
    image = str((info.get("Config") or {}).get("Image") or info.get("Image") or "")
    if "docker-mailserver" not in image:
        raise MailFilterError(f"not a docker-mailserver container (image {image or 'unknown'})")
    mounts = {m.get("Destination"): m.get("Source") for m in info.get("Mounts") or []}
    config_dir = mounts.get(CONFIG_MOUNT)
    if not config_dir:
        raise MailFilterError(f"the container has no folder mounted on {CONFIG_MOUNT}")
    env = {}
    for item in (info.get("Config") or {}).get("Env") or []:
        key, _, value = str(item).partition("=")
        env[key] = value
    return MailServer(svc.container_id, image, config_dir.rstrip("/"), (mounts.get(MAIL_MOUNT) or "").rstrip("/") or None,
                      env)


def mailboxes(host: Host, server: MailServer) -> list[str]:
    """Addresses of postfix-accounts.cf (``address|{SCHEME}hash``): the hash is never read past the first ``|``."""
    text = host.read_text(f"{server.config_dir}/postfix-accounts.cf") or ""
    out = []
    for line in text.splitlines():
        address = line.split("|", 1)[0].strip().lower()
        local = address.split("@", 1)[0]
        # the local part becomes a folder name (mail/<domain>/<local>/home): never "." or "..", nor a hidden one
        if ADDRESS_RE.fullmatch(address) and not local.startswith(".") and ".." not in address and address not in out:
            out.append(address)
    return out


def _paths(server: MailServer, address: str) -> tuple[str, str | None]:
    local, domain = address.split("@", 1)
    config = f"{server.config_dir}/{address}.dovecot.sieve"
    live = f"{server.mail_dir}/{domain}/{local}/home/.dovecot.sieve" if server.mail_dir else None
    return config, live


def _check_text(value: Any, what: str, limit: int) -> str:
    if not isinstance(value, str) or not value.strip():
        raise MailFilterError(f"{what}: required")
    value = value.strip()
    if len(value) > limit:
        raise MailFilterError(f"{what}: {limit} characters at most")
    if CONTROL_RE.search(value):
        raise MailFilterError(f"{what}: no line breaks or control characters")
    return value


def validate(payload: dict) -> dict:
    """``{"spam_to_junk": bool, "rules": [{"field": "from|to|subject", "contains": "...", "folder": "..."}]}``."""
    if not isinstance(payload, dict):
        raise MailFilterError("filters: an object is expected")
    rules = payload.get("rules") or []
    if not isinstance(rules, list):
        raise MailFilterError("rules: a list is expected")
    if len(rules) > MAX_RULES:
        raise MailFilterError(f"rules: {MAX_RULES} at most")
    clean = []
    for i, rule in enumerate(rules, 1):
        if not isinstance(rule, dict):
            raise MailFilterError(f"rule {i}: an object is expected")
        fld = rule.get("field")
        if fld not in FIELDS:
            raise MailFilterError(f"rule {i}: field must be one of {', '.join(FIELDS)}")
        contains = _check_text(rule.get("contains"), f"rule {i} text", MAX_TEXT)
        folder = _check_text(rule.get("folder"), f"rule {i} folder", MAX_FOLDER)
        if folder.upper() == "INBOX":
            raise MailFilterError(f"rule {i}: the folder must be another folder than the inbox")
        clean.append({"field": fld, "contains": contains, "folder": folder})
    return {"spam_to_junk": bool(payload.get("spam_to_junk", True)), "rules": clean}


def _quote(text: str) -> str:
    return '"' + text.replace("\\", "\\\\").replace('"', '\\"') + '"'


def render(filters: dict) -> str:
    """The Sieve script of validated filters. The rules ride along as JSON in a comment, for reading them back."""
    lines = [MARKER, RULES_PREFIX + json.dumps(filters, ensure_ascii=True, separators=(",", ":")),
             'require ["fileinto", "mailbox"];', ""]
    if filters["spam_to_junk"]:
        lines += ["if anyof (" + ", ".join(SPAM_TESTS) + ") {", '    fileinto "Junk";', "    stop;", "}"]
    for rule in filters["rules"]:
        test = (f'header :contains "subject" {_quote(rule["contains"])}' if rule["field"] == "subject"
                else f'address :contains "{rule["field"]}" {_quote(rule["contains"])}')
        lines += [f"if {test} {{", f'    fileinto :create {_quote(rule["folder"])};', "    stop;", "}"]
    return "\n".join(lines) + "\n"


def parse(script: str | None) -> dict | None:
    """The filters of a script written by Mas; None for no script; MailFilterError for a script Mas did not write."""
    if script is None:
        return None
    if not script.startswith(MARKER):
        raise MailFilterError("foreign")
    for line in script.splitlines():
        if line.startswith(RULES_PREFIX):
            try:
                return validate(json.loads(line[len(RULES_PREFIX):]))
            except (ValueError, MailFilterError):
                break
    raise MailFilterError("foreign")


def _read(host: Host, path: str | None) -> str | None:
    if path is None or not host.exists(path):
        return None
    if host.is_symlink(path):  # ManageSieve (a webmail's filters) points the active script at its own file
        return ""
    return host.read_text(path, follow=False) or ""  # never through a link swapped in since the check


def status(host: Host, server: MailServer) -> dict:
    boxes = []
    for address in mailboxes(host, server):
        config, live = _paths(server, address)
        entry: dict[str, Any] = {"address": address, "filters": None, "foreign_script": False}
        for path in (config, live):
            try:
                found = parse(_read(host, path))
            except MailFilterError:
                entry["foreign_script"] = True
                entry["filters"] = None
                break
            if found is not None and entry["filters"] is None:
                entry["filters"] = found
        boxes.append(entry)
    engine = server.spam_engine
    return {
        "image": server.image,
        "spam_filter": {"engine": engine,
                        "move_spam_to_junk": engine is not None and server.env.get("MOVE_SPAM_TO_JUNK", "1") == "1"},
        "note": None if engine else (
            "No spam filter runs in this mail server (ENABLE_RSPAMD and ENABLE_SPAMASSASSIN are off): only mail "
            "already marked as spam by the sender's server is caught by spam_to_junk. Turning a filter on changes "
            "the container's environment and needs it recreated, which Mas does not do here."),
        "mailboxes": boxes,
    }


def write(host: Host, server: MailServer, address: str, payload: dict) -> dict:
    """Write (or remove, when there is nothing left to do) the filters of one mailbox."""
    address = address.strip().lower()
    if address not in mailboxes(host, server):
        raise MailFilterError(f"unknown mailbox {address}")
    filters = validate(payload)
    config, live = _paths(server, address)
    targets = [config] + ([live] if live and host.is_dir(live.rsplit("/", 1)[0]) else [])
    base = {config: server.config_dir, live: server.mail_dir}
    for path in targets:
        # The container owns these folders: a link in them must not turn a write of root into one elsewhere.
        if host.symlink_beneath(base[path], path, last=False):
            raise MailFilterError(f"{path.rsplit('/', 1)[0]} goes through a symbolic link: Mas does not write there")
    for path in targets:
        try:
            parse(_read(host, path))
        except MailFilterError:
            raise MailFilterError(
                f"{path} holds filters Mas did not write (by hand or from a webmail): Mas leaves them alone. "
                "Remove that script first if Mas should manage the filters of this mailbox.") from None
    backups = [b for b in (host.backup_beneath(base[p], p) for p in targets) if b]
    empty = not filters["spam_to_junk"] and not filters["rules"]
    try:
        for path in targets:
            if empty:
                host.remove_beneath(base[path], path)
            else:
                host.write_beneath(base[path], path, render(filters))
    except OSError as exc:
        raise MailFilterError(f"cannot write the filters: {exc.strerror or exc}") from None
    return {"address": address, "filters": filters, "removed": empty, "applied_now": live in targets,
            "restart_needed": live not in targets, "backups": backups}
