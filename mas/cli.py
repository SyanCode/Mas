"""``mas`` command line. Same modules as the API, no HTTP involved."""

from __future__ import annotations

import getpass
import ipaddress
import json
import logging
import os
import re
import shlex
import sqlite3
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Annotated, Optional

import typer
from rich.markup import escape
from rich.console import Console
from rich.table import Table

from mas import __version__, auth
from mas.actions import CONFIRM_ACTIONS, ActionError, available_actions, nginx_reload, run_action
from mas.config import Config, load_config
from mas.correlator import scan as run_scan
from mas.db import Database
from mas.host import FixtureHost, Host
from mas.logs import get_logs
from mas.models import ScanResult, Service, Status
from mas.state import run_scan as run_scan_with_meta

SSL_WARN_DAYS = 14

app = typer.Typer(help="Mas: discover and manage what already runs on this server.", add_completion=False)
user_app = typer.Typer(help="Manage the admin account and its two-factor authentication.",
                       no_args_is_help=True)
nginx_app = typer.Typer(help="nginx helpers.", no_args_is_help=True)
app.add_typer(user_app, name="user")
app.add_typer(nginx_app, name="nginx")
router_app = typer.Typer(help="Router port forwarding for temporary replacements (UPnP IGD).",
                         no_args_is_help=True)
app.add_typer(router_app, name="router")
token_app = typer.Typer(help="Personal API tokens for scripts and AI agents (MCP).", no_args_is_help=True)
backup_app = typer.Typer(help="Backups of Mas itself (its database, secret key and configuration) and of the apps' kept folders.", no_args_is_help=True)
app.add_typer(token_app, name="token")
app.add_typer(backup_app, name="backup")

console = Console()
err_console = Console(stderr=True)

STATUS_STYLE = {
    Status.RUNNING: ("●", "green"),
    Status.STOPPED: ("●", "red"),
    Status.ERRORED: ("●", "bright_red"),
    Status.UNKNOWN: ("○", "dim"),
}


class Env:
    """Host, config and database for the current invocation."""

    def __init__(self, fixture: Path | None = None, db_path: Path | None = None) -> None:
        self.host = FixtureHost(fixture) if fixture else Host()
        self.config: Config = load_config(self.host)
        if db_path:
            self.config.db_path = str(db_path)
        self._db: Database | None = None

    @property
    def db(self) -> Database:
        if self._db is None:
            try:
                self._db = Database(self.config.db_path)
            except (OSError, PermissionError) as exc:
                if not is_root():
                    fail(f"Mas needs administrator rights for this. Run: [bold]{sudo_hint(sys.argv[1:])}[/]")
                fail(f"cannot open {self.config.db_path} ({exc})")
            from mas import auditsyslog
            auditsyslog.attach(self._db, self.config)
        return self._db


def restart_hint() -> str:
    """The command that restarts Mas on this init system."""
    from .host import Host
    init = Host().init_system
    if init == "openrc":
        return "sudo rc-service mas restart"
    if init == "sysvinit":
        return "sudo service mas restart"
    if init == "runit":
        return "sudo sv restart mas"
    if init == "dinit":
        return "sudo dinitctl restart mas"
    return "sudo systemctl restart mas"


def fail(message: str, code: int = 1) -> None:
    err_console.print(f"[red]error:[/] {message}")
    raise typer.Exit(code)


def actor() -> str:
    return f"cli:{os.environ.get('SUDO_USER') or getpass.getuser()}"


NO_UPDATE_CHECK = {"self-update", "serve", "skills", "front"}


def notify_update(config: Config) -> None:
    """One line on stderr when the installed Mas is behind the official repository."""
    from mas.selfupdate import update_available

    if os.environ.get("MAS_NO_UPDATE_CHECK") or not err_console.is_terminal:
        return
    behind = update_available(config)
    if behind:
        err_console.print(f"[yellow]A new version of Mas is available[/] ({behind} commit{'s' if behind > 1 else ''} "
                          "behind). Update with: [bold]sudo mas self-update[/]\n")


@app.callback(invoke_without_command=True)
def main(
    ctx: typer.Context,
    version: Annotated[bool, typer.Option("--version", help="Show the version and exit.")] = False,
    fixture: Annotated[Optional[Path], typer.Option(hidden=True, help="Fixture server (development).")] = None,
    db: Annotated[Optional[Path], typer.Option(hidden=True, help="Database path (development).")] = None,
) -> None:
    if version:
        from mas.banner import colors, render
        if colors():  # a terminal: the logo; a script still gets "mas <version>"
            sys.stdout.write(render(__version__))
        else:
            print(f"mas {__version__}")
        raise typer.Exit()
    ctx.obj = Env(fixture, db)
    if fixture is None and ctx.invoked_subcommand not in NO_UPDATE_CHECK:
        notify_update(ctx.obj.config)
    if ctx.invoked_subcommand is None:
        console.print(ctx.get_help())
        raise typer.Exit()


# -- scan ----------------------------------------------------------------------


def _ssl_cell(svc: Service, now: datetime) -> str:
    if svc.ssl_expires is None:
        return "[dim]-[/]"
    days = (svc.ssl_expires - now).days
    date = svc.ssl_expires.strftime("%Y-%m-%d")
    if days < 0:
        return f"[bold red]{date} (expired)[/]"
    if days < SSL_WARN_DAYS:
        return f"[dark_orange]{date} ({days}d)[/]"
    return f"{date} [dim]({days}d)[/]"


def _git_cell(svc: Service) -> str:
    if not svc.git_remote:
        return "[dim]-[/]"
    remote = svc.git_remote
    for prefix in ("https://github.com/", "git@github.com:"):
        if remote.startswith(prefix):
            remote = "gh:" + remote[len(prefix):].removesuffix(".git")
    branch = f"@{svc.git_branch}" if svc.git_branch else ""
    return f"{remote}{branch}"


def render_table(result: ScanResult) -> Table:
    now = datetime.now(timezone.utc)
    table = Table(title=f"{len(result.services)} services", title_justify="left", header_style="bold")
    for col in ("", "Service", "Domains", "Type", "Manager", "Port", "PID", "User", "Path", "SSL", "Git"):
        table.add_column(col, overflow="fold")
    for svc in result.services:
        dot, color = STATUS_STYLE[svc.status]
        domains = "\n".join(svc.domains) if svc.domains else "[dim italic]no domain[/]"
        type_cell = svc.type.value + ("*" if svc.type_source == "manual" else "")
        table.add_row(
            f"[{color}]{dot}[/]",
            svc.display_name or svc.name,
            domains,
            type_cell,
            svc.manager.value,
            str(svc.port) if svc.port else "[dim]-[/]",
            str(svc.pid) if svc.pid else "[dim]-[/]",
            svc.user or "[dim]-[/]",
            svc.path or "[dim]-[/]",
            _ssl_cell(svc, now),
            _git_cell(svc),
        )
    return table


@app.command()
def scan(
    ctx: typer.Context,
    json_output: Annotated[bool, typer.Option("--json", help="Print the result as JSON.")] = False,
    fixture: Annotated[
        Optional[Path],
        typer.Option(help="Scan a fixture directory instead of this machine (development).",
                     exists=True, file_okay=False),
    ] = None,
    verbose: Annotated[bool, typer.Option("--verbose", "-v", help="Log collector details.")] = False,
) -> None:
    """Detect the sites and services running on this server (read-only)."""
    logging.basicConfig(level=logging.DEBUG if verbose else logging.ERROR,
                        format="%(levelname)s %(name)s: %(message)s")
    env: Env = ctx.obj if fixture is None else Env(fixture)
    result = run_scan(env.host, env.config)
    if json_output:
        typer.echo(result.model_dump_json(indent=2))
        return
    console.print(render_table(result))
    for warning in result.warnings:
        err_console.print(f"[yellow]warning:[/] {warning}")


# -- services: logs and actions ---------------------------------------------


def resolve_service(env: Env, query: str) -> Service:
    result = run_scan_with_meta(env.host, env.config, env.db)
    exact = [s for s in result.services if s.id == query]
    if exact:
        return exact[0]
    q = query.lower()
    # a name or unit given whole wins over the services whose id only contains it (mas-app-blog, mas-app-blog.2)
    bare = q.removesuffix(".service")
    named = [s for s in result.services
             if q == s.name.lower() or (s.unit and bare == s.unit.lower().removesuffix(".service"))]
    if len(named) == 1:
        return named[0]
    matches = [s for s in result.services
               if q in s.id.lower() or q == s.name.lower() or any(q in d for d in s.domains)
               or (s.unit and q == s.unit.lower())]
    if len(matches) == 1:
        return matches[0]
    if not matches:
        fail(f"no service matches {query!r} (see `mas scan`)")
    fail(f"{query!r} is ambiguous: " + ", ".join(s.id for s in matches))
    raise AssertionError  # unreachable


@app.command()
def logs(
    ctx: typer.Context,
    service: Annotated[str, typer.Argument(help="Service id, domain or name.")],
    lines: Annotated[int, typer.Option("--lines", "-n", min=1, max=2000)] = 100,
) -> None:
    """Show the recent logs of a service."""
    env: Env = ctx.obj
    svc = resolve_service(env, service)
    for source in get_logs(env.host, svc, lines):
        console.rule(f"[bold]{source.name}")
        if source.error:
            err_console.print(f"[yellow]{source.error}[/]")
        for line in source.lines:
            console.print(line, markup=False, highlight=False, soft_wrap=True)


def _action(ctx: typer.Context, service: str, action: str, yes: bool) -> None:
    env: Env = ctx.obj
    svc = resolve_service(env, service)
    if action not in available_actions(svc):
        allowed = ", ".join(available_actions(svc)) or "none"
        fail(f"{action} is not available for {svc.id} ({svc.manager.value}); allowed: {allowed}")
    if action in CONFIRM_ACTIONS and not yes:
        typer.confirm(f"{action} {svc.display_name or svc.name} ({svc.manager.value})?", abort=True)
    try:
        result = run_action(env.host, svc, action)
    except ActionError as exc:
        env.db.audit(actor(), action, False, svc.id, detail=str(exc))
        fail(str(exc))
        return
    env.db.audit(actor(), action, result.ok, svc.id, result.command, result.output)
    if result.output:
        console.print(result.output, markup=False, highlight=False)
    if not result.ok:
        fail(f"{action} failed")
    console.print(f"[green]✓[/] {action} {svc.id}")


YesOption = Annotated[bool, typer.Option("--yes", "-y", help="Do not ask for confirmation.")]
ServiceArg = Annotated[str, typer.Argument(help="Service id, domain or name.")]


@app.command()
def start(ctx: typer.Context, service: ServiceArg, yes: YesOption = False) -> None:
    """Start a service."""
    _action(ctx, service, "start", yes)


@app.command()
def stop(ctx: typer.Context, service: ServiceArg, yes: YesOption = False) -> None:
    """Stop a service (asks for confirmation)."""
    _action(ctx, service, "stop", yes)


@app.command()
def restart(ctx: typer.Context, service: ServiceArg, yes: YesOption = False) -> None:
    """Restart a service (asks for confirmation)."""
    _action(ctx, service, "restart", yes)


@app.command()
def reload(ctx: typer.Context, service: ServiceArg, yes: YesOption = False) -> None:
    """Reload a service."""
    _action(ctx, service, "reload", yes)


