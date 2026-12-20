"""Secrets taken out of text that leaves Mas or is kept in its history: what the robot reads (sent to an AI
provider, then partly stored in the run's steps, which end up in backups).

Only shapes that are secrets almost surely: known token formats, private keys, passwords in URLs, and values
assigned to a name that says password / secret / token / key. A hidden value reads ``MARKER``; a change that
carries the marker back is refused by the robot, so a file is never committed with its secret replaced.
"""

from __future__ import annotations

import re

MARKER = "[secret hidden by Mas]"

_TOKENS = re.compile(
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(?:-----END [A-Z ]*PRIVATE KEY-----|\Z)"
    r"|\bAKIA[0-9A-Z]{16}\b"
    r"|\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{36,}\b|\bgithub_pat_[A-Za-z0-9_]{22,}\b|\bglpat-[A-Za-z0-9_-]{20,}\b"
    r"|\bsk-(?:ant-|proj-)?[A-Za-z0-9_-]{20,}\b|\b[sr]k_live_[A-Za-z0-9]{10,}\b|\bwhsec_[A-Za-z0-9]{10,}\b"
    r"|\bxox[abporsu]-[A-Za-z0-9-]{10,}\b|\bAIza[0-9A-Za-z_-]{35}\b|\bSG\.[\w-]{16,}\.[\w-]{16,}\b"
    r"|\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}",
    re.S)
# scheme://user:password@host: the password only
_URL = re.compile(r"(\b[a-z][a-z0-9+.-]*://[^\s:/@'\"]+:)([^\s@'\"/]{3,})(@)", re.I)
_NAME = r"[\w.-]*(?:passw(?:or)?d|pass\b|pwd|secret|token|api[_-]?key|apikey|private[_-]?key|access[_-]?key|auth[_-]?key|salt)[\w.-]*"
# NAME = "value", NAME: 'value', "NAME": "value", define('NAME', 'value'), NAME=value (env style)
_ASSIGN = re.compile(
    r"""((?:["']?""" + _NAME + r"""["']?\s*(?:=>|[:=])\s*|define\(\s*["']""" + _NAME + r"""["']\s*,\s*)(["']))"""
    r"""([^"'\n]{4,})(\2)""",
    re.I)
# Password=value; in a connection string (unquoted, up to the next ; or space)
_CONN = re.compile(r"((?:^|[;\s\"'])(?:password|pwd)\s*=\s*)([^;\"'\s\[][^;\"'\s]{2,})", re.I)
# (a value already turned into the marker starts with "[": not hidden a second time, which would cut the marker)
_ENV = re.compile(r"(^\s*(?:export\s+)?" + _NAME + r"\s*=\s*)([^\s\"'#\[][^\s#]{3,})", re.I | re.M)
# Authorization: Bearer <token> (an HTTP header written in a command or printed in a log)
_BEARER = re.compile(r"(\b(?:Bearer|Token)\s+)([A-Za-z0-9._~+/=-]{16,})")


def hide(text: str) -> str:
    if not text:
        return text
    text = _TOKENS.sub(MARKER, text)
    text = _URL.sub(lambda m: m.group(1) + MARKER + m.group(3), text)
    text = _BEARER.sub(lambda m: m.group(1) + MARKER, text)
    text = _ASSIGN.sub(lambda m: m.group(1) + (m.group(3) if _harmless(m.group(3)) else MARKER) + m.group(4), text)
    text = _CONN.sub(lambda m: m.group(1) + (m.group(2) if _harmless(m.group(2)) or m.group(2) == MARKER
                                             else MARKER), text)
    return _ENV.sub(lambda m: m.group(1) + (m.group(2) if _harmless(m.group(2)) else MARKER), text)


# NAME=value anywhere in a line (a log line: "connecting with DB_PASSWORD=x to …"), not only at its start
_INLINE = re.compile(r"(\b" + _NAME + r"\s*=\s*)([^\s\"',;&\[*]{4,})", re.I)


def hide_log(text: str) -> str:
    """``hide``, plus NAME=value pairs in the middle of a line: for logs shown to who never sees the variables."""
    text = hide(text)
    return _INLINE.sub(lambda m: m.group(1) + (m.group(2) if _harmless(m.group(2)) else MARKER), text)


def _harmless(value: str) -> bool:
    """A value that is clearly not a secret: a reference to a variable, a placeholder, words of a page."""
    v = value.strip()
    return (v.startswith(("$", "{{", "%", "<", "process.env", "env(", "getenv", "os.environ"))
            or v.lower() in {"changeme", "password", "secret", "your-secret", "xxxx", "none", "null", "true", "false"}
            or v == MARKER or set(v) <= set("x*.-_ ") or " " in v)  # a sentence ("Forgot your password?")


_FLAG_NAME = r"(?:" + _NAME + r"|[\w.-]*(?:requirepass|masterauth|credentials?)[\w.-]*)"
_FLAG_EQ = re.compile(r"^(-{1,2}(?:D)?" + _FLAG_NAME + r"[=:])(.+)$", re.I)
_FLAG_ALONE = re.compile(r"^-{1,2}" + _FLAG_NAME + r"$", re.I)


def hide_argv(argv: list[str]) -> str:
    """A process's command line, shown to people and tools that may only read: ``--password x``,
    ``--token=x``, ``-Dapp.secret=x`` and the usual shapes lose their value."""
    out: list[str] = []
    masked_next = False
    for arg in argv:
        if masked_next:
            out.append(MARKER)
            masked_next = False
            continue
        m = _FLAG_EQ.match(arg)
        if m and not _harmless(m.group(2)):
            out.append(m.group(1) + MARKER)
            continue
        masked_next = bool(_FLAG_ALONE.match(arg))
        out.append(arg)
    return hide(" ".join(out))


_KEY_BEGIN = re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")
_KEY_END = re.compile(r"-----END [A-Z ]*PRIVATE KEY-----")


class LineHider:
    """``hide_log`` for a log read line by line (a live stream): the lines inside a private key, between its BEGIN
    and END lines, are hidden whole too."""

    def __init__(self) -> None:
        self.in_key = False

    def __call__(self, line: str) -> str:
        if self.in_key:
            if _KEY_END.search(line):
                self.in_key = False
                return MARKER + line[_KEY_END.search(line).end():]
            return MARKER
        begin = _KEY_BEGIN.search(line)
        if begin and not _KEY_END.search(line, begin.end()):
            self.in_key = True
        return hide_log(line)
