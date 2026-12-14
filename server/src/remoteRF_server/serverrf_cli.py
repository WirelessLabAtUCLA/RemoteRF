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

from __future__ import annotations

import sys
import os
import subprocess
import shutil
import re
import ssl
import ipaddress
from pathlib import Path
from typing import Any, Optional, Dict, List, Tuple
from datetime import datetime, timezone
import base64
import secrets
import hashlib
import json
import getpass
import yaml

from remoteRF_server.drivers.usrp.profiles import (
    USRP_PROFILES,
    get_usrp_profile,
    inventory_for_profile,
)

def _x509_notafter_utc(cert_path: Path) -> Optional[datetime]:
    # openssl output: notAfter=Feb 16 23:12:02 2027 GMT
    rc, out = _run_capture(["openssl", "x509", "-in", str(cert_path), "-noout", "-enddate"])
    if rc != 0 or not out:
        return None

    line = out.strip()
    if not line.startswith("notAfter="):
        return None

    s = line.split("=", 1)[1].strip()
    if s.endswith(" GMT"):
        s = s[:-4].strip()

    try:
        dt = datetime.strptime(s, "%b %d %H:%M:%S %Y").replace(tzinfo=timezone.utc)
        return dt
    except Exception:
        return None


def _fmt_remaining(na_utc: datetime) -> str:
    now = datetime.now(timezone.utc)
    delta = na_utc - now
    secs = int(delta.total_seconds())

    if secs <= 0:
        return "EXPIRED"

    days = secs // 86400
    secs %= 86400
    hours = secs // 3600
    secs %= 3600
    mins = secs // 60

    return f"{days}d {hours}h {mins}m"


_STATIC_IP_ENV_KEYS: Tuple[str, ...] = ("STATIC_IP", "SERVER_IP")


def _is_ip_address(value: str) -> bool:
    try:
        ipaddress.ip_address((value or "").strip())
        return True
    except ValueError:
        return False


def _x509_static_ip(cert_path: Path) -> str:
    if not cert_path.exists():
        raise FileNotFoundError(f"server cert not found: {cert_path}")

    try:
        cert = ssl._ssl._test_decode_cert(str(cert_path))
    except FileNotFoundError:
        raise
    except Exception as e:
        raise ValueError(f"could not parse server cert {cert_path}: {e}") from e

    for name, value in cert.get("subjectAltName", []):
        if name.lower() == "ip address":
            ip = (value or "").strip()
            if ip:
                return ip

    for group in cert.get("subject", []):
        for name, value in group:
            if name.lower() != "commonname":
                continue
            cn = (value or "").strip()
            if _is_ip_address(cn):
                return cn

    raise ValueError(f"server cert does not contain an IP SAN or IP common name: {cert_path}")


def _resolve_static_ip(kv: Dict[str, str]) -> Tuple[Optional[str], str, Optional[str]]:
    env_path = _server_env_path()
    for key in _STATIC_IP_ENV_KEYS:
        value = (kv.get(key, "") or "").strip()
        if value:
            return value, f"{env_path} ({key})", None

    cert_path = _certs_dir() / "server.crt"
    try:
        return _x509_static_ip(cert_path), str(cert_path), None
    except (FileNotFoundError, ValueError) as e:
        return None, str(cert_path), str(e)


# -----------------------------
# Repo-local server config locations
# -----------------------------

def _repo_root() -> Path:
    # <repo>/src/remoteRF_server/serverrf_cli.py -> parents[2] == <repo>
    return Path(__file__).resolve().parents[2]


def _xdg_config_home() -> Path:
    return Path(os.getenv("XDG_CONFIG_HOME", Path.home() / ".config"))


def _cfg_dir() -> Path:
    # default: ~/.config/remoterf
    return Path(os.getenv("REMOTERF_CONFIG_DIR", _xdg_config_home() / "remoterf"))


def _certs_dir() -> Path:
    # allow override via REMOTERF_CERT_DIR (matches your server runtime)
    return Path(os.getenv("REMOTERF_CERT_DIR", _cfg_dir() / "certs"))


def _server_env_path() -> Path:
    return _cfg_dir() / "server.env"


def _devices_env_path() -> Path:
    # Read-only migration source for pre-YAML installations.
    return _cfg_dir() / "devices.env"


def _devices_yaml_path() -> Path:
    return _cfg_dir() / "devices.yml"


def _gen_certs_path() -> Path:
    """
    Prefer repo-local tools next to this module, but allow repo-root /tools fallback.
      - <repo>/src/remoteRF_server/tools/gen_certs.py
      - <repo>/tools/gen_certs.py
    """
    here = Path(__file__).resolve().parent
    p1 = (here / "tools" / "gen_certs.py").resolve()
    if p1.exists():
        return p1
    return (_repo_root() / "tools" / "gen_certs.py").resolve()

def _tos_ack_path() -> Path:
    # Stored alongside server.env/devices.yml under ~/.config/remoterf by default
    return _cfg_dir() / "tos.env"


DEFAULT_GRPC_PORT = 61005
_TOS_VERSION = "2026"
_TOS_URL = "https://remoterf.net/tos"
BANNER_CREDIT = "Created by the Wireless Lab at UCLA"


def _tos_acknowledged() -> bool:
    kv = _read_env_kv(_tos_ack_path())
    accepted = kv.get("REMOTERF_TOS_ACKNOWLEDGED", "").strip().lower()
    version = kv.get("REMOTERF_TOS_VERSION", "").strip()
    return accepted in {"1", "true", "yes", "y"} and version == _TOS_VERSION


def _print_tos_acknowledgement() -> None:
    from remoteRF_server.common.utils.panel import marker, print_panel

    print()
    print_panel(
        "Terms of Service",
        [
            f"{marker()} RemoteRF 2026",
            "",
            "By continuing, you confirm that you have reviewed and agree",
            "to the RemoteRF Terms of Service and understand that use of",
            "the client and service is at your own risk. RemoteRF is not",
            "liable for losses or damages arising from use of the",
            "platform.",
            "",
            f"Terms of Service: {_TOS_URL}",
        ],
    )
    print()


def _ensure_tos_acknowledged() -> bool:
    if _tos_acknowledged():
        return True

    from remoteRF_server.common.utils.panel import confirm

    _print_tos_acknowledgement()
    # No default: accepting terms is never something a bare Enter should do.
    accepted = confirm("Do you agree to the RemoteRF Terms of Service?")
    if accepted is None:
        print("\n  Terms of Service acknowledgement is required before starting the server.")
        return False
    if not accepted:
        print("  Terms of Service not accepted. Server startup cancelled.")
        return False

    _write_env_kv(
        _tos_ack_path(),
        {
            "REMOTERF_TOS_ACKNOWLEDGED": "true",
            "REMOTERF_TOS_VERSION": _TOS_VERSION,
            "REMOTERF_TOS_URL": _TOS_URL,
            "REMOTERF_TOS_ACKNOWLEDGED_AT": datetime.now(timezone.utc).isoformat(),
            "REMOTERF_TOS_ACKNOWLEDGED_BY": getpass.getuser(),
        },
    )
    from remoteRF_server.common.utils.ansi_codes import Sty, printf

    printf(f"  Saved to {_tos_ack_path()}", Sty.GRAY)
    return True

# -----------------------------
# First-run setup
# -----------------------------

def _detect_lan_address() -> str:
    import socket

    try:
        probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            probe.connect(("192.0.2.1", 1))
            return probe.getsockname()[0]
        finally:
            probe.close()
    except OSError:
        return "127.0.0.1"


def _ensure_network_configured() -> bool:
    """Ask for the address and ports on first run, instead of failing later.

    Runs before the RemoteRF Global question so the address this deployment
    reports to Global is the one the operator actually chose.
    """
    from remoteRF_server.common.utils.panel import marker, print_panel

    kv = _read_env_kv(_server_env_path())
    if kv.get("GRPC_PORT") and kv.get("CERT_PORT"):
        return True

    detected = _detect_lan_address()
    print()
    print_panel(
        "Network setup",
        [f"{marker()} Where clients reach this server. Enter keeps the default."],
    )
    print()
    try:
        address = input(f"  Address on your network [{detected}]: ").strip() or detected
        grpc_raw = input(f"  gRPC port [{DEFAULT_GRPC_PORT}]: ").strip() or str(
            DEFAULT_GRPC_PORT
        )
        cert_raw = input(f"  Certificate port [{int(grpc_raw) + 1}]: ").strip() or str(
            int(grpc_raw) + 1
        )
    except (EOFError, KeyboardInterrupt, ValueError):
        print("\n  Setup cancelled.")
        return False

    try:
        grpc_port, cert_port = int(grpc_raw), int(cert_raw)
    except ValueError:
        print("  Ports must be whole numbers.")
        return False
    for port, name in ((grpc_port, "gRPC port"), (cert_port, "certificate port")):
        if _validate_port(port, name=name):
            print(f"  {name} is out of range.")
            return False
    if grpc_port == cert_port:
        print("  The two ports must differ.")
        return False

    kv.update(GRPC_PORT=str(grpc_port), CERT_PORT=str(cert_port), STATIC_IP=address)
    _write_env_kv(_server_env_path(), kv)
    from remoteRF_server.common.utils.ansi_codes import Sty, printf

    printf(f"  Saved to {_server_env_path()}", Sty.GRAY)
    return True


def _ensure_certificates() -> bool:
    """Issue the deployment's TLS material on first run.

    Deliberately after the RemoteRF Global question: if this deployment asked
    for a public name, that name belongs in the certificate from the start.
    Adding it later means reissuing the CA, which breaks every enrolled client.
    """
    from remoteRF_server.common.utils.ansi_codes import Sty, printf
    from remoteRF_server.common.utils.panel import marker, print_panel

    certs = _certs_dir()
    if (certs / "server.crt").exists() and (certs / "server.key").exists():
        return True

    kv = _read_env_kv(_server_env_path())
    address = (kv.get("STATIC_IP") or "").strip() or _detect_lan_address()
    names: List[str] = []
    try:
        from remoteRF_server.server.global_onboarding import hostname, participating

        if participating() and hostname():
            names.append(hostname())
    except Exception:  # noqa: BLE001 - certificates must not depend on Global
        pass

    print()
    print_panel(
        "Certificates",
        [f"{marker()} Issuing TLS for " + ", ".join([address, *names]) + "."],
    )
    print()
    result = _gen_certs(
        static_ip=address,
        days=365,
        ca_days=3650,
        bits=2048,
        dns=names,
        cn=None,
        force=False,
        no_detect_ip=True,
        quiet=True,
    )
    if result not in (None, 0):
        return False
    printf(f"  Saved to {certs}", Sty.GRAY)
    return True


def _ensure_certificate_names() -> None:
    """A Global hostname chosen after the certificates were issued goes into
    server.crt now, under the existing CA, so enrolled clients keep their trust."""
    from remoteRF_server.common.utils.ansi_codes import Sty, printf

    try:
        from remoteRF_server.server.global_onboarding import hostname, participating
        from remoteRF_server.tools.gen_certs import ensure_certificate_names

        name = hostname() if participating() else None
        if name and ensure_certificate_names(_certs_dir(), [name]):
            printf(f"  Server certificate now also covers {name} (CA unchanged).", Sty.GRAY)
    except Exception as exc:  # noqa: BLE001 - never block startup on this
        printf(f"  Could not add the Global hostname to the server certificate: {exc}", Sty.YELLOW)


# -----------------------------
# Help (exact commands only)
# -----------------------------

def print_help() -> None:
    from remoteRF_server.server.commands import cmd_help

    cmd_help([])


def _serve(*, headless: bool = False) -> int:
    """
    Alias for the RRRFserver entrypoint.
    Equivalent to running the RRRFserver console_script.
    """
    if not _ensure_tos_acknowledged():
        return 1

    # Network first: the address reported to RemoteRF Global has to be the one
    # the operator chose, not a guess made before they were asked.
    if not _ensure_network_configured():
        return 1

    from remoteRF_server.server.global_onboarding import ensure_consent
    if not ensure_consent():
        return 1

    if not _ensure_certificates():
        return 1
    _ensure_certificate_names()

    # UHD writes native log messages to stderr/std::clog. Set this before the
    # server imports device drivers so those messages cannot corrupt the
    # interactive prompt. RemoteRF keeps this off even when the surrounding
    # shell has a noisy UHD default; diagnostics require an explicit RemoteRF
    # opt-in.
    os.environ["UHD_LOG_CONSOLE_LEVEL"] = os.getenv(
        "REMOTERF_UHD_CONSOLE_LEVEL",
        "off",
    )

    from remoteRF_server.server.grpc_server import (
        headless_main,
        main as interactive_main,
    )
    grpc_main = headless_main if headless else interactive_main
    grpc_main()
    return 0


# -----------------------------
# Tiny env utils (same style as hostrf)
# -----------------------------