@app.command()
def history(
    ctx: typer.Context,
    limit: Annotated[int, typer.Option("--limit", "-n", min=1, max=1000)] = 30,
    service: Annotated[Optional[str], typer.Option("--service", "-s", help="Only this service id.")] = None,
) -> None:
    """Show the audit log (actions, logins, edits)."""
    env: Env = ctx.obj
    table = Table(header_style="bold")
    for col in ("When", "Who", "Service", "Action", "Result"):
        table.add_column(col)
    for row in env.db.history(service, limit):
        table.add_row(row["at"].replace("T", " ")[:19], row["actor"], row["service_id"] or "-",
                      row["action"], "[green]ok[/]" if row["ok"] else "[red]failed[/]")
    console.print(table)


@nginx_app.command("reload")
def nginx_reload_cmd(ctx: typer.Context) -> None:
    """Run `nginx -t`, then reload nginx only if the configuration is valid."""
    env: Env = ctx.obj
    result = nginx_reload(env.host)
    env.db.audit(actor(), "nginx-reload", result.ok, None, result.command, result.output)
    if result.output:
        console.print(result.output, markup=False, highlight=False)
    if not result.ok:
        fail("nginx was not reloaded")
    console.print("[green]✓[/] nginx reloaded")


# -- users / 2FA ---------------------------------------------------------------


def _prompt_password() -> str:
    while True:
        password = typer.prompt("Password", hide_input=True, confirmation_prompt=True)
        problem = auth.check_password_strength(password)
        if problem is None:
            return password
        err_console.print(f"[yellow]{problem}[/]")


def _enroll_totp(db: Database, user_id: int, username: str) -> bool:
    secret = auth.new_totp_secret()
    uri = auth.provisioning_uri(secret, username)
    console.print("\n[bold]Two-factor authentication[/]")
    console.print("Scan this QR code with Google Authenticator, Aegis, 1Password, Bitwarden…\n")
    auth.qr_terminal(uri)
    grouped = " ".join(secret[i:i + 4] for i in range(0, len(secret), 4))
    console.print(f"\nOr enter this key manually: [bold]{grouped}[/]\n")
    for _ in range(3):
        code = typer.prompt("6-digit code shown by the app")
        step = auth.match_totp(secret, code)
        if step is not None:
            db.update_user(user_id, totp_secret=secret, totp_pending=None, totp_last_step=step)
            console.print("[green]✓[/] two-factor authentication enabled")
            console.print("\n[bold]Recovery codes[/] (each works once if you lose your phone; they are shown only now):\n")
            for code in auth.store_recovery_codes(db, user_id):
                console.print(f"  {code}")
            console.print()
            return True
        err_console.print("[yellow]wrong code (check the phone's clock), try again[/]")
    err_console.print("[red]2FA not enabled.[/] Retry with `mas user 2fa " + username + "`.")
    return False


def _get_user(env: Env, username: str):
    user = env.db.get_user(username)
    if user is None:
        fail(f"no user {username!r} (see `mas user list`)")
    return user


@user_app.command("create")
def user_create(
    ctx: typer.Context,
    username: Annotated[str, typer.Argument(help="Login name.")] = "admin",
    no_2fa: Annotated[bool, typer.Option("--no-2fa", help="Skip two-factor setup (not recommended).")] = False,
    role: Annotated[str, typer.Option(help="admin (default) or viewer: the whole dashboard, read only.")] = "admin",
    password_stdin: Annotated[bool, typer.Option(
        "--password-stdin", help="Read the password from the first line of stdin (automated installs); "
                                 "2FA is then set up later with `mas user 2fa`.")] = False,
) -> None:
    """Create the admin account (or a read-only one), then set up 2FA with a QR code."""
    env: Env = ctx.obj
    username = username.strip().lower()
    if not auth.USERNAME_RE.fullmatch(username):
        fail("username: 2-32 chars, lowercase letters, digits, . _ -")
    if env.db.get_user(username):
        fail(f"user {username!r} already exists")
    if role not in ("admin", "viewer"):
        fail("role: admin or viewer")
    if password_stdin:
        password = sys.stdin.readline().rstrip("\r\n")  # never an argument or a variable: ps and /proc show those
        if problem := auth.check_password_strength(password):
            fail(problem)
    else:
        password = _prompt_password()
    user_id = env.db.create_user(username, auth.hash_password(password), role=role)
    env.db.audit(actor(), "user-create", True, detail=f"{username} ({role})" + (", password from stdin" if password_stdin else ""))
    console.print(f"[green]✓[/] user {username} created")
    if password_stdin:
        if not no_2fa:
            console.print(f"[yellow]Two-factor authentication is not set up yet:[/] run `sudo mas user 2fa {username}` "
                          "in a terminal, or use Settings → Two-factor authentication after signing in.")
    elif not no_2fa:
        _enroll_totp(env.db, user_id, username)


@user_app.command("profile")
def user_profile(
    ctx: typer.Context,
    username: Annotated[str, typer.Argument()] = "admin",
    name: Annotated[Optional[str], typer.Option("--name", help="Full name (empty text removes it).")] = None,
    nickname: Annotated[Optional[str], typer.Option("--nickname", help="Nickname shown first (empty text removes it).")] = None,
    bio: Annotated[Optional[str], typer.Option("--about", help="A few words about the person.")] = None,
) -> None:
    """Show or set the full name, nickname and presentation of an account (the picture is set in the dashboard)."""
    from mas import profile

    env: Env = ctx.obj
    user = _get_user(env, username)
    given = {k: v for k, v in (("display_name", name), ("nickname", nickname), ("bio", bio)) if v is not None}
    if given:
        try:
            fields = profile.clean_profile(given)
        except profile.ProfileError as exc:
            fail(str(exc))
        env.db.update_profile(user["id"], **fields)
        env.db.audit(actor(), "profile-update", True, detail=f"{username}: {', '.join(fields)}")
        user = _get_user(env, username)
    console.print(f"{user['username']}  [bold]{user['display_name'] or '-'}[/]  nickname: {user['nickname'] or '-'}  "
                  f"picture: {'yes' if user['has_avatar'] else 'no'}")
    if user["bio"]:
        console.print(user["bio"], markup=False, highlight=False)


@user_app.command("rename")
def user_rename(
    ctx: typer.Context,
    username: Annotated[str, typer.Argument(help="Current login name.")],
    new: Annotated[str, typer.Argument(help="New login name.")],
) -> None:
    """Change the login name of an account (password, 2FA and sessions are kept)."""
    env: Env = ctx.obj
    new = new.strip().lower()
    _get_user(env, username)
    if not auth.USERNAME_RE.fullmatch(new):
        fail("username: 2-32 chars, lowercase letters, digits, . _ -")
    if env.db.get_user(new):
        fail(f"user {new!r} already exists")
    env.db.rename_user(username, new)
    env.db.audit(actor(), "user-rename", True, detail=f"{username} → {new}")
    console.print(f"[green]✓[/] {username} is now {new} (the authenticator app keeps working; "
                  "its label shows the old name until you run `mas user 2fa`)")


@user_app.command("list")
def user_list(ctx: typer.Context) -> None:
    """List accounts."""
    env: Env = ctx.obj
    for u in env.db.list_users():
        state = "[green]2FA on[/]" if u["totp_secret"] else "[yellow]2FA off[/]"
        console.print(f"{u['username']}  {u['role']}  {state}  created {u['created_at'][:10]}")


@user_app.command("passwd")
def user_passwd(ctx: typer.Context, username: Annotated[str, typer.Argument()] = "admin") -> None:
    """Set a new password (signs out every session and revokes the account's API tokens)."""
    env: Env = ctx.obj
    user = _get_user(env, username)
    env.db.update_user(user["id"], password_hash=auth.hash_password(_prompt_password()))
    env.db.delete_user_sessions(user["id"])
    revoked = env.db.delete_user_api_tokens(user["id"])  # as in the dashboard: a token made by an intruder goes too
    keys = env.db.delete_user_passkeys(user["id"])  # and a passkey, which signs in without the password
    env.db.audit(actor(), "password-change", True,
                 detail=f"{username}, {revoked} API token(s) revoked, {keys} passkey(s) removed")
    console.print(f"[green]✓[/] password changed, every session signed out, {revoked} API token(s) revoked, "
                  f"{keys} passkey(s) removed")


@user_app.command("2fa")
def user_2fa(ctx: typer.Context, username: Annotated[str, typer.Argument()] = "admin") -> None:
    """Set up (or replace) the authenticator app of an account."""
    env: Env = ctx.obj
    user = _get_user(env, username)
    if user["totp_secret"]:
        typer.confirm("2FA is already enabled. Replace the authenticator?", abort=True)
    if _enroll_totp(env.db, user["id"], username):
        env.db.delete_user_sessions(user["id"])
        revoked = env.db.delete_user_api_tokens(user["id"])
        env.db.audit(actor(), "2fa-enable", True, detail=f"{username}, {revoked} API token(s) revoked")
        console.print(f"Every session signed out, {revoked} API token(s) revoked.")


@user_app.command("2fa-reset")
def user_2fa_reset(ctx: typer.Context, username: Annotated[str, typer.Argument()] = "admin") -> None:
    """Disable 2FA of an account (lost phone). Requires root on the server."""
    env: Env = ctx.obj
    user = _get_user(env, username)
    typer.confirm(f"Disable two-factor authentication for {username}?", abort=True)
    env.db.update_user(user["id"], totp_secret=None, totp_pending=None, totp_last_step=0)
    env.db.delete_user_passkeys(user["id"])  # a lost phone may have held a passkey too
    env.db.delete_user_sessions(user["id"])
    revoked = env.db.delete_user_api_tokens(user["id"])
    env.db.audit(actor(), "2fa-reset", True, detail=f"{username}, {revoked} API token(s) revoked")
    console.print(f"[green]✓[/] 2FA disabled, {revoked} API token(s) revoked. Run `mas user 2fa {username}` to set it up again.")


@user_app.command("delete")
def user_delete(ctx: typer.Context, username: Annotated[str, typer.Argument()]) -> None:
    """Delete an account."""
    env: Env = ctx.obj
    _get_user(env, username)
    typer.confirm(f"Delete user {username}?", abort=True)
    env.db.delete_user(username)
    env.db.audit(actor(), "user-delete", True, detail=username)
    console.print(f"[green]✓[/] user {username} deleted")


# -- API tokens --------------------------------------------------------------------


@token_app.command("create")
def token_create(
    ctx: typer.Context,
    name: Annotated[str, typer.Argument(help="What uses it, e.g. claude.")],
    user: Annotated[str, typer.Option("--user", help="Account the token acts as.")] = "admin",
    write: Annotated[bool, typer.Option("--write", help="Allow actions (restart, deploy...). Default: read-only.")] = False,
    create: Annotated[bool, typer.Option("--create", help="--write, plus creating apps from the repositories "
                                                          "allowed in Settings → Claude.")] = False,
    days: Annotated[int, typer.Option("--days", help="Expires after N days (0: never).")] = 90,
    apps: Annotated[list[str] | None, typer.Option("--app", help="Only this app (repeat for several). "
                                                                 "Default: every app and the whole server.")] = None,
    ips: Annotated[list[str] | None, typer.Option("--ip", help="Only usable from this address or network "
                                                               "(CIDR; repeat for several). Default: anywhere.")] = None,
) -> None:
    """Create a token. It is shown once: Mas only keeps its hash."""
    import time

    env: Env = ctx.obj
    account = _get_user(env, user)
    if account["role"] != "admin":
        fail(f"{user} is not an administrator: its token could not reach the server routes")
    name = name.strip()[:60] or "token"
    token = auth.new_api_token()
    expires = time.time() + days * 86400 if days > 0 else None
    scope = "create" if create else "write" if write else "read"
    apps = sorted(set(apps or []))
    unknown = [a for a in apps if env.db.get_app(a) is None]
    if unknown:
        fail(f"unknown apps: {', '.join(unknown)}")
    if apps and create:
        fail("a token limited to some apps cannot create new ones: drop --create or --app")
    try:
        nets = auth.token_networks(ips or [])
    except ValueError as exc:
        fail(str(exc))
    env.db.create_api_token(name, auth.hash_token(token), account["id"], scope, expires, apps or None, nets or None)
    env.db.audit(actor(), "api-token-create", True,
                 detail=f"{name} ({scope}, {user}{'; apps: ' + ', '.join(apps) if apps else ''}"
                        f"{'; from: ' + ', '.join(nets) if nets else ''})")
    console.print(f"[green]✓[/] token [bold]{name}[/] ({scope}"
                  f"{f', {days} days' if expires else ', no expiry'}). Copy it now, it will not be shown again:")
    console.print(token, soft_wrap=True, highlight=False)


