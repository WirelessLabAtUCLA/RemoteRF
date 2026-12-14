# Copyright (C) 2026 RemoteRF
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program.  If not, see <https://www.gnu.org/licenses/>.

"""One command table for both doors: the shell (`serverrf devices add …`)
and the console prompt inside `serverrf -s` (`devices add …`).

A command declares where it can run. `any` commands touch files or the
databases and run in whichever process typed them; `daemon` commands need the
live server and, from a shell, are sent to it over the control socket. After
a command that changes devices, certificates or ports, the running server
reloads or restarts itself.
"""

from __future__ import annotations

import os
import sys
import textwrap
from dataclasses import dataclass
from typing import Callable, Iterable, Optional

from . import control


class RestartRequested(Exception):
    """Raised inside the server process when a command needs a restart."""


class StopRequested(Exception):
    """Raised inside the server process by `stop`/`quit`."""


@dataclass(frozen=True)
class Command:
    names: tuple[str, ...]          # first is canonical, the rest are aliases
    help: str
    run: Callable[[list[str]], Optional[int]]
    section: str
    where: str = "any"              # "any" | "daemon"
    after: Optional[str] = None     # "reload_devices" | "restart"
    interactive: bool = False       # daemon + interactive: needs the console's prompt
    console_only: bool = False      # meaningless from a shell (clear, detach)
    hidden: bool = False


# Plural/singular and old spellings people type first.
_SYNONYMS = {
    "device": "devices", "dev": "devices", "d": "devices",
    "user": "users", "u": "users", "accounts": "users", "account": "users",
    "group": "groups", "g": "groups",
    "code": "codes", "c": "codes",
    "reservation": "reservations", "res": "reservations", "r": "reservations",
    "host": "hosts",
    "clusters": "cluster",
    "schemas": "schema",
    "cert": "certs", "certificate": "certs", "certificates": "certs",
    "admin": "admins",
    "ls": "list", "show": "list", "rm": "remove", "del": "remove", "delete": "remove",
    "mk": "create", "add": "add", "new": "create",
}


def _lazy(module: str, name: str):
    def run(argv):
        import importlib

        return getattr(importlib.import_module(module, __package__), name)(argv)
    return run


def _daemon(name: str):
    return _lazy(".grpc_server", name)


def _shell(name: str):
    return _lazy("remoteRF_server.serverrf_cli", name)


def _admins(name: str):
    return _lazy(".remote_admin", name)


def _global(verb: str):
    return lambda argv: _shell("cmd_global")([verb, *argv])


def _federation(verb: str):
    return lambda argv: _shell("cmd_federation")([*verb.split(), *argv])


