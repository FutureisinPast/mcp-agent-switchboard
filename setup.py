#!/usr/bin/env python3
"""Agent Switchboard — one-run installer / uninstaller.

Detects which agents you have (Codex, Claude, Antigravity, VS Code), registers the
broker's MCP server with each, installs the bridge extension, and (optionally) sets
up Antigravity's debug port. Run with no arguments for an interactive menu, or use
the subcommands for automation/testing:

    python setup.py status                 # show what was detected + current state
    python setup.py install   [--dry-run] [--debug-port]
    python setup.py hierarchy [--dry-run]
    python setup.py uninstall [--dry-run] [--remove-data]

Two supported install paths, both with a built-in uninstall/rollback:
  - Python 3.10+: `python setup.py install` (agents run `python agent_broker_mcp.py`).
  - Self-contained `agent-switchboard.exe` (PyInstaller, no Python needed): the same exe is
    dual-mode — run it for the install/uninstall menu, and agents run `agent-switchboard.exe
    serve` as the MCP server. The bridge VSIX is embedded and installed automatically.

Everything is idempotent and every edited file is backed up first under
%USERPROFILE%/.agent-broker/setup-backups/<timestamp>/. Uninstall reverses MCP
registration in all four hosts and removes the bridge extension.
"""

from __future__ import annotations

import filecmp
import hashlib
import json
import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path, PureWindowsPath

import cli_copies
import hierarchy_install
import model_roles
import project_atlas_registry
from atomic_io import FileLock, atomic_write_text
from switchboard_version import BROKER_VERSION

# Keep child probes from flashing a console window on Windows.
WINDOWS_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

# --- locations -------------------------------------------------------------
HOME = Path.home()
APPDATA = Path(os.environ.get("APPDATA", HOME / "AppData" / "Roaming"))
LOCALAPPDATA = Path(os.environ.get("LOCALAPPDATA", HOME / "AppData" / "Local"))
BROKER_HOME = Path(os.environ.get("AGENT_BROKER_HOME", HOME / ".agent-broker"))
FROZEN = bool(getattr(sys, "frozen", False))
# Source installer mode. The public install path is the PowerShell wrapper
# calling this Python setup script, OR the self-contained agent-switchboard.exe.
SETUP_DIR = Path(__file__).resolve().parent
# When frozen by PyInstaller, bundled data files (the VSIX, helper scripts,
# config.example.json) are extracted to sys._MEIPASS at runtime.
BUNDLE_DIR = Path(getattr(sys, "_MEIPASS", SETUP_DIR))
SERVER_NAME = "agent_broker_mcp.py"


def find_asset(rel: str) -> Path | None:
    """Locate a bundled/source asset by relative path, preferring the frozen
    bundle, then the source tree, then the installed broker home."""
    for base in (BUNDLE_DIR, SETUP_DIR, BROKER_HOME):
        candidate = base / rel
        if candidate.exists():
            return candidate
    return None

CODEX_TOML = HOME / ".codex" / "config.toml"
CLAUDE_JSON = HOME / ".claude.json"
# The Claude DESKTOP app (separate product from Claude Code) reads its MCP servers here.
# Wiring it up lets it PUSH into the broker's nerve system; it can't be read on disk.
CLAUDE_DESKTOP_CONFIG = APPDATA / "Claude" / "claude_desktop_config.json"
ANTIGRAVITY_USER_DIRS = [
    APPDATA / "Antigravity IDE" / "User",
    APPDATA / "Antigravity" / "User",
]
# Antigravity reads its MCP registration from the Gemini home, not from the
# VS Code-style roaming profile directories.  The roaming paths are retained only
# to diagnose and safely migrate registrations written by older Switchboard builds.
ANTIGRAVITY_MCP = HOME / ".gemini" / "config" / "mcp_config.json"
ANTIGRAVITY_LEGACY_MCP_CANDIDATES = [p / "mcp_config.json" for p in ANTIGRAVITY_USER_DIRS]
ANTIGRAVITY_MCP_CANDIDATES = [ANTIGRAVITY_MCP, *ANTIGRAVITY_LEGACY_MCP_CANDIDATES]
VSCODE_MCP = APPDATA / "Code" / "User" / "mcp.json"

# MCP server key names per host (Codex uses an underscore; the rest use a hyphen).
CODEX_KEY = "agent_switchboard"
MCP_KEY = "agent-switchboard"

_backup_root: Path | None = None


# --- small utilities -------------------------------------------------------
def info(msg: str) -> None:
    print(f"  {msg}")


def head(msg: str) -> None:
    print(f"\n=== {msg} ===")


def backup_dir() -> Path:
    global _backup_root
    if _backup_root is None:
        stamp = time.strftime("%Y%m%d-%H%M%S")
        _backup_root = BROKER_HOME / "setup-backups" / stamp
        _backup_root.mkdir(parents=True, exist_ok=True)
    return _backup_root


def backup_file(path: Path, quiet: bool = False) -> None:
    if path.exists():
        dest = backup_dir() / path.name
        i = 1
        while dest.exists():
            dest = backup_dir() / f"{path.stem}.{i}{path.suffix}"
            i += 1
        shutil.copy2(path, dest)
        if not quiet:
            info(f"backed up {path} -> {dest}")


def python_command() -> str:
    """A python launcher that will exist at runtime (not the bundled exe)."""
    return shutil.which("python") or shutil.which("py") or (
        sys.executable if sys.executable.lower().endswith("python.exe") else "python"
    )


def server_path() -> Path:
    """Where the MCP server .py lives — alongside this file, else in BROKER_HOME."""
    found = find_asset(SERVER_NAME)
    return found if found else BROKER_HOME / SERVER_NAME


def frozen_broker_exe() -> Path:
    """Stable home for the self-contained exe, so the registered command keeps working
    even if the user deletes the downloaded file."""
    return BROKER_HOME / "agent-switchboard.exe"


def install_self_if_frozen(dry: bool) -> str | None:
    """Copy the running self-contained exe into BROKER_HOME so agents launch a durable
    path. No-op outside frozen mode."""
    if not FROZEN:
        return None
    dest = frozen_broker_exe()
    if dry:
        return f"would copy exe -> {dest}"
    try:
        dest.parent.mkdir(parents=True, exist_ok=True)
        src = Path(sys.executable).resolve()
        if src == dest.resolve():
            return f"already installed at {dest}"
        if (
            dest.exists()
            and src.stat().st_size == dest.stat().st_size
            and filecmp.cmp(src, dest, shallow=False)
        ):
            return f"already current at {dest}"
        # Stage then atomically replace. os.replace can overwrite a target held open by
        # readers where copy-over-open can fail, and is atomic. If it's locked by a
        # running `agent-switchboard.exe serve`, report a hard error so do_install aborts
        # rather than silently leaving the stale exe registered.
        tmp = dest.with_name(dest.stem + ".new" + dest.suffix)
        shutil.copy2(src, tmp)
        try:
            os.replace(tmp, dest)
        except OSError:
            return (
                f"ERROR: {dest} is in use (a running 'agent-switchboard.exe serve'?). "
                f"Close any Codex/Claude sessions using the broker and re-run. "
                f"Staged the new exe at {tmp}."
            )
        return f"installed exe -> {dest}"
    except Exception as exc:  # noqa: BLE001
        return f"ERROR copying exe: {exc}"


def broker_command() -> tuple[str, list[str]]:
    """The (command, args) the agents should run to start the broker.

    - Frozen (self-contained agent-switchboard.exe): the same exe is dual-mode, so agents
      run `<exe> serve` to start the MCP server — no Python required at runtime. Prefer
      the durable copy in BROKER_HOME once installed.
    - Source/Python mode: agents run `python agent_broker_mcp.py`.
    """
    if FROZEN:
        exe = frozen_broker_exe()
        return (str(exe) if exe.exists() else sys.executable), ["serve"]
    return python_command(), [str(server_path())]


def which(name: str) -> str | None:
    return shutil.which(name) or shutil.which(name + ".cmd") or shutil.which(name + ".exe")


# --- registration health (WP1) --------------------------------------------
# A host can keep running an OLD broker binary forever: `refresh` deliberately skips
# MCP registration (safe while IDE windows are open), so a hand-pinned or historical
# command such as `agent-switchboard-1.0.25.exe serve` survives every upgrade. The
# hooks then run the NEW exe while the MCP server is years behind, which silently
# disables every server-side capability (tool schemas, envelopes, validation).
_VERSION_RE = re.compile(r"Agent Switchboard\s+(\d+\.\d+\.\d+)")
LEGACY_VERSION = "legacy (<1.0.26)"