@token_app.command("list")
def token_list(ctx: typer.Context) -> None:
    """List tokens (never their value)."""
    env: Env = ctx.obj
    rows = env.db.list_api_tokens()
    if not rows:
        console.print("no API token")
        return
    table = Table("id", "name", "scope", "apps", "from", "user", "created", "expires", "last used", "last address")
    for r in rows:
        exp = datetime.fromtimestamp(r["expires_at"], timezone.utc).strftime("%Y-%m-%d") if r["expires_at"] else "never"
        try:
            limited = ", ".join(json.loads(r["apps"])) if r.get("apps") else "all"
        except ValueError:
            limited = "none (unreadable)"
        try:
            where = ", ".join(json.loads(r["ips"])) if r.get("ips") else "anywhere"
        except ValueError:
            where = "nowhere (unreadable)"
        table.add_row(str(r["id"]), r["name"], r["scope"], limited, where, r["username"], r["created_at"][:10], exp,
                      (r["last_used"] or "never")[:16], r.get("last_ip") or "-")
    console.print(table)


@token_app.command("revoke")
def token_revoke(ctx: typer.Context, token_id: Annotated[int, typer.Argument(help="Id from `mas token list`.")]) -> None:
    """Revoke a token immediately."""
    env: Env = ctx.obj
    if not env.db.delete_api_token(token_id):
        fail(f"no token {token_id}")
    env.db.audit(actor(), "api-token-revoke", True, detail=str(token_id))
    console.print(f"[green]✓[/] token {token_id} revoked")


# -- health (phase 2.5) ------------------------------------------------------------

LEVEL_STYLE = {"error": "[bold red]error[/]", "warning": "[dark_orange]warn [/]", "info": "[cyan]info [/]"}


@app.command()
def doctor(
    ctx: typer.Context,
    no_dns: Annotated[bool, typer.Option("--no-dns", help="Skip DNS resolution checks.")] = False,
    fix: Annotated[bool, typer.Option("--fix", help="Apply the safe one-click fixes of the Health page, then check "
                                                    "again (asks first; risky ones are only listed).")] = False,
    yes: Annotated[bool, typer.Option("--yes", "-y", help="With --fix: do not ask.")] = False,
) -> None:
    """Check certificates, certbot renewal, nginx, DNS, backups and this server (read-only without --fix)."""
    from mas.health import run_checks

    env: Env = ctx.obj
    checks = run_checks(env.host, env.config, dns=not no_dns, db=env.db)
    if fix:
        checks = _doctor_fix(env, checks, yes, dns=not no_dns)
    if not checks:
        console.print("[green]✓[/] no problem found")
        return
    for c in checks:
        console.print(f"{LEVEL_STYLE[c.level]} [bold]{c.title}[/] [dim]({c.category})[/]")
        if c.detail:
            console.print(f"       {c.detail}", markup=False, highlight=False)
        if c.fix:
            console.print(f"       [green]fix:[/] {c.fix}", highlight=False)
    errors = sum(c.level == "error" for c in checks)
    console.print(f"\n{errors} error(s), {sum(c.level == 'warning' for c in checks)} warning(s)")
    if errors:
        raise typer.Exit(1)


def _doctor_fix(env: "Env", checks: list, yes: bool, dns: bool) -> list:
    """Apply the fixes the Health page offers in one click (mas.healthfix), the safe ones only; the checks after."""
    from pathlib import Path

    from mas.health import run_checks
    from mas.healthfix import ACTIONS, FixError, HealthFixer

    fixable = [c for c in checks if c.action and c.target]
    safe = [c for c in fixable if not ACTIONS[c.action].get("danger")]
    for c in fixable:
        if c not in safe:
            console.print(f"[yellow]skipped[/] {ACTIONS[c.action]['label']} ({c.target}): it needs a person to "
                          "decide — Health page of the dashboard", highlight=False)
    if not safe:
        console.print("[dim]no safe fix to apply[/]")
        return checks
    for c in safe:
        console.print(f"  • {ACTIONS[c.action]['label']} — {c.target}", highlight=False)
    if not yes and not typer.confirm(f"Apply {len(safe)} fix(es)?", default=True):
        return checks
    def redeploy_now(app_ids: list[str]) -> str:
        deployer, done = _deployer(env), []
        for app_id in app_ids:
            rid = env.db.create_release(app_id, "manual", actor())
            ok = deployer.run(rid, echo=lambda line: console.print(line, markup=False, highlight=False))
            done.append(f"{app_id} {'deployed' if ok else f'failed (#{rid})'}")
        return ", ".join(done)

    fixer = HealthFixer(env.host, env.config, Path(env.db.path).parent / "backups", redeploy_now, env.db)
    for c in safe:
        try:
            result = fixer.apply(c.action, c.target)
        except FixError as exc:
            console.print(f"[red]✗[/] {ACTIONS[c.action]['label']} ({c.target}): {exc}", highlight=False)
            env.db.audit("cli", f"fix-{c.action}", False, detail=f"{c.target}: {exc}"[:500])
            continue
        mark = "[green]✓[/]" if result["ok"] else "[red]✗[/]"
        console.print(f"{mark} {ACTIONS[c.action]['label']} ({c.target})", highlight=False)
        if not result["ok"] and result.get("output"):
            console.print(f"       {str(result['output'])[-400:]}", markup=False, highlight=False)
        env.db.audit("cli", f"fix-{c.action}", bool(result["ok"]), detail=c.target)
    console.print("\n[bold]Checking again[/]")
    return run_checks(env.host, env.config, dns=dns, db=env.db)


@app.command()
def platform(
    ctx: typer.Context,
    as_json: Annotated[bool, typer.Option("--json", help="Print JSON.")] = False,
) -> None:
    """What this machine is (distribution, init, containers, web servers) and which features of Mas work on it."""
    import json

    from mas.platform import detect

    env: Env = ctx.obj
    info = detect(env.host)
    if as_json:
        print(json.dumps(info.as_dict(), indent=2))
        return
    console.print(f"[bold]{info.os_name}[/] ({info.family}, {info.arch or '?'}), init: [bold]{info.init}[/], "
                  f"packages: {info.package_manager or '?'}", highlight=False)
    console.print(f"containers: {info.container_engine or 'none'}"
                  f"{f' ({info.container_socket})' if info.container_socket else ''}, web servers: "
                  f"{', '.join(info.web_servers) or 'none'}, firewall: {info.firewall or 'none'}, "
                  f"MAC: {info.mac or 'none'}, cgroup: {info.cgroup or '?'}", highlight=False)
    for f in info.features:
        mark = "[green]✓[/]" if f.ok else "[dark_orange]✗[/]"
        console.print(f"{mark} [bold]{f.key}[/]: {f.detail}", highlight=False)
        if f.fix and not f.ok:
            console.print(f"    [green]fix:[/] {f.fix}", highlight=False)


@app.command()
def deps(
    ctx: typer.Context,
    app_id: Annotated[str | None, typer.Argument(help="Only this app.")] = None,
    check: Annotated[bool, typer.Option("--check", help="Ask the OSV database now instead of showing the last result.")] = False,
    on: Annotated[bool, typer.Option("--on", help="Turn the daily check on.")] = False,
    off: Annotated[bool, typer.Option("--off", help="Turn the daily check off (nothing is sent to OSV).")] = False,
    auto: Annotated[str | None, typer.Option("--auto", help="Automatic upgrades: push (commit and deploy, undone "
                                             "if the release fails), pr (pull request) or off.")] = None,
    update: Annotated[bool, typer.Option("--update", help="Upgrade the vulnerable packages of APP_ID now.")] = False,
) -> None:
    """Known vulnerabilities in the packages installed with each app (checked daily against osv.dev), upgraded automatically."""
    from mas.depaudit import DepAudit, upgrade_command
    from mas.depupdate import MODES, DepUpdater, UpdateError

    env: Env = ctx.obj
    audit = DepAudit(env.db, env.host, env.config)
    if on or off:
        audit.configure(on)
        console.print(f"[green]✓[/] daily dependency check {'on' if on else 'off'}")
        return
    updater = DepUpdater(env.db, env.host, env.config, lambda: _github_client(env), None, audit)
    if auto is not None:
        if auto not in MODES:
            fail(f"--auto: {', '.join(MODES)}")
        updater.configure(auto)
        console.print(f"[green]✓[/] automatic upgrades: {auto}")
        return
    if update:
        found = env.db.get_app(app_id) if app_id else None
        if found is None:
            fail("give the app to upgrade: mas deps APP_ID --update")
        audit.run([found], "cli")
        try:
            rec = updater.update(found, trigger="cli")
        except UpdateError as exc:
            fail(str(exc))
        if rec["state"] == "deploying" and not found.get("auto_deploy"):
            console.print("[dark_orange]the app does not deploy on push: run `mas deploy " + found["id"] + "`[/]")
        for t in rec.get("done") or []:
            console.print(f"[green]✓[/] {t['name']} {t['version']} → {t['now']}", highlight=False)
        for t in (rec.get("failed") or []) + (rec.get("manual") or []):
            console.print(f"[dark_orange]-[/] {t['name']} {t['version']}: {t.get('why') or 'not upgraded'}", highlight=False)
        if rec.get("pr"):
            console.print(f"pull request: {rec['pr'].get('url')}")
        if rec["state"] == "failed":
            fail(rec.get("error") or "the upgrade failed")
        return
    apps = None
    if app_id:
        found = env.db.get_app(app_id)
        if found is None:
            fail(f"unknown app {app_id}")
        apps = [found]
    if check:
        audit.run(apps, "cli")
    rows = [r for r in audit.report() if not app_id or r["app"] == app_id]
    total = 0
    for r in rows:
        if not r.get("at"):
            console.print(f"[dim]{r['app']}: not checked yet (mas deps --check)[/]")
            continue
        head = f"[bold]{r['app']}[/] [dim]{r['packages']} packages ({', '.join(r['lockfiles']) or 'no lock file'}), {r['at']}[/]"
        if r.get("error"):
            head += f" [dark_orange]{r['error']}[/]"
        console.print(head, highlight=False)
        for f in r["findings"]:
            total += 1
            style = "bold red" if f["direct"] or f["severity"] in ("critical", "high") else "dark_orange"
            ids = ", ".join(v["id"] for v in f["vulns"][:5])
            console.print(f"  [{style}]{f['name']} {f['version']}[/] {f['severity']} "
                          f"{'' if f['direct'] else '(sub-dependency) '}{ids}", highlight=False)
            if f["upgrade_to"]:
                console.print(f"     [green]fix:[/] {upgrade_command(f)}", highlight=False, markup=False)
    if not audit.settings()["enabled"]:
        console.print("[dim]The daily check is off (mas deps --on).[/]")
    console.print(f"[dim]Automatic upgrades: {updater.mode()} (mas deps --auto push|pr|off)[/]")
    if total:
        raise typer.Exit(1)


