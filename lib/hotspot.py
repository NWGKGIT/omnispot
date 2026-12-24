"""Mobile hotspot backend for the omnispot.omarchy bar widget.

Commands
--------
    hotspot.py status              Print state as JSON
    hotspot.py start               Turn the hotspot on
    hotspot.py stop                Turn the hotspot off
    hotspot.py set SSID PASS BAND  Save settings (BAND: any|2.4|5), restart if on
    hotspot.py genpass             Generate a cryptographically random password
    hotspot.py setup               One-time root setup (installs helper + polkit)
    hotspot.py uninstall           Remove system files installed by setup

Every command writes a single JSON object to stdout:
    {"ok": true, "data": {...}}          on success
    {"ok": false, "error": "message"}    on failure

"""

from __future__ import annotations

import ipaddress
import json
import os
import secrets
import shutil
import signal
import subprocess
import sys
import tempfile
import textwrap
import time
from pathlib import Path

# ---------------------------------------------------------------------------
# Paths
# ---------------------------------------------------------------------------

HERE = Path(__file__).resolve().parent.parent  # plugin root (one level up from lib/)
AP = "ap0"

_config_home = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config"))
CONFIG_DIR = _config_home / "omarchy" / "hotspot"
SETTINGS = CONFIG_DIR / "settings.json"

DEFAULT_RUN_DIR = Path("/run/omnispot")
DEFAULT_HELPER = Path("/usr/local/bin/omnispot-helper")
LOCK_FILE = Path("/run/omnispot.lock")

# Never honor caller environment path overrides when executing as root.
if os.geteuid() == 0:
    RUN_DIR = DEFAULT_RUN_DIR
    HELPER = DEFAULT_HELPER
else:
    RUN_DIR = Path(os.environ.get("HOTSPOT_RUN", str(DEFAULT_RUN_DIR)))
    HELPER = Path(os.environ.get("HOTSPOT_HELPER", str(DEFAULT_HELPER)))

POLKIT_RULE = Path("/etc/polkit-1/rules.d/49-omnispot.rules")
NM_CONF = Path("/etc/NetworkManager/conf.d/omnispot.conf")

# ---------------------------------------------------------------------------
# JSON output helpers
# ---------------------------------------------------------------------------

def json_ok(data: dict | None = None) -> str:
    payload: dict = {"ok": True}
    if data is not None:
        payload["data"] = data
    return json.dumps(payload)


def json_error(message: str) -> str:
    return json.dumps({"ok": False, "error": message})


def respond_ok(data: dict | None = None) -> None:
    print(json_ok(data))
    sys.exit(0)


def respond_error(message: str) -> None:
    print(json_error(message))
    sys.exit(1)

# ---------------------------------------------------------------------------
# Subprocess helpers
# ---------------------------------------------------------------------------

def run_quiet(cmd: list[str], **kwargs) -> subprocess.CompletedProcess:
    """Run a command, capturing output, never raising on failure."""
    return subprocess.run(cmd, check=False, capture_output=True, text=True, **kwargs)


def _split_nmcli(line: str) -> list[str]:
    """Split a terse `nmcli -t` line on unescaped colons and unescape fields."""
    fields: list[str] = []
    buf: list[str] = []
    escaped = False
    for ch in line:
        if escaped:
            buf.append(ch)
            escaped = False
        elif ch == "\\":
            escaped = True
        elif ch == ":":
            fields.append("".join(buf))
            buf = []
        else:
            buf.append(ch)
    if escaped:
        buf.append("\\")
    fields.append("".join(buf))
    return fields


