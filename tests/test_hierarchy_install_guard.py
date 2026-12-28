"""Tests for test-isolation guards in hierarchy_install.py and tests/conftest.py."""
from __future__ import annotations

import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import hierarchy_install  # noqa: E402


CODEX_ROLES = {
    "frontier": {"id": "gpt-synth-astra"},
    "workhorse": {"id": "gpt-synth-sol"},
    "reader": {"id": "gpt-synth-luna"},
}
CLAUDE_ROLES = {"frontier": ["fable"], "workhorse": "sonnet", "reader": "haiku"}
REAL_EXE_PREFIX = '"C:\\Agent Switchboard\\agent-switchboard.exe" routing-hook'


def _conftest_module():
    loaded = sys.modules.get("tests.conftest") or sys.modules.get("conftest")
    if loaded is not None:
        return loaded
    from tests import conftest as imported

    return imported


def _setup_guard_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path, Path]:
    fake_temp = tmp_path / "fake-temp"
    monkeypatch.setattr(hierarchy_install, "_temp_root", lambda: fake_temp)
    home = tmp_path / "home"
    broker = fake_temp / "broker"
    return fake_temp, home, broker


def test_refresh_refuses_temp_broker_with_real_home_without_touching_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Case (a): refresh() returns the guard ERROR and writes/locks nothing under home."""
    _fake_temp, home, broker = _setup_guard_env(tmp_path, monkeypatch)
    paths = hierarchy_install.HierarchyPaths(home, broker)
    paths.claude_settings.parent.mkdir(parents=True, exist_ok=True)
    original = b'{"model": "keep-user-settings"}\n'
    paths.claude_settings.write_bytes(original)
    backups: list[Path] = []

    result = hierarchy_install.refresh(
        paths, CODEX_ROLES, CLAUDE_ROLES, REAL_EXE_PREFIX, backups.append
    )

    assert result == {
        "Hierarchy": (
            "ERROR: broker home is a temp folder but the host home is real; "
            "refusing to write host files (test isolation guard); left untouched"
        )
    }
    assert backups == []
    assert not paths.lock.exists()
    assert paths.claude_settings.read_bytes() == original
    assert [p for p in home.rglob("*") if p.is_file()] == [paths.claude_settings]

    upper_paths = hierarchy_install.HierarchyPaths(home, Path(str(broker).upper()))
    assert hierarchy_install._temp_broker_with_real_home(upper_paths) is True
    assert hierarchy_install.refresh(
        upper_paths, CODEX_ROLES, CLAUDE_ROLES, REAL_EXE_PREFIX, backups.append
    ) == result


def test_uninstall_refuses_temp_broker_with_real_home_without_touching_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Case (b): uninstall() returns the guard ERROR and leaves host files intact."""
    _fake_temp, home, broker = _setup_guard_env(tmp_path, monkeypatch)
    paths = hierarchy_install.HierarchyPaths(home, broker)
    paths.claude_settings.parent.mkdir(parents=True, exist_ok=True)
    original_settings = json.dumps(
        {
            "hooks": {
                "PreToolUse": [
                    {
                        "matcher": ".*",
                        "hooks": [
                            {
                                "type": "command",
                                "command": "C:\\Agent Switchboard\\agent-switchboard.exe",
                                "args": ["routing-hook", "PreToolUse", "agent-switchboard", "claude"],
                            }
                        ],
                    }
                ]
            }
        }
    ).encode("utf-8")
    paths.claude_settings.write_bytes(original_settings)
    original_md = hierarchy_install._render_block("body").encode("utf-8")
    paths.claude_md.write_bytes(original_md)
    backups: list[Path] = []

    result = hierarchy_install.uninstall(paths, backups.append)

    assert result == {
        "Hierarchy": (
            "ERROR: broker home is a temp folder but the host home is real; "
            "refusing to write host files (test isolation guard); left untouched"
        )
    }
    assert backups == []
    assert not paths.lock.exists()
    assert paths.claude_settings.read_bytes() == original_settings
    assert paths.claude_md.read_bytes() == original_md