# -- GitHub & deployments (phase 3) ------------------------------------------------

github_app = typer.Typer(help="GitHub App configuration.", no_args_is_help=True)
app.add_typer(github_app, name="github")


def _github_client(env: Env):
    from mas.github import GitHubApp

    if not env.config.github_app_id:
        return None
    pem = env.host.read_bytes(env.config.github_private_key_path)
    return GitHubApp(env.config.github_app_id, pem) if pem else None


def _deployer(env: Env):
    from mas.deploy import Deployer
    from mas.state import Scanner

    scanner = Scanner(env.host, env.config, env.db)
    return Deployer(env.host, env.config, env.db, lambda: _github_client(env), find_service=scanner.get)


@github_app.command("setup")
def github_setup(ctx: typer.Context) -> None:
    """Configure an existing GitHub App by hand (the dashboard can create one for you)."""
    import secrets as pysecrets

    from mas.config import save_section

    env: Env = ctx.obj
    console.print("Create the App on https://github.com/settings/apps/new (see README), then:")
    app_id = typer.prompt("App ID", type=int)
    slug = typer.prompt("App slug (github.com/apps/<slug>)")
    pem_file = Path(typer.prompt("Path to the downloaded private key (.pem)"))
    if not pem_file.is_file():
        fail(f"{pem_file} not found")
    secret = typer.prompt("Webhook secret (empty = generate one)", default="", show_default=False) or \
        pysecrets.token_urlsafe(32)
    env.host.write_text(env.config.github_private_key_path, pem_file.read_text(), mode=0o600)
    save_section(env.host, "github", {"app_id": app_id, "app_slug": slug,
                                      "private_key_path": env.config.github_private_key_path,
                                      "webhook_secret": secret})
    env.db.audit(actor(), "github-app-setup", True, detail=f"app {slug} ({app_id})")
    console.print(f"[green]✓[/] saved. Webhook secret to paste in the App settings: [bold]{secret}[/]")
    console.print(f"Restart Mas to apply: {restart_hint()}")


@github_app.command("status")
def github_status(ctx: typer.Context) -> None:
    """Show the GitHub App and its installations."""
    from mas.github import GitHubError

    env: Env = ctx.obj
    gh = _github_client(env)
    if gh is None:
        fail("GitHub App not configured: Settings → GitHub in the dashboard, or `mas github setup`")
    try:
        console.print(f"App [bold]{env.config.github_app_slug}[/] (id {env.config.github_app_id})")
        for inst in gh.installations():
            console.print(f"  installed on {inst.get('account', {}).get('login')} (installation {inst['id']})")
    except GitHubError as exc:
        fail(str(exc))


@app.command("apps")
def apps_list(ctx: typer.Context) -> None:
    """List apps deployed from GitHub."""
    env: Env = ctx.obj
    table = Table(header_style="bold")
    for col in ("App", "Repository", "Domain", "Type", "Mode", "Live release", "Last deploy"):
        table.add_column(col)
    for a in env.db.list_apps():
        live = env.db.get_release(a["current_release"]) if a["current_release"] else None
        last = (env.db.list_releases(a["id"], 1) or [None])[0]
        table.add_row(a["id"], f"{a['repo']}@{a['branch']}", a["domain"] or "-", a["type"], a["mode"],
                      f"#{live['id']} {(live['sha'] or '')[:7]}" if live else "-",
                      f"#{last['id']} {last['status']}" if last else "-")
    console.print(table)


@app.command()
def deploy(ctx: typer.Context,
           app_id: Annotated[Optional[str], typer.Argument(help="App id (see `mas apps`).")] = None,
           all_apps: Annotated[bool, typer.Option("--all", help="Every app deployed from GitHub, one after "
                                                                "the other.")] = False) -> None:
    """Deploy the latest commit of an app's branch now (logs printed live)."""
    env: Env = ctx.obj
    if all_apps == bool(app_id):
        fail("give an app id, or --all")
    deployer = _deployer(env)
    targets = deployer.redeploy_targets() if all_apps else [app_id]
    if app_id and env.db.get_app(app_id) is None:
        fail(f"unknown app {app_id} (see `mas apps`)")
    failed = []
    for target in targets:
        if all_apps:
            console.print(f"[bold]== {target}[/]")
        rid = env.db.create_release(target, "manual", actor())
        if not deployer.run(rid, echo=lambda line: console.print(line, markup=False, highlight=False)):
            failed.append(f"{target} (#{rid})")
    if all_apps:
        console.print(f"{len(targets) - len(failed)}/{len(targets)} app(s) deployed")
    if failed:
        fail(f"failed: {', '.join(failed)}")


@app.command()
def releases(ctx: typer.Context, app_id: Annotated[str, typer.Argument()],
             limit: Annotated[int, typer.Option("--limit", "-n")] = 15) -> None:
    """List the releases of an app."""
    env: Env = ctx.obj
    table = Table(header_style="bold")
    for col in ("#", "Status", "Commit", "Trigger", "By", "When", "Folder"):
        table.add_column(col)
    style = {"live": "green", "failed": "red", "building": "yellow", "queued": "yellow"}
    for r in env.db.list_releases(app_id, limit):
        table.add_row(str(r["id"]), f"[{style.get(r['status'], 'dim')}]{r['status']}[/]",
                      f"{(r['sha'] or '')[:7]} {r['message'] or ''}"[:60], r["trigger"], r["actor"] or "-",
                      r["created_at"][:16].replace("T", " "), "kept" if r["path"] else "-")
    console.print(table)


@app.command()
def rollback(ctx: typer.Context, app_id: Annotated[str, typer.Argument()],
             release_id: Annotated[Optional[int], typer.Argument(help="Release to restore (default: previous).")]
             = None, yes: YesOption = False) -> None:
    """Put a previous release back in production."""
    env: Env = ctx.obj
    app_row = env.db.get_app(app_id)
    if app_row is None:
        fail(f"unknown app {app_id}")
    if release_id is None:
        candidates = [r for r in env.db.list_releases(app_id, 50)
                      if r["path"] and r["id"] != app_row["current_release"] and r["status"] in ("superseded", "live")]
        if not candidates:
            fail("no previous release available")
        release_id = candidates[0]["id"]
    target = env.db.get_release(release_id)
    if not target or target["app_id"] != app_id or not target["path"]:
        fail("this release is not available anymore")
    if not yes:
        typer.confirm(f"Roll {app_id} back to release #{release_id}?", abort=True)
    rid = env.db.create_release(app_id, "rollback", actor(), target["sha"])
    env.db.update_release(rid, path=target["path"], message=f"Rollback to #{release_id}: {target['message'] or ''}")
    if not _deployer(env).run(rid, echo=lambda line: console.print(line, markup=False, highlight=False)):
        fail(f"rollback #{rid} failed")


@app.command("deploy-watch")
def deploy_watch(ctx: typer.Context, state: Annotated[str, typer.Argument(help="on or off")] = "") -> None:
    """Show or set the watch after each deploy: an app that crashes in a loop or stops answering in the ten minutes
    after going live is rolled back to the previous release on its own (on by default)."""
    env: Env = ctx.obj
    if state not in ("", "on", "off"):
        fail("on or off")
    if state:
        env.db.set_setting("deploy:watch:off", "1" if state == "off" else None)
        env.db.audit(actor(), "deploy-watch", True, detail=state)
    console.print("on" if env.db.get_setting("deploy:watch:off") != "1" else "off")


@app.command("builds")
def builds_cmd(ctx: typer.Context) -> None:
    """GitHub Actions jobs run on the servers of Mas (set up on the Builds page): the latest ones."""
    env: Env = ctx.obj
    rows = env.db.list_builds(20)
    if not rows:
        console.print("no build yet (turn a repository on in the dashboard, Builds page)")
    for r in rows:
        when = time.strftime("%Y-%m-%d %H:%M", time.localtime(r["created_at"]))
        console.print(f"#{r['id']}  {when}  {r['status']}  {r['repo']}  {r['name'] or ''}"
                      + (f"  ({r['note']})" if r["note"] else ""), markup=False)


@app.command("jobs")
def jobs_cmd(ctx: typer.Context, app_id: Annotated[str, typer.Argument(help="the app")],
             run: Annotated[str, typer.Option("--run", help="run this job now (its name or id) and wait")] = "") -> None:
    """Scheduled jobs of an app (set on its page in the dashboard): schedule, next run, last result."""
    from mas.jobs import Jobs
    env: Env = ctx.obj
    app_row = env.db.get_app(app_id)
    if app_row is None:
        fail(f"unknown app {app_id}")
    jobs = Jobs(env.db, _deployer(env).run_job)
    if run:
        job = next((j for j in jobs.jobs(app_id) if run in (j["id"], j["name"])), None)
        if job is None:
            fail(f"no job {run!r} on {app_id}")
        env.db.audit(actor(), "job-run", True, service_id=app_id, detail=job["name"])
        jobs._run(app_row, job, "cli")
        last = jobs.runs(app_id)[-1]
        console.print(last["output"] or "(no output)", markup=False)
        if not last["ok"]:
            fail(f"{job['name']} failed (exit code {last['exit_code']})")
        console.print(f"[green]✓[/] {job['name']} done in {last['duration_s']} s")
        return
    view = jobs.overview(app_id)
    if not view["jobs"]:
        console.print("no scheduled job (add them on the app's page in the dashboard)")
    for j in view["jobs"]:
        nxt = time.strftime("%Y-%m-%d %H:%M", time.localtime(j["next_at"])) if j["next_at"] else "-"
        last = next((r for r in view["runs"] if r["job"] == j["id"]), None)
        result = "never run" if last is None else "ok" if last["ok"] else \
            "skipped" if last.get("skipped") else f"failed ({last['exit_code']})"
        console.print(f"{j['name']}  [dim]{j['schedule']}[/]  {'on' if j['enabled'] else 'off'}  next {nxt}  "
                      f"last {result}", markup=True)
        console.print(f"  $ {j['command']}", markup=False)


@backup_app.command("kept")
def backup_kept(ctx: typer.Context, app_id: Annotated[str, typer.Argument(help="the app")],
                now: Annotated[bool, typer.Option("--now", help="back up the kept folders now")] = False,
                restore: Annotated[str, typer.Option("--restore", help="restore this backup (its name)")] = "",
                yes: Annotated[bool, typer.Option("--yes", help="do not ask before restoring")] = False) -> None:
    """Backups of an app's kept folders (uploads, SQLite databases): list, back up now, restore."""
    from mas.kept_backups import KeptBackups
    from mas.stack_backups import BackupError
    env: Env = ctx.obj
    backups = KeptBackups(_deployer(env), keep=env.config.stacks_keep_backups)
    try:
        if now:
            name = backups.backup(app_id)
            check = backups.verify(app_id, name)
            env.db.audit(actor(), "kept-backup", True, service_id=app_id, detail=name)
            console.print(f"[green]✓[/] {backups.dir(app_id) / name} ({check['files']} files read back)")
            return
        if restore:
            if not yes and not typer.confirm(f"Replace the kept folders of {app_id} with {restore}? "
                                             "The current folder is kept in shared.before-restore."):
                raise typer.Exit(1)
            out = backups.restore(app_id, restore)
            env.db.audit(actor(), "kept-restore", True, service_id=app_id, detail=out[:300])
            console.print(f"[green]✓[/] {out}", markup=True)
            return
        backups._app(app_id)
    except BackupError as exc:
        fail(str(exc))
    rows = backups.list(app_id)
    if not rows:
        console.print(f"no backup yet in {backups.dir(app_id)}")
    for b in rows:
        check = b["check"]
        state = "" if check is None else "  read back ok" if check["ok"] else f"  CANNOT BE RESTORED: {check['error']}"
        console.print(f"{b['name']}  {b['size'] / 1048576:.1f} MB{state}", markup=False)


