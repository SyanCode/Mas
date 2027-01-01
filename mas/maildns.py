"""The mail records of a domain (MX, SPF, DKIM, DMARC), worked out from the SXN Mail server of this machine.

Nothing here is chosen by the caller but the domain: the MX is the address of the mail server, the DKIM key is the one
it signs with, and the domain must already hold a mailbox there. That is why an API token may use it where it may not
write a mail record by hand. Records are created or updated, never deleted: a registrar's extra MX records all
become this server's, with different priorities.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from mas.dnsproviders import DnsConflict, DnsError, Provider, fqdn, validate_zone

SPF = "v=spf1 mx ~all"
DATA = "/data"
DB = f"{DATA}/db/sxnmail.db"
SELECTOR_RE = re.compile(r"[a-z0-9](?:[a-z0-9_-]{0,61}[a-z0-9])?")
ADDRESS_RE = re.compile(r"[a-z0-9._+-]{1,64}@[a-z0-9.-]{1,253}")
KEY_RE = re.compile(r"[A-Za-z0-9+/]{100,2000}={0,2}")


class MailDnsError(Exception):
    pass


@dataclass
class MailDomain:
    domain: str
    host: str  # name of the mail server, the target of the MX
    selector: str
    public_key: str
    mailbox: str  # where the DMARC reports go


def read_domain(run, host: str | None, domain: str) -> MailDomain:
    """``run(argv)`` runs a command in the mail container and returns its output."""
    domain = validate_zone(domain)  # letters, digits, dots and dashes: safe in the query and the path below
    if not host:
        raise MailDnsError("the mail server has no address (domain) yet")
    found = run(["sqlite3", "-readonly", DB,
                 f"SELECT dkim_selector FROM domains WHERE name = '{domain}' AND active = 1"]).strip()
    if not found:
        raise MailDnsError(f"{domain} is not a domain of this mail server: add it in its admin first")
    if not SELECTOR_RE.fullmatch(found):
        raise MailDnsError(f"unexpected DKIM selector for {domain}")
    boxes = run(["sqlite3", "-readonly", DB,
                 f"SELECT address FROM mailboxes WHERE domain = '{domain}' AND active = 1 ORDER BY address LIMIT 1"])
    mailbox = boxes.strip()
    if not ADDRESS_RE.fullmatch(mailbox):
        raise MailDnsError(f"{domain} has no mailbox yet: its mail would be refused. Create one in the admin first")
    pem = run(["openssl", "rsa", "-in", f"{DATA}/dkim/{domain}.{found}.key", "-pubout"])
    key = "".join(line.strip() for line in pem.splitlines() if line.strip() and "-----" not in line)
    if not KEY_RE.fullmatch(key):
        raise MailDnsError(f"cannot read the DKIM key of {domain}")
    return MailDomain(domain, host.lower().rstrip("."), found, key, mailbox)


def _mx_host(target: str) -> str:
    return target.split()[-1].lower().rstrip(".") if target.split() else ""


def _family(records: list[dict], head: str) -> list[dict]:
    return [r for r in records if r["target"].strip().lower().startswith(head)]


def point_mail(provider: Provider, mail: MailDomain, replace: bool = False) -> dict:
    """Create the missing records. Different ones are listed in a DnsConflict, and only changed with ``replace``."""
    zone = mail.domain
    if zone not in provider.zones():
        raise DnsError(f"{zone} is not a zone of this {provider.label} account")
    if not provider.mx_in_target:
        raise DnsError(f"Mas cannot write MX records at {provider.label} yet: set them there")

    creates: list[tuple[str, str, str]] = []
    updates: list[tuple[str, dict, str]] = []
    same: list[str] = []

    mx = provider.records(zone, "", ("MX",))
    if not mx:
        creates.append(("", "MX", f"10 {mail.host}."))
    elif all(_mx_host(r["target"]) == mail.host for r in mx):
        same.append("MX")
    else:
        updates += [("", r, f"{10 * (i + 1)} {mail.host}.") for i, r in enumerate(mx)]

    def one_txt(sub: str, label: str, head: str, value: str, good) -> None:
        rivals = _family(provider.records(zone, sub, ("TXT",)), head)
        if not rivals:
            creates.append((sub, "TXT", value))
        elif all(good(r["target"]) for r in rivals) and len({r["target"] for r in rivals}) == 1:
            same.append(label)
        else:
            # two SPF records make both invalid: identical ones are served as a single record
            updates.extend((sub, r, value) for r in rivals if r["target"] != value)

    one_txt("", "SPF", "v=spf1", SPF, lambda t: {"mx", "+mx"} & set(t.lower().split()))
    dkim = f"v=DKIM1; k=rsa; p={mail.public_key}"
    one_txt(f"{mail.selector}._domainkey", "DKIM", "v=dkim1", dkim,
            lambda t: re.sub(r"\s", "", t).split("p=")[-1].rstrip(";") == mail.public_key)
    # an existing policy is a choice: kept as it is
    one_txt("_dmarc", "DMARC", "v=dmarc1", f"v=DMARC1; p=quarantine; rua=mailto:{mail.mailbox}", lambda t: True)

    if updates and not replace:
        was = "; ".join(f"{fqdn(zone, sub)} {r['type']} {r['target']}" for sub, r, _ in updates)
        raise DnsConflict("points-elsewhere", f"these records would be replaced: {was}", [r for _, r, _ in updates])

    changes = []
    try:
        # the MX last: mail moves here once the rest is in place
        for sub, rtype, value in sorted(creates, key=lambda c: c[1] == "MX"):
            provider.create(zone, sub, rtype, value)
            changes.append(f"{fqdn(zone, sub)} {rtype} {value} (created)")
        for sub, record, value in sorted(updates, key=lambda u: u[1]["type"] == "MX"):
            provider.update(zone, sub, record, value)
            changes.append(f"{fqdn(zone, sub)} {record['type']} {record['target']} → {value}")
    finally:
        if changes:  # what was written is published even when a later record fails
            provider.commit(zone)
    return {"domain": zone, "provider": provider.label, "changes": changes, "already_set": same}
