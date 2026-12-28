"""Roles use the newest model every Codex app in use lists."""

from __future__ import annotations

import os
from pathlib import Path
import sys
import time

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import cli_copies  # noqa: E402
import setup as broker_setup  # noqa: E402

_REAL_CODEX_COPIES = cli_copies.codex_copies


def _m(slug, priority=1, visibility="list"):
    entry = {"slug": slug, "display_name": slug, "priority": priority}
    if visibility is not None:
        entry["visibility"] = visibility
    return entry


def _touch(path: Path, age_days: float = 0) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x")
    stamp = time.time() - age_days * 86400
    os.utime(path, (stamp, stamp))
    return str(path)


class _Env:
    def __init__(self, monkeypatch, tmp_path):
        self.lists: dict[str, object] = {}
        self.versions: dict[str, str] = {}
        self.hosts: list[str] = []
        monkeypatch.delenv("AGENT_BROKER_MODEL_DISCOVERY", raising=False)
        monkeypatch.setattr(broker_setup, "BROKER_HOME", tmp_path / "home")
        monkeypatch.setattr(cli_copies, "codex_host_copies", lambda **_: list(self.hosts))
        monkeypatch.setattr(broker_setup, "resolve_codex_path", lambda: "old-codex")
        monkeypatch.setattr(broker_setup, "_codex_models_data", self._data)
        monkeypatch.setattr(cli_copies, "codex_copies", self._copies)

    def _data(self, path):
        value = self.lists[path]
        if isinstance(value, Exception):
            raise value
        return {"models": value}

    def _copies(self, home, paths, fetch, **kw):
        return _REAL_CODEX_COPIES(home, paths, fetch, version_of=lambda p: self.versions.get(p), **kw)

    def workhorse(self):
        codex, _ = broker_setup._discover_hierarchy_roles()
        return (codex["workhorse"] or {}).get("id")


@pytest.fixture
def env(monkeypatch, tmp_path):
    monkeypatch.setattr(broker_setup.model_roles, "select_claude_roles", lambda: {})
    return _Env(monkeypatch, tmp_path)


def _luna_astra(*extra):
    return [_m("gpt-6-astra", 1), _m("gpt-6-luna", 3), *extra]


def test_worker_stays_on_model_every_app_lists(env):
    env.hosts = ["a", "b"]
    env.versions = {"a": "1.0.0", "b": "2.0.0"}
    env.lists = {
        "a": _luna_astra(_m("gpt-6.2-sol", 2)),
        "b": _luna_astra(_m("gpt-6.2-sol", 2), _m("gpt-6.3-sol", 2)),
    }
    assert env.workhorse() == "gpt-6.2-sol"


def test_worker_moves_up_once_both_apps_list_it(env):
    env.hosts = ["a", "b"]
    env.versions = {"a": "1.0.0", "b": "2.0.0"}
    both = _luna_astra(_m("gpt-6.2-sol", 2), _m("gpt-6.3-sol", 2))
    env.lists = {"a": both, "b": both}
    assert env.workhorse() == "gpt-6.3-sol"


def test_hidden_entry_does_not_count(env):
    env.hosts = ["a", "b"]
    env.versions = {"a": "1.0.0", "b": "2.0.0"}
    env.lists = {
        "a": _luna_astra(_m("gpt-6.2-sol", 2), _m("gpt-6.3-sol", 2, "hidden")),
        "b": _luna_astra(_m("gpt-6.2-sol", 2), _m("gpt-6.3-sol", 2)),
    }
    assert env.workhorse() == "gpt-6.2-sol"


def test_app_that_fails_is_ignored(env):
    env.hosts = ["a", "b"]
    env.versions = {"a": "1.0.0", "b": "2.0.0"}
    env.lists = {"a": RuntimeError("down"), "b": _luna_astra(_m("gpt-6.3-sol", 2))}
    assert env.workhorse() == "gpt-6.3-sol"


def test_no_hosts_uses_old_path(env):
    env.lists = {"old-codex": _luna_astra(_m("gpt-6.1-sol", 2))}
    assert env.workhorse() == "gpt-6.1-sol"