def test_refresh_proceeds_when_both_broker_and_home_are_outside_temp_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Case (c): when both broker and home are outside _temp_root(), refresh() runs normally."""
    _fake_temp, home, _temp_broker = _setup_guard_env(tmp_path, monkeypatch)
    broker = tmp_path / "broker"
    paths = hierarchy_install.HierarchyPaths(home, broker)
    backups: list[Path] = []

    result = hierarchy_install.refresh(
        paths, CODEX_ROLES, CLAUDE_ROLES, REAL_EXE_PREFIX, backups.append
    )

    assert "Hierarchy" not in result
    assert result["Claude routing hooks"] == "updated"
    assert result["Codex routing hooks"] == "updated"
    assert result["Claude global hierarchy"] == "updated"
    assert result["Codex global hierarchy"] == "updated"
    assert result["Gemini global hierarchy"] == "updated"
    assert not any(val.startswith("ERROR") for val in result.values()), result
    assert paths.claude_settings.is_file()
    assert paths.codex_hooks.is_file()


def test_update_hooks_refuses_temp_exe_for_non_temp_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Case (d): update_hooks refuses a temp hook exe against a non-temp config file."""
    fake_temp, home, broker = _setup_guard_env(tmp_path, monkeypatch)
    settings = home / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True, exist_ok=True)
    original = b'{"model": "keep-me"}\n'
    settings.write_bytes(original)
    temp_exe = broker / "agent-switchboard.exe"
    backups: list[Path] = []

    for prefix in (f'"{temp_exe}" routing-hook', [str(temp_exe), "routing-hook"]):
        result = hierarchy_install.update_hooks(settings, prefix, "claude", backups.append)
        assert result == "ERROR: hook command points into a temp folder; left untouched"
        assert backups == []
        assert settings.read_bytes() == original

    absent_hooks = home / ".codex" / "hooks.json"
    codex_result = hierarchy_install.update_hooks(
        absent_hooks, f'"{temp_exe}" routing-hook', "codex", backups.append
    )
    assert codex_result == "ERROR: hook command points into a temp folder; left untouched"
    assert not absent_hooks.exists()

    # Both exe and target config inside temp root (normal unit test): allowed.
    temp_settings = fake_temp / "home" / ".claude" / "settings.json"
    allowed_result = hierarchy_install.update_hooks(
        temp_settings, f'"{temp_exe}" routing-hook', "claude", backups.append
    )
    assert allowed_result == "updated"

    # Bare command name without path components is not misclassified by cwd inside temp.
    bare_result = hierarchy_install.update_hooks(
        settings, "agent-switchboard routing-hook", "claude", backups.append
    )
    assert bare_result == "updated"


def test_conftest_detects_leaked_pytest_hook_files_and_fails_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Case (e): conftest helper detects 'pytest-of' in fake settings/hooks files."""
    conftest_mod = _conftest_module()
    fake_home = tmp_path / "fake-home"
    assert conftest_mod.find_leaked_hook_files(fake_home) == []

    settings = fake_home / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True, exist_ok=True)
    settings.write_text('{"command": "C:\\\\Agent Switchboard\\\\agent-switchboard.exe"}\n', encoding="utf-8")
    assert conftest_mod.find_leaked_hook_files(fake_home) == []

    leaked_cmd = (
        "C:\\\\Users\\\\dev\\\\AppData\\\\Local\\\\Temp\\\\pytest-of-dev\\\\pytest-3433"
        "\\\\test_5_rejection_receipt_surfa0\\\\broker-home\\\\agent-switchboard.exe"
    )
    settings.write_text(json.dumps({"hooks": {"PreToolUse": [{"command": leaked_cmd}]}}), encoding="utf-8")
    assert conftest_mod.find_leaked_hook_files(fake_home) == [settings]

    codex_hooks = fake_home / ".codex" / "hooks.json"
    codex_hooks.parent.mkdir(parents=True, exist_ok=True)
    codex_hooks.write_text(json.dumps({"hooks": {"PreToolUse": [{"command": leaked_cmd}]}}), encoding="utf-8")
    assert conftest_mod.find_leaked_hook_files(fake_home) == [settings, codex_hooks]

    monkeypatch.setattr(conftest_mod, "_REAL_USER_HOME", fake_home)
    fake_session = SimpleNamespace(
        exitstatus=0,
        config=SimpleNamespace(pluginmanager=SimpleNamespace(get_plugin=lambda _name: None)),
    )
    conftest_mod.pytest_sessionfinish(fake_session, 0)
    captured = capsys.readouterr()
    assert fake_session.exitstatus == 1
    assert str(settings) in captured.err
    assert str(codex_hooks) in captured.err
    assert "pytest-of" in captured.err

    recorded: list[tuple[str, dict]] = []
    reporter = SimpleNamespace(
        ensure_newline=lambda: None,
        write_line=lambda line, **kwargs: recorded.append((line, kwargs)),
    )
    reporter_session = SimpleNamespace(
        exitstatus=0,
        config=SimpleNamespace(pluginmanager=SimpleNamespace(get_plugin=lambda _name: reporter)),
    )
    conftest_mod.pytest_sessionfinish(reporter_session, 0)
    assert reporter_session.exitstatus == 1
    assert any(str(settings) in line and "pytest-of" in line for line, _kw in recorded)
