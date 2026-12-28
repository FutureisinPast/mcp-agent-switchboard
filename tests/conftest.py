"""Suite-wide safety net: no test may spawn a real Flash (agy) worker.

route_agent_task now defaults Flash research/implementation packages to a detached
worker (WP-SB10). A test that routes such a package without mocking would otherwise
launch a real `run-flash-request` process and, through it, a real agy. Tests that
exercise the worker start (tests/test_flash_async_lane.py) restore the real function
themselves and mock subprocess.Popen.
"""
from __future__ import annotations

import functools
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest import mock

import pytest

_REAL_USER_HOME = Path(os.path.expanduser("~"))
_LEAKED_HOOK_SENTINEL = "pytest-of"

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import agent_broker_mcp as broker  # noqa: E402
import code_graph_bridge  # noqa: E402
import project_map_events  # noqa: E402
import project_resolver  # noqa: E402
import routing_gate  # noqa: E402


_CLEARED_BROKER_ENV_VARS = (
    "AGENT_BROKER_CODE_GRAPH_PROJECTS",
    "AGENT_BROKER_CODE_GRAPH_TIMEOUT",
    "AGENT_BROKER_DIRECT_LABOUR_LIMIT",
    "AGENT_BROKER_OVERRIDE_HOURLY_BUDGET",
    "AGENT_BROKER_STATE_LOCK_TIMEOUT",
    "AGENT_BROKER_CONTEXT_INGRESS_MAX_CHARS",
    "AGENT_BROKER_CONTEXT_EVIDENCE_MAX_CHARS",
    "AGENT_BROKER_PROJECT_CONTEXT",
    "AGENT_BROKER_PROJECT_NOTE_REMINDER",
    "AGENT_BROKER_CALLER",
    "AGENT_BROKER_SESSION_ID",
    "AGENT_BROKER_TOOL_PROFILE",
    "AGENT_BROKER_ANTIGRAVITY_WORKHORSE",
    "AGENT_BROKER_QUOTA_LATCH_MINUTES",
    "AGENT_BROKER_UNAVAILABLE_RECHECK_MINUTES",
    "AGENT_BROKER_DECISION_EVALUATOR_TIMEOUT",
    "AGENT_BROKER_DECISION_EVALUATOR_REUSE_HOURS",
    "CODEX_SESSION_ID",
    "CODEX_THREAD_ID",
)


def _reset_module_caches() -> None:
    project_resolver.clear_cache()
    with project_map_events._WRITERS_LOCK:
        project_map_events._WRITERS_CACHE.clear()
    code_graph_bridge.reset_bridge()
    broker._FLAGSHIP_AVAILABILITY_LATCHES.clear()
    broker._DECISION_EVALUATOR_REVIEWS.clear()
    broker._reset_discovery_caches()
    cli_copies_mod = sys.modules.get("cli_copies")
    if cli_copies_mod is not None:
        with cli_copies_mod._VERSION_CACHE_LOCK:
            cli_copies_mod._VERSION_CACHE.clear()


@pytest.fixture(autouse=True)
def _no_real_flash_worker():
    stub = mock.Mock(return_value={"started": False, "reason": "disabled by tests/conftest.py"})
    with mock.patch.object(broker, "start_flash_request_worker", stub):
        yield


@pytest.fixture(autouse=True)
def _isolated_flash_apply_journal(tmp_path):
    """The write-back journal is durable evidence under the broker home; no test may
    read or leave records in the real one, and in-memory records must not leak
    between tests that reuse a work package id."""
    flash_dir = mock.patch.object(broker, "_flash_apply_dir", return_value=tmp_path / "flash-apply")
    memory = mock.patch.dict(broker._FLASH_APPLY_MEMORY, {}, clear=True)
    with flash_dir, memory:
        yield


@pytest.fixture(autouse=True)
def _isolated_broker_event_db(tmp_path, monkeypatch):
    """handle_tool("code_graph") records a usage event through record_agent_event into
    DB_PATH. No test may write the real broker DB, so every test gets a temp one; tests
    that need a specific DB monkeypatch DB_PATH again after this fixture runs."""
    db_path = tmp_path / "isolated-state.sqlite"
    monkeypatch.setattr(broker, "DB_PATH", db_path)
    monkeypatch.setattr(routing_gate, "DB_PATH", db_path)
    yield


@pytest.fixture(autouse=True)
def _no_live_decision_evaluator(monkeypatch):
    """Tests must never launch the real Antigravity CLI for the decision evaluator.
    Tests that exercise the evaluator mock it and opt in by setting the variable."""
    monkeypatch.setenv("AGENT_BROKER_DECISION_EVALUATOR_MODEL", "off")