def probe_exe_version(command: str, timeout: float = 20.0) -> str | None:
    """Version reported by a registered broker command, or LEGACY_VERSION when the
    binary predates `--version`, or None when it cannot be run at all.

    Only probes a self-contained exe; a `python agent_broker_mcp.py` registration is
    reported as None (the source tree is whatever is checked out)."""
    if not command:
        return None
    path = Path(command)
    if path.suffix.lower() != ".exe":
        return None
    if not path.exists():
        return None
    try:
        proc = subprocess.run(
            [str(path), "--version"],
            capture_output=True,
            text=True,
            timeout=timeout,
            creationflags=WINDOWS_NO_WINDOW,
        )
    except Exception:  # noqa: BLE001
        return None
    blob = f"{proc.stdout}\n{proc.stderr}"
    match = _VERSION_RE.search(blob)
    if match:
        return match.group(1)
    # Ran, but printed no version banner: a pre-1.0.26 build (usage text only).
    return LEGACY_VERSION


def registered_command(host: str) -> str | None:
    """The command string a host currently has registered for the broker, if any."""
    try:
        if host == "codex":
            if not CODEX_TOML.exists():
                return None
            text = CODEX_TOML.read_text(encoding="utf-8", errors="ignore")
            section = f"[mcp_servers.{CODEX_KEY}]"
            index = text.find(section)
            if index < 0:
                return None
            tail = text[index + len(section) :]
            for line in tail.splitlines():
                stripped = line.strip()
                if stripped.startswith("[") and stripped.endswith("]"):
                    break
                if stripped.startswith("command"):
                    _, _, value = stripped.partition("=")
                    try:
                        return json.loads(value.strip())
                    except Exception:  # noqa: BLE001
                        return value.strip().strip('"').strip("'")
            return None
        path = {
            "claude": CLAUDE_JSON,
            "claude_desktop": CLAUDE_DESKTOP_CONFIG,
            "antigravity": antigravity_mcp_path(),
            "vscode": VSCODE_MCP,
        }.get(host)
        if not path or not path.exists():
            return None
        data = json.loads(path.read_text(encoding="utf-8"))
        servers = data.get("mcpServers") or data.get("servers") or {}
        entry = servers.get(MCP_KEY) or {}
        command = entry.get("command")
        return str(command) if command else None
    except Exception:  # noqa: BLE001
        return None


ANTIGRAVITY_REQUIRED_MCP_TOOLS = {
    "consult_decision", "route_agent_task", "run_evidence_probe",
}


def effective_antigravity_mcp_registration() -> dict | None:
    """Read the broker entry from the profile Antigravity currently selects."""
    path = antigravity_mcp_path()
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        entry = (data.get("mcpServers") or {}).get(MCP_KEY)
        if not isinstance(entry, dict) or not str(entry.get("command") or "").strip():
            return None
        args = entry.get("args") or []
        env = entry.get("env") or {}
        if not isinstance(args, list) or not isinstance(env, dict):
            return None
        return {
            "config_path": str(path),
            "command": str(entry["command"]),
            "args": [str(value) for value in args],
            "env": {str(key): str(value) for key, value in env.items()},
        }
    except Exception:  # noqa: BLE001
        return None


def antigravity_mcp_stdio_diagnostic(timeout: float = 10.0) -> dict:
    """Probe the selected Antigravity MCP registration over stdio without mutation.

    This proves only that the registered process is locally callable. Antigravity
    host/chat exposure remains deliberately unverified until the user reloads it.
    """
    registration = effective_antigravity_mcp_registration()
    base = {
        "registered": bool(registration),
        "server_reachable": False,
        "tools_declared": {
            "required": sorted(ANTIGRAVITY_REQUIRED_MCP_TOOLS),
            "present": [],
            "missing": sorted(ANTIGRAVITY_REQUIRED_MCP_TOOLS),
            "ok": False,
        },
        "tool_callable": False,
        "host_exposure": "unavailable",
        "status": "mcp_unavailable",
    }
    if not registration:
        return {
            **base,
            "registration": None,
            "reason": "Selected Antigravity profile has no agent-switchboard MCP registration.",
        }

    command = registration["command"]
    args = list(registration["args"])
    registered_env = dict(registration["env"])
    base["registration"] = {
        "config_path": registration["config_path"],
        "command": command,
        "args": args,
        "env_keys": sorted(registered_env),
    }
    probe_env = os.environ.copy()
    probe_env.update(registered_env)
    probe_env["AGENT_BROKER_DIAGNOSTIC_PROBE"] = "1"
    messages = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "agent-switchboard-diagnostic", "version": BROKER_VERSION}}},
        {"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
        {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "get_model_routing_guide", "arguments": {}}},
    ]
    payload = "".join(json.dumps(item, separators=(",", ":")) + "\n" for item in messages)
    proc = None
    try:
        proc = subprocess.Popen(
            [command, *args],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=probe_env,
            shell=False,
            creationflags=WINDOWS_NO_WINDOW,
        )
        stdout, _stderr = proc.communicate(payload, timeout=max(0.1, float(timeout)))
    except subprocess.TimeoutExpired:
        if proc is not None:
            proc.kill()
            proc.communicate()
        return {**base, "reason": f"MCP stdio probe timed out after {timeout:g}s."}
    except Exception as exc:  # noqa: BLE001
        return {**base, "reason": f"MCP stdio process launch failed: {type(exc).__name__}: {exc}"}
    finally:
        if proc is not None and proc.poll() is None:
            proc.kill()
            proc.communicate()

    responses = {}
    for line in str(stdout or "").splitlines():
        try:
            item = json.loads(line)
        except (json.JSONDecodeError, TypeError):
            continue
        if isinstance(item, dict) and item.get("id") in {1, 2, 3}:
            responses[item["id"]] = item
    initialized = responses.get(1) or {}
    if "result" not in initialized or initialized.get("error"):
        return {**base, "reason": "MCP initialize did not return a successful response."}
    base["server_reachable"] = True
    listed = responses.get(2) or {}
    raw_tools = (listed.get("result") or {}).get("tools") if not listed.get("error") else None
    names = sorted({str(item.get("name")) for item in (raw_tools or []) if isinstance(item, dict) and item.get("name")})
    present = sorted(ANTIGRAVITY_REQUIRED_MCP_TOOLS.intersection(names))
    missing = sorted(ANTIGRAVITY_REQUIRED_MCP_TOOLS.difference(names))
    base["tools_declared"] = {
        "required": sorted(ANTIGRAVITY_REQUIRED_MCP_TOOLS),
        "present": present,
        "missing": missing,
        "ok": not missing,
    }
    if missing:
        return {**base, "reason": "MCP tools/list omitted required tools: " + ", ".join(missing)}
    called = responses.get(3) or {}
    call_result = called.get("result") if not called.get("error") else None
    if not isinstance(call_result, dict) or call_result.get("isError") is True:
        return {**base, "reason": "Read-only get_model_routing_guide tools/call failed."}
    base.update({
        "tool_callable": True,
        "host_exposure": "unverified",
        "status": "local_callable_host_unverified",
        "reason": "Registered MCP server is locally reachable, declares required tools, and completed a read-only call; Antigravity chat exposure is not yet proven.",
        "handoff": "Gracefully reload/restart Antigravity under user control, open a fresh chat, and verify that consult_decision, route_agent_task, and run_evidence_probe are exposed. Do not force-close the IDE.",
    })
    return base


def canonical_registration() -> tuple[str, list[str]]:
    """The command hosts SHOULD be registered to.

    Deliberately NOT just `broker_command()`: running this installer from source
    (`py setup.py status`) makes broker_command() return `python agent_broker_mcp.py`,
    and treating that as canonical would "repair" a perfectly good self-contained
    exe registration into a source registration on a machine that has no dev tree.
    A durable exe in BROKER_HOME always wins."""
    exe = frozen_broker_exe()
    if exe.exists():
        return str(exe), ["serve"]
    return broker_command()


def registration_report() -> list[dict]:
    """Per-host registration health: what is registered vs what SHOULD be, and the
    version the registered command actually reports."""
    canonical, _ = canonical_registration()
    rows = []
    version_cache: dict[str, str | None] = {}
    for host, label in (
        ("codex", "Codex"),
        ("claude", "Claude Code"),
        ("claude_desktop", "Claude Desktop"),
        ("antigravity", "Antigravity"),
        ("vscode", "VS Code"),
    ):
        current = registered_command(host)
        if current is None:
            continue
        if current not in version_cache:
            version_cache[current] = probe_exe_version(current)
        version = version_cache[current]
        same = bool(current) and Path(current).name.lower() == Path(canonical).name.lower() and (
            Path(current).resolve() == Path(canonical).resolve()
            if Path(current).exists() and Path(canonical).exists()
            else current == canonical
        )
        healthy = same and (version is None or version == BROKER_VERSION)
        rows.append({
            "host": host,
            "label": label,
            "registered": current,
            "canonical": canonical,
            "version": version,
            "matches_canonical": same,
            "healthy": healthy,
        })
    return rows