# -- Router port forwarding ---------------------------------------------------------

ROUTER_REPLACEMENT_SETTING = "replacement_router_snapshot"


@router_app.command("status")
def router_status(ctx: typer.Context) -> None:
    """Discover a local UPnP IGD router and list Mas-relevant capabilities."""
    import ipaddress
    from mas.router import RouterError, discover_gateway

    try:
        gateway = discover_gateway()
    except RouterError as exc:
        fail(str(exc))
    console.print(f"[green]✓[/] UPnP IGD found ({gateway.service_type})")
    try:
        external_ip = gateway.external_address()
        ip = ipaddress.ip_address(external_ip) if external_ip else None
        if ip and not ip.is_global:
            console.print(f"[yellow]![/] router WAN address {external_ip} is not public; check for CGNAT or double NAT")
        else:
            console.print(f"  WAN address: {external_ip or 'unknown'}")
    except RouterError as exc:
        console.print(f"[yellow]![/] could not read router WAN address: {exc}")
    console.print("  Mas can inspect and move existing TCP/UDP forwarding rules on this router.")


@router_app.command("switch")
def router_switch(
    ctx: typer.Context,
    old_address: Annotated[str, typer.Argument(help="Current server LAN IPv4 address.")],
    replacement_address: Annotated[str, typer.Argument(help="Replacement server LAN IPv4 address.")],
) -> None:
    """Move UPnP port mappings from the old server to its replacement."""
    import ipaddress
    import json
    from mas.router import RouterError, discover_gateway, switch_to

    env: Env = ctx.obj
    for address in (old_address, replacement_address):
        try:
            ip = ipaddress.ip_address(address)
        except ValueError:
            fail(f"invalid address: {address}")
        if (ip.version != 4 or (not ip.is_private and ip not in ipaddress.ip_network("100.64.0.0/10"))
                or ip.is_loopback or ip.is_link_local):
            fail("UPnP router switching requires private LAN IPv4 addresses")
    if env.db.get_setting(ROUTER_REPLACEMENT_SETTING):
        fail("a router replacement snapshot already exists; restore it before starting another switch")
    def save_snapshot(mappings: list[dict]) -> None:
        if mappings:
            env.db.set_setting(ROUTER_REPLACEMENT_SETTING,
                               json.dumps({"old": old_address, "replacement": replacement_address,
                                           "mappings": mappings}, separators=(",", ":")))

    try:
        gateway = discover_gateway()
        snapshot = switch_to(gateway, old_address, replacement_address, before_switch=save_snapshot)
    except RouterError as exc:
        fail(str(exc))
    if not snapshot:
        fail(f"no UPnP forwarding rules target {old_address}; no router settings changed")
    env.db.audit(actor(), "replacement-router-switch", True,
                 detail=f"{len(snapshot)} mapping(s): {old_address} -> {replacement_address}")
    console.print(f"[green]✓[/] {len(snapshot)} router mapping(s) moved to {replacement_address}")
    console.print("  Restore the original target after maintenance with: mas router restore")


@router_app.command("restore")
def router_restore(ctx: typer.Context) -> None:
    """Restore the router mappings saved by `mas router switch`."""
    import json
    from mas.router import RouterError, discover_gateway, restore

    env: Env = ctx.obj
    raw = env.db.get_setting(ROUTER_REPLACEMENT_SETTING)
    if not raw:
        fail("no saved router replacement snapshot")
    try:
        snapshot = json.loads(raw)
        gateway = discover_gateway()
        count = restore(gateway, snapshot["mappings"], snapshot["replacement"], snapshot["old"])
    except (ValueError, KeyError, RouterError) as exc:
        fail(str(exc))
    env.db.set_setting(ROUTER_REPLACEMENT_SETTING, None)
    env.db.audit(actor(), "replacement-router-restore", True,
                 detail=f"{count} mapping(s): {snapshot['replacement']} -> {snapshot['old']}")
    console.print(f"[green]✓[/] {count} router mapping(s) restored to {snapshot['old']}")


# -- DNS providers -----------------------------------------------------------------

dns_app = typer.Typer(help="DNS providers (OVH, Cloudflare, Gandi, Hetzner, DigitalOcean, Porkbun) and server IPs.",
                      no_args_is_help=True)
app.add_typer(dns_app, name="dns")


@dns_app.command("connect")
def dns_connect(
    ctx: typer.Context,
    provider: Annotated[str, typer.Argument(help="ovh, cloudflare, gandi, hetzner, digitalocean or porkbun")],
) -> None:
    """Connect a DNS provider account (credentials are verified, then stored encrypted)."""
    from mas.dns import load_providers, save_providers
    from mas.dnsproviders import PROVIDERS, DnsError, make_provider

    env: Env = ctx.obj
    if provider not in PROVIDERS:
        fail(f"provider must be one of {', '.join(PROVIDERS)}")
    cls = PROVIDERS[provider]
    console.print(f"[bold]{cls.label}[/]: {cls.help}")
    for name, url in cls.token_urls.items():
        console.print(f"  {'' if name == 'default' else name + ': '}{url}")
    creds = {}
    for f in cls.fields:
        if f.options:
            creds[f.name] = typer.prompt(f"{f.label} ({'/'.join(f.options)})", default=f.options[0])
        else:
            creds[f.name] = typer.prompt(f.label, hide_input=f.secret).strip()
    try:
        client = make_provider(provider, creds)
        account, zones = client.verify(), client.zones()
    except DnsError as exc:
        fail(str(exc))
        return
    connected = load_providers(env.host, env.config, env.db)
    connected[provider] = {"creds": creds, "account": account}
    save_providers(env.host, env.config, env.db, connected)
    env.db.audit(actor(), "dns-connect", True, detail=f"{cls.label} {account}")
    console.print(f"[green]✓[/] {cls.label} connected ({account}): {', '.join(zones) or 'no zone'}")


@dns_app.command("status")
def dns_status(ctx: typer.Context) -> None:
    """Show connected providers and the IPs used for new records."""
    from mas.dns import load_providers, server_ips
    from mas.dnsproviders import PROVIDERS

    env: Env = ctx.obj
    connected = load_providers(env.host, env.config, env.db)
    for ptype, entry in connected.items():
        console.print(f"{PROVIDERS[ptype].label}: {entry.get('account')}")
    if not connected:
        console.print("[dim]no DNS provider connected (mas dns connect <provider>)[/]")
    ipv4, ipv6 = server_ips(env.db, env.config)
    console.print(f"IPv4: {ipv4 or '[dim]not set (mas dns ip <address>)[/]'}")
    console.print(f"IPv6: {ipv6 or '[dim]-[/]'}")


@dns_app.command("ip")
def dns_ip(ctx: typer.Context, ipv4: Annotated[str, typer.Argument(help="Public IPv4 of this server.")],
           ipv6: Annotated[Optional[str], typer.Option(help="Public IPv6 (adds AAAA records).")] = None) -> None:
    """Set the public IPs that new DNS records point to."""
    from mas.dns import IPV4_KEY, IPV6_KEY
    from mas.ovh import OvhError, validate_ip

    env: Env = ctx.obj
    try:
        v4, v6 = validate_ip(ipv4, 4), validate_ip(ipv6, 6)
    except OvhError as exc:
        fail(str(exc))
        return
    env.db.set_setting(IPV4_KEY, v4)
    env.db.set_setting(IPV6_KEY, v6)
    console.print(f"[green]✓[/] new records will point to {v4}" + (f" and {v6}" if v6 else ""))


@dns_app.command("set")
def dns_set(ctx: typer.Context, zone: Annotated[str, typer.Argument(help="a connected zone, e.g. example.com")],
            name: Annotated[str, typer.Argument(help="the name in the zone (@ for the zone itself), e.g. mail._domainkey")],
            rtype: Annotated[str, typer.Argument(help="A, AAAA, CNAME or TXT")],
            target: Annotated[str, typer.Argument(help="the value (A/AAAA: empty for this server's IP)")] = "",
            overwrite: Annotated[bool, typer.Option("--overwrite", help="replace a different value")] = False) -> None:
    """Write one DNS record with no app: a mail server name, SPF, DKIM, DMARC, a verification TXT. Nothing deleted."""
    from mas.dns import server_ips, zone_index
    from mas.dnsproviders import DnsError, set_record

    env: Env = ctx.obj
    sub = "" if name in ("@", "") else name
    rtype = rtype.strip().upper()
    if not target and rtype in ("A", "AAAA"):
        target = server_ips(env.db, env.config)[0 if rtype == "A" else 1] or ""
        if not target:
            fail("set this server's public IP first (mas dns ip)")
    index, errors = zone_index(env.host, env.config, env.db)
    provider = index.get(zone.strip().lower().rstrip("."))
    if provider is None:
        fail(f"{zone} is not in a connected DNS account" + (f" ({'; '.join(errors)})" if errors else ""))
    try:
        result = set_record(provider, zone.strip().lower().rstrip("."), sub, rtype, target, overwrite)
    except DnsError as exc:
        fail(str(exc))
        return
    env.db.audit(actor(), "dns-record", True, detail=f"{result['domain']} ({result['provider']}): "
                 f"{'; '.join(result['changes'])}")
    console.print(f"[green]✓[/] {result['domain']}: {'; '.join(result['changes'])}")


@dns_app.command("zones")
def dns_zones(ctx: typer.Context) -> None:
    """List the domains of every connected provider."""
    from mas.dns import zone_index

    env: Env = ctx.obj
    index, errors = zone_index(env.host, env.config, env.db)
    for zone, provider in sorted(index.items()):
        console.print(f"{zone}  [dim]{provider.label}[/]")
    for error in errors:
        err_console.print(f"[yellow]{error}[/]")


cert_app = typer.Typer(help="Certificates beyond the one each app gets: a wildcard one through the DNS provider.",
                       no_args_is_help=True)
app.add_typer(cert_app, name="cert")
acme_dns_app = typer.Typer(help="DNS-01 hooks that certbot calls (not meant to be run by hand).", no_args_is_help=True,
                           hidden=True)
app.add_typer(acme_dns_app, name="acme-dns")


@cert_app.command("wildcard")
def cert_wildcard(
    ctx: typer.Context,
    domain: Annotated[str, typer.Argument(help="example.com: the certificate covers example.com and *.example.com")],
) -> None:
    """Get *.DOMAIN through the DNS-01 challenge, with the DNS provider connected in Mas (renewed by itself).

    Every app whose names it covers (previews pr12.DOMAIN included) uses it at its next deploy instead of asking
    Let's Encrypt for a certificate of its own."""
    from mas.acme import AcmeError
    from mas.acmedns import AcmeDnsError, certbot_argv, issue, zone_of
    from mas.dns import zone_index

    env: Env = ctx.obj
    domain = domain.strip().lower().removeprefix("*.")
    try:
        certbot_argv(env.host, env.config, domain)
    except (AcmeDnsError, AcmeError) as exc:
        fail(str(exc))
        return
    index, errors = zone_index(env.host, env.config, env.db)
    if zone_of(domain, list(index)) is None:
        fail(f"no DNS provider connected in Mas hosts {domain} (mas dns connect <provider>)"
             + (f": {'; '.join(errors)}" if errors else ""))
    console.print(f"certbot: *.{domain} and {domain} through DNS-01 (about {env.config.acme_dns_wait * 2 + 30} s)")
    ok, out = issue(env.host, env.config, domain)
    env.db.audit(actor(), "cert-wildcard", ok, detail=f"*.{domain}")
    if not ok:
        fail(f"certbot failed:\n{out[-2000:]}")
    console.print(f"[green]✓[/] /etc/letsencrypt/live/mas-wildcard-{domain}: apps under {domain} use it at their "
                  "next deploy")