def _table() -> list[Command]:
    S, D = "any", "daemon"
    return [
        # ---- server ----
        Command(("help", "h", "?"), "This list", _lazy(".commands", "cmd_help"), "Server"),
        Command(("status",), "What the server is doing", _daemon("cmd_status"), "Server", where=D),
        Command(("restart",), "Restart the server: restart [--safe [--within M] [--max-wait M] | --check [--within M]]", _daemon("cmd_restart"), "Server", where=D),
        Command(("stop", "quit", "exit", "q", "kill"), "Stop the server", _daemon("cmd_stop"), "Server", where=D),
        Command(("detach",), "Leave the console; the server keeps running", _daemon("cmd_detach"), "Server", where=D, console_only=True),
        Command(("clear", "cls"), "Clear the screen", _daemon("cmd_clear"), "Server", where=D, console_only=True),
        Command(("reload devices",), "Reload local devices: reload devices [--safe [--within M] [--max-wait M] | --check [--within M]]", _daemon("cmd_reload_devices"), "Server", where=D, hidden=True),
        # ---- devices ----
        Command(("devices list",), "Devices, with the host each is on", _shell("cmd_devices_list"), "Devices"),
        Command(("devices add",), "Add a device: guided (any type; Pluto USB/IP/PoE), or devices add <type> <name> --serial S [-y]; -h for all forms", _shell("cmd_devices_add"), "Devices", after="reload_devices"),
        Command(("devices remove",), "Remove a device by id", _shell("cmd_devices_remove"), "Devices", after="reload_devices"),
        Command(("devices rename",), "Rename a device: devices rename <id> <name>", _shell("cmd_devices_rename"), "Devices", after="reload_devices"),
        Command(("diag",), "Test every device in depth, skipping reserved ones: diag [--force] [--copy]", _daemon("cmd_diag"), "Devices", where=D, interactive=True),
        Command(("devices wipe",), "Remove ALL devices [-y]", _shell("cmd_devices_wipe"), "Devices", after="reload_devices"),
        # ---- users ----
        Command(("users list",), "List accounts", _daemon("cmd_users_list"), "Users", where=D),
        Command(("users manage",), "Change a user's role: users manage <user> --role <user|power-user|admin> --yes [--json]; no arguments is interactive", _daemon("cmd_users_manage"), "Users", where=D, interactive=True),
        Command(("users perms",), "Show permissions", _daemon("cmd_users_perms"), "Users", where=D),
        Command(("users purge",), "Remove ALL accounts", _daemon("cmd_users_purge"), "Users", where=D),
        Command(("users prune-proxies",), "Partner-deployment visitors whose home is gone: list them, -y removes [--stale DAYS]", _daemon("cmd_users_prune_proxies"), "Users", where=D),
        # ---- reservations ----
        Command(("reservations list",), "List reservations", _daemon("cmd_reservations_list"), "Reservations", where=D),
        Command(("reservations cancel",), "Cancel one reservation: reservations cancel <res_id> [-y]", _daemon("cmd_reservations_cancel"), "Reservations", where=D),
        Command(("reservations purge",), "Remove ALL reservations", _daemon("cmd_reservations_purge"), "Reservations", where=D),
        # ---- groups ----
        Command(("groups list",), "List user groups [--json]", _shell("cmd_groups_list"), "Groups"),
        Command(("groups create",), "Create a group: groups create <name> --devices <ids> [--blacklist-tags TX,FOO --whitelist-tags SIDECAR --max-reservations 3 --max-time 1800 --horizon 604800 --lifetime 0 --lan-only --public --share <clusters>] --yes [--json]; no name is interactive", _shell("cmd_groups_create"), "Groups"),
        Command(("groups edit",), "Edit a group: groups edit <id|name> [--name N --devices 0,1 --blacklist-tags TX,FOO|--clear-blacklist-tags --whitelist-tags SIDECAR|--clear-whitelist-tags --max-reservations N --max-time SEC --lifetime SEC --horizon SEC --lan-only|--no-lan-only --share a,b|none] --yes [--json]; no arguments is interactive", _shell("cmd_groups_edit"), "Groups"),
        Command(("groups remove",), "Delete a group: groups remove <id|name> --yes [--json]; no arguments is interactive", _shell("cmd_groups_remove"), "Groups"),
        Command(("groups public",), "Share a group with anyone on RemoteRF Global, or stop: groups public <group> on|off", _federation("public"), "Groups"),
        Command(("groups share",), "Where a group is shared, or change it: groups share <group> [<cluster> on|off]", _federation("share"), "Groups"),
        Command(("groups csv",), "Export ALL user groups as CSV to Downloads", _shell("cmd_groups_csv"), "Groups"),
        # ---- enrollment codes ----
        Command(("codes list",), "List enrollment codes", _shell("cmd_codes_list"), "Enrollment codes"),
        Command(("codes create",), "Create codes: codes create <group name|id|none> --count N [--length 10 --uses 1 --duration 3600] --yes [--json]; no group is interactive", _shell("cmd_codes_create"), "Enrollment codes"),
        Command(("codes remove",), "Delete codes: codes remove <code-or-invite> --yes [--json] | codes remove --group <id> --yes [--json]; no arguments is interactive", _shell("cmd_codes_remove"), "Enrollment codes"),
        Command(("codes csv",), "Export ALL enrollment codes as CSV to Downloads", _shell("cmd_codes_csv"), "Enrollment codes"),
        # ---- hosts ----
        Command(("hosts status",), "Live host online/last_seen/devices", _daemon("cmd_hosts_status"), "Hosts", where=D),
        Command(("hosts wipe",), "Wipe persisted host directory state [-y]", _daemon("cmd_hosts_wipe"), "Hosts", where=D),
        Command(("hosts token",), "Create a host token: hosts token <id> [--force]", _shell("cmd_hosts_token"), "Hosts"),
        Command(("hosts tokens",), "List host tokens [--secrets] | hosts tokens wipe", _shell("cmd_hosts_tokens"), "Hosts"),
        Command(("hosts forget",), "Forget a host and its devices: hosts forget <host_id>", _shell("cmd_hosts_forget"), "Hosts"),
        # ---- certificates / config ----
        Command(("certs list",), "Show the certificates [-v]", _shell("cmd_certs_show"), "Certificates"),
        Command(("certs reset",), "New CA + server cert: certs reset [ip] [--dns …]", _shell("cmd_certs_reset"), "Certificates", after="restart"),
        Command(("certs wipe",), "Delete the certs [-y]; reissued at next start", _shell("cmd_certs_wipe"), "Certificates", after="restart"),
        Command(("config list",), "Show ports and address", _shell("cmd_config_show"), "Config"),
        Command(("config ports",), "Set ports: config ports <grpc> [cert]", _shell("cmd_config_ports"), "Config", after="restart"),
        Command(("config wipe",), "Forget ports/address [-y]; asked at next start", _shell("cmd_config_wipe"), "Config", after="restart"),
        # ---- global / federation ----
        Command(("global status",), "Participation state", _global("status"), "Global"),
        Command(("global join",), "Request a public address [--yes --name <n> --email <e>]", _global("join"), "Global"),
        Command(("global verify",), "Redeem the emailed code [code]", _global("verify"), "Global"),
        Command(("global leave",), "Stop participating", _global("leave"), "Global"),
        # ---- driver schemas approved on RemoteRF Global (server/schema_registry.py) ----
        Command(("schema browse",), "Driver schemas approved on RemoteRF Global: schema browse [text]", _lazy(".schema_registry", "cmd_browse"), "Schemas"),
        Command(("schema download",), "Save one to the drivers folder, hash checked: schema download <name|hash> [-y]", _lazy(".schema_registry", "cmd_download"), "Schemas"),
        Command(("schema served",), "Which file serves a driver type, its hash, how each drivers file loaded: schema served <type> [--json]", _daemon("cmd_schema_served"), "Schemas", where=D),
        # ---- clusters (sharing devices with other deployments) ----
        Command(("cluster list",), "Clusters shared with other deployments", _federation("list"), "Clusters"),
        Command(("cluster info",), "Every deployment, shared group and device in a cluster", _federation("info"), "Clusters"),
        Command(("cluster create",), "Start a cluster: cluster create <name>", _federation("create"), "Clusters"),
        Command(("cluster invite",), "Invite code for a deployment: cluster invite <name>", _federation("invite"), "Clusters"),
        Command(("cluster join",), "Join with a code: cluster join <code>", _federation("join"), "Clusters"),
        Command(("cluster remove",), "Leave or disband: cluster remove <name>", _federation("remove"), "Clusters"),
        Command(("cluster kick",), "Put one deployment out of your cluster: cluster kick <name> <deployment>", _federation("kick"), "Clusters"),
        Command(("cluster cap",), "Reservations one deployment may hold here at a time: cluster cap <name> <n> (0 = no cap)", _federation("cap"), "Clusters"),
        # Sharing and codes live under `groups` / `codes`; these spellings still work.
        Command(("cluster groups",), "", _federation("groups"), "Clusters", hidden=True),
        Command(("cluster codes create",), "", _federation("codes create"), "Clusters", hidden=True),
        Command(("cluster codes list",), "", _federation("codes list"), "Clusters", hidden=True),
        Command(("cluster peers",), "Partner listeners this deployment dials directly: cluster peers [add <id> <host:port> --ca <ca.crt> | remove <id>]", _federation("peers"), "Clusters"),
        Command(("cluster accept",), "", _federation("accept"), "Clusters", hidden=True),
        Command(("global cluster",), "", _federation("cluster"), "Global", hidden=True),
        # ---- database ----
        Command(("db export",), "Archive DBs, devices, keys, certs to ~/Downloads [dir]", _shell("cmd_db_export"), "Database"),
        Command(("stats purge",), "Delete the activity log (reservation stats) [-y]", _daemon("cmd_stats_purge"), "Database", where=D),
        Command(("db purge",), "Remove all database entries", _daemon("cmd_db_purge"), "Database", where=D),
        Command(("wipe",), "Factory reset: delete all config and data [-y]", _shell("cmd_wipe"), "Database"),
        # ---- remote admin (pinning is never remote; see remote_admin_shell) ----
        Command(("admins list",), "Pinned remote admins, their devices, last use", _admins("cmd_admins_list"), "Remote admin"),
        Command(("admins add",), "Pin an Admin for remote admin; prints the pairing code: admins add <user> [--read-only]", _admins("cmd_admins_add"), "Remote admin"),
        Command(("admins code", "admins codes"), "One-time code for a new device or a forgotten password: admins code <user>", _admins("cmd_admins_code"), "Remote admin"),
        Command(("admins remove",), "Unpin; their sessions end: admins remove <user>", _admins("cmd_admins_remove"), "Remote admin"),
        Command(("admins devices",), "Approved device keys: admins devices [<user>]", _admins("cmd_admins_devices"), "Remote admin"),
        Command(("admins revoke",), "Revoke device keys: admins revoke <user> <fingerprint|all>", _admins("cmd_admins_revoke"), "Remote admin"),
        Command(("admins log",), "Audit log tail: admins log [N]", _admins("cmd_admins_log"), "Remote admin"),
        Command(("admins hostkey",), "Show the admin host key, or rotate it: admins hostkey [rotate]", _admins("cmd_admins_hostkey"), "Remote admin"),
        Command(("admins policy",), "admins policy [relay on|off] [new-device email|console]", _admins("cmd_admins_policy"), "Remote admin"),
        Command(("admins kick",), "End live remote-admin sessions: admins kick [<user>]", _admins("cmd_admins_kick"), "Remote admin"),
    ]


