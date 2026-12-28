#!/usr/bin/env python3
"""Single entry point for the self-contained agent-switchboard.exe (PyInstaller).

The one binary is dual-mode so a GitHub user needs no Python at all:

  agent-switchboard.exe                 -> interactive install / uninstall menu (setup.py)
  agent-switchboard.exe install ...     -> setup subcommands (install/uninstall/status)
  agent-switchboard.exe uninstall ...   -> rollback everything this tool changed
  agent-switchboard.exe serve           -> run the MCP server over stdio (what agents launch)
  agent-switchboard.exe doctor [--json] -> read-only capability report for this machine
  agent-switchboard.exe bridge <args>   -> broker CLI used by the bridge extension
  agent-switchboard.exe --version       -> print the packaged release version
  agent-switchboard.exe routing-override -> register a package-specific gate override [--budget N]
  agent-switchboard.exe routing-report  -> summarize a session's routing lanes
  agent-switchboard.exe code-graph-usage [--days N] -> summarize code_graph usage events
  agent-switchboard.exe canary flash    -> live read-only Flash dispatch + receipt
  agent-switchboard.exe gate-harness    -> deterministic proof the gate enforces
  agent-switchboard.exe setup <export|import|push> -> transfer an encrypted local setup
  agent-switchboard.exe rules <list|show|confirm|supersede|retire|import-memory> -> manage local owner rules
  agent-switchboard.exe dashboard [--port N] [--no-browser] [--hidden] -> open the local owner settings dashboard
  agent-switchboard.exe settings show -> print configured owner settings as JSON
  agent-switchboard.exe atlas list [--json] -> list registered local project atlases
  agent-switchboard.exe atlas open <project> -> refresh and open the local project atlas
  agent-switchboard.exe atlas refresh <project> -> refresh one local project atlas and print its URL
  agent-switchboard.exe atlas refresh --all -> refresh every registered local atlas
  agent-switchboard.exe atlas profile apply <profile.json> [--replace] [--dry-run] -> merge or replace a local atlas profile
  agent-switchboard.exe atlas source remove <project> <source-id> [--dry-run] -> remove a source from a project's atlas
  agent-switchboard.exe atlas correct <project> <claim-id> --state <workflow_state> --reason <text> [--verify] -> supersede a claim as owner

`broker_command()` in setup.py registers `<this-exe> serve` with every host, so the
exact same binary that installs the broker is also the broker server.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from typing import Any

SERVE_ALIASES = {"serve", "server", "mcp", "--serve", "stdio"}
VERSION_ALIASES = {"version", "--version", "-v"}
WORKER_RUN_MODES = {
    "run-codex-request",
    "run-claude-request",
    "run-flash-request",
    "run-decision-evaluator",
    "run-gemini-consult",
}
BACKGROUND_ALIASES = SERVE_ALIASES | {"bridge", "routing-hook"} | WORKER_RUN_MODES


def _hide_private_console_for_background_mode(command: str) -> bool:
    """Hide a console created only for a frozen background broker process.

    A console-subsystem PyInstaller executable is required for MCP stdio, but a GUI
    host may launch it without Windows' hidden-process flag.  Hide only when this is
    a background command and the console is private to this process; never hide a
    user's existing PowerShell/cmd window shared with the broker.
    """
    normalized = str(command or "").strip().lower()
    if os.name != "nt" or not getattr(sys, "frozen", False) or normalized not in BACKGROUND_ALIASES:
        return False
    try:
        import ctypes

        kernel32 = ctypes.windll.kernel32
        hwnd = kernel32.GetConsoleWindow()
        if not hwnd:
            return False
        process_ids = (ctypes.c_ulong * 2)()
        attached = int(kernel32.GetConsoleProcessList(process_ids, len(process_ids)))
        if attached > 1:
            return False
        return bool(ctypes.windll.user32.ShowWindow(hwnd, 0))
    except Exception:  # noqa: BLE001
        return False


def _popen(argv: list[str], **kwargs: Any) -> Any:
    return subprocess.Popen(argv, **kwargs)


def _log_hidden_launch(message: str) -> None:
    try:
        import dashboard_server

        dashboard_server._append_launch_log(None, message)
    except Exception:  # noqa: BLE001
        pass


def _launch_hidden_dashboard(args: list[str]) -> int:
    _log_hidden_launch("launcher start")
    if os.environ.get("AGENT_BROKER_CHILD") == "1":
        _log_hidden_launch("guard refused: AGENT_BROKER_CHILD=1")
        print(
            "dashboard needs an interactive terminal; run it yourself",
            file=sys.stderr,
        )
        return 2
    forwarded = [arg for arg in args if arg != "--hidden"]
    if os.name != "nt":
        import dashboard_server
        return dashboard_server.main(forwarded)
    if getattr(sys, "frozen", False):
        cmd = [sys.executable, "dashboard", *forwarded]
    else:
        cmd = [sys.executable, str(Path(__file__).resolve()), "dashboard", *forwarded]
    create_new_console = getattr(subprocess, "CREATE_NEW_CONSOLE", 0x00000010)
    create_new_group = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
    startf_useshowwindow = getattr(subprocess, "STARTF_USESHOWWINDOW", 0x00000001)
    sw_hide = getattr(subprocess, "SW_HIDE", 0)
    startupinfo_cls = getattr(subprocess, "STARTUPINFO", None)
    if startupinfo_cls is not None:
        startupinfo = startupinfo_cls()
        startupinfo.dwFlags |= startf_useshowwindow
        startupinfo.wShowWindow = sw_hide
    else:
        from types import SimpleNamespace
        startupinfo = SimpleNamespace(dwFlags=startf_useshowwindow, wShowWindow=sw_hide)
    env = dict(os.environ)
    env["PYINSTALLER_RESET_ENVIRONMENT"] = "1"
    env["AGENT_BROKER_DASHBOARD_HIDDEN"] = "1"
    try:
        proc = _popen(
            cmd,
            creationflags=create_new_console | create_new_group,
            startupinfo=startupinfo,
            env=env,
        )
    except Exception as exc:
        _log_hidden_launch(f"spawn error: {type(exc).__name__}")
        raise
    pid = getattr(proc, "pid", None)
    pid_str = str(pid) if isinstance(pid, int) and not isinstance(pid, bool) else "unknown"
    _log_hidden_launch(f"child spawned (pid={pid_str})")
    return 0


def run() -> int:
    first = sys.argv[1].lower() if len(sys.argv) > 1 else ""
    _hide_private_console_for_background_mode(first)
    if first in VERSION_ALIASES:
        from switchboard_version import BROKER_VERSION
        print(f"Agent Switchboard {BROKER_VERSION}")
        return 0
    if first == "setup":
        import setup_sync
        return setup_sync.main(sys.argv[2:])
    if first == "rules":
        import owner_rules
        return owner_rules.main(sys.argv[2:])
    if first == "dashboard":
        if "--hidden" in sys.argv[2:]:
            return _launch_hidden_dashboard(sys.argv[2:])
        import dashboard_server
        return dashboard_server.main(sys.argv[2:])
    if first == "settings":
        import dashboard_server
        return dashboard_server.settings_main(sys.argv[2:])
    if first in SERVE_ALIASES | {"doctor", "debate", "bridge"}:
        import setup_sync
        try:
            setup_sync.load_setting_defaults()
        except Exception as exc:  # fail open: restored settings must never block server start
            print(f"Agent Switchboard setup settings: {exc}", file=sys.stderr)
    if first == "routing-override":
        import routing_gate
        return routing_gate.routing_override_cli(sys.argv[2:])
    if first == "routing-report":
        import routing_gate
        return routing_gate.routing_report_cli(sys.argv[2:])
    if first == "code-graph-usage":
        import routing_gate
        return routing_gate.code_graph_usage_cli(sys.argv[2:])
    if first == "atlas":
        import project_atlas
        is_child = os.environ.get("AGENT_BROKER_CHILD") == "1"
        opener = None if is_child else project_atlas.open_in_default_browser
        return project_atlas.main(sys.argv[2:], opener=opener, allow_owner=not is_child)
    if first == "tidy":
        import broker_layout
        return broker_layout.tidy_cli(sys.argv[2:])
    if first == "routing-hook":
        import routing_gate
        return routing_gate.main(sys.argv[2:])
    if first == "canary":
        import switchboard_canary
        return switchboard_canary.main(sys.argv[2:])
    if first == "gate-harness":
        import switchboard_canary
        return switchboard_canary.gate_harness(sys.argv[2:])
    if first in SERVE_ALIASES:
        import setup
        if os.environ.get("AGENT_BROKER_DIAGNOSTIC_PROBE") != "1":
            try:
                hierarchy = setup.refresh_hierarchy(silent=True)
                errors = [f"{name}: {result}" for name, result in hierarchy.items() if result.startswith("ERROR")]
                if errors:
                    print("Agent Switchboard hierarchy refresh: " + "; ".join(errors), file=sys.stderr)
            except Exception as exc:  # noqa: BLE001
                print(f"Agent Switchboard hierarchy refresh failed open: {exc}", file=sys.stderr)
        import agent_broker_mcp as broker
        # Enter the MCP stdio loop: the server keys off argv, so present it with none.
        sys.argv = [sys.argv[0]]
        return broker.main()
    if first in ("doctor", "debate"):
        import agent_broker_mcp as broker
        # Map `agent-broker doctor|debate [args]` onto the broker's `bridge` path.
        sys.argv = [sys.argv[0], "bridge", *sys.argv[1:]]
        return broker.main()
    if first == "bridge":
        import agent_broker_mcp as broker
        # broker.main() dispatches "bridge <subcommand>" from sys.argv as-is.
        return broker.main()
    import setup
    return setup.main(sys.argv[1:])


if __name__ == "__main__":
    raise SystemExit(run())
