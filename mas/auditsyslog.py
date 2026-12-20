"""Each line of Mas's audit log also sent to the system log (``audit_syslog = true`` in ``[server]``).

The audit log lives in Mas's database: whoever takes over Mas (or root) can change it. A copy in the system log
(journald, rsyslog, syslog-ng) can be forwarded off the server by the system's own tools (``*.* @@siem:514``,
systemd-journal-upload…), where it stays as it was written. One JSON object per line, tagged ``mas-audit``,
facility ``auth``: ``journalctl -t mas-audit`` or ``grep mas-audit /var/log/auth.log`` reads it.
"""

from __future__ import annotations

import json
import syslog

IDENT = "mas-audit"
SETTING = "audit:syslog"  # "1": turned on from the dashboard (the configuration can turn it on for good)
MAX_DETAIL = 1000

_opened = False


def message(actor: str, action: str, ok: bool, service_id: str | None, command: str | None,
            detail: str | None) -> str:
    """One line whatever the values hold: JSON escapes line breaks and control characters."""
    entry = {"actor": actor, "action": action, "ok": bool(ok)}
    if service_id:
        entry["service"] = service_id
    if command:
        entry["command"] = command[:MAX_DETAIL]
    if detail:
        entry["detail"] = detail[:MAX_DETAIL]
    return json.dumps(entry, ensure_ascii=True, separators=(",", ":"))


def enabled(db, config) -> bool:
    return bool(getattr(config, "audit_syslog", False)) or db.get_setting(SETTING) == "1"


def attach(db, config) -> None:
    """Each audit line of ``db`` sent to the system log while it is on (read at each line: a change in the dashboard
    applies at once, in the CLI too)."""
    def sink(actor, action, ok, service_id=None, command=None, detail=None) -> None:
        if enabled(db, config):
            send(actor, action, ok, service_id, command, detail)
    db.audit_sink = sink


def send(actor: str, action: str, ok: bool, service_id: str | None = None, command: str | None = None,
         detail: str | None = None) -> None:
    global _opened
    if not _opened:
        syslog.openlog(IDENT, syslog.LOG_PID, syslog.LOG_AUTH)
        _opened = True
    syslog.syslog(syslog.LOG_NOTICE if ok else syslog.LOG_WARNING,
                  message(actor, action, ok, service_id, command, detail))