_COMMANDS: list[Command] | None = None


def commands() -> list[Command]:
    global _COMMANDS
    if _COMMANDS is None:
        _COMMANDS = _table()
    return _COMMANDS


def normalize(argv: Iterable[str]) -> list[str]:
    words = [w for w in (str(a).strip() for a in argv) if w]
    if words:
        words[0] = _SYNONYMS.get(words[0].lower(), words[0].lower())
    if len(words) > 1:
        words[1] = _SYNONYMS.get(words[1].lower(), words[1].lower())
    return words


def resolve(argv: list[str]) -> tuple[Optional[Command], list[str]]:
    """Longest phrase match wins: `devices add pluto` → ("devices add", ["pluto"])."""
    words = normalize(argv)
    for length in (3, 2, 1):
        phrase = " ".join(words[:length]).lower()
        for command in commands():
            if phrase in command.names:
                return command, words[length:]
    return None, words


_SECTION_BLURB = {
    "Server": "status, restart, stop",
    "Devices": "the radios this server offers, and diag",
    "Users": "accounts and roles",
    "Reservations": "who has what, and until when",
    "Groups": "user groups: devices, quotas, time limits",
    "Enrollment codes": "codes new users register with",
    "Hosts": "remote host machines and their tokens",
    "Certificates": "TLS certs clients trust",
    "Config": "ports and address",
    "Global": "public address and relay",
    "Clusters": "sharing devices with other deployments",
    "Schemas": "driver schemas approved on RemoteRF Global",
    "Database": "export, or wipe everything",
    "Remote admin": "admins who reach this console from anywhere",
}