def _atomic_write_root(path: Path, data: bytes, mode: int) -> None:
    """Atomically install a root-owned file without following destination symlinks."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        try:
            os.fchmod(fd, mode)
            if os.geteuid() == 0:
                os.fchown(fd, 0, 0)
            os.write(fd, data)
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(tmp_name, path)
    except Exception:
        Path(tmp_name).unlink(missing_ok=True)
        raise

# ---------------------------------------------------------------------------
# Subnet selection: 10.42.0.0/24 by default, with conflict resolution
# ---------------------------------------------------------------------------

DEFAULT_SUBNETS = [
    "10.42.0.0/24",
    "10.42.1.0/24",
    "10.42.2.0/24",
    "10.43.0.0/24",
]

FALLBACK_SUBNET = "10.42.99.0/24"


def get_routes() -> list[dict]:
    """Return the parsed output of `ip -j route`."""
    result = run_quiet(["ip", "-j", "route"])
    if result.returncode != 0:
        return []
    try:
        return json.loads(result.stdout)
    except (json.JSONDecodeError, TypeError):
        return []


def pick_subnet() -> str:
    """Pick the first candidate subnet not already in the routing table."""
    routes = get_routes()
    used: set[ipaddress.IPv4Network] = set()
    for r in routes:
        dst = r.get("dst", "")
        if dst == "default":
            continue
        try:
            parsed = ipaddress.ip_network(dst, strict=False)
            if isinstance(parsed, ipaddress.IPv4Network):
                used.add(parsed)
        except ValueError:
            pass

    for candidate in DEFAULT_SUBNETS:
        net = ipaddress.ip_network(candidate)
        if not any(net.overlaps(u) for u in used):
            return candidate
    return FALLBACK_SUBNET


def subnet_gateway(subnet: str) -> str:
    """Return the .1 address of a /24 subnet string, e.g. '10.42.0.1'."""
    net = ipaddress.ip_network(subnet)
    return str(next(iter(net.hosts())))


def subnet_prefix(subnet: str) -> str:
    """Return the first three octets, e.g. '10.42.0' from '10.42.0.0/24'."""
    return ".".join(subnet.split("/")[0].split(".")[:3])

# ---------------------------------------------------------------------------
# NetworkManager queries
# ---------------------------------------------------------------------------

def wifi_device() -> str:
    """Return the name of the first Wi-Fi device that is not the AP."""
    result = run_quiet(["nmcli", "-t", "-f", "DEVICE,TYPE", "device", "status"])
    for line in result.stdout.strip().splitlines():
        parts = _split_nmcli(line)
        if len(parts) >= 2 and parts[1] == "wifi" and parts[0] != AP:
            return parts[0]
    return ""


def station_connection(dev: str) -> str:
    """Name of the Wi-Fi network the station interface is connected to."""
    if not dev:
        return ""
    result = run_quiet([
        "nmcli", "-t", "-f", "GENERAL.STATE,GENERAL.CONNECTION",
        "device", "show", dev,
    ])
    state_up = False
    for line in result.stdout.strip().splitlines():
        if line.startswith("GENERAL.STATE:"):
            parts = _split_nmcli(line)
            state_up = len(parts) >= 2 and parts[1].strip().startswith("100")
        elif line.startswith("GENERAL.CONNECTION:") and state_up:
            parts = _split_nmcli(line)
            return ":".join(parts[1:]).strip()
    return ""


def uplink_name() -> str:
    """Name of the active wired or wireless connection used as uplink."""
    result = run_quiet([
        "nmcli", "-t", "-f", "NAME,TYPE,DEVICE",
        "connection", "show", "--active",
    ])
    for line in result.stdout.strip().splitlines():
        parts = _split_nmcli(line)
        if (
            len(parts) >= 3
            and parts[2]
            and parts[2] != AP
            and parts[1] in ("802-3-ethernet", "802-11-wireless")
        ):
            return parts[0]
    return ""

# ---------------------------------------------------------------------------
# Process management
# ---------------------------------------------------------------------------

def is_active() -> bool:
    """True if hostapd is running (its PID file points to a live hostapd process)."""
    pidfile = RUN_DIR / "hostapd.pid"
    try:
        pid = int(pidfile.read_text().strip())
    except (FileNotFoundError, ValueError, OSError):
        return False
    if pid <= 0:
        return False
    comm_path = Path(f"/proc/{pid}/comm")
    try:
        return comm_path.read_text().strip() == "hostapd"
    except OSError:
        return False


def stop_process(pidfile: Path, timeout: float = 5.0) -> None:
    """Send SIGTERM, wait up to *timeout* seconds, then SIGKILL."""
    try:
        pid = int(pidfile.read_text().strip())
    except (FileNotFoundError, ValueError, OSError):
        return
    if pid <= 0:
        pidfile.unlink(missing_ok=True)
        return
    try:
        os.kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        pidfile.unlink(missing_ok=True)
        return
    except PermissionError:
        return

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
            time.sleep(0.1)
        except ProcessLookupError:
            break
        except PermissionError:
            return
    else:
        # Still alive after timeout: force kill.
        try:
            os.kill(pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
    pidfile.unlink(missing_ok=True)

# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------

_SAFE_CHARS = "ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnpqrstuvwxyz23456789"


def random_password(length: int = 12) -> str:
    return "".join(secrets.choice(_SAFE_CHARS) for _ in range(length))


def valid_ssid(ssid: str) -> bool:
    if not isinstance(ssid, str):
        return False
    encoded = ssid.encode("utf-8")
    return (
        1 <= len(encoded) <= 32
        and not any(ord(c) < 32 or ord(c) == 127 for c in ssid)
    )


def valid_pass(password: str) -> bool:
    if not isinstance(password, str):
        return False
    return (
        8 <= len(password) <= 63
        and all(32 <= ord(c) < 127 for c in password)
    )


def read_settings() -> dict:
    """Read settings.json, returning defaults if missing or invalid."""
    try:
        data = json.loads(SETTINGS.read_text())
        if isinstance(data, dict):
            return data
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        pass
    return {}


def write_settings(ssid: str, password: str, band: str) -> None:
    CONFIG_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        os.chmod(CONFIG_DIR, 0o700)
    except OSError:
        pass
    payload = {"ssid": ssid, "password": password, "band": band}
    data = json.dumps(payload, indent=2).encode("utf-8") + b"\n"
    # Atomic write with owner-only permissions so concurrent status polls
    # never observe a truncated file and existing looser modes are tightened.
    fd, tmp_name = tempfile.mkstemp(prefix=".settings.", dir=CONFIG_DIR)
    try:
        try:
            os.fchmod(fd, 0o600)
            os.write(fd, data)
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(tmp_name, SETTINGS)
    except Exception:
        Path(tmp_name).unlink(missing_ok=True)
        raise


def ensure_settings() -> dict:
    """Make sure a valid settings file exists; create or repair defaults if not."""
    settings = read_settings()
    raw_ssid = settings.get("ssid")
    raw_pass = settings.get("password")
    raw_band = settings.get("band", "any")
    if (
        isinstance(raw_ssid, str)
        and isinstance(raw_pass, str)
        and valid_ssid(raw_ssid)
        and valid_pass(raw_pass)
        and raw_band in ("any", "2.4", "5")
    ):
        return {"ssid": raw_ssid, "password": raw_pass, "band": raw_band}

    ssid = raw_ssid if isinstance(raw_ssid, str) and valid_ssid(raw_ssid) else f"{os.uname().nodename} hotspot"
    if not valid_ssid(ssid):
        ssid = "omarchy hotspot"
    password = raw_pass if isinstance(raw_pass, str) and valid_pass(raw_pass) else random_password()
    band = raw_band if raw_band in ("any", "2.4", "5") else "any"
    write_settings(ssid, password, band)
    return {"ssid": ssid, "password": password, "band": band}


def band_pref(settings: dict) -> str:
    b = settings.get("band", "any")
    return b if b in ("2.4", "5") else "any"

# ---------------------------------------------------------------------------
# Setup detection
# ---------------------------------------------------------------------------

REQUIRED_TOOLS = ("hostapd", "dnsmasq", "iw", "iptables", "nmcli")


def missing_tools() -> list[str]:
    return [t for t in REQUIRED_TOOLS if shutil.which(t) is None]


def helper_installed() -> bool:
    """True if the installed helper matches the bundled one, has safe perms, and tools exist."""
    bundled = HERE / "omnispot-helper"
    if not HELPER.exists() or not bundled.exists() or HELPER.is_symlink():
        return False
    try:
        st = HELPER.stat()
        if (st.st_mode & 0o022) != 0:
            return False
        if HELPER == DEFAULT_HELPER and (st.st_uid != 0 or not os.access(HELPER, os.X_OK)):
            return False
        if HELPER.read_bytes() != bundled.read_bytes():
            return False
    except OSError:
        return False
    return not missing_tools()

# ---------------------------------------------------------------------------
# Client enumeration
# ---------------------------------------------------------------------------

def list_clients() -> list[dict]:
    """List connected stations with their lease information."""
    result = run_quiet(["iw", "dev", AP, "station", "dump"])
    macs: list[str] = []
    for line in result.stdout.splitlines():
        if line.startswith("Station"):
            parts = line.split()
            if len(parts) >= 2:
                macs.append(parts[1])

    leases: dict[str, tuple[str, str]] = {}
    lease_file = RUN_DIR / "leases"
    if lease_file.exists():
        try:
            for line in lease_file.read_text().splitlines():
                parts = line.split()
                if len(parts) >= 4:
                    mac_lower = parts[1].lower()
                    ip_addr = parts[2]
                    name = parts[3] if parts[3] != "*" else ""
                    leases[mac_lower] = (ip_addr, name)
        except OSError:
            pass

    clients: list[dict] = []
    for mac in macs:
        ip_addr, name = leases.get(mac.lower(), ("", ""))
        clients.append({"mac": mac, "ip": ip_addr, "name": name})
    return clients

# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------

def phy_of(dev: str) -> str:
    """Name of the wiphy (e.g. 'phy0') that a Wi-Fi interface belongs to."""
    try:
        return Path(f"/sys/class/net/{dev}/phy80211/name").read_text().strip()
    except OSError:
        pass
    for line in run_quiet(["iw", "dev", dev, "info"]).stdout.splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[0] == "wiphy":
            return f"phy{parts[1]}"
    return ""


def pick_5ghz_channel(dev: str) -> str:
    """A 5 GHz channel the card can currently beacon on, or '' if none.

    Reads the card's own live channel table, which already reflects its
    regulatory domain, so nothing here depends on a country or a region.
    """
    phy = phy_of(dev)
    if not phy:
        return ""
    res = run_quiet(["iw", "phy", phy, "channels"])
    usable: list[str] = []
    freq, chan, bad = 0, "", False

    def flush() -> None:
        if chan and 5000 <= freq < 5925 and not bad:
            usable.append(chan)

    for line in res.stdout.splitlines():
        line = line.strip()
        if line.startswith("*") and "MHz" in line and "[" in line:
            flush()
            try:
                freq = int(line.split()[1])
                chan = line.split("[")[1].split("]")[0]
            except (IndexError, ValueError):
                freq, chan = 0, ""
            bad = "disabled" in line.lower()
        elif chan:
            lower = line.lower()
            if "no ir" in lower or "disabled" in lower or "radar detection" in lower:
                bad = True
    flush()

    for preferred in ("149", "153", "157", "161", "36", "40", "44", "48"):
        if preferred in usable:
            return preferred
    return usable[0] if usable else ""


def wifi_radio_on() -> bool:
    """False when Wi-Fi is switched off (nmcli radio / rfkill)."""
    res = run_quiet(["nmcli", "radio", "wifi"])
    return res.returncode != 0 or res.stdout.strip() != "disabled"


def cmd_status() -> None:
    settings = ensure_settings()
    wifi = wifi_device()
    on = is_active()
    clients = list_clients() if on else []
    respond_ok({
        "on": on,
        "ssid": settings.get("ssid", ""),
        "password": settings.get("password", ""),
        "band": band_pref(settings),
        "wifi": wifi,
        "station": station_connection(wifi),
        "uplink": uplink_name(),
        "helper": helper_installed(),
        "clients": clients,
    })


def cmd_genpass() -> None:
    respond_ok({"password": random_password()})


def cmd_start() -> None:
    settings = ensure_settings()
    if not helper_installed():
        respond_error("Run setup first")

    ssid = settings.get("ssid", "")
    password = settings.get("password", "")
    if not valid_ssid(ssid):
        respond_error("Network name must be 1-32 characters")
    if not valid_pass(password):
        respond_error("Password must be 8-63 printable characters")

    wifi = wifi_device()
    if not wifi:
        respond_error("No Wi-Fi adapter found")

    if not wifi_radio_on():
        respond_error("Wi-Fi is turned off. Turn Wi-Fi on, then start the hotspot.")

    station = station_connection(wifi)
    if station:
        # Follow the Wi-Fi connection's channel.
        result = run_quiet(["iw", "dev", wifi, "info"])
        channel = ""
        mode = "g"
        for line in result.stdout.splitlines():
            line = line.strip()
            if line.startswith("channel"):
                parts = line.split()
                if len(parts) >= 2 and parts[1].isdigit():
                    channel = parts[1]
                # Detect 5 GHz: frequency is in parentheses, e.g. "(5220 MHz)"
                if "(" in line:
                    freq_str = line.split("(")[1].split()[0]
                    try:
                        freq = int(freq_str)
                    except ValueError:
                        freq = 0
                    if freq >= 5925:
                        respond_error("Sharing a 6 GHz Wi-Fi network is not supported. Connect to a 2.4 or 5 GHz network.")
                    if freq >= 5000:
                        mode = "a"
                break
        if not channel:
            channel = "6"
    else:
        b = band_pref(settings)
        if b == "5":
            mode = "a"
            channel = pick_5ghz_channel(wifi)
            if not channel:
                respond_error("Your Wi-Fi card cannot host a 5 GHz hotspot right now. Choose 2.4 GHz or Any in the hotspot settings.")
        else:
            mode = "g"
            channel = "6"

    subnet = pick_subnet()

    # Feed parameters to the root helper via stdin through pkexec.
    stdin_data = "\n".join([
        wifi,
        ssid,
        password,
        mode,
        channel,
        subnet,
    ]) + "\n"

    result = subprocess.run(
        ["pkexec", str(HELPER), "up"],
        input=stdin_data,
        check=False,
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        # Extract a meaningful message from stderr.
        err = result.stderr.strip().splitlines()
        msg = err[-1] if err else "Could not start the hotspot"
        if "Hardware does not support configured channel" in msg or "Could not select hw_mode and channel" in msg:
            msg = (
                "Your Wi-Fi card does not allow access points on this channel "
                "(regulatory restriction). Disconnect from Wi-Fi, connect to a 2.4 GHz network, or use Ethernet."
            )
        respond_error(msg)
    respond_ok()


def cmd_stop() -> None:
    if not HELPER.exists():
        respond_ok()
        return
    result = subprocess.run(
        ["pkexec", str(HELPER), "down"],
        check=False,
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        err = result.stderr.strip().splitlines()
        msg = err[-1] if err else "Could not stop the hotspot"
        respond_error(msg)
    respond_ok()


def cmd_set(args: list[str]) -> None:
    # The UI passes the name and password through the environment so the
    # password never shows up in the process list; the 3-argument form is
    # kept for command-line use.
    if len(args) >= 3:
        ssid, password, band = args[0], args[1], args[2]
    elif len(args) == 1 and "OMNISPOT_SSID" in os.environ:
        ssid, password, band = os.environ["OMNISPOT_SSID"], os.environ.get("OMNISPOT_PASS", ""), args[0]
    else:
        respond_error("Usage: set SSID PASSWORD BAND")

    if not valid_ssid(ssid):
        respond_error("Network name must be 1-32 characters")
    if not valid_pass(password):
        respond_error("Password must be 8-63 printable characters")
    if band == "match":
        band = read_settings().get("band", "any")
    if band not in ("any", "2.4", "5"):
        respond_error(f"Unknown band: {band}")

    write_settings(ssid, password, band)

    if is_active():
        # Restart with new settings.
        cmd_start()
        return
    respond_ok()


def polkit_rule_content(helper_path: Path = HELPER) -> str:
    """Return the polkit rule restricting passwordless helper execution to local active admins."""
    return textwrap.dedent(f"""\
        // Lets local active admin users start/stop the omnispot.omarchy widget's hotspot.
        polkit.addRule(function(action, subject) {{
          if (action.id == "org.freedesktop.policykit.exec" &&
              action.lookup("program") == {json.dumps(str(helper_path))} &&
              subject.local && subject.active &&
              (subject.isInGroup("wheel") || subject.isInGroup("sudo"))) {{
            return polkit.Result.YES;
          }}
        }});
    """)


def cmd_setup() -> None:
    # Check for required tools before requesting root privileges.
    missing = missing_tools()
    if missing:
        respond_error(
            "Missing required programs: " + ", ".join(missing)
            + ". Install them with your package manager, then run setup again."
        )

    # If not root, re-exec through pkexec in isolated Python mode (-I).
    if os.geteuid() != 0:
        result = subprocess.run(
            ["pkexec", sys.executable, "-I", str(Path(__file__).resolve()), "setup"],
            check=False,
            capture_output=True,
            text=True,
        )
        stdout = result.stdout.strip()
        if stdout:
            try:
                data = json.loads(stdout)
                if not data.get("ok"):
                    respond_error(data.get("error", "Setup failed"))
            except (json.JSONDecodeError, TypeError):
                pass
            print(stdout)
            sys.exit(0 if result.returncode == 0 else 1)

        if result.returncode != 0:
            err = result.stderr.strip().splitlines()
            msg = err[-1] if err else "Setup failed"
            respond_error(msg)
        respond_ok()
        return

    # --- Running as root from here. ---

    missing = missing_tools()
    if missing:
        respond_error(
            "Missing required programs: " + ", ".join(missing)
            + ". Install them with your package manager, then run setup again."
        )

    # Install the helper atomically with root:root 0755 ownership.
    bundled_helper = HERE / "omnispot-helper"
    if not bundled_helper.exists() or bundled_helper.is_symlink():
        respond_error("Bundled helper not found")

    _atomic_write_root(HELPER, bundled_helper.read_bytes(), 0o755)

    # NetworkManager: ignore the AP interface.
    nm_content = textwrap.dedent(f"""\
        # The omnispot.omarchy widget runs hostapd on {AP} itself.
        [device-omnispot]
        match-device=interface-name:{AP}
        managed=0
    """)
    _atomic_write_root(NM_CONF, nm_content.encode("utf-8"), 0o644)
    run_quiet(["nmcli", "general", "reload", "conf"])

    # Polkit: let local active admin users run the helper without a password.
    _atomic_write_root(POLKIT_RULE, polkit_rule_content(HELPER).encode("utf-8"), 0o644)

    respond_ok()


def cmd_uninstall() -> None:
    # Stop a running hotspot first.
    if is_active() and HELPER.exists():
        stop_cmd = [str(HELPER), "down"] if os.geteuid() == 0 else ["pkexec", str(HELPER), "down"]
        subprocess.run(
            stop_cmd,
            check=False,
            capture_output=True,
            text=True,
        )

    # If not root, re-exec through pkexec in isolated Python mode (-I).
    if os.geteuid() != 0:
        result = subprocess.run(
            ["pkexec", sys.executable, "-I", str(Path(__file__).resolve()), "uninstall"],
            check=False,
            capture_output=True,
            text=True,
        )
        stdout = result.stdout.strip()
        if stdout:
            print(stdout)
            sys.exit(0 if result.returncode == 0 else 1)
        if result.returncode != 0:
            err = result.stderr.strip().splitlines()
            msg = err[-1] if err else "Uninstall failed"
            respond_error(msg)
        respond_ok()
        return

    # --- Running as root from here. ---
    removed: list[str] = []
    for path in [HELPER, POLKIT_RULE, NM_CONF, LOCK_FILE]:
        if path.exists() or path.is_symlink():
            path.unlink()
            removed.append(str(path))

    run_quiet(["nmcli", "general", "reload", "conf"])

    # Clean up the runtime directory.
    if RUN_DIR.exists():
        shutil.rmtree(RUN_DIR, ignore_errors=True)
        removed.append(str(RUN_DIR))

    respond_ok({"removed": removed})

# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

COMMANDS = {
    "status": lambda args: cmd_status(),
    "start": lambda args: cmd_start(),
    "stop": lambda args: cmd_stop(),
    "set": cmd_set,
    "genpass": lambda args: cmd_genpass(),
    "setup": lambda args: cmd_setup(),
    "uninstall": lambda args: cmd_uninstall(),
}


def main() -> None:
    if len(sys.argv) < 2 or sys.argv[1] not in COMMANDS:
        respond_error(
            "Usage: hotspot.py status|start|stop|set SSID PASSWORD BAND|genpass|setup|uninstall"
        )
    COMMANDS[sys.argv[1]](sys.argv[2:])


if __name__ == "__main__":
    main()