def test_discovery_off_uses_old_path(env, monkeypatch):
    monkeypatch.setenv("AGENT_BROKER_MODEL_DISCOVERY", "0")
    env.hosts = ["a"]
    env.versions = {"a": "1.0.0"}
    env.lists = {"a": _luna_astra(_m("gpt-6.3-sol", 2)), "old-codex": _luna_astra(_m("gpt-6.1-sol", 2))}
    assert env.workhorse() == "gpt-6.1-sol"


def test_host_failure_everywhere_falls_back(env):
    env.hosts = ["a"]
    env.versions = {"a": "1.0.0"}
    env.lists = {"a": RuntimeError("down"), "old-codex": _luna_astra(_m("gpt-6.1-sol", 2))}
    assert env.workhorse() == "gpt-6.1-sol"


def test_old_ide_copy_is_left_out(monkeypatch, tmp_path):
    fresh = _touch(tmp_path / "fresh" / "codex.exe")
    stale = _touch(tmp_path / "stale" / "codex.exe", age_days=40)
    desk = _touch(tmp_path / "desk" / "app" / "resources" / "codex.exe", age_days=90)
    monkeypatch.setattr(cli_copies, "codex_extension_copies", lambda: [fresh, stale])
    monkeypatch.setenv("AGENT_BROKER_CODEX_DESKTOP_ROOT", str(tmp_path / "desk"))
    assert cli_copies.codex_host_copies() == [fresh, desk]
    assert cli_copies.codex_host_copies(max_age_days=100) == [fresh, stale, desk]


def test_desktop_env_override(monkeypatch, tmp_path):
    one = _touch(tmp_path / "one" / "app" / "resources" / "codex.exe")
    monkeypatch.setenv("AGENT_BROKER_CODEX_DESKTOP_ROOT", os.pathsep.join([str(tmp_path / "one"), str(tmp_path / "none")]))
    assert cli_copies.codex_desktop_copies() == [one]
    monkeypatch.setenv("AGENT_BROKER_CODEX_DESKTOP_ROOT", "")
    assert cli_copies.codex_desktop_copies() == []


def test_desktop_registry_newest_first_and_errors(monkeypatch, tmp_path):
    old = _touch(tmp_path / "old" / "app" / "resources" / "codex.exe")
    new = _touch(tmp_path / "new" / "app" / "resources" / "codex.exe")
    monkeypatch.delenv("AGENT_BROKER_CODEX_DESKTOP_ROOT", raising=False)
    monkeypatch.setattr(os, "name", "nt")
    monkeypatch.setattr(
        cli_copies,
        "_registry_package_roots",
        lambda: [
            ("OpenAI.Codex_26.9.0.0_x64__x", str(tmp_path / "old")),
            ("OpenAI.Codex_26.10.0.0_x64__x", str(tmp_path / "new")),
        ],
    )
    assert cli_copies.codex_desktop_copies() == [new, old]

    def boom():
        raise OSError("no registry")

    monkeypatch.setattr(cli_copies, "_registry_package_roots", boom)
    assert cli_copies.codex_desktop_copies() == []


def test_desktop_non_windows_without_env(monkeypatch):
    monkeypatch.delenv("AGENT_BROKER_CODEX_DESKTOP_ROOT", raising=False)
    monkeypatch.setattr(os, "name", "posix")
    assert cli_copies.codex_desktop_copies() == []


def test_common_models_edge_cases():
    def c(path, version, models):
        return cli_copies.CodexCopy(path=path, version=version, models=models, fresh=True)

    assert cli_copies.common_models([]) == []
    assert cli_copies.common_models([c("a", "1.0.0", [])]) == []
    best = c("b", "2.0.0", [_m("x", 1), _m("y", 2), _m("z", 3, None)])
    other = c("a", "1.0.0", [_m("y", 1), _m("z", 1)])
    empty = c("e", "9.0.0", [])
    got = cli_copies.common_models([other, best, empty])
    assert [m["slug"] for m in got] == ["y", "z"]