_SECTION_NOTES = {
    "Server": (
        "For upgrades or maintenance, use `restart --safe` (or `reload devices --safe`) "
        "to wait until no reservation is live or starting soon. A plain `restart` disrupts "
        "users mid-session (in-flight calls, Dynamic v2 sessions, and direct paths drop, "
        "and local devices reopen or power-cycle), while reservations survive in the database."
    ),
}


def _visible(in_daemon: bool) -> list[Command]:
    return [c for c in commands() if not c.hidden and (in_daemon or not c.console_only)]


def help_text(*, in_daemon: bool, section: Optional[str] = None) -> list[str]:
    """No section: the groups. A section (any case, singular ok): its commands."""
    rows = _visible(in_daemon)
    if section is None:
        keys = list(dict.fromkeys(c.section for c in rows))
        width = max(len(k) for k in keys)
        return [f"  {k:<{width}}  {_SECTION_BLURB.get(k, '')}" for k in keys]
    rows = [c for c in rows if c.section.lower() == section.lower()]
    width = max(len(c.names[0]) for c in rows)
    return [f"  {c.names[0]:<{width}}  {c.help}" for c in rows]


def section_for(word: str) -> Optional[str]:
    """`help devices`, `help device`, `help codes` → the section name."""
    word = _SYNONYMS.get(word.lower(), word.lower())
    for c in _visible(True):
        first = c.names[0].split()[0]
        if word in (first, c.section.lower(), c.section.lower().split()[0]):
            return c.section
    return None


DEVICE_TYPES = "pluto, pluto-mimo, rtl-sdr, hackrf, ti-mmwave, usrp-2901, usrp-b205-mini, usrp-n210, usrp-profile"


