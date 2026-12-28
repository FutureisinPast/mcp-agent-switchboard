"""Regression coverage for Git branch import cursors."""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess

import pytest

import project_map_events as pme
import project_map_import as pmi


PROJECT = "git-cursor"
BASE_DATE = "2024-01-01T12:00:00Z"
OLDER_DATE = "2024-01-02T12:00:00Z"
MAIN_DATE = "2024-01-03T12:00:00Z"
NEW_DATE = "2024-01-04T12:00:00Z"


def _git(repo: Path, *args: str, date: str = BASE_DATE) -> str:
    env = {
        **os.environ,
        "GIT_AUTHOR_DATE": date,
        "GIT_COMMITTER_DATE": date,
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
    }
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()


def _commit(repo: Path, file: str, date: str) -> str:
    (repo / file).write_text(f"{file}\n", encoding="utf-8")
    _git(repo, "add", file)
    _git(repo, "commit", "-m", f"Add {file}", date=date)
    return _git(repo, "rev-parse", "HEAD")


@pytest.fixture
def git_project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path, dict]:
    if shutil.which("git") is None:
        pytest.skip("git CLI not installed")
    home = tmp_path / "home"
    monkeypatch.setenv("AGENT_BROKER_HOME", str(home))
    pme._WRITERS_CACHE.clear()

    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "Test Author")
    _git(repo, "config", "user.email", "test@example.com")
    return repo, home, {
        "git": {"repo": str(repo), "branches": ["main"]},
        "exclude_globs": ["*.tmp"],
    }


def _import(home: Path, config: dict) -> dict:
    return pmi.run_import(PROJECT, config, home=home, sources=["git"])


def _state_file(home: Path) -> Path:
    return home / "projects" / PROJECT / "map" / "import_state.json"


def _cursor(home: Path) -> str:
    return json.loads(_state_file(home).read_text(encoding="utf-8"))["git"]["main"]


def _event_ids(home: Path) -> list[str]:
    return [
        event["id"]
        for segment in pme.list_segments(PROJECT, home=home)
        for event, _ in pme.iter_events(segment)
    ]


def test_project_map_import_older_commit_merged_after_cursor(git_project):
    repo, home, config = git_project
    base = _commit(repo, "base.txt", BASE_DATE)
    main = _commit(repo, "main.txt", MAIN_DATE)
    initial = _import(home, config)
    assert initial["errors"] == []
    assert initial["emitted"] == 2
    assert _cursor(home) == main

    _git(repo, "checkout", "-b", "side", base)
    older = _commit(repo, "side.txt", OLDER_DATE)
    _git(repo, "checkout", "main")
    _git(repo, "merge", "side", "-m", "Merge side", date=NEW_DATE)
    head = _git(repo, "rev-parse", "main")
    assert _git(repo, "log", "--format=%H", "main").splitlines() == [head, main, older, base]

    result = _import(home, config)
    assert result["errors"] == []
    assert result["emitted"] == 2
    assert _cursor(home) == head

    repeat = _import(home, config)
    assert repeat["errors"] == []
    assert repeat["emitted"] == repeat["skipped_existing"] == 0
    assert sorted(_event_ids(home)) == sorted(
        pmi.make_event_id("git", sha, "main") for sha in (base, main, older, head)
    )


@pytest.mark.parametrize("unknown_cursor", [False, True], ids=["rewritten", "unknown"])
def test_project_map_import_cursor_falls_back_to_full_history(git_project, unknown_cursor):
    repo, home, config = git_project
    base = _commit(repo, "base.txt", BASE_DATE)
    old_head = _commit(repo, "old.txt", MAIN_DATE)
    assert _import(home, config)["emitted"] == 2
    assert _cursor(home) == old_head

    _git(repo, "reset", "--hard", base)
    new_head = _commit(repo, "replacement.txt", NEW_DATE)
    if unknown_cursor:
        _state_file(home).write_text(
            json.dumps({"git": {"main": "0" * len(old_head)}}), encoding="utf-8"
        )

    result = _import(home, config)
    assert result["errors"] == []
    assert result["emitted"] == result["skipped_existing"] == 1
    assert _cursor(home) == new_head
    assert sorted(_event_ids(home)) == sorted(
        pmi.make_event_id("git", sha, "main") for sha in (base, old_head, new_head)
    )


def test_project_map_import_excluded_head_is_counted_and_checkpointed(git_project):
    repo, home, config = git_project
    _commit(repo, "base.txt", BASE_DATE)
    assert _import(home, config)["emitted"] == 1
    head = _commit(repo, "scratch.tmp", MAIN_DATE)

    result = _import(home, config)
    assert result["errors"] == []
    assert result["emitted"] == 0
    assert result["skipped_excluded"] == result["sources"]["git"]["skipped_excluded"] == 1
    assert _cursor(home) == head
    assert _import(home, config)["skipped_excluded"] == 0
    assert len(_event_ids(home)) == 1


def test_project_map_import_git_failure_keeps_cursor(git_project):
    repo, home, config = git_project
    head = _commit(repo, "base.txt", BASE_DATE)
    assert _import(home, config)["emitted"] == 1
    _git(repo, "checkout", "-b", "side")
    _git(repo, "branch", "-D", "main")

    result = _import(home, config)
    assert result["emitted"] == 0
    assert len(result["errors"]) == 1
    assert "main failed" in result["errors"][0]
    assert _cursor(home) == head