@acme_dns_app.command("auth")
def acme_dns_auth(ctx: typer.Context) -> None:
    """certbot --manual-auth-hook: write the TXT record of the challenge."""
    from mas.acmedns import AcmeDnsError, auth

    env: Env = ctx.obj
    try:
        name = auth(env.host, env.config, env.db)
    except AcmeDnsError as exc:
        fail(str(exc))
        return
    print(f"{name}: TXT written")


@acme_dns_app.command("cleanup")
def acme_dns_cleanup(ctx: typer.Context) -> None:
    """certbot --manual-cleanup-hook: the record stays, to be reused at the next renewal."""
    from mas.acmedns import AcmeDnsError, cleanup

    env: Env = ctx.obj
    try:
        cleanup(env.host)
    except AcmeDnsError as exc:
        fail(str(exc))


@app.command("domain")
def set_domain(
    ctx: typer.Context,
    app_id: Annotated[str, typer.Argument(help="App id (see `mas apps`).")],
    domain: Annotated[str, typer.Argument(help="e.g. test.example.com")],
    no_dns: Annotated[bool, typer.Option("--no-dns", help="Do not create the DNS record.")] = False,
    overwrite: Annotated[bool, typer.Option(help="Replace a record pointing elsewhere.")] = False,
) -> None:
    """Give an app a domain: DNS record at your registrar, then nginx + HTTPS (redeploys)."""
    from mas.deploy import DOMAIN_RE, domain_conflict, vhost_paths
    from mas.dns import server_ips, zone_index
    from mas.dnsproviders import DnsError, point_domain
    import json

    from mas.domains import aliases_for, point_www

    env: Env = ctx.obj
    domain = domain.strip().lower()
    target = env.db.get_app(app_id)
    if target is None:
        fail(f"unknown app {app_id}")
    if target["mode"] != "managed":
        fail("an adopted service keeps its own nginx vhost and domain")
    if not DOMAIN_RE.fullmatch(domain):
        fail(f"invalid domain: {domain}")
    conflict = domain_conflict(env.host, domain, set(vhost_paths(app_id)))
    if conflict:
        fail(f"{domain} is already served by {conflict}")
    if not no_dns:
        index, _ = zone_index(env.host, env.config, env.db)
        zones = [z for z in index if domain == z or domain.endswith("." + z)]
        if not zones:
            fail(f"no connected DNS zone for {domain} (use --no-dns if its DNS is managed elsewhere)")
        ipv4, ipv6 = server_ips(env.db, env.config)
        if not ipv4:
            fail("set the server IP first: mas dns ip <address>")
        zone = max(zones, key=len)
        try:
            result = point_domain(index[zone], zone, domain[: -len(zone)].rstrip("."), ipv4, ipv6, overwrite)
        except DnsError as exc:
            fail(f"{exc}" + ("" if overwrite else " (use --overwrite to replace it)"))
            return
        result["changes"] += point_www(index[zone], zone, domain[: -len(zone)].rstrip("."), ipv4, ipv6)
        for change in result["changes"]:
            console.print(f"DNS ({result['provider']}): {change}")
    aliases = aliases_for(env.db, app_id, domain, json.loads(target.get("aliases") or "[]"),
                          old_domain=target["domain"])
    if aliases:
        console.print(f"Also served as: {', '.join(aliases)}")
    env.db.update_app(app_id, domain=domain, aliases=json.dumps(aliases) if aliases else None)
    env.db.audit(actor(), "app-domain", True, detail=f"{app_id} → {domain}")
    rid = env.db.create_release(app_id, "manual", actor())
    if not _deployer(env).run(rid, echo=lambda line: console.print(line, markup=False, highlight=False)):
        fail(f"release #{rid} failed")


# -- server ----------------------------------------------------------------------


@app.command()
def serve(
    ctx: typer.Context,
    host: Annotated[str, typer.Option(help="Bind address (loopback only).")] = "127.0.0.1",
    port: Annotated[Optional[int], typer.Option(help="Port (default from config: 7070).")] = None,
    insecure_cookie: Annotated[bool, typer.Option(hidden=True, help="Allow cookies over plain HTTP (dev).")] = False,
) -> None:
    """Run the API and the dashboard (used by mas.service); an agent serves the cluster calls only."""
    import uvicorn

    from mas.api import create_app

    from mas.lan import Beacon

    env: Env = ctx.obj
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    if env.config.cluster_role == "agent":
        from mas.agent import create_agent_app
        from mas.cluster import ClusterError, validate_address
        try:  # an agent listens on the private network, never on a public address
            host = validate_address(env.config.cluster_address or "")
        except ClusterError as exc:
            fail(f"agent: [cluster] address in /etc/mas/config.toml: {exc}")
        agent = create_agent_app(env.host, env.config, env.db)
        Beacon(agent.state.cluster).start()
        agent.state.takeover.start()
        uvicorn.run(agent, host=host, port=port or env.config.port,
                    proxy_headers=False, server_header=False, log_level="warning")
        return
    try:
        loopback = ipaddress.ip_address(host).is_loopback
    except ValueError:
        loopback = host == "localhost"
    if not loopback:
        fail("Mas only listens on loopback; expose it through nginx (deploy/nginx-mas.conf)")
    if insecure_cookie:
        env.config.cookie_secure = False
    application = create_app(env.host, env.config, env.db)
    application.state.lan_port = port or env.config.port
    if env.config.cluster_discoverable or env.db.list_cluster_tokens():
        Beacon(application.state.cluster).start()
    application.state.takeover.start()
    # No line per request: the dashboard polls every few seconds, and journald would write (and keep) every one of
    # them. Actions are in Mas's own history; errors still reach the journal.
    logging.getLogger("httpx2").setLevel(logging.WARNING)  # the robot's and MCP's in-process calls
    uvicorn.run(application, host=host, port=port or env.config.port, access_log=False,
                proxy_headers=False, server_header=False, log_level="info")


agent_app = typer.Typer(help="This server as an agent of a cluster: no dashboard, driven by the primary server.",
                        no_args_is_help=True)
app.add_typer(agent_app, name="agent")


@agent_app.command("init")
def agent_init(
    ctx: typer.Context,
    address: Annotated[str, typer.Option(help="Private address of this server (VPC, WireGuard, Tailscale).")],
    name: Annotated[Optional[str], typer.Option(help="Name shown in the cluster (default: hostname).")] = None,
    restart: Annotated[bool, typer.Option(help="Restart mas to apply.")] = True,
) -> None:
    """Make this server an agent and print the join token to paste on the primary server."""
    from mas.cluster import Cluster, ClusterError, validate_address
    from mas.config import CONFIG_PATH, save_section
    from mas.deploy import Deployer

    env: Env = ctx.obj
    try:
        address = validate_address(address)
    except ClusterError as exc:
        fail(str(exc))
    save_section(env.host, "cluster", {"role": "agent", "address": address}, CONFIG_PATH)
    cluster = Cluster(env.host, env.config, env.db, Deployer(env.host, env.config, env.db, lambda: None))
    cluster.configure(name, address)
    token = cluster.create_token("primary")
    if restart:
        env.host.run(["systemctl", "restart", "mas"], timeout=60)
    console.print(f"[green]✓[/] {cluster.name()} is an agent, listening on {address}:{env.config.port}\n")
    console.print("On the primary server: Servers → Add a server")
    console.print(f"  address: [bold]http://{address}:{env.config.port}[/]")
    console.print(f"  token:   [bold]{token}[/]   (shown once)\n")
    console.print("[dim]Open the port on the private network only. To show the dashboard again: "
                  "sudo mas agent leave[/]")


@agent_app.command("token")
def agent_token(ctx: typer.Context) -> None:
    """Create another join token (the previous ones keep working until revoked)."""
    from mas.cluster import Cluster
    from mas.deploy import Deployer

    env: Env = ctx.obj
    cluster = Cluster(env.host, env.config, env.db, Deployer(env.host, env.config, env.db, lambda: None))
    console.print(cluster.create_token("primary"))


@agent_app.command("promote")
def agent_promote(
    ctx: typer.Context,
    force: Annotated[bool, typer.Option("--force", help="Even if the former primary still answers.")] = False,
    restart: Annotated[bool, typer.Option(help="Restart mas as the primary.")] = True,
) -> None:
    """The primary is out of service: make this server the primary, from the state it last sent."""
    from mas.cluster import Cluster, ClusterError
    from mas.deploy import Deployer

    env: Env = ctx.obj
    cluster = Cluster(env.host, env.config, env.db, Deployer(env.host, env.config, env.db, lambda: None))
    try:
        done = cluster.promote(force=force)
    except ClusterError as exc:
        fail(str(exc))
    console.print(f"[green]✓[/] {cluster.name()} is the primary now (epoch {done['epoch']}, "
                  f"replacing {done['former_primary'] or 'the former primary'})")
    console.print(f"  apps rebuilt here at restart: {', '.join(done['apps']) or 'none'}")
    for note in done["notes"]:
        console.print(f"  [yellow]![/] {note}")
    if done["domains"]:
        console.print("\n[bold]Point these domains to this server[/] (DNS A/AAAA records), then the certificates follow:")
        console.print("  " + ", ".join(done["domains"]))
    console.print("\nDashboard: through nginx as before (sudo bash deploy/install.sh --domain <dashboard domain>), "
                  "or right now: ssh -L 7070:127.0.0.1:7070 <you>@<this server>, then http://localhost:7070")
    if restart:
        env.host.run(["systemctl", "restart", "mas"], timeout=60)


@agent_app.command("rotate-tokens")
def agent_rotate_tokens(ctx: typer.Context) -> None:
    """On the primary: give every server it drives a new join token (after a promotion, the former primary
    still holds the old ones)."""
    from mas.cluster import Cluster
    from mas.deploy import Deployer

    env: Env = ctx.obj
    cluster = Cluster(env.host, env.config, env.db, Deployer(env.host, env.config, env.db, lambda: None))
    notes = cluster.rotate_tokens()
    for note in notes:
        console.print(f"  [yellow]![/] {note}")
    if notes:
        raise typer.Exit(1)
    console.print(f"[green]✓[/] new join tokens on {len(env.db.list_cluster_servers())} server(s)")


@agent_app.command("leave")
def agent_leave(ctx: typer.Context, restart: Annotated[bool, typer.Option(help="Restart mas to apply.")] = True) -> None:
    """Back to a normal Mas with its dashboard (the copies it runs keep running until removed)."""
    from mas.config import CONFIG_PATH, save_section

    env: Env = ctx.obj
    save_section(env.host, "cluster", {"role": "primary"}, CONFIG_PATH)
    if restart:
        env.host.run(["systemctl", "restart", "mas"], timeout=60)
    console.print("[green]✓[/] this server is a normal Mas again (dashboard on 127.0.0.1, behind nginx)")