REGISTRATION_HOSTS = (
    ("codex", "Codex"),
    ("claude", "Claude Code"),
    ("claude_desktop", "Claude Desktop"),
    ("antigravity", "Antigravity"),
    ("vscode", "VS Code"),
)


def host_is_installed(host: str) -> bool:
    """Whether the host app is present, independent of any registration."""
    try:
        if host == "codex":
            return bool(CODEX_TOML.exists() or which("codex"))
        if host == "claude":
            return bool(CLAUDE_JSON.exists() or which("claude"))
        if host == "claude_desktop":
            return bool(claude_desktop_installed())
        if host == "antigravity":
            return bool(
                antigravity_mcp_path().exists()
                or antigravity_user_dir().exists()
                or antigravity_cli()
            )
        if host == "vscode":
            return bool((APPDATA / "Code" / "User").exists() or vscode_cli())
    except Exception:  # noqa: BLE001
        return False
    return False


def missing_registrations() -> list[dict]:
    """Installed hosts carrying no broker registration at all.

    `registration_report()` yields a row only for hosts that HAVE a command
    registered, so a host whose entry was removed -- or was written into a profile
    directory the app does not actually read -- produced no row whatsoever and
    read as healthy. An empty `mcpServers` and a missing file are the same silence.
    Absence has to be reported as loudly as staleness, or `status` confirms a
    working install that is not there.
    """
    missing = []
    for host, label in REGISTRATION_HOSTS:
        if registered_command(host) is not None:
            continue
        if not host_is_installed(host):
            continue
        missing.append({"host": host, "label": label})
    return missing


def antigravity_profile_report() -> list[dict]:
    """Report the authoritative Gemini-home config plus existing legacy profiles."""
    rows = []
    candidates = [(antigravity_mcp_path(), True)] + [
        (path, False) for path in ANTIGRAVITY_LEGACY_MCP_CANDIDATES if path.exists() or path.parent.exists()
    ]
    for config, authoritative in candidates:
        registered = None
        if config.exists():
            try:
                data = json.loads(config.read_text(encoding="utf-8"))
                entry = (data.get("mcpServers") or {}).get(MCP_KEY) or {}
                registered = entry.get("command")
            except Exception:  # noqa: BLE001
                registered = None
        rows.append({
            "directory": str(config.parent),
            "config_path": str(config),
            "selected": authoritative,
            "authoritative": authoritative,
            "legacy": not authoritative,
            "config_exists": config.exists(),
            "registered": registered,
        })
    return rows


def repair_registrations(dry: bool) -> dict[str, str]:
    """Re-point any host whose registered broker command is not the canonical exe.

    Deliberately narrow: hosts already on the canonical command are left untouched,
    so this is safe to run from `refresh` while IDE windows are open (a host only
    reads its MCP config at startup, so a reload is still required to take effect)."""
    results: dict[str, str] = {}
    # MUST be the same source of truth the health report uses. Using broker_command()
    # here instead would let a source-mode run ("py setup.py hierarchy") re-point a
    # working self-contained-exe registration at `python agent_broker_mcp.py`.
    command, cargs = canonical_registration()
    writers = {
        "codex": ("Codex MCP", register_codex),
        "claude": ("Claude MCP", register_claude),
        "claude_desktop": ("Claude Desktop MCP", register_claude_desktop),
        "antigravity": ("Antigravity MCP", register_antigravity),
        "vscode": ("VS Code MCP", register_vscode),
    }
    for row in registration_report():
        if row["matches_canonical"]:
            continue
        label, writer = writers[row["host"]]
        stale = Path(row["registered"]).name
        if dry:
            results[label] = f"would re-point {stale} -> {Path(command).name}"
            continue
        outcome = writer(command, cargs, False)
        results[label] = (
            f"re-pointed {stale} -> {Path(command).name}" if outcome.startswith("registered") else outcome
        )
    if host_is_installed("antigravity") and registered_command("antigravity") is None:
        results["Antigravity MCP"] = register_antigravity(command, cargs, dry)
    legacy_cleanup = _cleanup_legacy_antigravity_registrations(dry)
    if legacy_cleanup:
        results["Antigravity legacy MCP"] = legacy_cleanup
    return results


def codex_cli_path_marker() -> str | None:
    """Read a valid CODEX_CLI_PATH marker out of ~/.codex/config.toml, if present."""
    if not CODEX_TOML.exists():
        return None
    text = CODEX_TOML.read_text(encoding="utf-8", errors="ignore")
    marker = "CODEX_CLI_PATH"
    index = text.find(marker)
    if index < 0:
        return None
    tail = text[index : index + 300]
    for quote in ("'", '"'):
        start = tail.find(quote)
        end = tail.find(quote, start + 1) if start >= 0 else -1
        if start >= 0 and end > start:
            candidate = tail[start + 1 : end]
            if Path(candidate).exists():
                return candidate
    return None


def resolve_codex_path() -> str:
    """Valid CODEX_CLI_PATH marker first, then PATH."""
    return codex_cli_path_marker() or which("codex") or ""


def running_ide_windows() -> list[dict[str, str]]:
    if os.name != "nt":
        return []
    ps = shutil.which("powershell") or shutil.which("pwsh")
    if not ps:
        return []
    script = r"""
$names = @("Antigravity IDE", "Antigravity", "Code")
Get-Process -ErrorAction SilentlyContinue |
  Where-Object { ($names -contains $_.ProcessName) -and ($_.MainWindowHandle -ne 0) } |
  ForEach-Object { "{0}|{1}|{2}" -f $_.ProcessName, $_.Id, $_.MainWindowTitle }
""".strip()
    try:
        proc = subprocess.run(
            [ps, "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", script],
            text=True,
            capture_output=True,
            timeout=8,
            check=False,
            creationflags=WINDOWS_NO_WINDOW,
        )
    except Exception:  # noqa: BLE001
        return []
    windows = []
    for line in proc.stdout.splitlines():
        parts = line.split("|", 2)
        if len(parts) == 3:
            label = "VS Code" if parts[0] == "Code" else "Antigravity"
            windows.append({"app": label, "process": parts[0], "pid": parts[1], "title": parts[2]})
    return windows


def require_ide_windows_closed(action: str, dry: bool) -> bool:
    if dry:
        return True
    windows = running_ide_windows()
    if not windows:
        return True
    head("Close apps first")
    print(f"  Agent Switchboard cannot {action} while Antigravity or VS Code windows are open.")
    print("  Close these windows, then run setup again:")
    for window in windows:
        title = f" - {window['title']}" if window.get("title") else ""
        print(f"  - {window['app']} pid={window['pid']}{title}")
    print("\n  Nothing was changed.")
    return False


def existing_file(path: str | Path | None) -> str | None:
    if not path:
        return None
    try:
        p = Path(path)
        return str(p) if p.exists() else None
    except OSError:
        return None