def _columns(rows: list[tuple[str, str]], indent: str = "  ") -> list[str]:
    from ..common.utils.panel import MAX_CONTENT_WIDTH, _terminal_columns

    width = max(len(left) for left, _ in rows)
    # Wrap under the right column: a literal panel clips, and the usage sits at the end.
    room = max(20, min(MAX_CONTENT_WIDTH, _terminal_columns() - 4) - len(indent) - width - 2)
    out = []
    for left, right in rows:
        first, *rest = textwrap.wrap(right, room) or [""]
        out.append(f"{indent}{left:<{width}}  {first}")
        out += [f"{indent}{'':<{width}}  {piece}" for piece in rest]
    return out


def cmd_help(argv: list[str]) -> int:
    from ..common.utils.panel import print_panel

    prefix = "" if _IN_DAEMON else "serverrf "
    if argv:
        section = section_for(argv[0])
        if section is None:
            print(f"No such group: {argv[0]}. Try `{prefix}help`.", file=sys.stderr)
            return 2
        rows = [c for c in _visible(_IN_DAEMON) if c.section == section]
        lines = [_SECTION_BLURB.get(section, ""), ""] + _columns([(prefix + c.names[0], c.help) for c in rows])
        note = _SECTION_NOTES.get(section)
        if note:
            from ..common.utils.panel import MAX_CONTENT_WIDTH, MIN_CONTENT_WIDTH, _terminal_columns

            width = max(MIN_CONTENT_WIDTH, min(MAX_CONTENT_WIDTH, _terminal_columns() - 4))
            lines += ["", *textwrap.wrap(note, width)]
        print_panel(section, lines, literal=True)
        return 0
    lines: list[str] = []
    if not _IN_DAEMON:
        lines += _columns([("serverrf -s", "The console (attach, or start the server)"),
                           ("serverrf --serve --daemon", "Start in the background")], indent="")
        lines.append("")
    sections = list(dict.fromkeys(c.section for c in _visible(_IN_DAEMON)))
    lines += _columns([(f"{prefix}help {k.lower().split()[0]}", _SECTION_BLURB.get(k, "")) for k in sections], indent="")
    if not _IN_DAEMON:
        lines += ["", "Every command also works at the console prompt."]
    print_panel("RemoteRF Server", lines, literal=True)
    return 0


_IN_DAEMON = False


def dispatch(argv: list[str], *, in_daemon: bool) -> int:
    """Run one command from either door. Returns the exit code."""
    global _IN_DAEMON
    _IN_DAEMON = in_daemon
    command, rest = resolve(argv)
    if command is None and len(argv) == 1 and section_for(argv[0]):
        return cmd_help([argv[0]])
    if command is None:
        print(f"Unknown command: {' '.join(argv)}", file=sys.stderr)
        print("Type `help` to see the commands.", file=sys.stderr)
        return 2
    if command.where == "daemon" and not in_daemon:
        return _run_in_daemon(command, rest)
    rc = int(command.run(rest) or 0)
    if rc == 0 and command.after and not {"-h", "--help"} & set(rest):
        _after(command.after, in_daemon=in_daemon)
    return rc