cluster_app = typer.Typer(help="Servers of the network: find them, accept one that asks to drive this server.",
                          no_args_is_help=True)
app.add_typer(cluster_app, name="cluster")


def _cluster(env: Env):
    from mas.cluster import Cluster
    from mas.deploy import Deployer
    return Cluster(env.host, env.config, env.db, Deployer(env.host, env.config, env.db, lambda: None))


@cluster_app.command("find")
def cluster_find(ctx: typer.Context) -> None:
    """The other servers of the private network that run Mas."""
    from mas.lan import Finder

    found = Finder(_cluster(ctx.obj)).look(deep=True)
    for s in found:
        state = "driven by another Mas" if s["driven"] else "can be added from the Servers page"
        console.print(f"  [bold]{escape(s['name'])}[/]  {s['address']}  [dim]{state}[/]")
    if not found:
        console.print("no other Mas answers on the private network; on the other server: sudo mas cluster open")


@cluster_app.command("requests")
def cluster_requests(ctx: typer.Context) -> None:
    """The servers that ask to drive this one, with the code each shows."""
    from mas.pairing import Pairing

    waiting = Pairing(_cluster(ctx.obj)).requests()
    for r in waiting:
        console.print(f"  [bold]{escape(r['name'])}[/] ({r['address']})  code [bold]{r['code'][:3]} {r['code'][3:]}[/]")
    console.print("Accept one only if its page shows the same code: sudo mas cluster accept <code>" if waiting
                  else "no server asks to drive this one")


@cluster_app.command("accept")
def cluster_accept(
    ctx: typer.Context,
    code: Annotated[list[str], typer.Argument(help="The six digits shown on the other server.")],
) -> None:
    """Let the server that shows this code drive this one (it can deploy code here, like root)."""
    from mas.cluster import ClusterError
    from mas.pairing import Pairing

    env: Env = ctx.obj
    pairing = Pairing(_cluster(env))
    typed = re.sub(r"\D", "", "".join(code))
    match = [r for r in pairing.requests() if r["code"] == typed]
    if len(match) != 1:
        fail("no request with this code. If the other server shows another code, refuse: someone may be in between")
    try:
        done = pairing.accept(match[0]["id"], actor())
    except ClusterError as exc:
        fail(str(exc))
    console.print(f"[green]✓[/] {escape(done['name'])} ({done['address']}) drives this server now")
    for note in done["notes"]:
        console.print(f"  {note}")


@cluster_app.command("open")
def cluster_open(ctx: typer.Context) -> None:
    """Let the servers of the private networks find this one through the firewall (ports 7070/tcp and 7071/udp)."""
    notes = _cluster(ctx.obj).open_to_network()
    for note in notes:
        console.print(f"  {note}")
    if not notes:
        console.print("no firewall to change, or no private address on this server")


def _discoverable(env: Env, value: bool, restart: bool) -> None:
    from mas.config import CONFIG_PATH, save_section
    save_section(env.host, "cluster", {"discoverable": value}, CONFIG_PATH)
    if restart:
        env.host.run(["systemctl", "restart", "mas"], timeout=60)


@cluster_app.command("hide")
def cluster_hide(ctx: typer.Context, restart: Annotated[bool, typer.Option(help="Restart mas to apply.")] = True) -> None:
    """Stop answering the other servers of the network (one already accepted keeps driving this one)."""
    _discoverable(ctx.obj, False, restart)
    console.print("[green]✓[/] this server cannot be found anymore")


@cluster_app.command("show")
def cluster_show(ctx: typer.Context, restart: Annotated[bool, typer.Option(help="Restart mas to apply.")] = True) -> None:
    """Answer the other servers of the network again."""
    _discoverable(ctx.obj, True, restart)
    console.print("[green]✓[/] this server can be found from the Servers page of another one")


@cluster_app.command("vip")
def cluster_vip(
    ctx: typer.Context,
    address: Annotated[Optional[str], typer.Argument(help="A free address of the local network; nothing: show it.")] = None,
    suggest: Annotated[bool, typer.Option("--suggest", help="Look for a free address.")] = False,
    remove: Annotated[bool, typer.Option("--remove", help="Give the address up.")] = False,
) -> None:
    """The virtual IP the router's port forwards point at: carried next to this server's own address."""
    from mas.cluster import ClusterError
    from mas.vip import VirtualIp

    env: Env = ctx.obj
    vip = VirtualIp(_cluster(env))
    try:
        if suggest:
            console.print(vip.suggest() or "no free address found: choose one in your router's page")
            return
        if address or remove:
            if remove and address:
                fail("give an address or --remove, not both")
            if vip.cluster.driven_by() or vip.cluster.superseded():
                fail("another server leads this cluster: set the address there")
            vip.set(address)
            env.db.audit(actor(), "cluster-vip", True, detail=address or "none")
        status, only = vip.status(), vip.own_ports()
    except ClusterError as exc:
        fail(str(exc))
    if status is None:
        console.print("no virtual IP")
        return
    console.print(f"[green]✓[/] {status['address']} is carried by this server ({status['interface']})" if status["held"]
                  else f"[yellow]{status['address']} is not carried by this server[/]")
    if only:
        console.print(f"[yellow]These ports answer on the server's own address only:[/] {', '.join(map(str, only))}")


@app.command("replacement-prepare")
def replacement_prepare(
    ctx: typer.Context,
    remote: Annotated[str, typer.Argument(help="SSH target of the prepared replacement, in user@host form.")],
    final: Annotated[bool, typer.Option("--final", help="Stop Mas, nginx and Docker during the final file sync.")] = False,
) -> None:
    """Copy Mas configuration, apps, service data and TLS files to a temporary host."""
    from mas.replacement import Replacement, ReplacementError

    env: Env = ctx.obj
    try:
        result = Replacement(env.host).prepare(remote, final=final)
    except ReplacementError as exc:
        fail(str(exc))
    console.print(f"[green]✓[/] Replacement synchronized: {result['remote']}")
    console.print("  copied: " + ", ".join(result["paths"]))
    console.print("  " + result["next"])


def _need_root(env: "Env") -> None:
    if env.host.euid != 0:
        fail(f"Mas needs administrator rights for this. Run: [bold]{sudo_hint(sys.argv[1:])}[/]")


@backup_app.command("create")
def backup_create(
    ctx: typer.Context,
    output: Annotated[Optional[Path], typer.Option("--output", "-o", help="Folder to write into (default /var/lib/mas/backups/mas).")] = None,
    keep: Annotated[int, typer.Option(help="Backups kept in the folder (0: keep all).")] = 7,
) -> None:
    """Back up Mas: database snapshot, secret key, config and GitHub App key, in one private archive."""
    from mas import selfbackup

    env: Env = ctx.obj
    _need_root(env)
    try:
        path = selfbackup.create(env.config, output, keep)
    except selfbackup.SelfBackupError as exc:
        fail(str(exc))
    env.db.audit(actor(), "mas-backup", True, detail=path.name)
    env.db.set_setting(selfbackup.FAILED, "")  # a backup works again
    console.print(f"[green]✓[/] {path} ({path.stat().st_size // 1024} KiB)")
    console.print("[yellow]It holds the keys that decrypt your secrets:[/] copy it off this server, keep it private.")


@backup_app.command("list")
def backup_list(ctx: typer.Context, directory: Annotated[Optional[Path], typer.Argument()] = None) -> None:
    """List the backups of Mas."""
    from mas import selfbackup

    rows = selfbackup.list_backups(directory or selfbackup.BACKUP_DIR)
    if not rows:
        console.print("[dim]no backup (create one with `sudo mas backup create`)[/]")
    for r in rows:
        console.print(f"{r['name']}  {r['size'] // 1024} KiB")


@backup_app.command("key")
def backup_key(
    ctx: typer.Context,
    rotate: Annotated[bool, typer.Option("--rotate", help="Make a new key for the next copies (when the old one "
                                                          "may be known by someone else). Earlier copies keep theirs.")] = False,
) -> None:
    """Show the recovery key of the remote copies (they are encrypted with it): write it down off this server."""
    from mas.notify import Notifier
    from mas.offsite import Offsite

    env: Env = ctx.obj
    _need_root(env)
    offsite = Offsite(env.db, Notifier(env.db, env.host, env.config))
    if rotate:
        key = offsite.rotate_key()
        env.db.audit(actor(), "mas-backup-key", True, detail="recovery key replaced (CLI)")
        console.print("New recovery key: the next copies are encrypted with it. [yellow]Keep the old one too[/]: the "
                      "copies already sent open only with it.")
        console.print(key, highlight=False, soft_wrap=True)
        return
    key = offsite.reveal_key()
    env.db.audit(actor(), "mas-backup-key", True, detail="recovery key shown (CLI)")
    console.print(key, highlight=False, soft_wrap=True)
    console.print("[yellow]Keep it outside this server[/] (password manager, paper): a new server needs it to "
                  "restore a remote copy (mas backup restore <file>.enc --key …).")


@backup_app.command("verify-remote")
def backup_verify_remote(ctx: typer.Context) -> None:
    """Download the last copy sent to the S3 storage, decrypt it and check it as a restore would."""
    from mas.notify import Notifier
    from mas.offsite import Offsite, OffsiteError

    env: Env = ctx.obj
    _need_root(env)
    try:
        result = Offsite(env.db, Notifier(env.db, env.host, env.config)).verify()
    except OffsiteError as exc:
        fail(f"the last copy is not usable: {exc}")
    console.print(f"[green]✓[/] {result['name']}: downloaded, decrypted and checked "
                  f"(Mas {result.get('version') or '?'}, database + {', '.join(result.get('files') or []) or 'no file'})")


def _ask_key(key: Optional[str]) -> str:
    return key or typer.prompt("Recovery key (masbk1-…)", hide_input=True)


@backup_app.command("decrypt")
def backup_decrypt(
    source: Annotated[Path, typer.Argument(exists=True, dir_okay=False, help="An encrypted copy (*.enc).")],
    output: Annotated[Path, typer.Option("--output", "-o", help="Where to write the decrypted archive.")],
    key: Annotated[Optional[str], typer.Option("--key", help="The recovery key (asked when missing).")] = None,
) -> None:
    """Decrypt a remote copy downloaded from the storage (a backup of Mas, GitLab or a service)."""
    from mas import sealedfile

    if output.exists():
        fail(f"{output} already exists")
    try:
        sealedfile.decrypt_file(source, output, _ask_key(key))
    except (sealedfile.SealError, OSError) as exc:
        fail(str(exc))
    console.print(f"[green]✓[/] {output}")


@backup_app.command("restore")
def backup_restore(
    ctx: typer.Context,
    archive: Annotated[Path, typer.Argument(exists=True, dir_okay=False, help="A mas-*.tar.gz backup, or its remote copy (*.enc).")],
    yes: Annotated[bool, typer.Option("--yes", "-y", help="Do not ask for confirmation.")] = False,
    key: Annotated[Optional[str], typer.Option("--key", help="Recovery key of an encrypted remote copy (asked when missing).")] = None,
    force: Annotated[bool, typer.Option("--force", help="Restore even when the checks say Mas would be left broken.")] = False,
) -> None:
    """Restore Mas from a backup (current files are kept as *.before-restore)."""
    import tempfile

    from mas import sealedfile

    env: Env = ctx.obj
    _need_root(env)
    if sealedfile.is_sealed(archive):
        with tempfile.TemporaryDirectory(prefix="mas-restore-") as tmp:
            plain = Path(tmp) / "backup.tar.gz"
            try:
                sealedfile.decrypt_file(archive, plain, _ask_key(key))
            except (sealedfile.SealError, OSError) as exc:
                fail(str(exc))
            _restore(env, plain, yes, force, named=archive.name)
        return
    _restore(env, archive, yes, force, named=archive.name)