def broker_config() -> dict:
    cfg_path = BROKER_HOME / "config.json"
    if not cfg_path.exists():
        return {}
    try:
        return json.loads(cfg_path.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return {}


def antigravity_cli() -> str | None:
    # Antigravity renamed its install folder/CLI to "Antigravity IDE". Prefer
    # the new product path over stale PATH/config entries when both exist.
    new_install = [
        LOCALAPPDATA / "Programs" / "Antigravity IDE" / "bin" / "antigravity-ide.cmd",
        LOCALAPPDATA / "Programs" / "Antigravity IDE" / "Antigravity IDE.exe",
    ]
    for candidate in new_install:
        resolved = existing_file(candidate)
        if resolved:
            return resolved

    cfg = broker_config()
    for raw in (os.environ.get("ANTIGRAVITY_PATH"), cfg.get("antigravity_path")):
        resolved = existing_file(raw)
        if resolved:
            return resolved

    old_install = [
        LOCALAPPDATA / "Programs" / "Antigravity" / "bin" / "antigravity.cmd",
        LOCALAPPDATA / "Programs" / "Antigravity" / "Antigravity.exe",
    ]
    for candidate in old_install:
        resolved = existing_file(candidate)
        if resolved:
            return resolved

    return (
        which("antigravity-ide")
        or which("antigravity-ide.cmd")
        or which("antigravity")
        or which("antigravity.cmd")
    )


def antigravity_agent_cli() -> str | None:
    """Standalone headless Antigravity CLI (`agy`), separate from the IDE launcher."""
    cfg = broker_config()
    for raw in (os.environ.get("ANTIGRAVITY_CLI_PATH"), cfg.get("antigravity_cli_path")):
        resolved = existing_file(raw)
        if resolved:
            return resolved
    for candidate in (
        LOCALAPPDATA / "agy" / "bin" / "agy.exe",
        LOCALAPPDATA / "agy" / "bin" / "agy",
    ):
        resolved = existing_file(candidate)
        if resolved:
            return resolved
    return which("agy") or which("agy.exe")


def vscode_cli() -> str | None:
    cfg = broker_config()
    for raw in (os.environ.get("VSCODE_PATH"), cfg.get("vscode_path")):
        resolved = existing_file(raw)
        if resolved:
            return resolved
    for candidate in (
        LOCALAPPDATA / "Programs" / "Microsoft VS Code" / "bin" / "code.cmd",
        LOCALAPPDATA / "Programs" / "Microsoft VS Code" / "Code.exe",
    ):
        resolved = existing_file(candidate)
        if resolved:
            return resolved
    return which("code")


def antigravity_user_dir() -> Path:
    for path in ANTIGRAVITY_USER_DIRS:
        if path.exists():
            return path
    return ANTIGRAVITY_USER_DIRS[0]


def antigravity_mcp_path() -> Path:
    return ANTIGRAVITY_MCP


def antigravity_schema() -> str | None:
    for base in ("Antigravity IDE", "Antigravity"):
        schema = (
            LOCALAPPDATA
            / "Programs"
            / base
            / "resources"
            / "app"
            / "extensions"
            / "antigravity"
            / "schemas"
            / "mcp_config.schema.json"
        )
        if schema.exists():
            return str(schema)
    return None


def claude_desktop_installed() -> bool:
    """True if the Claude DESKTOP app (the GUI/Cowork app, distinct from Claude Code)
    is present. Covers all three install shapes so Store users aren't false-negatived:
      - modern Microsoft Store / MSIX 'Cowork' build -> %APPDATA%/Claude data dir
        (created on first launch), or a registered *Claude* AppX package
      - legacy standalone installer                  -> %LOCALAPPDATA%/AnthropicClaude
    The cheap filesystem checks handle the common case; the AppX probe (best effort,
    Windows only) catches a Store package that's registered but never launched, so its
    %APPDATA%/Claude dir doesn't exist yet."""
    if CLAUDE_DESKTOP_CONFIG.parent.exists():  # %APPDATA%/Claude (modern Cowork/CCD)
        return True
    if (LOCALAPPDATA / "AnthropicClaude").exists():  # legacy standalone installer
        return True
    if os.name == "nt":
        ps = shutil.which("powershell") or shutil.which("pwsh")
        if ps:
            try:
                proc = subprocess.run(
                    [ps, "-NoProfile", "-Command",
                     "if (Get-AppxPackage -Name '*Claude*') { 'yes' } else { 'no' }"],
                    text=True, capture_output=True, timeout=8, check=False,
                    creationflags=WINDOWS_NO_WINDOW,
                )
                if "yes" in (proc.stdout or "").lower():
                    return True
            except Exception:  # noqa: BLE001
                pass
    return False


# --- detection -------------------------------------------------------------
def detect() -> dict[str, dict]:
    hosts = {
        "codex": {
            "label": "Codex",
            "cli": which("codex"),
            "config": CODEX_TOML if CODEX_TOML.exists() else None,
        },
        "claude": {
            "label": "Claude Code",
            "cli": which("claude"),
            "config": CLAUDE_JSON if CLAUDE_JSON.exists() else None,
        },
        "claude_desktop": {
            "label": "Claude Desktop",
            "cli": None,
            # Report "config found" off the ACTUAL file (consistent with the other JSON/TOML
            # hosts), but treat the app as installed when its %APPDATA%/Claude data dir exists
            # even before any mcpServers file is written (install will create/merge it then).
            "config": CLAUDE_DESKTOP_CONFIG if CLAUDE_DESKTOP_CONFIG.exists() else None,
            "installed": claude_desktop_installed(),
        },
        "antigravity": {
            "label": "Antigravity IDE",
            "cli": antigravity_cli(),
            "config": antigravity_mcp_path() if antigravity_mcp_path().exists() else None,
        },
        "vscode": {
            "label": "VS Code",
            "cli": vscode_cli(),
            "config": VSCODE_MCP if (APPDATA / "Code" / "User").exists() else None,
        },
    }
    for h in hosts.values():
        h["present"] = bool(h["cli"] or h["config"] or h.get("installed"))
    return hosts


# --- MCP registration writers (idempotent, backed up) ----------------------
def _mcp_block(caller: str, command: str, args: list[str], *, include_type: bool = True) -> dict:
    # The host's stdio pipe is not guaranteed to be UTF-8 (Windows consoles
    # default to the system codepage); force the interpreter's own side so
    # the server always reads/writes UTF-8 regardless of host locale.
    block = {"command": command, "args": list(args),
             "env": {"AGENT_BROKER_CALLER": caller, "PYTHONUTF8": "1"}}
    if include_type:
        block["type"] = "stdio"
    return block


def register_codex(command: str, args: list[str], dry: bool) -> str:
    if not (CODEX_TOML.exists() or which("codex")):
        return "skipped (not installed)"
    # json.dumps yields a valid TOML basic string (backslashes escaped). Plain
    # f-string interpolation of a Windows path produces invalid TOML escapes (\U, \P).
    args_toml = ", ".join(json.dumps(a) for a in args)
    block = (
        f"\n[mcp_servers.{CODEX_KEY}]\n"
        f"command = {json.dumps(command)}\n"
        f"args = [{args_toml}]\n\n"
        f"[mcp_servers.{CODEX_KEY}.env]\n"
        f"AGENT_BROKER_CALLER = \"codex\"\n"
    )
    if dry:
        return f"would write [mcp_servers.{CODEX_KEY}] to ~/.codex/config.toml"
    CODEX_TOML.parent.mkdir(parents=True, exist_ok=True)
    text = CODEX_TOML.read_text(encoding="utf-8") if CODEX_TOML.exists() else ""
    backup_file(CODEX_TOML)
    text = _remove_toml_sections(text, [f"mcp_servers.{CODEX_KEY}", f"mcp_servers.{CODEX_KEY}.env"])
    text = text.rstrip() + "\n" + block
    CODEX_TOML.write_text(text, encoding="utf-8")
    return "registered"


def _remove_toml_sections(text: str, sections: list[str]) -> str:
    """Drop the named [section] tables (header line through the line before the next
    table header). Tolerant of array values that contain '[' mid-line."""
    targets = {f"[{s}]" for s in sections}
    out, skipping = [], False
    for line in text.splitlines():
        stripped = line.strip()
        is_header = stripped.startswith("[") and stripped.endswith("]") and "=" not in stripped
        if is_header:
            skipping = stripped in targets
        if not skipping:
            out.append(line)
    return "\n".join(out)


def _register_json(
    path: Path,
    caller: str,
    command: str,
    args: list[str],
    dry: bool,
    ensure_schema=None,
    *,
    include_type: bool = True,
    allow_empty: bool = False,
) -> str:
    if dry:
        return f"would set mcpServers['{MCP_KEY}'] in {path.name}"
    path.parent.mkdir(parents=True, exist_ok=True)
    data = {}
    backed_up = False
    if path.exists():
        raw = path.read_text(encoding="utf-8")
        if allow_empty and not raw.strip():
            # Antigravity can leave its authoritative MCP file at zero bytes. It is
            # safe to initialize that state, but preserve the original first.
            backup_file(path)
            backed_up = True
            data = {}
        else:
            try:
                data = json.loads(raw)
            except Exception as exc:  # noqa: BLE001
                return f"ERROR: {path.name} is not valid JSON ({exc}); left untouched"
    if not backed_up:
        backup_file(path)
    if ensure_schema and "$schema" not in data:
        data["$schema"] = ensure_schema
    servers = data.setdefault("mcpServers", {})
    servers[MCP_KEY] = _mcp_block(caller, command, args, include_type=include_type)
    path.write_text(json.dumps(data, indent=2), encoding="utf-8")
    return "registered"


def register_claude(command: str, args: list[str], dry: bool) -> str:
    if not (CLAUDE_JSON.exists() or which("claude")):
        return "skipped (not installed)"
    if not CLAUDE_JSON.exists() and not dry:
        # don't fabricate a fresh ~/.claude.json; let Claude create it on first run
        return "skipped (~/.claude.json not present yet — run Claude once, then re-install)"
    return _register_json(CLAUDE_JSON, "claude", command, args, dry)


def register_claude_desktop(command: str, args: list[str], dry: bool) -> str:
    # The Claude DESKTOP app (distinct from Claude Code) reads MCP servers from
    # claude_desktop_config.json. Registering lets the desktop app CALL broker tools, so it
    # can PUSH context into the nerve system — closing the gap where a disconnected desktop
    # chat was invisible to every other agent. Caveat (honest): the desktop app still can't
    # be READ on disk like Claude Code/Codex, and only contributes when it proactively
    # records. Only touch the config if the desktop app is actually installed.
    if not claude_desktop_installed():
        return "skipped (not installed)"
    return _register_json(CLAUDE_DESKTOP_CONFIG, "claude_desktop", command, args, dry)


def register_antigravity(command: str, args: list[str], dry: bool) -> str:
    if not (
        antigravity_mcp_path().exists()
        or any(path.parent.exists() for path in ANTIGRAVITY_LEGACY_MCP_CANDIDATES)
        or antigravity_cli()
    ):
        return "skipped (not installed)"
    schema = antigravity_schema()
    outcome = _register_json(
        antigravity_mcp_path(),
        "antigravity",
        command,
        args,
        dry,
        ensure_schema=schema,
        include_type=False,
        allow_empty=True,
    )
    if outcome == "registered":
        cleanup = _cleanup_legacy_antigravity_registrations(False)
        return outcome + (f"; {cleanup}" if cleanup else "")
    if dry:
        cleanup = _cleanup_legacy_antigravity_registrations(True)
        return outcome + (f"; {cleanup}" if cleanup else "")
    return outcome


def register_vscode(command: str, args: list[str], dry: bool) -> str:
    if not (APPDATA / "Code" / "User").exists() and not vscode_cli():
        return "skipped (not installed)"
    if dry:
        return f"would set servers['{MCP_KEY}'] in {VSCODE_MCP.name}"
    VSCODE_MCP.parent.mkdir(parents=True, exist_ok=True)
    data = {}
    if VSCODE_MCP.exists():
        try:
            data = json.loads(VSCODE_MCP.read_text(encoding="utf-8"))
        except Exception as exc:  # noqa: BLE001
            return f"ERROR: {VSCODE_MCP.name} invalid JSON ({exc}); left untouched"
    backup_file(VSCODE_MCP)
    servers = data.setdefault("servers", {})
    servers[MCP_KEY] = {"type": "stdio", "command": command, "args": list(args),
                        "env": {"AGENT_BROKER_CALLER": "vscode"}}
    VSCODE_MCP.write_text(json.dumps(data, indent=2), encoding="utf-8")
    return "registered"


# --- unregister ------------------------------------------------------------
def unregister_codex(dry: bool) -> str:
    if not CODEX_TOML.exists():
        return "nothing to remove"
    if dry:
        return f"would remove [mcp_servers.{CODEX_KEY}] from config.toml"
    backup_file(CODEX_TOML)
    text = _remove_toml_sections(CODEX_TOML.read_text(encoding="utf-8"),
                                 [f"mcp_servers.{CODEX_KEY}", f"mcp_servers.{CODEX_KEY}.env"])
    CODEX_TOML.write_text(text.rstrip() + "\n", encoding="utf-8")
    return "removed"


def _unregister_json(path: Path, key_parent: str, dry: bool) -> str:
    if not path.exists():
        return "nothing to remove"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return "skipped (invalid JSON)"
    if MCP_KEY not in (data.get(key_parent) or {}):
        return "nothing to remove"
    if dry:
        return f"would remove {key_parent}['{MCP_KEY}'] from {path.name}"
    backup_file(path)
    data[key_parent].pop(MCP_KEY, None)
    path.write_text(json.dumps(data, indent=2), encoding="utf-8")
    return "removed"


def _is_recognized_switchboard_entry(entry: object) -> bool:
    """Whether a JSON MCP entry points to a known Switchboard launch shape."""
    if not isinstance(entry, dict):
        return False
    command = str(entry.get("command") or "").strip()
    if not command:
        return False
    command_name = Path(command.replace("\\", "/")).name.lower()
    if command_name == "agent-switchboard.exe" or (
        command_name.startswith("agent-switchboard-") and command_name.endswith(".exe")
    ):
        return True
    args = entry.get("args") or []
    if not isinstance(args, list):
        return False
    python_names = {"python", "python.exe", "python3", "python3.exe", "py", "py.exe"}
    return command_name in python_names and any(
        Path(str(value).replace("\\", "/")).name.lower() == SERVER_NAME.lower()
        for value in args
    )


def _unregister_owned_antigravity_entry(path: Path, dry: bool) -> str:
    """Remove only a recognized Switchboard entry, preserving all unrelated data."""
    if not path.exists():
        return "nothing to remove"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return "skipped (invalid JSON)"
    servers = data.get("mcpServers") or {}
    entry = servers.get(MCP_KEY) if isinstance(servers, dict) else None
    if entry is None:
        return "nothing to remove"
    if not _is_recognized_switchboard_entry(entry):
        return "preserved (unrecognized command)"
    if dry:
        return f"would remove mcpServers['{MCP_KEY}'] from {path.name}"
    backup_file(path)
    servers.pop(MCP_KEY, None)
    path.write_text(json.dumps(data, indent=2), encoding="utf-8")
    return "removed"


def _cleanup_legacy_antigravity_registrations(dry: bool) -> str:
    results = []
    for path in ANTIGRAVITY_LEGACY_MCP_CANDIDATES:
        if not path.exists():
            continue
        outcome = _unregister_owned_antigravity_entry(path, dry)
        if outcome != "nothing to remove":
            results.append(f"{path.parent.parent.name}: {outcome}")
    return "; ".join(results)


def unregister_antigravity(dry: bool) -> str:
    paths = [p for p in [antigravity_mcp_path(), *ANTIGRAVITY_LEGACY_MCP_CANDIDATES] if p.exists()]
    if not paths:
        return "nothing to remove"
    results = []
    for path in paths:
        label = "authoritative" if path == antigravity_mcp_path() else f"legacy {path.parent.parent.name}"
        results.append(f"{label}: {_unregister_owned_antigravity_entry(path, dry)}")
    return "; ".join(results)


# --- config.json -----------------------------------------------------------
def write_config(dry: bool) -> str:
    cfg_path = BROKER_HOME / "config.json"
    desired = {
        "codex_path": resolve_codex_path(),
        "antigravity_path": antigravity_cli() or "",
        "antigravity_cli_path": antigravity_agent_cli() or "",
        "vscode_path": vscode_cli() or "",
        "claude_path": which("claude") or "",
        "claude_model": "fable",
        "gemini_model": "gemini-2.5-pro",
        "app_autopaste": False,
        "app_autosubmit": False,
        "antigravity_cdp_port": 9000,
        "vscode_cdp_port": 9010,
        "antigravity_cdp_autoselect": False,
    }
    if dry:
        return f"would write {cfg_path}"
    BROKER_HOME.mkdir(parents=True, exist_ok=True)
    existing = {}
    if cfg_path.exists():
        try:
            existing = json.loads(cfg_path.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            existing = {}
        backup_file(cfg_path)
    # Only fill in MISSING keys — never overwrite a value the user/GPT already set.
    for k, v in desired.items():
        existing.setdefault(k, v)
    # Fill the executable paths only if currently empty/missing (don't clobber a working path).
    current_codex = str(existing.get("codex_path") or "")
    if not current_codex or not Path(current_codex).exists():
        resolved_codex = resolve_codex_path()
        if resolved_codex:
            existing["codex_path"] = resolved_codex
    resolved_antigravity_agent_cli = antigravity_agent_cli() or ""
    current_antigravity_agent_cli = str(existing.get("antigravity_cli_path") or "")
    if resolved_antigravity_agent_cli and (
        not current_antigravity_agent_cli or not Path(current_antigravity_agent_cli).exists()
    ):
        existing["antigravity_cli_path"] = resolved_antigravity_agent_cli
    resolved_antigravity = antigravity_cli() or ""
    current_antigravity = str(existing.get("antigravity_path") or "")
    if (
        resolved_antigravity
        and (
            not current_antigravity
            or not Path(current_antigravity).exists()
            or ("Antigravity IDE" in resolved_antigravity and "Antigravity IDE" not in current_antigravity)
        )
    ):
        existing["antigravity_path"] = resolved_antigravity
    resolved_vscode = vscode_cli() or ""
    current_vscode = str(existing.get("vscode_path") or "")
    if resolved_vscode and (not current_vscode or not Path(current_vscode).exists()):
        existing["vscode_path"] = resolved_vscode
    if not existing.get("claude_path"):
        existing["claude_path"] = which("claude") or ""
    cfg_path.write_text(json.dumps(existing, indent=2), encoding="utf-8")
    return "written"


# --- bridge extension ------------------------------------------------------
def _vsix_version_key(p: Path) -> tuple:
    """Sort key from a trailing semver in the filename (e.g. ...-0.5.0.vsix),
    falling back to mtime so a build without a version still resolves."""
    m = re.search(r"(\d+)\.(\d+)\.(\d+)", p.stem)
    version = tuple(int(x) for x in m.groups()) if m else (0, 0, 0)
    try:
        mtime = p.stat().st_mtime
    except OSError:
        mtime = 0.0
    return (version, mtime)


def latest_vsix() -> Path | None:
    """Find the newest bridge VSIX. Searches the frozen bundle, the source tree, and
    BROKER_HOME RECURSIVELY (the VSIX lives in extensions/antigravity-agent-broker-bridge/),
    and picks the highest version — the old non-recursive top-level glob missed it."""
    found: dict[Path, Path] = {}
    for base in (BUNDLE_DIR, SETUP_DIR, BROKER_HOME):
        ext_dir = base / "extensions"
        if not ext_dir.exists():
            continue
        for p in ext_dir.rglob("*.vsix"):
            found[p.resolve()] = p
    if not found:
        return None
    return sorted(found.values(), key=_vsix_version_key)[-1]


BRIDGE_EXTENSION_ID = "futureisinpast.antigravity-agent-broker-bridge"
# Earlier builds published the bridge under the "local" publisher; the host
# treats that as a separate extension, so both loaded and the old one failed on duplicate command ids.
LEGACY_BRIDGE_EXTENSION_IDS = ("local.antigravity-agent-broker-bridge",)


def _host_cli(host_cli: str) -> str | None:
    if host_cli == "antigravity":
        return antigravity_cli()
    if host_cli == "code":
        return vscode_cli()
    return which(host_cli)


def durable_vsix() -> Path | None:
    """Return a VSIX path that outlives this process. When frozen, the bundled VSIX
    lives in the temp _MEIPASS dir, so copy it into BROKER_HOME/extensions first so
    re-install/uninstall and later inspection still work."""
    vsix = latest_vsix()
    if not vsix:
        return None
    try:
        is_temp = str(vsix).startswith(str(BUNDLE_DIR)) and FROZEN
    except Exception:  # noqa: BLE001
        is_temp = FROZEN
    if not is_temp:
        return vsix
    dest_dir = BROKER_HOME / "extensions"
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = dest_dir / vsix.name
    try:
        shutil.copy2(vsix, dest)
        return dest
    except Exception:  # noqa: BLE001
        return vsix


def _uninstall_extension(cli: str, ext_id: str) -> str:
    proc = subprocess.run(
        [cli, "--uninstall-extension", ext_id],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
        creationflags=WINDOWS_NO_WINDOW,
    )
    if "not installed" in (proc.stdout + proc.stderr).lower():
        return "not installed"
    return f"uninstalled {ext_id}"


def remove_legacy_bridges(cli: str, dry: bool) -> list[str]:
    """Uninstall earlier publisher variants of the bridge extension."""
    out: list[str] = []
    for ext_id in LEGACY_BRIDGE_EXTENSION_IDS:
        if dry:
            out.append(f"would run {cli} --uninstall-extension {ext_id}")
        else:
            try:
                res = _uninstall_extension(cli, ext_id)
                if res != "not installed":
                    out.append(f"removed legacy {ext_id}")
            except Exception as exc:  # noqa: BLE001
                out.append(f"legacy {ext_id}: ERROR: {exc}")
    return out


def install_bridge(host_cli: str, dry: bool) -> str:
    cli = _host_cli(host_cli)
    vsix = durable_vsix()
    if not cli:
        return f"skipped ({host_cli} CLI not found)"
    if not vsix:
        return "skipped (no .vsix found)"
    if dry:
        return "; ".join([*remove_legacy_bridges(cli, True), f"would run {cli} --install-extension {vsix.name}"])
    legacy = remove_legacy_bridges(cli, False)
    try:
        subprocess.run([cli, "--install-extension", str(vsix), "--force"],
                       capture_output=True, text=True, timeout=120, check=False,
                       creationflags=WINDOWS_NO_WINDOW)
        return "; ".join([*legacy, f"installed {vsix.name}"])
    except Exception as exc:  # noqa: BLE001
        return f"ERROR: {exc}"


def uninstall_bridge(host_cli: str, dry: bool) -> str:
    cli = _host_cli(host_cli)
    if not cli:
        return f"skipped ({host_cli} CLI not found)"
    if dry:
        return "; ".join([f"would run {cli} --uninstall-extension {BRIDGE_EXTENSION_ID}", *remove_legacy_bridges(cli, True)])
    try:
        result = _uninstall_extension(cli, BRIDGE_EXTENSION_ID)
    except Exception as exc:  # noqa: BLE001
        return f"ERROR: {exc}"
    return "; ".join([result, *remove_legacy_bridges(cli, False)])


# --- installer-managed hierarchy ------------------------------------------
def _codex_models_data(codex: str) -> dict:
    proc = subprocess.run(
        [codex, "debug", "models"],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=25,
        check=False,
        creationflags=WINDOWS_NO_WINDOW,
    )
    return json.loads(proc.stdout) if proc.returncode == 0 and proc.stdout else {}


def _common_codex_data() -> dict | None:
    """Models every Codex app in use lists, or None when not applicable."""
    if os.environ.get("AGENT_BROKER_MODEL_DISCOVERY") == "0":
        return None
    try:
        hosts = cli_copies.codex_host_copies()
        if not hosts:
            return None

        def fetch(path: str):
            data = _codex_models_data(path)
            return data.get("models") if isinstance(data, dict) else None

        models = cli_copies.common_models(cli_copies.codex_copies(BROKER_HOME, hosts, fetch))
    except Exception:  # noqa: BLE001
        return None
    return {"models": models} if models else None


def _discover_hierarchy_roles() -> tuple[dict, dict]:
    codex_roles = {"frontier": None, "workhorse": None, "reader": None}
    codex = resolve_codex_path()
    common = _common_codex_data()
    if codex or common:
        try:
            data = common if common else _codex_models_data(codex)
            selected = model_roles.select_codex_roles(model_roles.seed_codex_frontier(data))
            codex_roles = {
                "frontier": selected.frontier,
                "workhorse": selected.workhorse,
                "reader": selected.reader,
            }
        except Exception:  # noqa: BLE001
            pass
    return codex_roles, model_roles.select_claude_roles()


def _routing_hook_command_prefix() -> str:
    if FROZEN:
        argv = [str(frozen_broker_exe()), "routing-hook"]
    else:
        entry = find_asset("agent_broker_entry.py") or (SETUP_DIR / "agent_broker_entry.py")
        argv = [python_command(), str(entry), "routing-hook"]
    return subprocess.list2cmdline(argv) if os.name == "nt" else shlex.join(argv)


def refresh_hierarchy(dry: bool = False, silent: bool = False) -> dict[str, str]:
    codex_roles, claude_roles = _discover_hierarchy_roles()
    backup = lambda path: backup_file(path, quiet=silent)
    return hierarchy_install.refresh(
        hierarchy_install.HierarchyPaths(HOME, BROKER_HOME),
        codex_roles,
        claude_roles,
        _routing_hook_command_prefix(),
        backup,
        dry,
    )


def uninstall_hierarchy(dry: bool = False) -> dict[str, str]:
    return hierarchy_install.uninstall(
        hierarchy_install.HierarchyPaths(HOME, BROKER_HOME), backup_file, dry
    )


# --- Project Atlas Start Menu shortcuts -------------------------------------
def _atlas_shortcut_folder() -> Path:
    import ctypes

    # CSIDL_PROGRAMS, current user and current location (including redirection).
    programs = ctypes.create_unicode_buffer(260)
    if ctypes.windll.shell32.SHGetFolderPathW(None, 2, None, 0, programs) != 0:
        raise OSError("Could not find the current user's Start Menu Programs folder")
    return Path(programs.value) / "Agent Switchboard"


def _valid_atlas_link_name(name: str) -> bool:
    return (
        name.endswith(" Project.lnk")
        and not re.search(r'[<>:"/\\|?*\x00-\x1f]', name)
        and not PureWindowsPath(name).is_reserved()
    )


def _atlas_shortcut_projects() -> dict[Path, str]:
    registry = project_atlas_registry.load_registry()
    projects = {}
    names = set()
    for project_id, entry in registry.items():
        if not isinstance(entry, dict) or "atlas" not in entry:
            continue
        display = entry["atlas"]["display_name"].strip()
        name = f"{display} Project.lnk"
        if display in {".", ".."} or not _valid_atlas_link_name(name):
            raise ValueError(f"Atlas display name cannot be used for a Windows shortcut: {display!r}")
        if name.casefold() in names:
            raise ValueError(f"More than one Atlas uses the shortcut name {name!r}")
        names.add(name.casefold())
        projects[Path(name)] = project_id
    return projects


def _write_atlas_link(path: Path, target: Path, arguments: str) -> None:
    # The command is fixed. Windows paths and arguments pass as data, including
    # spaces, quotes and Unicode, without PowerShell interpreting them.
    script = (
        "$ErrorActionPreference = 'Stop'; "
        "$shell = New-Object -ComObject WScript.Shell; "
        "$link = $shell.CreateShortcut($env:SWITCHBOARD_LINK_PATH); "
        "$link.TargetPath = $env:SWITCHBOARD_LINK_TARGET; "
        "$link.Arguments = $env:SWITCHBOARD_LINK_ARGS; "
        "$link.Save()"
    )
    subprocess.run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script],
        env={**os.environ, "SWITCHBOARD_LINK_PATH": str(path),
             "SWITCHBOARD_LINK_TARGET": str(target), "SWITCHBOARD_LINK_ARGS": arguments},
        stdin=subprocess.DEVNULL, capture_output=True, text=True, errors="replace",
        check=True, timeout=15, creationflags=WINDOWS_NO_WINDOW,
    )