@pytest.fixture(autouse=True)
def _fable_mode_on_request(monkeypatch):
    """Existing decision tests assume Fable is opt-in; tests that exercise Fable by default
    override or pop AGENT_BROKER_FABLE_MODE."""
    monkeypatch.setenv("AGENT_BROKER_FABLE_MODE", "on_request")


@pytest.fixture(autouse=True)
def _native_flash_skip_off(monkeypatch):
    """Older gate tests predate the native flash_skip check; tests/test_native_flash_skip.py
    turns it back on."""
    monkeypatch.setenv("AGENT_BROKER_NATIVE_FLASH_SKIP", "off")


@pytest.fixture(autouse=True)
def _override_cap_off(monkeypatch):
    """Older gate tests predate the hourly override cap; tests/test_override_budget.py
    turns it back on."""
    monkeypatch.setenv("AGENT_BROKER_OVERRIDE_CAP", "off")
    monkeypatch.setenv("AGENT_BROKER_OVERRIDE_MAX_BUDGET", "12")


@pytest.fixture(autouse=True)
def _clear_agent_broker_child(monkeypatch):
    monkeypatch.setenv("AGENT_BROKER_CHILD", "")


@pytest.fixture(autouse=True)
def _isolated_broker_home_and_fast_wait(tmp_path, monkeypatch):
    """Isolate the broker home, code-graph home, agy home, import-time module paths,
    and in-memory caches per test, and cap inline-wait for detached workers low."""
    home = tmp_path / "broker-home"
    home.mkdir(exist_ok=True)
    agy_home = tmp_path / "agy-home"
    catalog_path = home / "antigravity-models.json"
    quarantine_dir = home / "quarantine"

    for env_name in _CLEARED_BROKER_ENV_VARS:
        monkeypatch.delenv(env_name, raising=False)

    monkeypatch.setenv("AGENT_BROKER_INLINE_WAIT_SECONDS", "15")
    monkeypatch.setenv("AGENT_BROKER_HOME", str(home))
    monkeypatch.setenv("AGENT_BROKER_CODE_GRAPH_HOME", str(home / "code-graph"))
    monkeypatch.setenv("AGENT_BROKER_AGY_HOME", str(agy_home))
    monkeypatch.setenv("AGENT_BROKER_GATE_MODE", "enforce")
    monkeypatch.setenv("AGENT_BROKER_AUDIT_MODE", "on-demand")
    monkeypatch.setenv("AGENT_BROKER_MODEL_DISCOVERY", "0")
    monkeypatch.setenv("AGENT_BROKER_IDE_EXTENSION_ROOTS", "")
    monkeypatch.setenv("AGENT_BROKER_RUN_LEDGER", "0")

    monkeypatch.setattr(broker, "BROKER_DIR", home)
    monkeypatch.setattr(broker, "LOG_PATH", home / "agent-broker.log")
    monkeypatch.setattr(broker, "CONFIG_PATH", home / "config.json")
    monkeypatch.setattr(broker, "ANTIGRAVITY_CATALOG_PATH", catalog_path)
    monkeypatch.setattr(
        broker, "ANTIGRAVITY_CATALOG_LOCK_PATH", catalog_path.with_suffix(".lock")
    )
    monkeypatch.setattr(broker, "WORKER_LOG_DIR", home / "flash-logs")
    monkeypatch.setattr(broker, "QUARANTINE_ROOT", quarantine_dir / "rejected")
    monkeypatch.setattr(broker, "QUARANTINE_LOCK_PATH", quarantine_dir / ".prune.lock")
    monkeypatch.setattr(broker, "_quarantine_last_prune_at", 0.0)
    monkeypatch.setattr(broker, "_run_ledger_last_sweep_at", None)
    monkeypatch.setattr(broker, "_MCP_CLIENT_NAME", "")
    monkeypatch.setattr(broker, "_CODEX_ROLE_CACHE", {"expires_at": 0.0, "roles": None})
    monkeypatch.setattr(broker, "_ANTIGRAVITY_MODEL_CACHE", None)
    monkeypatch.setattr(broker, "_ANTIGRAVITY_MODEL_CACHE_AT", 0.0)
    monkeypatch.setattr(broker, "_ANTIGRAVITY_LAST_DISCOVERY_STATUS", {})
    monkeypatch.setattr(broker, "_REDACT_TERMS_CACHE", {"key": None, "patterns": []})

    monkeypatch.setattr(routing_gate, "BROKER_HOME", home)
    monkeypatch.setattr(routing_gate, "STATE_DIR", home / "routing-gate")
    monkeypatch.setattr(routing_gate, "EVIDENCE_DIR", home / "context-evidence")
    monkeypatch.setattr(
        routing_gate, "DIRECT_LABOUR_LIMIT", routing_gate.DIRECT_LABOUR_LIMIT_DEFAULT
    )
    monkeypatch.setattr(routing_gate, "STATE_LOCK_TIMEOUT_SECONDS", 4.0)
    monkeypatch.setattr(routing_gate, "CONTEXT_INGRESS_MAX_CHARS", 8_000)
    monkeypatch.setattr(routing_gate, "CONTEXT_EVIDENCE_MAX_CHARS", 5_000_000)

    setup_mod = sys.modules.get("setup")
    if setup_mod is not None:
        monkeypatch.setattr(setup_mod, "BROKER_HOME", home)
        monkeypatch.setattr(setup_mod, "_backup_root", None)

    _reset_module_caches()
    try:
        yield
    finally:
        _reset_module_caches()