def _restore(env: "Env", archive: Path, yes: bool, force: bool = False, named: str = "") -> None:
    import re

    from mas import selfbackup

    try:
        info = selfbackup.inspect(archive, env.config)
        # Whoever can write the off-site bucket could put an older, genuine copy under the newest name: the
        # archive says when it was made, its name too.
        stamp = re.match(r"mas-(\d{8}-\d{6})\.tar\.gz", named)
        if stamp and info.get("created") != stamp.group(1):
            info["problems"] = [*info.get("problems", []), f"this file is named after the backup of {stamp.group(1)} "
                                f"but holds the one of {str(info.get('created'))[:20]}: an older copy put in its place?"]
    except selfbackup.SelfBackupError as exc:
        fail(str(exc))
    console.print(f"Backup of Mas {info.get('version', '?')} made {info.get('created', '?')}: database + {', '.join(info.get('files', [])) or 'no file'}.")
    for problem in info["problems"]:
        err_console.print(f"[red]✗[/] {problem}")
    if info["problems"] and not force:
        fail("nothing was changed (--force restores it anyway)")
    if not yes:
        typer.confirm("Replace the current database, keys and configuration?", abort=True)
    # A running Mas keeps the old database open: its journal files (-wal) written after the swap would be applied
    # to the restored database at the next start. Stop it first, start it again after.
    # (systemctl is rc-service on OpenRC: Host.run translates it.)
    state = env.host.run(["systemctl", "is-active", "mas"])
    running = state is not None and state.returncode == 0
    if running:
        console.print("Stopping Mas during the restore…")
        stopped = env.host.run(["systemctl", "stop", "mas"], timeout=60)
        if stopped is None or stopped.returncode != 0:
            fail("Mas could not be stopped: nothing was changed. Stop it, then restore again.")
    # Whatever the service manager says (none, a timeout, Mas started by hand): a process that still has the
    # database open would keep writing to the replaced file, and lose it all at its next start.
    busy = selfbackup.holders(env.config.db_path)
    if busy:
        if running:
            env.host.run(["systemctl", "start", "mas"], timeout=60)
        fail(f"the database is still open (process {', '.join(map(str, busy[:5]))}): nothing was changed. "
             "Stop Mas, then restore again.")
    try:
        done = selfbackup.restore(env.config, archive)
    except selfbackup.SelfBackupError as exc:
        fail(str(exc))
    finally:
        if running:
            env.host.run(["systemctl", "start", "mas"], timeout=60)
    for path in done:
        console.print(f"[green]✓[/] {path}")
    if running:
        console.print("[green]✓[/] Mas started again on the restored data")
    else:
        console.print(f"Start Mas to use it: [bold]{restart_hint()}[/]")


@app.command("self-update")
def self_update_cmd(
    ctx: typer.Context,
    from_archive: Annotated[
        Optional[Path],
        typer.Option("--from", exists=True, dir_okay=False, help="Install from a `git archive` tarball."),
    ] = None,
    no_restart: Annotated[bool, typer.Option("--no-restart", help="Do not restart mas.service.")] = False,
) -> None:
    """Update Mas: new source (git pull or --from tarball), reinstall, rebuild, restart."""
    from mas.selfupdate import UpdateError, self_update

    env: Env = ctx.obj
    if env.host.euid != 0:
        fail(f"Mas needs administrator rights for this. Run: [bold]{sudo_hint(sys.argv[1:])}[/]")
    try:
        self_update(env.config, from_archive, restart=not no_restart, log=console.print)
    except UpdateError as exc:
        fail(str(exc))
    from mas.banner import colors, render, version_from_source
    if colors():
        sys.stdout.write(render(version_from_source(env.config.src_dir) or __version__, subtitle="updated"))
    console.print("[green]✓[/] Mas updated")


# -- web server in front ------------------------------------------------------------

@app.command()
def front(
    ctx: typer.Context,
    server: Annotated[Optional[str], typer.Argument(help="caddy, apache or off (nothing: show it).")] = None,
    port: Annotated[int, typer.Option(help="Local port of nginx behind the front server.")] = 8088,
) -> None:
    """Put nginx behind Caddy or Apache (they keep ports 80/443 and HTTPS), or give it the web ports back."""
    from mas.deploy import DeployError
    from mas.front import Front, FrontError, switch
    env: Env = ctx.obj
    current = Front(env.host, env.db).get()
    if server is None:
        console.print("nginx holds ports 80 and 443" if not current else
                      f"nginx is behind [bold]{current['server']}[/], on 127.0.0.1:{current['port']}")
        return
    if server not in ("caddy", "apache", "off"):
        fail("caddy, apache or off")
    if env.host.euid != 0:
        fail(f"Mas needs administrator rights for this. Run: [bold]{sudo_hint(sys.argv[1:])}[/]")
    from mas.api import create_app
    application = create_app(env.host, env.config, env.db, background=False)
    deployer = application.state.deployer
    try:
        done = switch(deployer.front, deployer, application.state.supabase_manager, None if server == "off" else server,
                      port, env.config.port, log=console.print)
    except (FrontError, DeployError) as exc:
        fail(str(exc))
    for line in done:
        console.print(f"  [green]✓[/] {line}")


# -- economy mode ----------------------------------------------------------------

@app.command()
def economy(
    ctx: typer.Context,
    state: Annotated[Optional[str], typer.Argument(help="on or off (nothing: show it).")] = None,
    shrink: Annotated[Optional[bool], typer.Option("--shrink/--no-shrink", help="Also lower limits far too wide and cap heavy containers.")] = None,
) -> None:
    """Economy mode: memory limits and sleep of quiet apps applied by themselves (Resources page)."""
    from mas.resources import AUTO, SHRINK
    env: Env = ctx.obj
    if shrink is not None:
        env.db.set_setting(SHRINK, "1" if shrink else None)
    if state is None:
        on = env.db.get_setting(AUTO) == "1"
        console.print(f"economy mode: [bold]{'on' if on else 'off'}[/], lowering too-wide limits and capping "
                      f"containers: [bold]{'on' if env.db.get_setting(SHRINK) == '1' else 'off'}[/]")
        return
    if state not in ("on", "off"):
        fail("on or off")
    env.db.set_setting(AUTO, "1" if state == "on" else None)
    env.db.set_setting(AUTO + "_at", None)
    env.db.audit(actor(), "resources-auto", True, detail=state + ("" if shrink is None else f", shrink {'on' if shrink else 'off'}"))
    console.print(f"[green]✓[/] economy mode {state}" + (" (first look within a minute)" if state == "on" else ""))


# -- search engines ----------------------------------------------------------------

seo_app = typer.Typer(help="SEO engine of the websites: Google Search Console, Bing, what holds each site back.", invoke_without_command=True)
app.add_typer(seo_app, name="seo")


def seo_engine():
    from mas.seoengine import SeoEngine
    return SeoEngine(env.host, env.config, env.db, None)


@seo_app.callback()
def seo_list(ctx: typer.Context) -> None:
    """The websites: score, connections, clicks from Google, things to do."""
    if ctx.invoked_subcommand is not None:
        return
    engine = seo_engine()
    table = Table("Site", "Domain", "Score", "Google", "Bing", "Clicks (28 d)", "To do", box=None)
    for s in engine.sites():
        st, data, audit = engine.site_state(s["key"]), engine.data(s["key"]), engine.audit_of(s["key"])
        todo = sum(a["level"] != "info" for a in engine.advice(s, st, data, audit)) if s["enabled"] else "-"
        clicks = (data.get("google") or {}).get("totals", {}).get("clicks", "-")
        table.add_row(f"[bold]{s['key']}[/]", s["domain"], str((audit or {}).get("score", "-")),
                      (st.get("google") or {}).get("state", "-"), (st.get("bing") or {}).get("state", "-"), str(clicks), str(todo))
    console.print(table)


@seo_app.command("show")
def seo_show(key: Annotated[str, typer.Argument(help="Site from `mas seo` (an app, or ext:domain).")],
             refresh: Annotated[bool, typer.Option("--refresh", help="Look at the site and ask the engines now.")] = False) -> None:
    """What to do first for a site, and its place for each search it aims at."""
    from mas.searchengines import SearchError
    from mas.seoengine import SeoError, summary
    engine = seo_engine()
    try:
        if refresh:
            engine.refresh(key)
        view = summary(engine.view(key))
    except (SeoError, SearchError) as exc:
        fail(str(exc))
    console.print(f"[bold]{view['domain']}[/]  score {view['seo_score'] if view['seo_score'] is not None else '-'}")
    for row in view["positions"]:
        g = row.get("google")
        place = "no data" if g is None else "not shown" if g["position"] is None else f"position {g['position']}, {g['clicks']} click(s)"
        console.print(f"  {row['query']}: {place}", markup=False)
    for item in view["todo"]:
        console.print(f"- {item['level']}: {item['what']}\n    {item['how']}", markup=False)


# -- skills ----------------------------------------------------------------------

skills_app = typer.Typer(help="Skills of the robot (SEO checklist, not-vibecoded design and copy…), also for Claude Code.",
                         invoke_without_command=True)
app.add_typer(skills_app, name="skills")


@skills_app.callback()
def skills_list(ctx: typer.Context) -> None:
    """List the skills."""
    if ctx.invoked_subcommand is not None:
        return
    from mas import skills
    table = Table("Skill", "When it is used", box=None)
    for s in skills.catalog():
        table.add_row(f"[bold]{s['name']}[/]", s["description"])
    console.print(table)
    console.print("[dim]mas skills show NAME · mas skills export DIR (writes DIR/.claude/skills/*/SKILL.md for Claude Code)[/]")


@skills_app.command("show")
def skills_show(name: Annotated[str, typer.Argument(help="Name from `mas skills`.")]) -> None:
    """Print a skill."""
    from mas import skills
    try:
        sys.stdout.write(skills.get(name)["text"])
    except skills.SkillError as exc:
        fail(str(exc))


@skills_app.command("export")
def skills_export(dest: Annotated[Path, typer.Argument(help="A project folder (its .claude/skills is written).")] = Path(".")) -> None:
    """Write the skills into a project as Claude Code skills (.claude/skills/<name>/SKILL.md)."""
    from mas import skills
    if not dest.is_dir():
        fail(f"{dest} is not a folder")
    written = skills.export(dest)
    console.print(f"[green]✓[/] {len(written)} skills written under {dest / '.claude' / 'skills'}")


def is_root() -> bool:
    return getattr(os, "geteuid", lambda: 0)() == 0


def sudo_hint(argv: list[str]) -> str:
    return "sudo mas " + " ".join(shlex.quote(a) for a in argv)


def run(argv: list[str] | None = None) -> None:
    """Entry point of the ``mas`` command: permission problems become a hint to use sudo."""
    argv = sys.argv[1:] if argv is None else argv
    try:
        app(args=argv, prog_name="mas")
    except (PermissionError, sqlite3.OperationalError) as exc:
        denied = isinstance(exc, PermissionError) or any(
            s in str(exc) for s in ("unable to open database", "readonly database", "disk I/O error"))
        if is_root() or not denied:
            raise
        err_console.print(f"[red]error:[/] Mas needs administrator rights for this. Run: [bold]{sudo_hint(argv)}[/]")
        raise SystemExit(1) from None


if __name__ == "__main__":
    run()