def _atlas_link_digest(path: Path) -> str | None:
    try:
        if not stat.S_ISREG(path.lstat().st_mode):
            return ""  # An existing entry we do not own.
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except FileNotFoundError:
        return None


def _read_atlas_shortcut_manifest(path: Path) -> dict[Path, list[str]]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    if not isinstance(data, dict) or any(
        not _valid_atlas_link_name(name) or not isinstance(digests, list)
        or not digests or not all(isinstance(d, str) and re.fullmatch(r"[0-9a-f]{64}", d) for d in digests)
        for name, digests in data.items()
    ):
        raise ValueError("Invalid Atlas shortcut manifest")
    return {Path(name): digests for name, digests in data.items()}


def _save_atlas_shortcut_manifest(path: Path, owned: dict[Path, list[str]]) -> None:
    atomic_write_text(path, json.dumps({name.name: digests for name, digests in owned.items()}, indent=2) + "\n")


def sync_atlas_shortcuts(dry: bool, *, uninstall: bool = False) -> str:
    if os.name != "nt":
        return "skipped (Windows only)"
    manifest = BROKER_HOME / "atlas-shortcuts.json"
    try:
        projects = {} if uninstall else _atlas_shortcut_projects()
        if not projects and not manifest.exists():
            return "none"
        if dry:
            count = len(_read_atlas_shortcut_manifest(manifest))
            return f"would remove up to {count}" if uninstall else f"would sync {len(projects)}"

        with FileLock(manifest.with_suffix(".lock")):
            owned = _read_atlas_shortcut_manifest(manifest)
            folder = _atlas_shortcut_folder()
            if folder.exists() and folder.lstat().st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                raise OSError("The Agent Switchboard Start Menu folder is a reparse point")
            removed = 0
            for name in owned.keys() - projects.keys():
                link = folder / name
                if _atlas_link_digest(link) in owned[name]:
                    link.unlink(missing_ok=True)
                    removed += 1
                del owned[name]

            installed = 0
            conflicts = []
            if projects:
                if FROZEN:
                    target = frozen_broker_exe().absolute()
                    prefix = []
                else:
                    target = Path(sys.executable).absolute()
                    prefix = [str(SETUP_DIR / "agent_broker_entry.py")]
                folder.mkdir(parents=True, exist_ok=True)
                for name, project_id in projects.items():
                    link = folder / name
                    old_digest = _atlas_link_digest(link)
                    if old_digest is not None and old_digest not in owned.get(name, []):
                        conflicts.append(name.name)
                        continue
                    command = [*prefix, "atlas", "open"]
                    if project_id.startswith("-"):
                        command.append("--")
                    args = subprocess.list2cmdline([*command, project_id])
                    with tempfile.TemporaryDirectory(dir=folder) as staging:
                        staged = Path(staging) / name
                        _write_atlas_link(staged, target, args)
                        new_digest = _atlas_link_digest(staged)
                        if not new_digest:
                            raise OSError("PowerShell did not create an Atlas shortcut")
                        # Track both versions before publishing so cleanup works even
                        # if setup is interrupted between the manifest and link writes.
                        owned[name] = [old_digest, new_digest] if old_digest else [new_digest]
                        _save_atlas_shortcut_manifest(manifest, owned)
                        if _atlas_link_digest(link) != old_digest:
                            conflicts.append(name.name)
                            continue
                        if old_digest is None:
                            staged.rename(link)  # On Windows this refuses an existing destination.
                        else:
                            staged.replace(link)
                        owned[name] = [new_digest]
                        installed += 1
            if owned:
                _save_atlas_shortcut_manifest(manifest, owned)
            else:
                manifest.unlink(missing_ok=True)
            if conflicts:
                return "ERROR: shortcut name already in use: " + ", ".join(conflicts)
            return f"removed {removed}" if uninstall else f"installed or updated {installed}, removed {removed}"
    except subprocess.CalledProcessError as exc:
        return f"ERROR creating Atlas shortcuts: {(exc.stderr or str(exc)).strip()}"
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        return f"ERROR managing Atlas shortcuts: {exc}"