def _write_env_kv(path: Path, kv: Dict[str, str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    lines: List[str] = []
    for k, v in kv.items():
        v = str(v)
        if any(c.isspace() for c in v) or any(c in v for c in ['"', "'"]):
            v = v.replace('"', '\\"')
            lines.append(f'{k}="{v}"')
        else:
            lines.append(f"{k}={v}")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _read_env_kv(path: Path) -> Dict[str, str]:
    out: Dict[str, str] = {}
    if not path.exists():
        return out
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        out[k.strip()] = v.strip().strip('"').strip("'")
    return out


def _validate_port(n: int, *, name: str) -> Optional[str]:
    if n <= 0 or n > 65535:
        return f"{name} out of range (1..65535)"
    return None

# -----------------------------
# Subprocess utils
# -----------------------------

def _run(cmd: List[str]) -> int:
    try:
        subprocess.run(cmd, check=True)
        return 0
    except subprocess.CalledProcessError as e:
        return int(e.returncode)


def _run_capture(cmd: List[str]) -> Tuple[int, str]:
    try:
        p = subprocess.run(cmd, check=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        return 0, p.stdout
    except subprocess.CalledProcessError as e:
        out = ""
        if getattr(e, "stdout", None):
            out = e.stdout if isinstance(e.stdout, str) else e.stdout.decode(errors="replace")
        return int(e.returncode), out


# -----------------------------
# Cert actions
# -----------------------------

def _looks_like_pem_cert(p: Path) -> bool:
    try:
        data = p.read_bytes()
    except Exception:
        return False
    return b"BEGIN CERTIFICATE" in data and b"END CERTIFICATE" in data


def _show_certs(*, verbose: bool) -> int:
    from remoteRF_server.common.utils.panel import marker, print_panel

    d = _certs_dir()
    if not d.exists():
        print(f"Certs dir: {d}\n  (missing)")
        return 1

    files = sorted([p for p in d.iterdir() if p.is_file()])
    if not files:
        print(f"Certs dir: {d}\n  (empty)")
        return 1

    rows = [f"{marker()} {d}", ""]
    for p in files:
        try:
            size = p.stat().st_size
        except Exception:
            size = -1
        tag = ""
        if p.suffix in (".crt", ".pem") and _looks_like_pem_cert(p):
            tag = "  [cert]"
        elif p.suffix == ".key":
            tag = "  [key]"
        rows.append(f"{p.name} ({size} bytes){tag}")

    rc, _ = _run_capture(["openssl", "version"])
    if rc != 0:
        rows += ["", "(openssl not available; install it to view cert expiry)"]
    else:
        candidates: List[Path] = []
        ca = d / "ca.crt"
        srv = d / "server.crt"
        if ca.exists():
            candidates.append(ca)
        if srv.exists():
            candidates.append(srv)

        for p in files:
            if p in candidates:
                continue
            if p.suffix in (".crt", ".pem") and _looks_like_pem_cert(p):
                candidates.append(p)

        rows += ["", "Expiry:"]
        if not candidates:
            rows.append("  (no cert files found)")
        for p in candidates:
            na = _x509_notafter_utc(p)
            if not na:
                rows.append(f"  {p.name}: (could not read notAfter)")
                continue
            remaining = _fmt_remaining(na)
            local = na.astimezone().strftime("%Y-%m-%d %H:%M:%S %Z")
            rows.append(f"  {p.name}: expires {local}  ({remaining})")
    print()
    print_panel("Certificates", rows, literal=True)
    print()

    if not verbose:
        return 0

    if rc != 0:
        print("\n(openssl not available; install it to view cert details)")
        return 0

    print("\nCertificate details (openssl):")
    for p in files:
        if p.suffix not in (".crt", ".pem"):
            continue
        if not _looks_like_pem_cert(p):
            continue

        print(f"\n== {p.name} ==")
        rc2, out2 = _run_capture(["openssl", "x509", "-in", str(p), "-noout", "-subject", "-issuer", "-dates"])
        if rc2 == 0 and out2.strip():
            print(out2.rstrip())
        else:
            print("  (failed to parse with openssl)")

        rc2, out2 = _run_capture(["openssl", "x509", "-in", str(p), "-noout", "-ext", "subjectAltName"])
        if rc2 == 0 and out2.strip():
            print(out2.rstrip())

    return 0


def _wipe_certs(*, yes: bool) -> int:
    d = _certs_dir()
    if not d.exists():
        print(f"No cert output found at: {d}")
        return 0

    if not yes:
        try:
            if input(f"This will delete ALL cert outputs at:\n  {d}\nType 'wipe' to confirm: ").strip().lower() != "wipe":
                print("Wipe aborted.")
                return 1
        except KeyboardInterrupt:
            print("\nCancelled.")
            return 1

    shutil.rmtree(d)
    print(f"Wiped cert output: {d}")
    return 0


def _gen_certs(
    *,
    static_ip: str,
    days: int,
    ca_days: int,
    bits: int,
    dns: List[str],
    cn: Optional[str],
    force: bool,
    no_detect_ip: bool,
    quiet: bool = False,
) -> int:
    gen_path = _gen_certs_path()
    if not gen_path.exists():
        print(f"ERROR: cert generator not found: {gen_path}", file=sys.stderr)
        return 2

    _cfg_dir().mkdir(parents=True, exist_ok=True)

    cmd: List[str] = [
        sys.executable,
        str(gen_path),
        "--days", str(days),
        "--ca-days", str(ca_days),
        "--bits", str(bits),
        "--config-dir", str(_cfg_dir()),
        "--out-subdir", "certs",
        "--ip", static_ip,
    ]

    if force:
        cmd.append("--force")
    if no_detect_ip:
        cmd.append("--no-detect-ip")
    for d in dns:
        cmd += ["--dns", d]
    if cn:
        cmd += ["--cn", cn]

    if quiet:
        from remoteRF_server.common.utils.ansi_codes import Sty, printf

        rc, output = _run_capture(cmd)
        for line in output.splitlines():
            printf("  " + line.rstrip() if line.strip() else "", Sty.GRAY)
        return rc

    rc = _run(cmd)
    if rc == 0:
        print("Generated certs:")
        print(f"  {_certs_dir()}")

    print("\nUsers/Hosts must reconfigure each time new certs are generated.")
    return rc


# -----------------------------
# Port config actions
# -----------------------------

def _config_show_ports() -> int:
    from remoteRF_server.common.utils.panel import marker, print_panel

    p = _server_env_path()
    kv = _read_env_kv(p)
    rows = [f"{marker()} {p}" + ("" if p.exists() else "  (missing)"), ""]
    fields = []
    if "GRPC_PORT" in kv:
        fields.append(("main port", kv["GRPC_PORT"]))
    if "CERT_PORT" in kv:
        fields.append(("cert port", kv["CERT_PORT"]))
    static_ip, source, err = _resolve_static_ip(kv)
    if static_ip:
        fields.append(("static ip", static_ip))
        if source != f"{p} (STATIC_IP)":
            fields.append(("ip source", source))
    else:
        fields.append(("static ip", f"(not set) {err or f'could not resolve from {source}'}"))
    width = max(len(k) for k, _ in fields)
    rows += [f"{k:<{width}}  {v}" for k, v in fields]
    print()
    print_panel("Config", rows, literal=True)
    print()
    return 0


def _config_set_ports(*, main_port: Optional[int], cert_port: Optional[int]) -> int:
    if main_port is None and cert_port is None:
        print("ERROR: expected --main-port <int> and/or --cert-port <int>", file=sys.stderr)
        return 2

    if main_port is not None:
        err = _validate_port(main_port, name="main-port")
        if err:
            print(f"ERROR: {err}", file=sys.stderr)
            return 2

    if cert_port is not None:
        err = _validate_port(cert_port, name="cert-port")
        if err:
            print(f"ERROR: {err}", file=sys.stderr)
            return 2

    _cfg_dir().mkdir(parents=True, exist_ok=True)
    p = _server_env_path()
    kv = _read_env_kv(p)

    if main_port is not None:
        kv["GRPC_PORT"] = str(main_port)
    if cert_port is not None:
        kv["CERT_PORT"] = str(cert_port)

    _write_env_kv(p, kv)
    print("Configured ports:")
    print(f"  {p}")
    if main_port is not None:
        print(f"  GRPC_PORT={main_port}")
    if cert_port is not None:
        print(f"  CERT_PORT={cert_port}")
    return 0


def _config_wipe_ports(*, yes: bool) -> int:
    p = _server_env_path()
    if not p.exists():
        print(f"No port config found at: {p}")
        return 0

    if not yes:
        try:
            if input("This will delete server.env (ports). Type 'wipe' to confirm: ").strip().lower() != "wipe":
                print("Wipe aborted.")
                return 1
        except KeyboardInterrupt:
            print("\nCancelled.")
            return 1

    p.unlink()
    print("Wiped port config (server.env).")
    return 0


# -----------------------------
# Device storage/actions
# -----------------------------

_DEVICE_KEY_RE = re.compile(r"^DEVICE_(\d+)_(.+)$", re.IGNORECASE)
# Clients read a label ending in " [word]" as a handle tag (Server 1.2.0 labels).
_HANDLE_LIKE_NAME = re.compile(r" \[\S+\]$")
_HANDLE_LIKE_NAME_MSG = "name must not end in ' [<word>]': clients read that as a handle tag"


def _name_problem(name: str, gid: Optional[int] = None) -> Optional[str]:
    """Why device `gid` (None: one not added yet) cannot be named `name`. A name is
    also the device's handle, so it must be addressable and unique, with spaces
    and '_' alike, '-' as '_' and any case (handle_fold)."""
    from remoterf_federation_core import is_device_handle
    from remoteRF_server.common.utils import device_name_key, handle_fold

    if _HANDLE_LIKE_NAME.search(name):
        return _HANDLE_LIKE_NAME_MSG
    key = device_name_key(name)
    if not is_device_handle(key):
        return (f"name {name!r} cannot be typed as a handle: names can't contain '@', ':' or invisible "
                "characters, need a visible character, and can't start with 'rfg_' or 'bridge-'")
    try:
        recs = _read_device_records()
    except ValueError as exc:
        return str(exc)
    other = next((g for g, r in sorted(recs.items())
                  if g != gid and handle_fold(str(r.get("NAME") or "")) == handle_fold(key)), None)
    if other is not None:
        return f"a device named {recs[other]['NAME']!r} already exists (#{other})"
    return None


def _parse_serial_add_spec(tok: str, *, serial_label: str) -> Tuple[int, str, str]:
    parts = [p.strip() for p in (tok or "").split(":")]
    if len(parts) != 3:
        raise ValueError(f"Expected <gid:name:{serial_label}>")
    gid_s, name, serial = parts
    gid = int(gid_s)
    if gid < 0:
        raise ValueError("gid must be >= 0")
    if not name:
        raise ValueError("name is empty")
    problem = _name_problem(name)
    if problem:
        raise ValueError(problem)
    if not serial:
        raise ValueError(f"{serial_label} is empty")
    return gid, name, serial


def _parse_pluto_add_spec(tok: str) -> Tuple[int, str, str]:
    return _parse_serial_add_spec(tok, serial_label="iio_serial")


def _parse_address_add_spec(tok: str) -> Tuple[int, str, str]:
    gid, name, address = _parse_serial_add_spec(tok, serial_label="addr")
    if not _is_ip_address(address):
        raise ValueError("addr must be an IPv4 or IPv6 address")
    return gid, name, address


def _parse_rtl_sdr_add_spec(tok: str) -> Tuple[int, str, str, Any]:
    gid, name, selector = _parse_serial_add_spec(tok, serial_label="selector")
    if selector.startswith("index="):
        raw_index = selector.partition("=")[2].strip()
        try:
            device_index = int(raw_index)
        except ValueError as exc:
            raise ValueError("index selector must be an integer") from exc
        if device_index < 0:
            raise ValueError("index selector must be >= 0")
        return gid, name, "device_index", device_index
    if selector.startswith("serial="):
        selector = selector.partition("=")[2].strip()
    if not selector:
        raise ValueError("serial selector is empty")
    return gid, name, "serial", selector


def _parse_usrp_profile_add_spec(tok: str) -> Tuple[int, str, str, str]:
    parts = [part.strip() for part in (tok or "").split(":", 3)]
    if len(parts) != 4:
        raise ValueError("Expected <gid:name:profile:selector>")
    gid_s, name, profile_name, selector = parts
    gid = int(gid_s)
    if gid < 0:
        raise ValueError("gid must be >= 0")
    if not name:
        raise ValueError("name is empty")
    problem = _name_problem(name)
    if problem:
        raise ValueError(problem)
    if not selector:
        raise ValueError("selector is empty")
    profile = get_usrp_profile(profile_name)
    if profile.selector == "address" and not _is_ip_address(selector):
        raise ValueError("selector must be an IPv4 or IPv6 address")
    return gid, name, profile.profile_id, selector

def _device_edit_name(global_id_str: str, new_name: str) -> int:
    try:
        gid = int((global_id_str or "").strip())
    except Exception:
        print("ERROR: --edit-name expects <gid:int> <new_name>", file=sys.stderr)
        return 2

    name = (new_name or "").strip()
    if not name:
        print("ERROR: new_name is empty", file=sys.stderr)
        return 2

    try:
        recs = _read_device_records()
    except ValueError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    if gid not in recs:
        print(f"ERROR: global_id {gid} not present; cannot edit name.", file=sys.stderr)
        return 2
    problem = _name_problem(name, gid)
    if problem:
        print(f"ERROR: {problem}", file=sys.stderr)
        return 2

    recs[gid]["NAME"] = name
    _write_device_records(recs)
    print(f"Updated device name: {gid} name={name}")
    return 0

def _read_device_records() -> Dict[int, Dict[str, Any]]:
    yaml_path = _devices_yaml_path()
    if yaml_path.exists() and yaml_path.stat().st_size:
        try:
            data = yaml.safe_load(yaml_path.read_text(encoding="utf-8")) or {}
            devices = data.get("devices") or []
            if not isinstance(devices, list):
                raise ValueError("'devices' must be a list")
            recs: Dict[int, Dict[str, Any]] = {}
            for item in devices:
                if not isinstance(item, dict):
                    continue
                gid = int(item["device_id"])
                dtype = str(item.get("device_type") or "").strip().lower()
                if not dtype:
                    raise ValueError(f"device {gid} has no device_type")
                init = item.get("init") or {}
                if not isinstance(init, dict):
                    raise ValueError(f"device {gid} init must be a mapping")
                address = str(init.get("addr") or "").strip()
                serial = str(init.get("serial") or "").strip()
                device_args = str(init.get("args") or "").strip()
                device_index = (
                    str(init.get("device_index")).strip()
                    if "device_index" in init
                    else ""
                )
                ident = address or serial or device_args or device_index
                recs[gid] = {
                    "TYPE": dtype,
                    "NAME": str(item.get("name") or f"device-{gid}").strip(),
                    "IDENT_KIND": (
                        "address"
                        if address
                        else "device_args"
                        if device_args
                        else "device_index"
                        if device_index
                        else "iio_serial"
                        if dtype in {"pluto", "adalm_pluto", "adalm_pluto_mimo"}
                        else "serial"
                    ),
                    "IDENT": ident,
                    "INIT": dict(init),
                }
            return recs
        except Exception as exc:
            raise ValueError(f"invalid device inventory {yaml_path}: {exc}") from exc

    kv = _read_env_kv(_devices_env_path())
    recs: Dict[int, Dict[str, Any]] = {}
    for k, v in kv.items():
        m = _DEVICE_KEY_RE.match(k.strip())
        if not m:
            continue
        gid = int(m.group(1))
        field = m.group(2).upper().strip()
        recs.setdefault(gid, {})[field] = str(v).strip()
    return recs


def _write_device_records(recs: Dict[int, Dict[str, Any]], *, backup: bool = False) -> Optional[Path]:
    """Rewrite devices.yml atomically; backup=True first copies the current file to
    devices.yml.<timestamp>.bak and returns that path."""
    devices: List[Dict[str, Any]] = []
    for gid in sorted(recs.keys()):
        fields = recs[gid]
        dtype = str(fields.get("TYPE") or "").strip().lower()
        ident = str(fields.get("IDENT") or "").strip()
        init = fields.get("INIT") or {}
        if not isinstance(init, dict):
            init = {}
        init = dict(init)
        if ident:
            ident_kind = str(fields.get("IDENT_KIND") or "")
            if ident_kind == "address":
                init["addr"] = ident
                init.pop("serial", None)
                init.pop("args", None)
                init.pop("device_index", None)
            elif ident_kind == "device_args":
                init["args"] = ident
                init.pop("addr", None)
                init.pop("serial", None)
                init.pop("device_index", None)
            elif ident_kind == "device_index":
                init["device_index"] = int(ident)
                init.pop("addr", None)
                init.pop("serial", None)
                init.pop("args", None)
            else:
                init["serial"] = ident
                init.pop("addr", None)
                init.pop("args", None)
                init.pop("device_index", None)
        entry: Dict[str, Any] = {
            "device_id": int(gid),
            "device_type": dtype,
            "name": str(fields.get("NAME") or f"device-{gid}"),
        }
        entry["init"] = init
        devices.append(entry)
    _cfg_dir().mkdir(parents=True, exist_ok=True)
    path = _devices_yaml_path()
    saved = None
    if backup and path.exists() and path.stat().st_size:
        saved = path.with_name(f"{path.name}.{datetime.now():%Y%m%d-%H%M%S}.bak")
        shutil.copy2(path, saved)
    target = path.resolve()  # a symlinked devices.yml keeps its link
    tmp = target.with_name(f".{target.name}.tmp")
    try:
        tmp.write_text(yaml.safe_dump({"devices": devices}, sort_keys=False), encoding="utf-8")
        if target.exists():
            shutil.copymode(target, tmp)
        os.replace(tmp, target)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    # Once a legacy inventory has been migrated successfully, remove it so
    # there is exactly one authoritative device manifest.
    _devices_env_path().unlink(missing_ok=True)
    return saved


def _device_add_pluto(spec: str) -> int:
    try:
        gid, name, iio_serial = _parse_pluto_add_spec(spec)
    except Exception as e:
        print(f"ERROR: invalid pluto spec: {e}", file=sys.stderr)
        return 2

    _cfg_dir().mkdir(parents=True, exist_ok=True)
    try:
        recs = _read_device_records()
    except ValueError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2

    if gid in recs:
        print(f"ERROR: global_id {gid} already exists", file=sys.stderr)
        return 2

    for other_gid, r in recs.items():
        if r.get("IDENT_KIND", "") == "iio_serial" and r.get("IDENT", "") == iio_serial:
            print(f"ERROR: iio_serial already used by global_id={other_gid}", file=sys.stderr)
            return 2

    recs[gid] = {
        "TYPE": "adalm_pluto",
        "NAME": name,
        "IDENT_KIND": "iio_serial",
        "IDENT": iio_serial,
    }
    _write_device_records(recs)

    print(f"Added device: {gid} type=adalm_pluto name={name} iio_serial={iio_serial}")
    return 0


def _device_add_pluto_mimo(spec: str) -> int:
    try:
        gid, name, iio_serial = _parse_pluto_add_spec(spec)
    except Exception as exc:
        print(f"ERROR: invalid pluto-mimo spec: {exc}", file=sys.stderr)
        return 2

    _cfg_dir().mkdir(parents=True, exist_ok=True)
    try:
        recs = _read_device_records()
    except ValueError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2

    if gid in recs:
        print(f"ERROR: global_id {gid} already exists", file=sys.stderr)
        return 2

    for other_gid, record in recs.items():
        if (
            record.get("IDENT_KIND", "") == "iio_serial"
            and record.get("IDENT", "") == iio_serial
        ):
            print(
                f"ERROR: iio_serial already used by global_id={other_gid}",
                file=sys.stderr,
            )
            return 2

    recs[gid] = {
        "TYPE": "adalm_pluto_mimo",
        "NAME": name,
        "IDENT_KIND": "iio_serial",
        "IDENT": iio_serial,
        "INIT": {
            "rx_enabled_channels": [0, 1],
            "tx_enabled_channels": [0, 1],
        },
    }
    _write_device_records(recs)

    print(
        f"Added device: {gid} type=adalm_pluto_mimo name={name} "
        f"iio_serial={iio_serial} rx_channels=0,1 tx_channels=0,1"
    )
    return 0


def _device_add_rtl_sdr(spec: str) -> int:
    try:
        gid, name, selector_kind, selector = _parse_rtl_sdr_add_spec(spec)
    except Exception as exc:
        print(f"ERROR: invalid rtl-sdr spec: {exc}", file=sys.stderr)
        return 2

    _cfg_dir().mkdir(parents=True, exist_ok=True)
    try:
        recs = _read_device_records()
    except ValueError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    if gid in recs:
        print(f"ERROR: global_id {gid} already exists", file=sys.stderr)
        return 2
    selector_text = str(selector)
    for other_gid, record in recs.items():
        if (
            str(record.get("TYPE") or "") == "rtl_sdr"
            and str(record.get("IDENT_KIND") or "") == selector_kind
            and str(record.get("IDENT") or "") == selector_text
        ):
            print(
                f"ERROR: RTL-SDR {selector_kind} already used by "
                f"global_id={other_gid}",
                file=sys.stderr,
            )
            return 2

    recs[gid] = {
        "TYPE": "rtl_sdr",
        "NAME": name,
        "IDENT_KIND": selector_kind,
        "IDENT": selector_text,
        "INIT": {selector_kind: selector},
    }
    _write_device_records(recs)
    print(
        f"Added device: {gid} type=rtl_sdr name={name} "
        f"{selector_kind}={selector}"
    )
    return 0


def _device_add_ti_mmwave(spec: str) -> int:
    try:
        gid, name, serial = _parse_serial_add_spec(
            spec,
            serial_label="cp2105_serial",
        )
    except Exception as exc:
        print(f"ERROR: invalid ti-mmwave spec: {exc}", file=sys.stderr)
        return 2

    _cfg_dir().mkdir(parents=True, exist_ok=True)
    try:
        recs = _read_device_records()
    except ValueError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    if gid in recs:
        print(f"ERROR: global_id {gid} already exists", file=sys.stderr)
        return 2

    for other_gid, record in recs.items():
        if (
            str(record.get("TYPE") or "") == "ti_mmwave"
            and str(record.get("IDENT") or "") == serial
        ):
            print(
                f"ERROR: TI mmWave serial already used by global_id={other_gid}",
                file=sys.stderr,
            )
            return 2

    recs[gid] = {
        "TYPE": "ti_mmwave",
        "NAME": name,
        "IDENT_KIND": "serial",
        "IDENT": serial,
        "INIT": {
            "serial": serial,
            "firmware_profile": "xwr68xx_oob_sdk3",
            "cli_baud": 115200,
            "data_baud": 921600,
            "frame_queue_depth": 8,
        },
    }
    _write_device_records(recs)
    print(
        f"Added device: {gid} type=ti_mmwave name={name} "
        f"cp2105_serial={serial}"
    )
    return 0


def _device_add_usrp(spec: str) -> int:
    try:
        gid, name, serial = _parse_serial_add_spec(spec, serial_label="serial")
    except Exception as e:
        print(f"ERROR: invalid usrp spec: {e}", file=sys.stderr)
        return 2

    _cfg_dir().mkdir(parents=True, exist_ok=True)
    try:
        recs = _read_device_records()
    except ValueError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2

    if gid in recs:
        print(f"ERROR: global_id {gid} already exists", file=sys.stderr)
        return 2

    for other_gid, record in recs.items():
        if str(record.get("IDENT", "")) == serial:
            print(f"ERROR: serial already used by global_id={other_gid}", file=sys.stderr)
            return 2

    recs[gid] = {
        "TYPE": "usrp",
        "NAME": name,
        "IDENT_KIND": "serial",
        "IDENT": serial,
        "INIT": inventory_for_profile("usrp2901", serial),
    }
    _write_device_records(recs)
    print(f"Added device: {gid} type=usrp name={name} serial={serial}")
    return 0


def _device_add_usrp_n210(spec: str) -> int:
    try:
        gid, name, address = _parse_address_add_spec(spec)
    except Exception as exc:
        print(f"ERROR: invalid usrp-n210 spec: {exc}", file=sys.stderr)
        return 2

    _cfg_dir().mkdir(parents=True, exist_ok=True)
    try:
        recs = _read_device_records()
    except ValueError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2

    if gid in recs:
        print(f"ERROR: global_id {gid} already exists", file=sys.stderr)
        return 2
    for other_gid, record in recs.items():
        if (
            str(record.get("IDENT_KIND") or "") == "address"
            and str(record.get("IDENT") or "") == address
        ):
            print(f"ERROR: address already used by global_id={other_gid}", file=sys.stderr)
            return 2

    recs[gid] = {
        "TYPE": "usrp",
        "NAME": name,
        "IDENT_KIND": "address",
        "IDENT": address,
        "INIT": inventory_for_profile("n210", address),
    }
    _write_device_records(recs)
    print(f"Added device: {gid} type=usrp profile=n210 addr={address}")
    return 0


def _device_add_usrp_b205mini(spec: str) -> int:
    try:
        gid, name, serial = _parse_serial_add_spec(
            spec,
            serial_label="serial",
        )
    except Exception as exc:
        print(f"ERROR: invalid usrp-b205-mini spec: {exc}", file=sys.stderr)
        return 2
    return _device_add_usrp_profile(f"{gid}:{name}:b205mini:{serial}")


def _device_add_usrp_profile(spec: str) -> int:
    try:
        gid, name, profile_name, selector = _parse_usrp_profile_add_spec(spec)
        profile = get_usrp_profile(profile_name)
        init = inventory_for_profile(profile_name, selector)
    except Exception as exc:
        print(f"ERROR: invalid usrp-profile spec: {exc}", file=sys.stderr)
        return 2

    _cfg_dir().mkdir(parents=True, exist_ok=True)
    try:
        recs = _read_device_records()
    except ValueError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    if gid in recs:
        print(f"ERROR: global_id {gid} already exists", file=sys.stderr)
        return 2
    for other_gid, record in recs.items():
        if (
            str(record.get("IDENT_KIND") or "") == profile.selector
            and str(record.get("IDENT") or "") == selector
        ):
            print(
                f"ERROR: {profile.selector} already used by global_id={other_gid}",
                file=sys.stderr,
            )
            return 2

    recs[gid] = {
        "TYPE": "usrp",
        "NAME": name,
        "IDENT_KIND": profile.selector,
        "IDENT": selector,
        "INIT": init,
    }
    _write_device_records(recs)
    print(
        f"Added device: {gid} type=usrp profile={profile.profile_id} "
        f"{profile.selector}={selector}"
    )
    return 0


def _device_remove(global_id_str: str) -> int:
    try:
        gid = int((global_id_str or "").strip())
    except Exception:
        print("ERROR: --remove expects <gid:int>", file=sys.stderr)
        return 2

    try:
        recs = _read_device_records()
    except ValueError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    if gid not in recs:
        print(f"WARNING: global_id {gid} not present; nothing to remove.")
        return 0

    recs.pop(gid, None)
    _write_device_records(recs)
    print(f"Removed device: {gid}")
    return 0


def _device_show(*, json_output: bool = False) -> int:
    from remoteRF_server.common.utils.panel import print_table

    p = _devices_yaml_path()
    if not p.exists() and not _devices_env_path().exists():
        if json_output:
            print("[]")
            return 0
        print(f"No devices configured (missing {p}).")
        return 0

    try:
        recs = _read_device_records()
    except ValueError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    from remoterf_federation_core import is_device_handle
    from remoteRF_server.common.utils import device_name_key

    seen: set = set()
    handles: Dict[int, str] = {}
    for gid, r in sorted(recs.items()):
        h = device_name_key(str(r.get("NAME") or ""))
        if is_device_handle(h):
            handles[gid] = h if h not in seen else f"{h} ignored (duplicate name)"
            seen.add(h)
    if json_output:
        print(json.dumps([{
            "device_id": int(gid),
            "name": str(record.get("NAME", "")),
            "handle": str(handles.get(gid, "")),
            "type": str(record.get("TYPE", "")),
            "host": "local",
            "online": False,
            "state": None,
            "last_seen": None,
        } for gid, record in sorted(recs.items())], separators=(",", ":")))
        return 0
    rows = [
        {"id": gid, "type": r.get("TYPE", ""), "name": r.get("NAME", ""),
         "handle": handles.get(gid, "-"),
         r.get("IDENT_KIND", "ident") or "ident": r.get("IDENT", "")}
        for gid, r in sorted(recs.items())
    ]
    columns = list(dict.fromkeys(k for row in rows for k in row))
    print_table("Devices", rows, columns, empty=f"(none) -- {p}")
    return 0


def _wipe_devices_only(*, yes: bool) -> int:
    paths = [
        p
        for p in (_devices_yaml_path(), _cfg_dir() / "devices.yaml", _devices_env_path())
        if p.exists()
    ]
    if not paths:
        print(f"No device config found at: {_devices_yaml_path()}")
        return 0

    if not yes:
        try:
            if input("This will delete the device inventory. Type 'wipe' to confirm: ").strip().lower() != "wipe":
                print("Wipe aborted.")
                return 1
        except KeyboardInterrupt:
            print("\nCancelled.")
            return 1

    for path in paths:
        path.unlink()
    print("Wiped device inventory.")
    return 0

# -----------------------------
# CLI parser (ONLY commands in help)
# -----------------------------

# -----------------------------
# The command table (server/commands.py) calls these by name. Each works from
# a shell and from the console prompt; missing arguments are asked for.
# -----------------------------

def _flag(argv: List[str], name: str) -> Optional[str]:
    for i, tok in enumerate(argv):
        if tok == f"--{name}" and i + 1 < len(argv):
            return argv[i + 1]
        if tok.startswith(f"--{name}="):
            return tok.split("=", 1)[1]
    return None


def _flags(argv: List[str], name: str) -> List[str]:
    return [argv[i + 1] for i, tok in enumerate(argv) if tok == f"--{name}" and i + 1 < len(argv)]


def _positional(argv: List[str]) -> List[str]:
    out, skip = [], False
    for tok in argv:
        if skip:
            skip = False
            continue
        if tok.startswith("--") and "=" not in tok:
            skip = True
            continue
        if not tok.startswith("-"):
            out.append(tok)
    return out


def _yes(argv: List[str]) -> bool:
    return "-y" in argv or "--yes" in argv


def _parse_create_args(argv, *, value_flags, bool_flags):
    """Small strict parser for forced-command-safe flag forms."""
    positional, values = [], {}
    i = 0
    while i < len(argv):
        token = argv[i]
        if token == "-y" and "yes" in bool_flags:
            values["yes"] = True
            i += 1
            continue
        if not token.startswith("--"):
            positional.append(token)
            i += 1
            continue
        option, equals, inline = token[2:].partition("=")
        if option in bool_flags:
            if equals:
                return None, f"--{option} does not take a value"
            values[option] = True
            i += 1
            continue
        if option not in value_flags:
            return None, f"unknown option --{option}"
        if equals:
            value = inline
        elif i + 1 < len(argv) and not argv[i + 1].startswith("--"):
            i += 1
            value = argv[i]
        else:
            return None, f"--{option} requires a value"
        values[option] = value
        i += 1
    return (positional, values), None


def _bounded_int(value, option, *, minimum, maximum=None):
    try:
        number = int(value)
    except (TypeError, ValueError):
        raise ValueError(f"{option} must be an integer") from None
    if number < minimum:
        raise ValueError(f"{option} must be >= {minimum}")
    if maximum is not None and number > maximum:
        raise ValueError(f"{option} must be <= {maximum}")
    return number


def _comma_ints(value, *, required=False):
    if value is None:
        if required:
            raise ValueError("--devices is required")
        return []
    parts = [part for part in str(value).replace(",", " ").split() if part]
    if not parts:
        raise ValueError("--devices requires one or more device ids")
    try:
        devices = [int(part) for part in parts]
    except ValueError:
        raise ValueError("--devices must be comma-separated integer ids") from None
    if any(device < 0 for device in devices):
        raise ValueError("--devices ids must be >= 0")
    return list(dict.fromkeys(devices))


def _ask(prompt: str, default: str = "") -> str:
    try:
        value = input(f"  {prompt}{f' [{default}]' if default else ''}: ").strip()
    except (EOFError, KeyboardInterrupt):
        print()
        return ""
    return value or default


def _prompt_session():
    """A prompt for the interactive group/code editors: the console's own when
    inside the server, a fresh one from a shell."""
    from remoteRF_server.server import commands

    if commands._IN_DAEMON:
        from remoteRF_server.server.grpc_server import session

        return session
    from prompt_toolkit import PromptSession

    return PromptSession()


def _device_add_hackrf(spec: str) -> int:
    try:
        gid, name, serial = _parse_serial_add_spec(spec, serial_label="serial")
    except Exception as e:
        print(f"ERROR: invalid hackrf spec: {e}", file=sys.stderr)
        return 2
    recs = _read_device_records()
    if gid in recs:
        print(f"ERROR: global_id {gid} already exists", file=sys.stderr)
        return 2
    recs[gid] = {"TYPE": "hackrf", "NAME": name, "IDENT_KIND": "serial", "IDENT": serial}
    _write_device_records(recs)
    print(f"Added device: {gid} type=hackrf name={name} serial={serial}")
    return 0


_DEVICE_TYPES: Dict[str, Tuple[str, Any]] = {
    "pluto": ("iio serial", lambda spec: _device_add_pluto(spec)),
    "pluto-mimo": ("iio serial", lambda spec: _device_add_pluto_mimo(spec)),
    "rtl-sdr": ("serial (or index=N)", lambda spec: _device_add_rtl_sdr(spec)),
    "hackrf": ("serial", _device_add_hackrf),
    "ti-mmwave": ("CP2105 serial", lambda spec: _device_add_ti_mmwave(spec)),
    "usrp-2901": ("serial", lambda spec: _device_add_usrp(spec)),
    "usrp-b205-mini": ("serial", lambda spec: _device_add_usrp_b205mini(spec)),
    "usrp-n210": ("address", lambda spec: _device_add_usrp_n210(spec)),
    "usrp-profile": ("profile:selector", lambda spec: _device_add_usrp_profile(spec)),
}


def cmd_devices_list(argv: List[str]) -> int:
    from remoteRF_server.server import commands, control

    if commands._IN_DAEMON:
        from remoteRF_server.server.grpc_server import get_devices

        get_devices(json_output="--json" in argv)
        return 0
    reply = control.call(["devices", "list", *(["--json"] if "--json" in argv else [])])
    if reply is not None:
        sys.stdout.write(reply[1])
        return reply[0]
    return _device_show(json_output="--json" in argv)


# -----------------------------
# `devices add` with no arguments: a guided wizard that writes one devices.yml
# record per driver type, with exactly the init: keys that driver's make_device /
# bind_inventory reads.
# -----------------------------

# device_type: (one-line description, default name stem)
_WIZARD_TYPES: Dict[str, Tuple[str, str]] = {
    "adalm_pluto": ("ADALM-Pluto SDR over USB, Ethernet or PoE", "pluto"),
    "adalm_pluto_mimo": ("Pluto in 2x2 MIMO mode over USB (AD9361 boards)", "pluto-mimo"),
    "rtl_sdr": ("RTL-SDR receive-only dongle (USB)", "rtl-sdr"),
    "hackrf": ("HackRF One (USB)", "hackrf"),
    "usrp": ("Ettus/NI USRP: B2xx/2901 over USB, N2xx/X3xx/N3xx over Ethernet", "usrp"),
    "usrp_phaser": ("USRP driving an ADI CN0566 Phaser", "phaser"),
    "ti_mmwave": ("TI xWR68xx mmWave radar (CP2105 USB bridge)", "mmwave"),
    "gps": ("USB GPS receiver, NMEA serial", "gps"),
    "bluetooth": ("Bluetooth adapter through BlueZ", "bluetooth"),
}
# The argv type names `devices add` has always taken.
_WIZARD_ALIASES = {"pluto": "adalm_pluto", "pluto-mimo": "adalm_pluto_mimo", "rtl-sdr": "rtl_sdr",
                   "ti-mmwave": "ti_mmwave", "usrp-2901": "usrp", "usrp-b205-mini": "usrp",
                   "usrp-n210": "usrp", "usrp-profile": "usrp"}
_USRP_ALIAS_PROFILES = {"usrp-2901": "usrp2901", "usrp-b205-mini": "b205mini", "usrp-n210": "n210"}
_PLUTO_USB_IDS = ("0456:b673",)
_USB_IDS = {
    "rtl_sdr": ("0bda:2838", "0bda:2832"),
    "hackrf": ("1d50:6089", "1d50:cc15"),
    "usrp": ("2500:0020", "2500:0021", "2500:0022", "3923:7813", "3923:7814"),
    "ti_mmwave": ("10c4:ea70",),
}
_SYSFS_USB = Path("/sys/bus/usb/devices")
_SYSFS_BT = Path("/sys/class/bluetooth")
_SERIAL_BY_ID = Path("/dev/serial/by-id")
_POE_DEFAULTS = {"poe_switch": "192.168.88.1", "poe_user": "admin"}  # poe_pluto_from_init's


class _Cancel(Exception):
    pass


def _wask(prompt: str, default: Any = "", *, check=None, blank_ok: bool = False, secret: bool = False) -> str:
    """One wizard answer: 'c' cancels, blank takes the default, check(value) -> problem re-asks."""
    shown = f" [{default}]" if str(default) and not secret else ""
    while True:
        try:
            raw = (getpass.getpass if secret else input)(f"  {prompt}{shown}: ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            raise _Cancel
        if raw.lower() == "c":
            raise _Cancel
        value = raw or str(default)
        problem = None if (blank_ok and not value) else ("required" if not value else check(value) if check else None)
        if not problem:
            return value
        print(f"    {problem}")


def _wyes(prompt: str, default: bool) -> bool:
    answer = _wask(f"{prompt} (y/n)", "y" if default else "n",
                   check=lambda v: None if v.lower() in ("y", "yes", "n", "no") else "answer y or n")
    return answer.lower().startswith("y")


def _wpick(prompt: str, options: List[Tuple[str, str]], *, default: str = "1", typed=None, blank_ok: bool = False) -> str:
    """A numbered menu of (value, label). typed(value) -> problem also accepts a
    typed value (manual entry); without it only the listed values are accepted."""
    for i, (_, label) in enumerate(options, 1):
        print(f"    {i}) {label}")
    numbers = {str(i): value for i, (value, _) in enumerate(options, 1)}

    def check(v):
        if v in numbers or any(v == value for value, _ in options):
            return None
        return typed(v) if typed else f"pick 1-{len(options)}"

    answer = _wask(prompt, default if options else "", check=check, blank_ok=blank_ok)
    return numbers.get(answer, answer)


def _usb_devices(ids) -> List[Tuple[str, str]]:
    """(USB port path, serial) of attached devices with these vendor:product ids,
    read from Linux sysfs: nothing is opened."""
    found = []
    for d in sorted(_SYSFS_USB.glob("*")):
        try:
            vid_pid = f"{(d / 'idVendor').read_text().strip()}:{(d / 'idProduct').read_text().strip()}"
        except OSError:
            continue
        if vid_pid in ids:
            try:
                serial = (d / "serial").read_text().strip()
            except OSError:
                serial = ""
            found.append((d.name, serial))
    return found


def _iio_scan() -> List[Tuple[str, str]]:
    """(uri, serial) of every libiio context `iio_info -s` finds (it opens no device)."""
    try:
        out = subprocess.run(["iio_info", "-s"], capture_output=True, text=True, timeout=15).stdout
    except (OSError, subprocess.SubprocessError):
        return []
    found = []
    for line in out.splitlines():
        uri = re.search(r"\[((?:usb|ip):[^\]]+)\]", line)
        if uri:
            serial = re.search(r"serial=(\w+)", line)
            found.append((uri.group(1), serial.group(1) if serial else ""))
    return found


def _used_values(recs: Dict[int, Dict[str, Any]], key: str) -> Dict[str, int]:
    return {str(r.get("INIT", {}).get(key)): gid for gid, r in recs.items()
            if r.get("INIT", {}).get(key) not in (None, "")}


def _not_used(recs, key, label):
    used = _used_values(recs, key)
    return lambda v: f"{label} {v} is already device #{used[v]}" if v in used else None


def _both(*checks):
    return lambda v: next((p for p in (c(v) for c in checks) if p), None)


def _ip_check(v):
    return None if _is_ip_address(v) else "enter an IPv4 or IPv6 address, e.g. 192.168.4.50"


def _int_check(lo=0):
    return lambda v: None if v.lstrip("-").isdigit() and int(v) >= lo else f"enter a whole number >= {lo}"


def _wserial(recs, label: str, candidates: List[Tuple[str, str]], *, key: str = "serial") -> str:
    """Pick a detected serial (already configured ones hidden) or type one."""
    used = _used_values(recs, key)
    fresh = [(s, f"{s}  ({where})") for s, where in candidates if s and s not in used]
    if fresh:
        print(f"  Detected (number to pick, or type a {label}):")
        return _wpick(label, fresh, typed=_not_used(recs, key, label))
    return _wask(label, check=_not_used(recs, key, label))


def _serial_or_index(recs, dtype: str, label: str) -> Dict[str, Any]:
    by = _wpick("Select it by", [("serial", "USB serial (stable across replugs)"),
                                 ("device_index", "index among attached ones (0 = first)")])
    if by == "device_index":
        used = {str(r["INIT"]["device_index"]): gid for gid, r in recs.items()
                if r.get("TYPE") == dtype and "device_index" in r.get("INIT", {})}
        free = next(str(i) for i in range(len(used) + 1) if str(i) not in used)
        taken = lambda v: f"index {int(v)} is already device #{used[str(int(v))]}" if str(int(v)) in used else None
        return {"device_index": int(_wask("Index", free, check=_both(_int_check(), taken)))}
    return {"serial": _wserial(recs, label, [(s, f"USB {p}") for p, s in _usb_devices(_USB_IDS[dtype])])}


def _poe_switch(recs) -> Dict[str, str]:
    """Switch host/user: reuse the existing PoE Plutos', else ask."""
    for _, r in sorted(recs.items()):
        init = r.get("INIT", {})
        if str(init.get("poe", "")).strip().lower() in ("true", "yes", "1"):
            sw = {k: str(init.get(k) or d) for k, d in _POE_DEFAULTS.items()}
            print(f"  PoE switch: {sw['poe_switch']} as {sw['poe_user']} (same as the other PoE Plutos)")
            return sw
    print("  No PoE Pluto is configured yet: which MikroTik switch powers it (RouterOS API, TCP 8728)?")
    return {"poe_switch": _wask("Switch address", _POE_DEFAULTS["poe_switch"], check=_ip_check),
            "poe_user": _wask("Switch API user", _POE_DEFAULTS["poe_user"])}


def _poe_password_file() -> Path:
    from remoteRF_server.common.utils import get_remoterf_root

    return get_remoterf_root() / "poe_switch_password"  # where poe_pluto_from_init reads it


def _ask_pluto(recs, extra: Dict[str, Any]) -> Dict[str, Any]:
    reach = _wpick("How is it reached", [
        ("usb", "USB cable to this server"),
        ("ip", "Ethernet / static IP, always powered"),
        ("poe", "PoE: powered from a MikroTik switch port"),
    ])
    scan: List[Tuple[str, str]] = []
    if reach != "poe":  # a power-cycled PoE Pluto is off, so not listed
        print("  Looking for Plutos (iio_info -s) ...")
        scan = _iio_scan()
    if reach == "usb":
        usb = [(s, uri) for uri, s in scan if uri.startswith("usb:")]
        return {"serial": _wserial(recs, "iio serial", usb)}
    used_ips = _used_values(recs, "ip")
    ips = [(uri[3:], f"{uri[3:]}  (serial {s or '?'})") for uri, s in scan
           if uri.startswith("ip:") and _is_ip_address(uri[3:]) and uri[3:] not in used_ips]
    if ips:
        print("  Detected on the network (number to pick, or type an address):")
    ip_ok = _both(_ip_check, _not_used(recs, "ip", "address"))
    ip = _wpick("Pluto IP address (its ipaddr_eth)", ips, typed=ip_ok) if ips else _wask(
        "Pluto IP address (its ipaddr_eth)", check=ip_ok)
    seen = next((s for uri, s in scan if uri == f"ip:{ip}"), "")
    if seen in _used_values(recs, "serial"):
        seen = ""
    serial_used = _not_used(recs, "serial", "serial")
    serial = _wask(f"iio serial, checked on connect ({'-' if seen else 'blank'}: don't check)", seen, blank_ok=True,
                   check=lambda v: None if v == "-" else serial_used(v))
    serial = "" if serial == "-" else serial
    init: Dict[str, Any] = {"ip": ip, **({"serial": serial} if serial else {})}
    if reach == "ip":
        return init
    switch = _POE_DEFAULTS["poe_switch"]
    for r in recs.values():
        if str(r.get("INIT", {}).get("poe", "")).strip().lower() in ("true", "yes", "1"):
            switch = str(r["INIT"].get("poe_switch") or switch)
            break
    taken = {str(r["INIT"].get("poe_port")): gid for gid, r in recs.items()
             if r.get("INIT", {}).get("poe_port")
             and str(r["INIT"].get("poe_switch") or _POE_DEFAULTS["poe_switch"]) == switch}
    port = _wask("Switch port it is plugged into, e.g. ether7",
                 check=lambda v: (f"port {v} is already device #{taken[v]}" if v in taken
                                  else None if re.fullmatch(r"[\w./-]+", v) else "a RouterOS interface name, e.g. ether7"))
    print("  Power cycling: the server keeps the port off while the Pluto is idle, powers it on when")
    print("  a reservation starts (boot takes up to ~45 s) and off again when it ends.")
    if not _wyes("Let the server power-cycle it", True):
        print("  The server will not switch this port: keep its PoE output on.")
        return {**init, "poe": False, "poe_port": port}
    init = {**init, "poe": True, "poe_port": port, **_poe_switch(recs)}
    if not _poe_password_file().exists():
        pw = _wask(f"Switch password for {init['poe_user']} (saved to {_poe_password_file()}, blank: none)",
                   blank_ok=True, secret=True)
        extra["poe_password"] = pw
    return init


def _ask_pluto_mimo(recs, extra) -> Dict[str, Any]:
    by = _wpick("Select it by", [("serial", "iio serial"), ("usb_port", "USB port path (boards without a serial)")])
    if by == "serial":
        sel = {"serial": _wserial(recs, "iio serial", [(s, uri) for uri, s in _iio_scan() if uri.startswith("usb:")])}
    else:
        ports = [(p, f"serial {s or '-'}") for p, s in _usb_devices(_PLUTO_USB_IDS)]
        sel = {"usb_port": _wserial(recs, "USB port path, e.g. 1-2.3", ports, key="usb_port")}
    return {**sel, "rx_enabled_channels": [0, 1], "tx_enabled_channels": [0, 1]}


def _ask_usrp(recs, extra) -> Dict[str, Any]:
    default = next((str(i) for i, p in enumerate(USRP_PROFILES, 1) if p.profile_id == extra.get("usrp_profile")), "1")
    profile = get_usrp_profile(_wpick("Model", [(p.profile_id, f"{p.display_name} ({p.transport})") for p in USRP_PROFILES],
                                      default=default))
    if profile.selector == "serial":
        selector = _wserial(recs, "UHD serial", [(s, f"USB {p}") for p, s in _usb_devices(_USB_IDS["usrp"])])
    elif profile.selector == "address":
        selector = _wask("IP address, e.g. 192.168.10.2", check=_both(_ip_check, _not_used(recs, "addr", "address")))
    else:
        selector = _wask("UHD device args, e.g. type=x300,addr=192.168.40.2", check=_not_used(recs, "args", "args"))
    return inventory_for_profile(profile.profile_id, selector)


def _ask_usrp_phaser(recs, extra) -> Dict[str, Any]:
    init = _ask_usrp(recs, extra)
    init["phaser_uri"] = _wask("Phaser IIO URI", "ip:localhost",
                               check=lambda v: None if re.match(r"(ip|usb|local):", v) else "e.g. ip:phaser.local")
    return init


def _ask_ti_mmwave(recs, extra) -> Dict[str, Any]:
    serial = _wserial(recs, "CP2105 serial", [(s, f"USB {p}") for p, s in _usb_devices(_USB_IDS["ti_mmwave"])])
    return {"serial": serial, "firmware_profile": "xwr68xx_oob_sdk3", "cli_baud": 115200,
            "data_baud": 921600, "frame_queue_depth": 8}  # as `devices add ti-mmwave` writes


def _ask_gps(recs, extra) -> Dict[str, Any]:
    try:
        ports = sorted(str(p) for p in _SERIAL_BY_ID.iterdir())
    except OSError:
        ports = []
    used = _used_values(recs, "port")
    options = [(p, p) for p in ports if p not in used]
    print("  Serial port (a /dev/serial/by-id path survives replugs; blank: auto-detect a u-blox):")
    check = _both(lambda v: None if v.startswith("/dev/") else "a /dev/... path", _not_used(recs, "port", "port"))
    port = _wpick("Port", options, default="", typed=check, blank_ok=True)
    baud = int(_wask("Baud", "9600", check=_int_check(1)))
    return {**({"port": port} if port else {}), "baud": baud}


def _ask_bluetooth(recs, extra) -> Dict[str, Any]:
    try:
        adapters = sorted(p.name for p in _SYSFS_BT.iterdir() if re.fullmatch(r"hci\d+", p.name))
    except OSError:
        adapters = []
    used = _used_values(recs, "adapter")
    print("  Adapter (blank: look up the CSR dongle each time it opens; its hciN changes on replug):")
    adapter = _wpick("Adapter", [(a, a) for a in adapters if a not in used], default="", blank_ok=True,
                     typed=_both(lambda v: None if re.fullmatch(r"hci\d+", v) else "e.g. hci1",
                                 _not_used(recs, "adapter", "adapter")))
    if adapter:
        return {"adapter": adapter}
    other = next((gid for gid, r in sorted(recs.items()) if r.get("TYPE") == "bluetooth"
                  and not r.get("INIT", {}).get("adapter")), None)
    if other is not None:
        print(f"  Warning: device #{other} already looks up the CSR dongle; both would share it.")
    return {"allow_fallback": True} if _wyes("No CSR dongle: take any other adapter instead", False) else {}


def _ask_generic(recs, extra) -> Dict[str, Any]:
    print("  init: fields for this driver as key=value, blank line to finish (none is fine).")
    init: Dict[str, Any] = {}
    while True:
        line = _wask("key=value", blank_ok=True, check=lambda v: None if re.fullmatch(r"\w+=.*", v) else "key=value")
        if not line:
            return init
        key, _, value = line.partition("=")
        init[key] = value
        if key not in ("serial", "port", "addr", "ip", "args", "uri") and value.strip():
            try:
                init[key] = yaml.safe_load(value)  # numbers, booleans, lists
            except yaml.YAMLError:
                pass


def _driver_dir_types() -> Dict[str, str]:
    """device_type -> file for the drivers installed in the drivers directory."""
    from remoteRF_server.common.utils import get_drivers_dir

    found: Dict[str, str] = {}
    for f in sorted(get_drivers_dir().glob("*.py")):
        try:
            text = f.read_text(encoding="utf-8")
        except OSError:
            continue
        for t in re.findall(r"(?:idl_register|register_driver)\(\s*['\"]([^'\"]+)['\"]\s*\)", text):
            found.setdefault(t.strip().lower(), f.name)
    return found


def _active_reservations() -> int:
    """Reservations running now, read-only from the server's reservations.db."""
    import sqlite3
    from contextlib import closing
    from remoteRF_server.common.utils import get_db_dir

    db = get_db_dir() / "reservations.db"
    if not db.exists():
        return 0
    now = datetime.now().isoformat(" ")
    try:
        with closing(sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=5)) as conn:
            return int(conn.execute("SELECT COUNT(*) FROM Reservations WHERE start_time <= ? AND end_time > ?",
                                    (now, now)).fetchone()[0])
    except sqlite3.Error as exc:
        return 0 if "no such table" in str(exc) else -1  # -1: could not tell


def _reload_ok(yes: bool) -> bool:
    n = _active_reservations()
    if not n or yes:
        return True
    if n < 0:
        print("  Could not read reservations.db to check for running reservations.")
    else:
        print(f"  {n} reservation(s) are running now.")
    print("  Reloading devices reconnects EVERY local device, which interrupts running reservations.")
    try:
        return input("  Type 'reload' to go ahead (-y skips this): ").strip().lower() == "reload"
    except (EOFError, KeyboardInterrupt):
        print("\n  Refused: no answer. Pass -y to reload anyway.")
        return False


def _test_pluto(init: Dict[str, Any], password: Optional[str]) -> bool:
    import time
    from remoteRF_server.drivers.adalm_pluto import poe

    ip = init.get("ip")
    if not ip:
        found = any(s == init["serial"] for uri, s in _iio_scan() if uri.startswith("usb:"))
        print(f"  iio_info -s {'lists' if found else 'does not list'} serial {init['serial']}.")
        return found
    if not poe.is_poe(init):
        up = poe._iiod_up(ip)
        print(f"  {ip}:{poe.IIOD_PORT} {'answers' if up else 'does not answer'}.")
        return up
    if password is None:
        password = _poe_password_file().read_text().strip() if _poe_password_file().exists() else ""
    sw = {"switch": init["poe_switch"], "user": init["poe_user"], "password": password, "port": init["poe_port"]}
    print(f"  Powering {init['poe_port']} on; waiting up to {poe.BOOT_TIMEOUT_S} s for {ip} ...")
    up = False
    try:
        poe.set_poe(on=True, **sw)
        deadline = time.monotonic() + poe.BOOT_TIMEOUT_S
        while not (up := poe._iiod_up(ip)) and time.monotonic() < deadline:
            time.sleep(1)
    except Exception as exc:
        print(f"  Switch error: {exc}")
    finally:
        try:
            poe.set_poe(on=False, **sw)
            print(f"  Powered {init['poe_port']} off again.")
        except Exception as exc:
            print(f"  Could not power {init['poe_port']} off: {exc}")
    print(f"  {ip} {'booted and answered' if up else 'did not answer'}.")
    return up


def _device_add_wizard(dtype: str = "", *, yes: bool = False, gid_default: Optional[str] = None) -> int:
    try:
        recs = _read_device_records()
    except ValueError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    installed = _driver_dir_types()
    types = {t: d for t, (d, _) in _WIZARD_TYPES.items()}
    for t, fname in installed.items():
        types.setdefault(t, f"driver {fname} in the drivers directory")
    askers = {"adalm_pluto": _ask_pluto, "adalm_pluto_mimo": _ask_pluto_mimo, "usrp": _ask_usrp,
              "usrp_phaser": _ask_usrp_phaser, "ti_mmwave": _ask_ti_mmwave, "gps": _ask_gps,
              "bluetooth": _ask_bluetooth,
              "rtl_sdr": lambda r, e: _serial_or_index(r, "rtl_sdr", "RTL-SDR serial"),
              "hackrf": lambda r, e: _serial_or_index(r, "hackrf", "HackRF serial")}
    extra: Dict[str, Any] = {"usrp_profile": _USRP_ALIAS_PROFILES.get(dtype)}
    dtype = _WIZARD_ALIASES.get(dtype, dtype)
    if dtype and dtype not in types:
        print(f"ERROR: unknown device type {dtype!r}; one of: {', '.join(types)}", file=sys.stderr)
        return 2
    print("Add a device (type c at any prompt to cancel).")
    try:
        if not dtype:
            picked = _wpick("Type", [(t, f"{t:<17} {d}") for t, d in types.items()],
                            typed=lambda v: None if v in types or v in _WIZARD_ALIASES else f"pick 1-{len(types)}")
            extra["usrp_profile"] = _USRP_ALIAS_PROFILES.get(picked)
            dtype = _WIZARD_ALIASES.get(picked, picked)
        if dtype == "bluetooth":
            import importlib.util

            if importlib.util.find_spec("dbus_fast") is None or importlib.util.find_spec("bleak") is None:
                print("  Note: the bluetooth extra is not installed: run pip install 'remoteRF-server[bluetooth]'")
                print("  and restart the server. Until then the device is listed offline.")
        free = max(recs) + 1 if recs else 0
        gid = int(_wask("Device id", gid_default or free, check=lambda v: _int_check()(v) or (
            f"id {v} is taken by {recs[int(v)].get('NAME')!r}" if int(v) in recs else None)))
        name = _wask("Name (also its handle)", f"{_WIZARD_TYPES.get(dtype, ('', dtype))[1]}-{gid}",
                     check=_name_problem)
        init = askers.get(dtype, _ask_generic)(recs, extra)
        entry = {"device_id": gid, "device_type": dtype, "name": name, "init": init}
        print("\n  " + yaml.safe_dump(entry, sort_keys=False).strip().replace("\n", "\n  ") + "\n")
        if dtype == "adalm_pluto" and _wyes(
                "Test it now" + (" (powers the switch port on, then off)" if init.get("poe") is True else ""), False):
            if not _test_pluto(init, extra.get("poe_password")) and not _wyes("Add it anyway", False):
                raise _Cancel
        if not _wyes(f"Add device #{gid} to {_devices_yaml_path()}", True):
            raise _Cancel
    except (_Cancel, KeyboardInterrupt):  # Ctrl-C during the iio scan or the PoE boot wait too
        print("\nCancelled; nothing written.")
        return 1
    if not _reload_ok(yes):
        print("Cancelled; nothing written.")
        return 1
    if extra.get("poe_password"):
        path = _poe_password_file()
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(extra["poe_password"] + "\n")
        print(f"Saved the switch password to {path}.")
    recs = _read_device_records()  # the file may have changed while the questions were asked
    if gid in recs or _name_problem(name):
        print(f"ERROR: id {gid} or name {name!r} was taken meanwhile; nothing written.", file=sys.stderr)
        return 2
    recs[gid] = {"TYPE": dtype, "NAME": name, "INIT": init}
    saved = _write_device_records(recs, backup=True)
    print(f"Added device: {gid} type={dtype} name={name}" + (f" (backup: {saved})" if saved else ""))
    if init.get("poe") is True and not _poe_password_file().exists():
        print(f"No switch password saved: the server logs in with an empty one unless {_poe_password_file()} is created.")
    return 0


def cmd_devices_add(argv: List[str]) -> int:
    """`devices add [type]`: the guided wizard. `devices add <type> <name> --serial S`
    (--addr A, --index N, --profile P --selector S, or a third positional): no questions."""
    if "-h" in argv or "--help" in argv:
        print("devices add [type] [--id N] [-y]      guided: pick the type, answer its questions\n"
              "devices add <type> <name> <identifier> | --serial S | --addr A | --index N | --profile P --selector S\n"
              "                                      no questions (pluto, pluto-mimo, rtl-sdr, ti-mmwave, usrp-*)\n"
              "-y: reload even while reservations are running")
        return 0
    pos = _positional(argv)
    if len(pos) <= 1 and not any(_flag(argv, f) for f in ("serial", "addr", "index", "profile")):
        return _device_add_wizard(pos[0].lower() if pos else "", yes=_yes(argv), gid_default=_flag(argv, "id"))
    dtype = pos[0].lower()
    if dtype not in _DEVICE_TYPES:
        print(f"ERROR: unknown device type {dtype!r}; one of: {', '.join(_DEVICE_TYPES)}", file=sys.stderr)
        return 2
    label, add = _DEVICE_TYPES[dtype]
    name = pos[1] if len(pos) > 1 else _ask("Name")
    problem = _name_problem(name) if name else None
    if problem:
        print(f"ERROR: {problem}", file=sys.stderr)
        return 2
    ident = (
        _flag(argv, "serial") or _flag(argv, "addr")
        or (f"index={_flag(argv, 'index')}" if _flag(argv, "index") else None)
        or (f"{_flag(argv, 'profile')}:{_flag(argv, 'selector')}" if _flag(argv, "profile") else None)
        or (pos[2] if len(pos) > 2 else None)
        or _ask(label)
    )
    if not name or not ident:
        print("ERROR: a name and an identifier are required", file=sys.stderr)
        return 2
    gid = _flag(argv, "id")
    if gid is None:
        recs = _read_device_records()
        gid = str(max(recs) + 1 if recs else 0)
    if not _reload_ok(_yes(argv)):
        print("Cancelled; nothing written.")
        return 1
    return int(add(f"{gid}:{name}:{ident}"))


def cmd_devices_remove(argv: List[str]) -> int:
    pos = _positional(argv)
    return _device_remove(pos[0] if pos else _ask("Device id"))


def cmd_devices_rename(argv: List[str]) -> int:
    pos = _positional(argv)
    gid = pos[0] if pos else _ask("Device id")
    name = " ".join(pos[1:]) if len(pos) > 1 else _ask("New name")
    return _device_edit_name(gid, name)


def cmd_devices_wipe(argv: List[str]) -> int:
    return _wipe_devices_only(yes=_yes(argv))


def cmd_groups_list(argv):
    from remoteRF_server.server.user_group_cli import list_user_groups_local

    list_user_groups_local(None, json_output="--json" in argv)


def _comma_tags(raw: object, flag: str = "--blacklist-tags") -> List[str]:
    from remoterf_device_core.idl.tags import normalize_tags

    parts = [part.strip() for part in re.split(r"[\s,]+", str(raw or "")) if part.strip()]
    if not parts:
        raise ValueError(f"{flag} must list at least one tag")
    return list(normalize_tags(parts))


def _comma_whitelist_tags(raw: object, flag: str = "--whitelist-tags") -> List[str]:
    from remoterf_device_core.idl.tags import normalize_whitelisted_tags

    parts = [part.strip() for part in re.split(r"[\s,]+", str(raw or "")) if part.strip()]
    if not parts:
        raise ValueError(f"{flag} must list at least one tag")
    return list(normalize_whitelisted_tags(parts))


def cmd_groups_create(argv):
    from remoteRF_server.server import user_group_cli as groups

    if not _positional(argv) or (sys.stdin.isatty() and not any(a.startswith("-") for a in argv)):
        groups.make_user_group_local(_prompt_session())
        return 0
    if not _yes(argv):
        print("ERROR: non-interactive group creation requires --yes", file=sys.stderr)
        return 1

    parsed, error = _parse_create_args(
        argv,
        value_flags={"devices", "max-reservations", "max-time", "horizon", "lifetime", "share", "blacklist-tags", "whitelist-tags"},
        bool_flags={"yes", "json", "lan-only", "public"},
    )
    if error:
        print(f"ERROR: {error}", file=sys.stderr)
        return 1
    pos, flags = parsed
    if len(pos) != 1:
        print("ERROR: groups create requires exactly one group name", file=sys.stderr)
        return 1
    name = pos[0].strip()
    existing = groups.user_group_handler.get_all_user_groups(include_users=False) or []
    if any(g.get("group_name") == name for g in existing):
        print(f"ERROR: group {name!r} already exists", file=sys.stderr)
        return 1

    try:
        devices = _comma_ints(flags.get("devices"), required=True)
        max_reservations = _bounded_int(flags.get("max-reservations", "3"), "--max-reservations", minimum=1)
        max_time = _bounded_int(flags.get("max-time", "1800"), "--max-time", minimum=1)
        horizon = _bounded_int(flags.get("horizon", str(7 * 86400)), "--horizon", minimum=0)
        lifetime = _bounded_int(flags.get("lifetime", "0"), "--lifetime", minimum=0)
        blacklisted_tags = _comma_tags(flags["blacklist-tags"]) if "blacklist-tags" in flags else []
        whitelisted_tags = _comma_whitelist_tags(flags["whitelist-tags"]) if "whitelist-tags" in flags else []
    except ValueError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    lan_only = bool(flags.get("lan-only"))
    public = bool(flags.get("public"))
    shares = groups._names(str(flags.get("share", "none")))
    if lan_only and (public or shares):
        print("ERROR: a LAN-only group cannot be public or shared with partner clusters", file=sys.stderr)
        return 1

    group_id = groups.user_group_handler.create_user_group(
        group_name=name,
        devices_whitelist=devices,
        max_reservation_time_sec=max_time,
        max_reservations=max_reservations,
        lifetime_sec=lifetime,
        lan_only=lan_only,
        max_horizon_sec=horizon,
        blacklisted_tags=blacklisted_tags,
        whitelisted_tags=whitelisted_tags,
    )
    if group_id is None:
        now = groups.user_group_handler.get_all_user_groups(include_users=False) or []
        if any(g.get("group_name") == name for g in now):
            print(f"ERROR: group {name!r} already exists", file=sys.stderr)
        else:
            print(f"ERROR: failed to create group {name!r}", file=sys.stderr)
        return 1

    shared_with = []
    if public or shares:
        from remoteRF_server.server.federation import cluster

        for cluster_name in (["global"] if public else []) + shares:
            try:
                cluster.attach_group(cluster_name, str(group_id))
                shared_with.append(cluster_name)
            except (cluster.ClusterError, RuntimeError, OSError) as exc:
                print(f"WARNING: group was not shared with {cluster_name}: {exc}", file=sys.stderr)

    if flags.get("json"):
        created_group = next(
            (g for g in groups.user_group_handler.get_all_user_groups(include_users=False) or []
             if int(g.get("group_id", -1)) == int(group_id)),
            {},
        )
        print(json.dumps({
            "group_id": int(group_id), "group_name": name,
            "devices_whitelist": created_group.get("devices_whitelist", devices),
            "blacklisted_tags": created_group.get("blacklisted_tags", blacklisted_tags),
            "whitelisted_tags": created_group.get("whitelisted_tags", whitelisted_tags),
            "max_reservations": created_group.get("max_reservations", max_reservations),
            "max_reservation_time_sec": created_group.get("max_reservation_time_sec", max_time),
            "max_horizon_sec": created_group.get("max_horizon_sec", horizon),
            "lifetime_sec": created_group.get("lifetime_sec", lifetime),
            "lan_only": created_group.get("lan_only", lan_only),
            "public": "global" in shared_with, "shared_with": shared_with,
        }, separators=(",", ":")))
    else:
        print(f"Created group {name} (id {group_id})")
    return 0


def cmd_groups_edit(argv):
    from remoteRF_server.server import user_group_cli as groups

    if not argv:
        if sys.stdin.isatty():
            groups.edit_user_group_local(_prompt_session())
            return 0
        print("ERROR: non-interactive groups edit requires a group and change flags", file=sys.stderr)
        return 1
    if not _yes(argv):
        print("ERROR: non-interactive groups edit requires --yes", file=sys.stderr)
        return 1
    parsed, error = _parse_create_args(
        argv,
        value_flags={"name", "devices", "max-reservations", "max-time", "lifetime", "horizon", "share", "blacklist-tags", "whitelist-tags"},
        bool_flags={"yes", "json", "lan-only", "no-lan-only", "clear-blacklist-tags", "clear-whitelist-tags"},
    )
    if error:
        print(f"ERROR: {error}", file=sys.stderr)
        return 1
    pos, flags = parsed
    if len(pos) != 1:
        print("ERROR: groups edit requires exactly one group id or name", file=sys.stderr)
        return 1
    if "lan-only" in flags and "no-lan-only" in flags:
        print("ERROR: --lan-only and --no-lan-only are mutually exclusive", file=sys.stderr)
        return 1
    if "blacklist-tags" in flags and "clear-blacklist-tags" in flags:
        print("ERROR: --blacklist-tags and --clear-blacklist-tags are mutually exclusive", file=sys.stderr)
        return 1
    if "whitelist-tags" in flags and "clear-whitelist-tags" in flags:
        print("ERROR: --whitelist-tags and --clear-whitelist-tags are mutually exclusive", file=sys.stderr)
        return 1
    change_flags = set(flags) - {"yes", "json"}
    if not change_flags:
        print("ERROR: groups edit requires at least one change flag", file=sys.stderr)
        return 1

    all_groups = groups.user_group_handler.get_all_user_groups(include_users=False) or []
    ref = pos[0].strip()
    selected = next((g for g in all_groups if str(g.get("group_id")) == ref), None)
    if selected is None:
        selected = next((g for g in all_groups if str(g.get("group_name")) == ref), None)
    if selected is None:
        print(f"ERROR: unknown group {ref!r}", file=sys.stderr)
        return 1
    group_id = int(selected["group_id"])

    try:
        devices = _comma_ints(flags["devices"]) if "devices" in flags else None
        max_reservations = (_bounded_int(flags["max-reservations"], "--max-reservations", minimum=1)
                            if "max-reservations" in flags else None)
        max_time = (_bounded_int(flags["max-time"], "--max-time", minimum=1)
                    if "max-time" in flags else None)
        lifetime = (_bounded_int(flags["lifetime"], "--lifetime", minimum=0)
                    if "lifetime" in flags else None)
        horizon = (_bounded_int(flags["horizon"], "--horizon", minimum=0)
                   if "horizon" in flags else None)
        if flags.get("clear-blacklist-tags"):
            blacklisted_tags = []
        elif "blacklist-tags" in flags:
            blacklisted_tags = _comma_tags(flags["blacklist-tags"])
        else:
            blacklisted_tags = None
        if flags.get("clear-whitelist-tags"):
            whitelisted_tags = []
        elif "whitelist-tags" in flags:
            whitelisted_tags = _comma_whitelist_tags(flags["whitelist-tags"])
        else:
            whitelisted_tags = None
    except ValueError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    name = flags.get("name")
    if name is not None and not str(name).strip():
        print("ERROR: --name must not be empty", file=sys.stderr)
        return 1
    lan_only = True if flags.get("lan-only") else False if flags.get("no-lan-only") else None

    sharing = None
    if "share" in flags:
        from remoteRF_server.server.federation import cluster

        sharing = groups._names(str(flags["share"]))
        try:
            cluster.share_group(str(group_id), sharing)
        except cluster.ClusterError as exc:
            print(f"ERROR: sharing unchanged: {exc}", file=sys.stderr)
            return 1

    fields = (name, devices, max_time, max_reservations, lifetime, horizon, lan_only, blacklisted_tags, whitelisted_tags)
    if any(value is not None for value in fields):
        ok = groups.user_group_handler.edit_user_group(
            group_id=group_id,
            group_name=name,
            devices_whitelist=devices,
            max_reservation_time_sec=max_time,
            max_reservations=max_reservations,
            lifetime_sec=lifetime,
            lan_only=lan_only,
            max_horizon_sec=horizon,
            blacklisted_tags=blacklisted_tags,
            whitelisted_tags=whitelisted_tags,
        )
        if not ok:
            print(f"ERROR: failed to update group {ref!r}", file=sys.stderr)
            return 1

    updated = next((g for g in groups.user_group_handler.get_all_user_groups(include_users=False) or []
                    if int(g.get("group_id", -1)) == group_id), selected)
    if flags.get("json"):
        result = dict(updated)
        if sharing is not None:
            result["shared_with"] = sharing
        print(json.dumps(result, separators=(",", ":"), default=str))
    else:
        print(f"Updated group {updated.get('group_name', ref)} (id {group_id})")
    return 0


def cmd_groups_remove(argv):
    from remoteRF_server.server import user_group_cli as groups

    if not argv:
        if sys.stdin.isatty():
            groups.remove_user_group_local(_prompt_session())
            return 0
        print("ERROR: non-interactive groups remove requires a group and --yes", file=sys.stderr)
        return 1
    if not _yes(argv):
        print("ERROR: non-interactive groups remove requires --yes", file=sys.stderr)
        return 1
    parsed, error = _parse_create_args(argv, value_flags=set(), bool_flags={"yes", "json"})
    if error:
        print(f"ERROR: {error}", file=sys.stderr)
        return 1
    pos, flags = parsed
    if len(pos) != 1:
        print("ERROR: groups remove requires exactly one group id or name", file=sys.stderr)
        return 1
    ref = pos[0].strip()
    all_groups = groups.user_group_handler.get_all_user_groups(include_users=False) or []
    selected = next((g for g in all_groups if str(g.get("group_id")) == ref), None)
    if selected is None:
        selected = next((g for g in all_groups if str(g.get("group_name")) == ref), None)
    if selected is None:
        print(f"ERROR: unknown group {ref!r}", file=sys.stderr)
        return 1
    if not groups.user_group_handler.delete_user_group(group_id=int(selected["group_id"])):
        print(f"ERROR: failed to delete group {ref!r}", file=sys.stderr)
        return 1
    if flags.get("json"):
        print(json.dumps(selected, separators=(",", ":"), default=str))
    else:
        print(f"Deleted group {selected['group_name']} (id {selected['group_id']})")
    return 0


def cmd_groups_csv(argv):
    from remoteRF_server.server.user_group_cli import export_user_groups_csv_local

    export_user_groups_csv_local()


def cmd_codes_list(argv):
    from remoteRF_server.server.user_group_cli import list_enrollment_codes_local

    list_enrollment_codes_local(_prompt_session())


def cmd_codes_create(argv):
    from remoteRF_server.server import user_group_cli as groups

    if not _positional(argv) or (sys.stdin.isatty() and not any(a.startswith("-") for a in argv)):
        groups.make_enrollment_codes_local(_prompt_session())
        return 0
    if not _yes(argv):
        print("ERROR: non-interactive enrollment-code creation requires --yes", file=sys.stderr)
        return 1

    parsed, error = _parse_create_args(
        argv, value_flags={"count", "length", "uses", "duration"},
        bool_flags={"yes", "json"},
    )
    if error:
        print(f"ERROR: {error}", file=sys.stderr)
        return 1
    pos, flags = parsed
    if len(pos) != 1:
        print("ERROR: codes create requires exactly one group name, group id, or 'none'", file=sys.stderr)
        return 1

    ref = pos[0].strip()
    all_groups = groups.user_group_handler.get_all_user_groups(include_users=False) or []
    by_id = {int(g["group_id"]): g for g in all_groups}
    by_name = {str(g["group_name"]): g for g in all_groups}
    if ref.lower() == "none":
        group_id = -1
    else:
        selected = by_id.get(int(ref)) if ref.isdigit() else by_name.get(ref)
        if selected is None:
            print(f"ERROR: unknown group {ref!r}", file=sys.stderr)
            return 1
        group_id = int(selected["group_id"])

    try:
        if "count" not in flags:
            raise ValueError("--count is required")
        count = _bounded_int(flags["count"], "--count", minimum=1, maximum=500)
        length = _bounded_int(flags.get("length", "10"), "--length", minimum=4)
        uses = _bounded_int(flags.get("uses", "1"), "--uses", minimum=1)
        duration = _bounded_int(flags.get("duration", "3600"), "--duration", minimum=0)
    except ValueError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    code_names = groups.user_group_handler.generate_random_enrollment_code_names(
        count=count, char_count=length,
    ) or []
    if len(code_names) != count:
        print(f"ERROR: generated only {len(code_names)} of {count} enrollment codes", file=sys.stderr)
        return 1
    result = groups.user_group_handler.create_enrollment_codes(
        code_names=code_names, group_id=group_id, uses=uses, duration_sec=duration,
    )
    created = [row for row in groups.user_group_handler.get_all_enrollment_codes() or []
               if row.get("code_name") in code_names]
    if len(created) != count:
        print(f"ERROR: created only {len(created)} of {count} enrollment codes{f': {result}' if result else ''}", file=sys.stderr)
        return 1
    rows = groups._invites(created)
    if flags.get("json"):
        print(json.dumps({
            "group_id": group_id, "uses": uses, "duration_sec": duration,
            "invites": [row["invite"] for row in rows],
        }, separators=(",", ":")))
        return 0

    print(f"\n{result}")
    if rows[0]["invite"] == rows[0]["code_name"]:
        print(f"Hand these out as is; users connect first with: remoterf -c -a {groups.lan_endpoint() or '<lan address>'}")
    else:
        print("Hand these out as is; users enter one at: remoterf --register")
    groups.print_table("Enrollment codes", rows, ["invite"])
    return 0


def cmd_codes_remove(argv):
    from remoteRF_server.server import user_group_cli as groups

    if not argv:
        if sys.stdin.isatty():
            groups.remove_enrollment_code_local(_prompt_session())
            return 0
        print("ERROR: non-interactive codes remove requires a code or --group and --yes", file=sys.stderr)
        return 1
    if not _yes(argv):
        print("ERROR: non-interactive codes remove requires --yes", file=sys.stderr)
        return 1
    parsed, error = _parse_create_args(argv, value_flags={"group"}, bool_flags={"yes", "json"})
    if error:
        print(f"ERROR: {error}", file=sys.stderr)
        return 1
    pos, flags = parsed
    if (len(pos) != 1) == ("group" not in flags):
        print("ERROR: codes remove requires exactly one code/invite or --group <id>", file=sys.stderr)
        return 1
    rows = groups.user_group_handler.get_all_enrollment_codes() or []
    if "group" in flags:
        try:
            group_id = _bounded_int(flags["group"], "--group", minimum=0)
        except ValueError as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            return 1
        removed = [row for row in rows if int(row.get("group_id", -1)) == group_id]
        if not removed or not groups.user_group_handler.delete_enrollment_code_id(group_id=group_id):
            print(f"ERROR: no enrollment codes found for group {group_id}", file=sys.stderr)
            return 1
        result = {"group_id": group_id, "removed": removed}
        message = f"Deleted {len(removed)} enrollment code(s) for group {group_id}"
    else:
        code_name = pos[0].rpartition("/")[2].strip()
        selected = next((row for row in rows if row.get("code_name") == code_name), None)
        if selected is None or not groups.user_group_handler.delete_enrollment_code_name(code_name=code_name):
            print(f"ERROR: enrollment code {code_name!r} not found", file=sys.stderr)
            return 1
        result = selected
        message = f"Deleted enrollment code {code_name}"
    print(json.dumps(result, separators=(",", ":"), default=str) if flags.get("json") else message)
    return 0


def cmd_codes_csv(argv):
    from remoteRF_server.server.user_group_cli import export_enrollment_codes_csv_local

    export_enrollment_codes_csv_local()


def _cmd_users_manage_noninteractive(argv, perms) -> int:
    """Flag-only half of the daemon's users-manage command."""
    if "-y" not in argv and "--yes" not in argv:
        print("ERROR: non-interactive users manage requires --yes", file=sys.stderr)
        return 1
    parsed, error = _parse_create_args(
        argv, value_flags={"role"}, bool_flags={"yes", "json"},
    )
    if error:
        print(f"ERROR: {error}", file=sys.stderr)
        return 1
    positional, flags = parsed
    if len(positional) != 1 or "role" not in flags:
        print("ERROR: users manage requires exactly one user and --role <user|power-user|admin>", file=sys.stderr)
        return 1

    username = positional[0]
    current = perms.get_perms(username)
    if not current:
        print(f"ERROR: user {username!r} does not exist", file=sys.stderr)
        return 1
    raw_role = str(flags["role"]).strip().lower().replace("_", "-")
    roles = {
        "u": "Normal User", "user": "Normal User", "normal-user": "Normal User", "normal user": "Normal User",
        "p": "Power User", "power": "Power User", "power-user": "Power User", "power user": "Power User",
        "a": "Admin", "admin": "Admin",
    }
    role = roles.get(raw_role)
    if role is None:
        print("ERROR: --role must be user, power-user, or admin", file=sys.stderr)
        return 1
    if role == "Normal User":
        perms.set_user(username)
    elif role == "Admin":
        perms.set_admin(username, confirm=False, quiet=True)
    elif current[0][0] != "Power User":
        print("ERROR: changing to power-user requires its device and quota details; use interactive users manage", file=sys.stderr)
        return 1

    result = {"user": username, "role": role}
    if flags.get("json"):
        print(json.dumps(result, separators=(",", ":")))
    else:
        print(f"Set {username} role to {role}.")
    return 0


def cmd_hosts_token(argv: List[str]) -> int:
    from .host.host_auth_token import create_host_token

    pos = _positional(argv)
    host_id = pos[0] if pos else _ask("Host id")
    if not host_id:
        return 2
    length = int(_flag(argv, "length") or 8)
    try:
        token = create_host_token(host_id, length=length, overwrite="--force" in argv)
    except Exception as exc:  # noqa: BLE001
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    from .server.global_onboarding import cert_sha256, lan_endpoint

    print("Host token created and stored at ~/.config/remoterf/db/hosts_auth.env")
    print(f'On the host, run:\n  hostrf --host --set {host_id} "{token}"')
    ca = cert_sha256()
    if ca:
        print(f"  hostrf --config --addr {lan_endpoint() or '<lab address>:<grpc port>'} --ca-sha256 {ca}   (hostrf 1.3+)")
    return 0


def cmd_hosts_tokens(argv: List[str]) -> int:
    from .host.host_auth_token import show_host_tokens, wipe_all_host_tokens

    if "wipe" in argv:
        if not _yes(argv) and _ask("This deletes ALL host tokens. Type 'wipe' to confirm") != "wipe":
            print("  Cancelled.")
            return 1
        print(f"Wiped {wipe_all_host_tokens()} host token record(s).")
        return 0
    show_host_tokens(include_secrets="--secrets" in argv, file=sys.stdout)
    return 0


def cmd_hosts_forget(argv: List[str]) -> int:
    from .host import host_tunnel_server as hts
    from .host.host_auth_token import _validate_host_id, delete_host_token

    pos = _positional(argv)
    try:
        host_id = _validate_host_id(pos[0] if pos else _ask("Host id"))
    except ValueError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    from .server import commands, control

    # A running server owns the directory files (they are not written atomically): let it do the forget.
    if not commands._IN_DAEMON:
        reply = control.call(["hosts", "forget", host_id])
        if reply is not None:
            sys.stdout.write(reply[1])
            return reply[0]
    # In the server process this is the live registry; from a shell, a copy loaded from the same files.
    live = hts.get_tunnel_registry(create=False)
    try:
        dids = (live or hts.HostTunnelRegistry()).forget_host(host_id)
    except RuntimeError:
        print(f"Host {host_id} is connected. Stop it first, then run: hosts forget {host_id}")
        return 1
    had_token = delete_host_token(host_id)
    if had_token:
        print(f"Deleted host token: {host_id}")
    if dids is None:
        if not had_token:
            print(f"No host token or directory entry found for: {host_id}")
            return 1
        return 0
    print(f"Removed host {host_id} and its devices from the directory: {', '.join(dids) or 'none'}")
    if live is not None:
        from .server import device_manager

        device_manager.forget_host_devices(dids)
    return 0


def cmd_certs_show(argv: List[str]) -> int:
    return _show_certs(verbose="-v" in argv or "--verbose" in argv)


def cmd_certs_reset(argv: List[str]) -> int:
    pos = _positional(argv)
    kv = _read_env_kv(_server_env_path())
    ip = pos[0] if pos else ((kv.get("STATIC_IP") or "").strip() or _detect_lan_address())
    if not _yes(argv):
        print("  This replaces the CA: every enrolled client must re-run `remoterf -c` afterwards.")
        if _ask("Type 'reset' to continue") != "reset":
            print("  Cancelled.")
            return 1
    return _gen_certs(
        static_ip=ip, days=int(_flag(argv, "days") or 365), ca_days=int(_flag(argv, "ca-days") or 3650),
        bits=2048, dns=_flags(argv, "dns"), cn=None, force=True, no_detect_ip=True,
    )


def cmd_config_show(argv: List[str]) -> int:
    return _config_show_ports()


def cmd_config_wipe(argv: List[str]) -> int:
    return _config_wipe_ports(yes=_yes(argv))


def cmd_db_export(argv: List[str]) -> int:
    """Archive the whole config root (databases, devices, keys, certs) into ~/Downloads."""
    import sqlite3
    import tarfile
    import tempfile

    root = _cfg_dir()
    pos = _positional(argv)
    out_dir = Path(pos[0]).expanduser() if pos else Path.home() / "Downloads"
    out_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%dT%H%M%S")
    archive = out_dir / f"remoterf-export-{stamp}.tgz"
    with tempfile.TemporaryDirectory() as tmp, tarfile.open(archive, "w:gz") as tar:
        for path in sorted(root.rglob("*")):
            if not path.is_file() or path.suffix == ".sock" or path.name.endswith("-journal"):
                continue
            if path.relative_to(root).parts[:2] == ("remote_admin", "backups"):
                continue  # the remote-admin backups are themselves exports
            arcname = str(Path("remoterf") / path.relative_to(root))
            if path.suffix == ".db":
                # A consistent snapshot even while the server is writing.
                snapshot = Path(tmp) / path.name
                with sqlite3.connect(path) as src, sqlite3.connect(snapshot) as dst:
                    src.backup(dst)
                tar.add(snapshot, arcname=arcname)
            else:
                tar.add(path, arcname=arcname)
    os.chmod(archive, 0o600)
    print(f"Exported {root} -> {archive}")
    return 0


def cmd_wipe(argv: List[str]) -> int:
    """Factory reset: delete the config root, certs and the deployment identity."""
    from remoteRF_server.server import control, global_onboarding

    if control.running():
        print("ERROR: the server is running. Stop it first: serverrf stop", file=sys.stderr)
        return 1

    roots = list(dict.fromkeys((_cfg_dir(), _certs_dir(), global_onboarding.identity_dir())))
    targets = [p for p in roots if p.exists() and not any(p != q and p.is_relative_to(q) for q in roots)]
    if not targets:
        print("Nothing to wipe.")
        return 0

    print("This deletes all RemoteRF server config and data (devices, drivers, databases, certs, keys):")
    for p in targets:
        print(f"  {p}")
    if not _yes(argv):
        try:
            if input("Type 'wipe' to confirm: ").strip().lower() != "wipe":
                print("Wipe aborted.")
                return 1
        except KeyboardInterrupt:
            print("\nCancelled.")
            return 1

    # Release the Global name while the key that signs the request still exists.
    if global_onboarding.participating() and global_onboarding.state() not in ("unregistered", *global_onboarding.TERMINAL_STATES):
        global_onboarding.cmd_leave()

    for p in targets:
        shutil.rmtree(p)
    print("Wiped. The next `serverrf -s` runs first-time setup.")
    return 0


def cmd_certs_wipe(argv: List[str]) -> int:
    return _wipe_certs(yes=_yes(argv))


def cmd_config_ports(argv: List[str]) -> int:
    pos = _positional(argv)
    grpc = pos[0] if pos else _ask("gRPC port", str(DEFAULT_GRPC_PORT))
    cert = pos[1] if len(pos) > 1 else _ask("Certificate port", str(int(grpc) + 1))
    try:
        return _config_set_ports(main_port=int(grpc), cert_port=int(cert))
    except ValueError:
        print("ERROR: ports must be whole numbers", file=sys.stderr)
        return 2


def cmd_global(argv: List[str]) -> int:
    from remoteRF_server.server.global_onboarding import main as global_main

    rc = global_main(list(argv))
    if rc == 0 and "--json" not in argv:
        _ensure_certificate_names()
    return rc


def cmd_federation(argv: List[str]) -> int:
    from remoteRF_server.server.federation.cli import main as federation_main

    return federation_main(list(argv))


def _status_or_usage() -> int:
    from remoteRF_server.server import control

    reply = control.call(["status"])
    if reply is None:
        print("The server is not running. Start it with: serverrf -s")
    else:
        sys.stdout.write(reply[1])
    print("Commands: serverrf help")
    return 0


def main() -> int:
    from remoteRF_server.common.utils.ansi_codes import Sty, printf

    argv = list(sys.argv[1:])

    if len(argv) == 0:
        return _status_or_usage()

    # help
    if argv[0] in ("--help", "-h", "-help", "--h"):
        print_help()
        return 0

    # IMPORTANT: ONLY "serverrf -s/--serve" (first arg) starts the server.
    if argv[0] in ("--serve", "-s"):
        from remoteRF_server.server import console

        flags = set(argv[1:])
        if not flags <= {"--headless", "--foreground", "--daemon"} or len(flags) > 1:
            print(
                "ERROR: -s/--serve accepts one of --headless, --foreground or --daemon.",
                file=sys.stderr,
            )
            return 2
        if "--headless" in flags:
            return _serve(headless=True)
        # The console: attach to the running server, or start one. Inside the
        # console this same command runs the server for real.
        if console.attached() or "--foreground" in flags or not console.available():
            if not console.available() and not console.attached():
                printf("tmux is not installed; running in the foreground (Ctrl-C stops the server).", Sty.GRAY)
            return _serve()
        if "--daemon" in flags:
            return 0 if console.start_detached(_cfg_dir(), ["--serve"]) else 1
        return console.attach_or_start(_cfg_dir(), ["--serve"])

    if not argv[0].startswith("-"):
        from remoteRF_server.server.commands import dispatch

        return dispatch(argv, in_daemon=False)

    printf("  (old flag form; `serverrf help` shows the current commands)", Sty.GRAY)
    return _legacy_main(argv)


def _legacy_main(argv: List[str]) -> int:
    yes = False
    verbose = False

    # cert commands
    gen_ip: Optional[str] = None
    show_certs = False
    wipe_certs = False

    # gen-certs options
    days = 365
    ca_days = 3650
    bits = 2048
    dns: List[str] = []
    cn: Optional[str] = None
    force = False
    no_detect_ip = False

    # config commands
    config_mode = False
    config_show = False
    config_wipe = False
    main_port: Optional[int] = None
    cert_port: Optional[int] = None

    # device commands
    device_mode = False
    device_show = False
    device_wipe = False
    device_add_type: Optional[str] = None
    device_add_spec: Optional[str] = None
    device_remove_gid: Optional[str] = None
    device_edit_gid: Optional[str] = None
    device_edit_new_name: Optional[str] = None
    
    # host commands
    host_mode = False
    host_token_create_id: Optional[str] = None
    host_delete_id: Optional[str] = None
    host_list = False
    host_wipe = False
    host_show_secrets = False  # optional
    host_token_length: Optional[int] = None
    host_force = False  # host-only overwrite/rotate
    
    i = 0
    while i < len(argv):
        tok = argv[i]

        if tok in ("-y", "--yes", "-yes"):
            yes = True
            i += 1
            continue

        if tok in ("-v", "--verbose", "-verbose"):
            verbose = True
            i += 1
            continue

        # enter config mode
        if tok in ("--config", "-c", "-config"):
            config_mode = True
            i += 1
            continue

        # enter device mode
        if tok in ("--device", "-d", "-device"):
            device_mode = True
            i += 1
            continue

        # cert verbs
        if tok == "--show-certs":
            show_certs = True
            i += 1
            continue

        if tok == "--wipe-certs":
            wipe_certs = True
            i += 1
            continue

        if tok == "--gen-certs":
            if i + 1 >= len(argv):
                print("ERROR: missing value after --gen-certs <static_ip>", file=sys.stderr)
                return 2
            gen_ip = argv[i + 1].strip()
            i += 2
            continue

        # config verbs/options
        if config_mode and tok in ("--show", "-show", "-s"):
            config_show = True
            i += 1
            continue

        if config_mode and tok in ("-w", "--wipe", "-wipe"):
            config_wipe = True
            i += 1
            continue

        if config_mode and tok == "--main-port":
            if i + 1 >= len(argv):
                print("ERROR: missing value after --main-port <int>", file=sys.stderr)
                return 2
            try:
                main_port = int(argv[i + 1].strip())
            except Exception:
                print("ERROR: --main-port expects an int", file=sys.stderr)
                return 2
            i += 2
            continue

        if config_mode and tok == "--cert-port":
            if i + 1 >= len(argv):
                print("ERROR: missing value after --cert-port <int>", file=sys.stderr)
                return 2
            try:
                cert_port = int(argv[i + 1].strip())
            except Exception:
                print("ERROR: --cert-port expects an int", file=sys.stderr)
                return 2
            i += 2
            continue
        
        # enter host mode
        if tok in ("--host", "-host"):
            host_mode = True
            i += 1
            continue

        # host verbs
        if host_mode and tok in ("--token-create", "-token-create"):
            if i + 1 >= len(argv):
                print("ERROR: --token-create expects <host_id>", file=sys.stderr)
                return 2
            host_token_create_id = argv[i + 1].strip()
            i += 2
            continue
        
        if host_mode and tok in ("--length", "-length", "--token-length"):
            if i + 1 >= len(argv):
                print("ERROR: --length expects <int>", file=sys.stderr)
                return 2
            try:
                host_token_length = int(argv[i + 1].strip())
            except Exception:
                print("ERROR: --length expects an int", file=sys.stderr)
                return 2
            if host_token_length < 4 or host_token_length > 64:
                print("ERROR: --length out of range (4..64)", file=sys.stderr)
                return 2
            i += 2
            continue

        if host_mode and tok in ("--delete", "-delete", "--token-delete", "-token-delete"):
            if i + 1 >= len(argv):
                print("ERROR: --delete expects <host_id>", file=sys.stderr)
                return 2
            host_delete_id = argv[i + 1].strip()
            i += 2
            continue

        if host_mode and tok in ("--list", "-list", "--show", "-show"):
            host_list = True
            i += 1
            continue

        if host_mode and tok in ("--wipe", "-wipe", "-w"):
            host_wipe = True
            i += 1
            continue

        if host_mode and tok in ("--secrets", "-secrets"):
            host_show_secrets = True
            i += 1
            continue
        
        if host_mode and tok in ("--force", "-f", "--rotate"):
            host_force = True
            i += 1
            continue
        
        # device verbs/options
        if device_mode and tok in ("--show", "-show", "-s"):
            device_show = True
            i += 1
            continue

        if device_mode and tok in ("-w", "--wipe", "-wipe"):
            device_wipe = True
            i += 1
            continue

        if device_mode and tok in ("--add", "-add", "-a"):
            if i + 1 >= len(argv):
                print(
                    "ERROR: missing device type after --device --add "
                    "(expected --pluto, --pluto-mimo, --rtl-sdr, "
                    "--ti-mmwave, --usrp-2901, "
                    "--usrp-b205-mini, --usrp-n210, or --usrp-profile)",
                    file=sys.stderr,
                )
                return 2
            dt = argv[i + 1].strip()
            if dt not in (
                "--pluto",
                "--pluto-mimo",
                "--rtl-sdr",
                "--ti-mmwave",
                "--usrp-2901",
                "--usrp2901",
                "--usrp",
                "--usrp-b205-mini",
                "--usrp-b205mini",
                "--b205mini",
                "--usrp-n210",
                "--usrp-profile",
            ):
                print(
                    "ERROR: device type must be --pluto, --pluto-mimo, "
                    "--rtl-sdr, --ti-mmwave, "
                    "--usrp-2901, --usrp-b205-mini, --usrp-n210, or "
                    "--usrp-profile",
                    file=sys.stderr,
                )
                return 2
            if i + 2 >= len(argv):
                print(f"ERROR: missing spec after --device --add {dt}", file=sys.stderr)
                return 2
            if dt in ("--usrp-2901", "--usrp2901", "--usrp"):
                device_add_type = "usrp2901"
            elif dt in ("--usrp-b205-mini", "--usrp-b205mini", "--b205mini"):
                device_add_type = "usrp-b205-mini"
            else:
                device_add_type = dt[2:]
            device_add_spec = argv[i + 2].strip()
            i += 3
            continue

        if device_mode and tok in ("--remove", "-remove", "-r"):
            if i + 1 >= len(argv):
                print("ERROR: missing value after --device --remove <gid>", file=sys.stderr)
                return 2
            device_remove_gid = argv[i + 1].strip()
            i += 2
            continue

        if device_mode and tok in ("--edit-name", "-edit-name"):
            if i + 2 >= len(argv):
                print("ERROR: --edit-name expects <gid> <new_name>", file=sys.stderr)
                return 2
            device_edit_gid = argv[i + 1].strip()
            device_edit_new_name = argv[i + 2].strip()
            i += 3
            continue

        # gen-certs options
        if tok == "--days":
            if i + 1 >= len(argv):
                print("ERROR: missing value after --days <int>", file=sys.stderr)
                return 2
            try:
                days = int(argv[i + 1].strip())
            except Exception:
                print("ERROR: --days expects an int", file=sys.stderr)
                return 2
            i += 2
            continue

        if tok == "--ca-days":
            if i + 1 >= len(argv):
                print("ERROR: missing value after --ca-days <int>", file=sys.stderr)
                return 2
            try:
                ca_days = int(argv[i + 1].strip())
            except Exception:
                print("ERROR: --ca-days expects an int", file=sys.stderr)
                return 2
            i += 2
            continue

        if tok == "--bits":
            if i + 1 >= len(argv):
                print("ERROR: missing value after --bits <int>", file=sys.stderr)
                return 2
            try:
                bits = int(argv[i + 1].strip())
            except Exception:
                print("ERROR: --bits expects an int", file=sys.stderr)
                return 2
            i += 2
            continue

        if tok == "--dns":
            if i + 1 >= len(argv):
                print("ERROR: missing value after --dns <name>", file=sys.stderr)
                return 2
            dns.append(argv[i + 1].strip())
            i += 2
            continue

        if tok == "--cn":
            if i + 1 >= len(argv):
                print("ERROR: missing value after --cn <name>", file=sys.stderr)
                return 2
            cn = argv[i + 1].strip()
            i += 2
            continue

        if tok == "--force":
            force = True
            i += 1
            continue

        if tok == "--no-detect-ip":
            no_detect_ip = True
            i += 1
            continue

        print(f"ERROR: unknown option: {tok!r}", file=sys.stderr)
        return 2

    # ----------------
    # Enforce single-mode semantics (device vs config vs cert)
    # ----------------
    if device_mode and (config_mode or show_certs or wipe_certs or (gen_ip is not None)):
        print("ERROR: --device cannot be combined with config/cert commands. Run them separately.", file=sys.stderr)
        return 2

    if host_mode and (device_mode or config_mode or show_certs or wipe_certs or (gen_ip is not None)):
        print("ERROR: --host cannot be combined with device/config/cert commands. Run them separately.", file=sys.stderr)
        return 2
    
    if host_force and host_token_create_id is None:
        print("ERROR: --force is only valid with --host --token-create <host_id>", file=sys.stderr)
        return 2
    
    if host_mode:
        actions = int(host_token_create_id is not None) + int(host_delete_id is not None) + int(host_list) + int(host_wipe)
        if actions == 0:
            print_help()
            return 2
        if actions > 1:
            print("ERROR: host commands are mutually exclusive. Use exactly one of: --token-create, --delete, --list, --wipe", file=sys.stderr)
            return 2

        if host_wipe and not yes:
            # mimic your other wipe confirmations
            try:
                if input("This will delete ALL host tokens. Type 'wipe' to confirm: ").strip().lower() != "wipe":
                    print("Wipe aborted.")
                    return 1
            except KeyboardInterrupt:
                print("\nCancelled.")
                return 1
            
    # ----------------
    # Host mode execution
    # ----------------
    if host_mode:
        from .host.host_auth_token import create_host_token, delete_host_token, wipe_all_host_tokens, show_host_tokens

        # 1) list
        if host_list:
            show_host_tokens(include_secrets=host_show_secrets, file=sys.stdout)
            return 0

        # 2) delete
        if host_delete_id is not None:
            try:
                ok = delete_host_token(host_delete_id)
            except Exception as e:
                print(f"ERROR: {e}", file=sys.stderr)
                return 2

            if ok:
                print(f"Deleted host token: {host_delete_id}")
                return 0
            else:
                print(f"No host token found for: {host_delete_id}")
                return 1

        # 3) wipe all
        if host_wipe:
            try:
                n = wipe_all_host_tokens()
            except Exception as e:
                print(f"ERROR: {e}", file=sys.stderr)
                return 2
            print(f"Wiped {n} host token record(s).")
            return 0

        # 4) token create
        if host_token_create_id is None:
            print_help()
            return 2

        try:
            token_len = host_token_length if host_token_length is not None else 8
            token = create_host_token(host_token_create_id, length=token_len, overwrite=host_force)
        except Exception as e:
            print(f"ERROR: {e}", file=sys.stderr)
            return 2

        print("Host token created and stored at ~/.config/remoterf/db/hosts_auth.env")
        print("First start the server with 'serverrf -s'.")
        print(f'Then, on the host you want to set up, run the following:\n  hostrf --host --set {host_token_create_id} "{token}"')
        return 0

    # ----------------
    # Device mode execution
    # ----------------
    if device_mode:
        if device_wipe and (
            device_show
            or device_add_spec is not None
            or device_remove_gid is not None
            or device_edit_gid is not None
        ):
            print("ERROR: cannot combine device add/remove/show/edit with device wipe. Use '-d -w' only.", file=sys.stderr)
            return 2

        if device_wipe:
            return int(_wipe_devices_only(yes=yes))

        did_any = False

        if device_show:
            rc = _device_show()
            if rc != 0:
                return rc
            did_any = True

        if device_add_type == "pluto" and device_add_spec is not None:
            rc = _device_add_pluto(device_add_spec)
            if rc != 0:
                return rc
            did_any = True
        elif device_add_type == "pluto-mimo" and device_add_spec is not None:
            rc = _device_add_pluto_mimo(device_add_spec)
            if rc != 0:
                return rc
            did_any = True
        elif device_add_type == "rtl-sdr" and device_add_spec is not None:
            rc = _device_add_rtl_sdr(device_add_spec)
            if rc != 0:
                return rc
            did_any = True
        elif device_add_type == "ti-mmwave" and device_add_spec is not None:
            rc = _device_add_ti_mmwave(device_add_spec)
            if rc != 0:
                return rc
            did_any = True
        elif device_add_type == "usrp2901" and device_add_spec is not None:
            rc = _device_add_usrp(device_add_spec)
            if rc != 0:
                return rc
            did_any = True
        elif device_add_type == "usrp-b205-mini" and device_add_spec is not None:
            rc = _device_add_usrp_b205mini(device_add_spec)
            if rc != 0:
                return rc
            did_any = True
        elif device_add_type == "usrp-n210" and device_add_spec is not None:
            rc = _device_add_usrp_n210(device_add_spec)
            if rc != 0:
                return rc
            did_any = True
        elif device_add_type == "usrp-profile" and device_add_spec is not None:
            rc = _device_add_usrp_profile(device_add_spec)
            if rc != 0:
                return rc
            did_any = True

        if device_edit_gid is not None:
            rc = _device_edit_name(device_edit_gid, device_edit_new_name or "")
            if rc != 0:
                return rc
            did_any = True

        if device_remove_gid is not None:
            rc = _device_remove(device_remove_gid)
            if rc != 0:
                return rc
            did_any = True

        if not did_any:
            print_help()
            return 2

        return 0

    # ----------------
    # Config mode execution
    # ----------------
    if config_mode:
        if config_wipe and (config_show or main_port is not None or cert_port is not None):
            print("ERROR: cannot combine --wipe with --show or port. Use '-c -w' only.", file=sys.stderr)
            return 2

        if config_wipe:
            return int(_config_wipe_ports(yes=yes))

        did_any = False

        if config_show:
            rc = _config_show_ports()
            if rc != 0:
                return rc
            did_any = True

        if main_port is not None or cert_port is not None:
            rc = _config_set_ports(main_port=main_port, cert_port=cert_port)
            if rc != 0:
                return rc
            did_any = True

        if not did_any:
            print_help()
            return 2

        return 0

    # ----------------
    # Cert mode execution
    # ----------------
    if wipe_certs and show_certs:
        print("ERROR: cannot combine --show-certs with --wipe-certs", file=sys.stderr)
        return 2

    if wipe_certs:
        return int(_wipe_certs(yes=yes))

    if show_certs and gen_ip is None:
        return int(_show_certs(verbose=verbose))

    if gen_ip is None:
        print_help()
        return 2

    rc = _gen_certs(
        static_ip=gen_ip,
        days=days,
        ca_days=ca_days,
        bits=bits,
        dns=dns,
        cn=cn,
        force=force,
        no_detect_ip=no_detect_ip,
    )
    if rc != 0:
        return rc

    if show_certs:
        return int(_show_certs(verbose=verbose))

    return 0

if __name__ == "__main__":
    raise SystemExit(main())