def find_leaked_hook_files(home: Path | None = None) -> list[Path]:
    """Return host hook config files under ``home`` that contain a pytest temp path."""
    base = _REAL_USER_HOME if home is None else Path(home)
    leaked: list[Path] = []
    for rel in (Path(".claude") / "settings.json", Path(".codex") / "hooks.json"):
        candidate = base / rel
        try:
            if candidate.is_file() and _LEAKED_HOOK_SENTINEL in candidate.read_text(
                encoding="utf-8", errors="replace"
            ):
                leaked.append(candidate)
        except OSError:
            continue
    return leaked


def pytest_sessionfinish(session: pytest.Session, exitstatus: int) -> None:
    leaked = find_leaked_hook_files(_REAL_USER_HOME)
    if not leaked:
        return
    message = "\n".join(
        [
            "",
            "=" * 78,
            "ERROR: A test leaked a pytest temp path ('pytest-of') into real host hooks:",
            *(f"  - {path}" for path in leaked),
            "Real user hook configs must never point at a pytest temp directory.",
            "=" * 78,
        ]
    )
    reporter = session.config.pluginmanager.get_plugin("terminalreporter")
    if reporter is not None:
        reporter.ensure_newline()
        reporter.write_line(message, red=True, bold=True)
    else:
        sys.stderr.write(message + "\n")
        sys.stderr.flush()
    session.exitstatus = 1


_REAL_POPEN = subprocess.Popen
_AGY_NAMES = {"agy", "agy.exe", "agy.cmd", "agy.bat", "agy.ps1"}


def is_real_agy_command(args) -> bool:
    """True when ``args`` would start the real agy: a bare name found on PATH, or an agy
    executable outside the temp folder. Fake agy scripts that tests create under tmp stay allowed.

    A real agy loads its MCP servers, including the installed agent-switchboard.exe, which inherits
    the test's temp AGENT_BROKER_HOME and (before 1.0.96) rewrote the real host hooks with it."""
    if isinstance(args, (list, tuple)):
        first = str(args[0]) if args else ""
    else:
        text = str(args or "").strip()
        first = text[1:].split('"', 1)[0] if text.startswith('"') else (text.split() or [""])[0]
    if os.path.basename(first).lower() not in _AGY_NAMES:
        return False
    if os.path.dirname(first) == "":
        return True
    temp_root = os.path.normcase(os.path.abspath(tempfile.gettempdir()))
    return not os.path.normcase(os.path.abspath(first)).startswith(temp_root + os.sep)


class _NoRealAgyPopen(_REAL_POPEN):
    def __init__(self, args, *a, **kw):
        if is_real_agy_command(args):
            raise FileNotFoundError(2, "the real agy is blocked in tests", str(args))
        super().__init__(args, *a, **kw)


@pytest.fixture(autouse=True)
def _block_real_agy(monkeypatch):
    monkeypatch.setattr(subprocess, "Popen", _NoRealAgyPopen)
    yield


@pytest.fixture(scope="session", autouse=True)
def _windows_tempdir_ignore_cleanup_errors():
    """On Windows, sqlite/file-handle release lags can raise WinError 145/32 during
    TemporaryDirectory cleanup; default ignore_cleanup_errors=True unless passed."""
    if os.name != "nt":
        yield
        return
    orig_init = tempfile.TemporaryDirectory.__init__

    @functools.wraps(orig_init)
    def _safe_tempdir_init(self, *args, **kwargs):
        if len(args) < 4 and "ignore_cleanup_errors" not in kwargs:
            kwargs["ignore_cleanup_errors"] = True
        return orig_init(self, *args, **kwargs)

    tempfile.TemporaryDirectory.__init__ = _safe_tempdir_init
    try:
        yield
    finally:
        tempfile.TemporaryDirectory.__init__ = orig_init