# --- high-level actions ----------------------------------------------------
def show_detected() -> None:
    """Print the per-host detected/installed state. Shared by Status and the top of Install
    so picking Install shows what's already on the machine before it changes anything."""
    head("Detected agents")
    for key, h in detect().items():
        mark = "[x]" if h["present"] else "[ ]"
        cli = h["cli"] or "-"
        cfg = "config found" if h["config"] else "no config"
        print(f"  {mark} {h['label']:<14} cli={cli!s:<8} {cfg}")


def do_status() -> None:
    show_detected()
    head("Broker")
    cmd, cargs = broker_command()
    info(f"command: {' '.join([cmd, *cargs])}")
    info("mode:    " + ("self-contained exe (serve)" if FROZEN else "python script"))
    info(f"home:    {BROKER_HOME}")
    info(f"version: {BROKER_VERSION}")
    vsix = latest_vsix()
    info(f"bridge:  {vsix.name if vsix else 'no .vsix found (build it: see build-release.ps1)'}")
    show_registration_health()


def show_registration_health() -> bool:
    """Print what each host will actually LAUNCH as the MCP server, and whether that
    binary is the current build. Returns True when every host is healthy.

    Three distinct versions matter and only two are visible here:
      - configured-path version : what the registered command reports (probed below)
      - on-disk canonical version : this build, BROKER_VERSION
      - LIVE process version : provable only from an MCP response (_meta.switchboard)
    A host that is healthy here can still be SERVING an old process until reloaded."""
    head("MCP registration")
    rows = registration_report()
    healthy = True
    if not rows:
        info("no host has the broker registered yet — run: install")
    for row in rows:
        version = row["version"] or "unknown (python/source registration)"
        mark = "[ok]" if row["healthy"] else "[!!]"
        print(f"  {mark} {row['label']:<16} {Path(row['registered']).name}  reports {version}")
        if not row["healthy"]:
            healthy = False

    # An installed host with NO registration used to print nothing at all, so a
    # broken install and a clean one looked identical.
    for row in missing_registrations():
        healthy = False
        print(f"  [!!] {row['label']:<16} installed but NOT registered — run: install")

    # Roaming profile configs are historical only. Show them beside the selected
    # Gemini-home config without treating a legacy registration as healthy.
    profiles = antigravity_profile_report()
    if len(profiles) > 1:
        print("  [--] Antigravity authoritative and legacy MCP locations:")
        for profile in profiles:
            marker = "<- authoritative" if profile["authoritative"] else "   (legacy diagnostic only)"
            state = "registered" if profile["registered"] else "no broker entry"
            print(f"         {profile['directory']}  [{state}] {marker}")
        if not any(p["selected"] and p["registered"] for p in profiles):
            healthy = False
            print("  [!!] the authoritative Gemini-home config carries no broker entry — run: install")
    if not healthy:
        info("")
        info(f"UNHEALTHY: a host is registered to a binary that is not this build ({BROKER_VERSION}).")
        info("Every server-side capability (tool schemas, package envelopes, validation)")
        info("comes from the REGISTERED binary, not from the hooks. Fix with:")
        info("    agent-switchboard.exe hierarchy      (re-points stale registrations)")
        info("then FULLY RELOAD the IDE/CLI windows so the old server process exits.")
    else:
        info("")
        info("All registered commands are this build. A running window still serves the")
        info("process it started with — reload windows after an upgrade to be certain.")
    return healthy


