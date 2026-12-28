"""Tests for PYINSTALLER_RESET_ENVIRONMENT on independent child spawns."""

from __future__ import annotations

import ast
import inspect
import os
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import agent_broker_entry  # noqa: E402
import agent_broker_mcp  # noqa: E402

# Capture before tests/conftest.py's autouse fixture replaces start_flash_request_worker.
_REAL_START_FLASH_WORKER = agent_broker_mcp.start_flash_request_worker


def test_launch_hidden_dashboard_sets_pyinstaller_reset_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[list[str], dict[str, object]]] = []

    def fake_popen(argv: list[str], **kwargs: object) -> SimpleNamespace:
        calls.append((list(argv), dict(kwargs)))
        return SimpleNamespace(pid=4321)

    monkeypatch.setattr(agent_broker_entry, "_popen", fake_popen)
    monkeypatch.setattr(agent_broker_entry.os, "name", "nt")
    monkeypatch.setattr(agent_broker_entry.sys, "frozen", True, raising=False)
    monkeypatch.setattr(agent_broker_entry.sys, "executable", r"C:\tools\agent-switchboard.exe")
    monkeypatch.delenv("AGENT_BROKER_CHILD", raising=False)
    monkeypatch.delenv("PYINSTALLER_RESET_ENVIRONMENT", raising=False)
    monkeypatch.setenv("SWITCHBOARD_TEST_MARKER", "keep-me")

    rc = agent_broker_entry._launch_hidden_dashboard(
        ["--port", "9123", "--hidden", "--no-browser"]
    )
    assert rc == 0
    assert len(calls) == 1
    argv, kwargs = calls[0]
    assert argv == [
        r"C:\tools\agent-switchboard.exe",
        "dashboard",
        "--port",
        "9123",
        "--no-browser",
    ]
    env = kwargs["env"]
    assert isinstance(env, dict)
    assert env["PYINSTALLER_RESET_ENVIRONMENT"] == "1"
    assert env["AGENT_BROKER_DASHBOARD_HIDDEN"] == "1"
    assert env["SWITCHBOARD_TEST_MARKER"] == "keep-me"
    assert "PYINSTALLER_RESET_ENVIRONMENT" not in os.environ

    # Existing PYINSTALLER_RESET_ENVIRONMENT in ambient env is normalized to "1" without mutation.
    calls.clear()
    monkeypatch.setenv("PYINSTALLER_RESET_ENVIRONMENT", "0")
    assert agent_broker_entry._launch_hidden_dashboard(["--hidden"]) == 0
    assert len(calls) == 1
    assert calls[0][1]["env"]["PYINSTALLER_RESET_ENVIRONMENT"] == "1"
    assert os.environ["PYINSTALLER_RESET_ENVIRONMENT"] == "0"


def test_independent_child_env_helper(monkeypatch: pytest.MonkeyPatch) -> None:
    base = {"CUSTOM_VAR": "abc", "AGENT_BROKER_CALLER": "agent-broker-codex-worker"}
    env = agent_broker_mcp._independent_child_env(base)
    assert type(env) is dict
    assert env["PYINSTALLER_RESET_ENVIRONMENT"] == "1"
    assert env["CUSTOM_VAR"] == "abc"
    assert env["AGENT_BROKER_CALLER"] == "agent-broker-codex-worker"
    assert base == {"CUSTOM_VAR": "abc", "AGENT_BROKER_CALLER": "agent-broker-codex-worker"}
    assert env is not base

    existing = {"PYINSTALLER_RESET_ENVIRONMENT": "0", "KEEP": "1"}
    overridden = agent_broker_mcp._independent_child_env(existing)
    assert overridden == {"PYINSTALLER_RESET_ENVIRONMENT": "1", "KEEP": "1"}
    assert existing == {"PYINSTALLER_RESET_ENVIRONMENT": "0", "KEEP": "1"}

    monkeypatch.delenv("PYINSTALLER_RESET_ENVIRONMENT", raising=False)
    monkeypatch.setenv("SWITCHBOARD_HELPER_MARKER", "present")
    from_environ = agent_broker_mcp._independent_child_env()
    assert type(from_environ) is dict
    assert from_environ["PYINSTALLER_RESET_ENVIRONMENT"] == "1"
    assert from_environ["SWITCHBOARD_HELPER_MARKER"] == "present"
    assert "PYINSTALLER_RESET_ENVIRONMENT" not in os.environ


def test_background_worker_spawns_use_independent_child_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        agent_broker_mcp,
        "start_flash_request_worker",
        _REAL_START_FLASH_WORKER,
    )
    expected_funcs = (
        "start_codex_request_worker",
        "start_claude_request_worker",
        "start_flash_request_worker",
    )
    for func_name in expected_funcs:
        source = inspect.getsource(getattr(agent_broker_mcp, func_name))
        # Hidden console, not DETACHED_PROCESS: a detached onefile bootloader gives
        # its Python child a new visible console window for the whole job.
        assert "CREATE_NO_WINDOW" in source
        assert "DETACHED_PROCESS" not in source
        assert "_independent_child_env" in source
        tree = ast.parse(source)
        popen_calls = [
            node
            for node in ast.walk(tree)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id == "subprocess"
            and node.func.attr == "Popen"
        ]
        assert len(popen_calls) == 1, func_name
        env_kw = next((kw for kw in popen_calls[0].keywords if kw.arg == "env"), None)
        assert env_kw is not None, f"{func_name} missing env= keyword"
        assert isinstance(env_kw.value, ast.Call), f"{func_name} env= is not a helper call"
        assert isinstance(env_kw.value.func, ast.Name)
        assert env_kw.value.func.id == "_independent_child_env"

    module_source = Path(agent_broker_mcp.__file__).read_text(encoding="utf-8")
    module_lines = module_source.splitlines()
    module_tree = ast.parse(module_source)
    detached_funcs = sorted(
        func.name
        for func in ast.walk(module_tree)
        if isinstance(func, (ast.FunctionDef, ast.AsyncFunctionDef))
        and func.end_lineno is not None
        and func.name != "_independent_child_env"
        and "_independent_child_env(" in "\n".join(module_lines[func.lineno - 1 : func.end_lineno])
    )
    assert detached_funcs == sorted(expected_funcs)