def _run_safe_in_daemon(command: Command, rest: list[str], handle_not_running: Callable[[], int]) -> int:
    from . import safe_restart

    action = command.names[0]
    opts, error = safe_restart.parse_args(rest, action=action)
    if error is not None or opts is None:
        print(f"ERROR: {error}", file=sys.stderr, flush=True)
        return 2
    if opts.help:
        print(safe_restart.usage_text(action), flush=True)
        return 0
    if opts.check:
        return safe_restart.check_safe(action=action, within_minutes=opts.within_minutes)
    timeout = 120.0 if action == "reload devices" else 30.0
    if not opts.safe:
        if not control.running():
            return handle_not_running()
        reply = control.call(action.split(), timeout=timeout)
        if reply is None:
            print("The server stopped answering.", file=sys.stderr)
            return 1
        rc, out = reply
        sys.stdout.write(out)
        return rc

    if not control.running():
        return handle_not_running()

    mono_fn = safe_restart._make_monotonic(safe_restart._now)
    deadline_mono = mono_fn() + opts.max_wait_minutes * 60.0
    verify_args = ["--safe", "--within", str(opts.within_minutes), "--max-wait", "0"]
    retrying_after_busy = False
    last_busy_out = ""

    while True:
        before_mono = mono_fn()
        rc = safe_restart.wait_until_safe(
            action=action,
            within_minutes=opts.within_minutes,
            max_wait_minutes=opts.max_wait_minutes,
            monotonic=mono_fn,
            deadline_mono=deadline_mono,
        )
        if rc != 0:
            return rc
        # After a busy reply, back off unless our own wait already spent a poll interval.
        if retrying_after_busy and mono_fn() - before_mono < safe_restart.POLL_INTERVAL_SECONDS:
            remaining = deadline_mono - mono_fn()
            if remaining <= 0.0:
                if last_busy_out:
                    sys.stderr.write(last_busy_out)
                    sys.stderr.flush()
                else:
                    print(
                        f"Timed out after {opts.max_wait_minutes} min: server reported busy; "
                        f"{safe_restart._aborted_action_noun(action)}.",
                        file=sys.stderr,
                        flush=True,
                    )
                return 1
            try:
                safe_restart._sleep(min(safe_restart.POLL_INTERVAL_SECONDS, remaining))
            except KeyboardInterrupt:
                print(f"\nAborted; {safe_restart._aborted_action_noun(action)}.", file=sys.stderr, flush=True)
                return 130
            retrying_after_busy = False
            continue
        retrying_after_busy = False
        reply = control.call([*action.split(), *verify_args], timeout=timeout)
        if reply is None:
            if not control.running():
                return handle_not_running()
            print("The server stopped answering.", file=sys.stderr)
            return 1
        rc, out = reply
        if rc == safe_restart.BUSY_EXIT_CODE:
            last_busy_out = out
            retrying_after_busy = True
            continue
        if rc != 0:
            if out:
                sys.stderr.write(out)
                sys.stderr.flush()
            return rc
        sys.stdout.write(out)
        return 0


def _run_in_daemon(command: Command, rest: list[str]) -> int:
    from . import console

    def _handle_not_running() -> int:
        if command.names[0] == "restart":
            from .global_onboarding import cfg_dir

            ok = console.start_detached(cfg_dir(), ["--serve"]) if console.available() else False
            print("Server started." if ok else "The server is not running. Start it with: serverrf -s")
            return 0 if ok else 1
        print("The server is not running. Start it with: serverrf -s", file=sys.stderr)
        return 1

    if command.names[0] in ("restart", "reload devices") and rest:
        return _run_safe_in_daemon(command, rest, _handle_not_running)
    if not control.running():
        return _handle_not_running()
    remote = bool(os.environ.get("REMOTERF_REMOTE_ADMIN"))
    if command.console_only and remote:
        print(f"`{command.names[0]}` works only at the lab console.", file=sys.stderr)
        return 1
    users_manage_flags = command.names[0] == "users manage" and bool(rest)
    if command.names[0] == "users manage" and not rest and not remote and not sys.stdin.isatty():
        print("ERROR: non-interactive users manage requires a user, --role, and --yes", file=sys.stderr)
        return 1
    if command.console_only or (command.interactive and not remote and not users_manage_flags):
        # Prompts need the console's terminal: type it there and attach. Never
        # for a remote admin: that would hand them the live console, past the policy.
        return console.run_in_console([*command.names[0].split(), *rest])
    # A prompt inside the daemon is asked here, over the socket (control.call).
    timeout = (
        3600.0 if command.interactive
        else 120.0 if command.names[0] == "reload devices"
        else 30.0
    )
    reply = control.call([*command.names[0].split(), *rest], timeout=timeout)
    if reply is None:
        print("The server stopped answering.", file=sys.stderr)
        return 1
    rc, out = reply
    sys.stdout.write(out)
    return rc


def _after(what: str, *, in_daemon: bool) -> None:
    if in_daemon:
        if what == "reload_devices":
            from . import device_manager

            device_manager.reload_devices()
            print("Devices reloaded.")
        elif what == "restart":
            raise RestartRequested()
        return
    if not control.running():
        print("The server is not running; this takes effect when it starts.")
        return
    if what == "reload_devices":
        reply = control.call(["reload", "devices"], timeout=120.0)
        print("Devices reloaded on the running server." if reply and reply[0] == 0 else "Reload failed; restart the server.")
    elif what == "restart":
        reply = control.call(["restart"])
        print("Server restarting." if reply and reply[0] == 0 else "Could not restart the server; do it with: serverrf restart")