def do_refresh_hierarchy(dry: bool) -> bool:
    """Refresh the durable exe, global hierarchy assets, and STALE registrations.

    This avoids re-registering hosts that are already on the canonical command and
    never touches the bridge extension, so it stays safe while IDE windows are open.
    It does repair a host pinned to an OLD binary: leaving that alone was how a
    1.0.25 MCP server survived every upgrade while the hooks ran the new build.
    """
    head("Hierarchy refresh" + (" (dry-run)" if dry else ""))
    results = {}
    self_install = install_self_if_frozen(dry)
    if self_install:
        results["Broker exe"] = self_install
        if self_install.startswith("ERROR") and not dry:
            for key, value in results.items():
                print(f"  {key:<24} : {value}")
            return False
    repairs = repair_registrations(dry)
    results.update(repairs)
    results.update(refresh_hierarchy(dry=dry))
    for key, value in results.items():
        print(f"  {key:<24} : {value}")
    if repairs and not dry:
        info("")
        info("A stale MCP registration was re-pointed. FULLY RELOAD the affected IDE/CLI")
        info("windows: a running host keeps serving the process it launched at startup.")
    return not any(str(value).startswith("ERROR") for value in results.values())


def do_install(dry: bool, debug_port: bool) -> bool:
    head("Install" + (" (dry-run)" if dry else ""))
    # Show what's already detected/installed BEFORE changing anything, so the user can
    # see the current per-host state up front (then we proceed with the install).
    show_detected()
    if not require_ide_windows_closed("install or repair", dry):
        return False
    # In source/Python mode the agents run the .py, so it must exist. When frozen, the
    # exe serves itself (`<exe> serve`), so there is no .py to find.
    if not FROZEN and not server_path().exists():
        info(f"ERROR: {SERVER_NAME} was not found next to setup or in {BROKER_HOME}. Aborting.")
        return False
    self_install = install_self_if_frozen(dry)
    if self_install and self_install.startswith("ERROR") and not dry:
        info(self_install)
        info("Aborting: the broker exe could not be installed. Close any running agents "
             "(Codex/Claude) using the broker, then re-run. Nothing else was changed.")
        return False
    command, cargs = broker_command()
    info("broker: " + " ".join([command, *cargs]) + (" (self-contained exe)" if FROZEN else ""))
    print()
    results = {}
    if self_install:
        results["Broker exe"] = self_install
    results.update({
        "Codex MCP": register_codex(command, cargs, dry),
        "Claude MCP": register_claude(command, cargs, dry),
        "Claude Desktop MCP": register_claude_desktop(command, cargs, dry),
        "Antigravity MCP": register_antigravity(command, cargs, dry),
        "VS Code MCP": register_vscode(command, cargs, dry),
        "Antigravity bridge": install_bridge("antigravity", dry),
        "VS Code bridge": install_bridge("code", dry),
        "config.json": write_config(dry),
    })
    results.update(refresh_hierarchy(dry=dry))
    shortcuts = results["Atlas shortcuts"] = sync_atlas_shortcuts(dry)
    shortcuts_ok = not shortcuts.startswith("ERROR")
    if debug_port:
        results["Antigravity debug port"] = setup_debug_port(dry)
    for k, v in results.items():
        print(f"  {k:<22} : {v}")
    if not dry and shortcuts_ok:
        print("\n  Done. Restart the agents you use so they pick up the broker.")
        if debug_port:
            print("  For automated Antigravity selection, relaunch Antigravity from its shortcut (opens the debug port).")
    return shortcuts_ok


def do_uninstall(dry: bool, remove_data: bool) -> bool:
    head("Uninstall" + (" (dry-run)" if dry else ""))
    if not require_ide_windows_closed("uninstall", dry):
        return False
    results = {
        "Codex MCP": unregister_codex(dry),
        "Claude MCP": _unregister_json(CLAUDE_JSON, "mcpServers", dry),
        "Claude Desktop MCP": _unregister_json(CLAUDE_DESKTOP_CONFIG, "mcpServers", dry),
        "Antigravity MCP": unregister_antigravity(dry),
        "VS Code MCP": _unregister_json(VSCODE_MCP, "servers", dry),
        "Antigravity bridge": uninstall_bridge("antigravity", dry),
        "VS Code bridge": uninstall_bridge("code", dry),
    }
    results.update(uninstall_hierarchy(dry=dry))
    shortcuts = results["Atlas shortcuts"] = sync_atlas_shortcuts(dry, uninstall=True)
    shortcuts_ok = not shortcuts.startswith("ERROR")
    # Roll back the durable self-contained exe copy (best effort; can't delete the
    # currently-running exe on Windows, so note that case).
    exe = frozen_broker_exe()
    if exe.exists():
        if dry:
            results["Broker exe"] = f"would remove {exe}"
        else:
            try:
                running = Path(sys.executable).resolve() == exe.resolve()
            except Exception:  # noqa: BLE001
                running = False
            if running:
                results["Broker exe"] = f"left in place (in use): {exe}"
            else:
                try:
                    exe.unlink()
                    results["Broker exe"] = f"removed {exe}"
                except Exception as ex:  # noqa: BLE001
                    results["Broker exe"] = f"ERROR: {ex}"
    if remove_data and not shortcuts_ok:
        results["data"] = f"kept so Atlas shortcut cleanup can be retried ({BROKER_HOME})"
    elif remove_data and not dry:
        moved = BROKER_HOME.with_name(".agent-broker-removed-" + time.strftime("%Y%m%d-%H%M%S"))
        try:
            shutil.move(str(BROKER_HOME), str(moved))
            results["data"] = f"moved to {moved}"
        except Exception as exc:  # noqa: BLE001
            results["data"] = f"ERROR: {exc}"
    elif remove_data:
        results["data"] = f"would move {BROKER_HOME} aside"
    else:
        results["data"] = f"kept ({BROKER_HOME})"
    for k, v in results.items():
        print(f"  {k:<18} : {v}")
    info("Note: reopen Antigravity/VS Code so the removed bridge extension unloads.")
    info("To strip the Antigravity --remote-debugging-port flag, run uninstall-agent-broker.ps1")
    info("(it restores the patched shortcuts).")
    return shortcuts_ok


def setup_debug_port(dry: bool) -> str:
    enable = find_asset("enable-antigravity-debug-shortcuts.ps1")
    wrapper = find_asset("start-antigravity-debug.ps1")
    if not enable or not wrapper:
        return "skipped (helper script missing)"
    if dry:
        return "would patch Antigravity shortcuts with --remote-debugging-port=9000 (scripts -> ~/.agent-broker)"
    ps = shutil.which("powershell") or shutil.which("pwsh")
    if not ps:
        return "skipped (PowerShell not found)"
    # CRITICAL: the patched shortcut launches `powershell -File <dir>\start-antigravity-debug.ps1`,
    # where <dir> is wherever enable-...ps1 runs from ($PSScriptRoot). When frozen, find_asset
    # returns the PyInstaller TEMP bundle, which is DELETED when the installer exits — leaving the
    # Antigravity shortcut pointing at a vanished script, so Antigravity won't launch. Copy BOTH
    # scripts to a DURABLE location (BROKER_HOME) and run the durable copy, so the shortcut
    # references a path that persists.
    try:
        BROKER_HOME.mkdir(parents=True, exist_ok=True)
        durable_enable = BROKER_HOME / "enable-antigravity-debug-shortcuts.ps1"
        shutil.copy2(enable, durable_enable)
        shutil.copy2(wrapper, BROKER_HOME / "start-antigravity-debug.ps1")
    except Exception as exc:  # noqa: BLE001
        return f"ERROR copying debug scripts to {BROKER_HOME}: {exc}"
    try:
        subprocess.run([ps, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(durable_enable)],
                       capture_output=True, text=True, timeout=60, check=False,
                       creationflags=WINDOWS_NO_WINDOW)
        return "patched shortcuts (port 9000); debug scripts installed to ~/.agent-broker"
    except Exception as exc:  # noqa: BLE001
        return f"ERROR: {exc}"


# --- interactive menu ------------------------------------------------------
def menu() -> int:
    while True:
        print("\n" + "=" * 44)
        print("  Agent Switchboard - setup")
        print("=" * 44)
        print("  1) Install / repair")
        print("  2) Preview install (dry-run)")
        print("  3) Uninstall (keep my data)")
        print("  4) Uninstall + remove all data")
        print("  5) Status (what's detected)")
        print("  0) Quit")
        try:
            choice = input("\n  Choose: ").strip()
        except (EOFError, KeyboardInterrupt):
            return 0
        if choice == "1":
            do_install(dry=False, debug_port=False)
        elif choice == "2":
            do_install(dry=True, debug_port=False)
        elif choice == "3":
            do_uninstall(dry=False, remove_data=False)
        elif choice == "4":
            if input("  Type REMOVE to confirm deleting broker data: ").strip() == "REMOVE":
                do_uninstall(dry=False, remove_data=True)
            else:
                info("cancelled")
        elif choice == "5":
            do_status()
        elif choice == "0":
            return 0
        else:
            info("unknown choice")


def main(argv: list[str]) -> int:
    if not argv:
        return menu()
    cmd = argv[0]
    flags = set(argv[1:])
    dry = "--dry-run" in flags
    if cmd == "status":
        do_status()
    elif cmd == "install":
        return 0 if do_install(dry=dry, debug_port="--debug-port" in flags) else 1
    elif cmd in {"hierarchy", "refresh-hierarchy"}:
        return 0 if do_refresh_hierarchy(dry=dry) else 1
    elif cmd == "uninstall":
        return 0 if do_uninstall(dry=dry, remove_data="--remove-data" in flags) else 1
    else:
        print(__doc__)
        return 2
    return 0


if __name__ == "__main__":
    if sys.version_info < (3, 10):
        print(
            f"Agent Switchboard setup requires Python 3.10+ (found {sys.version.split()[0]}). "
            "Install a newer Python and re-run."
        )
        raise SystemExit(1)
    raise SystemExit(main(sys.argv[1:]))
