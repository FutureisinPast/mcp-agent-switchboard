"""Tests for atlas source remove, profile apply --replace, and refresh --all."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import time

import pytest

import agent_broker_entry
import atomic_io
import project_atlas as atlas
import project_atlas_registry as registry


@pytest.fixture
def synthetic_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    home = tmp_path / "atlas-home"
    home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("AGENT_BROKER_HOME", str(home))
    monkeypatch.delenv("AGENT_BROKER_CODE_GRAPH_HOME", raising=False)
    target = home / "code-graph" / "projects.json"
    monkeypatch.setenv("AGENT_BROKER_CODE_GRAPH_PROJECTS", str(target))
    monkeypatch.setattr(
        atlas,
        "open_in_default_browser",
        lambda _url: pytest.fail("Tests must never open a browser"),
    )
    target.parent.mkdir(parents=True)
    return home, target


def _write_crlf_registry(target: Path, data: dict) -> bytes:
    raw = (json.dumps(data, indent=4) + "\n").replace("\n", "\r\n").encode("utf-8")
    target.write_bytes(raw)
    return raw


def _run_entry(*args: str, monkeypatch: pytest.MonkeyPatch) -> int:
    monkeypatch.setattr(sys, "argv", ["agent-switchboard", "atlas", *args])
    return agent_broker_entry.run()


def _profile_block(
    display_name: str,
    sources: list[dict],
    *,
    workstreams: list[dict] | None = None,
    extra: dict | None = None,
) -> dict:
    block = {
        "schema_version": 1,
        "display_name": display_name,
        "workstreams": workstreams
        if workstreams is not None
        else [{"id": "core", "label": "Core", "areas": ["code", "docs", "data"]}],
        "sources": sources,
    }
    if extra:
        block.update(extra)
    return block


def test_source_remove_backup_dry_run_and_errors(
    synthetic_env: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    home, target = synthetic_env
    keep_dir = home / "keep-src"
    drop_dir = home / "drop-src"
    keep_dir.mkdir()
    drop_dir.mkdir()
    (keep_dir / "main.py").write_text("x = 1\n", encoding="utf-8")

    initial = {
        "synth-app": {
            "root": str(keep_dir),
            "out_dir": str(home / "graph-app"),
            "aliases": ["synth-alias"],
            "extension": {"keep": True},
            "atlas": _profile_block(
                "Synthetic App",
                [
                    {
                        "id": "keep-code",
                        "kind": "folder",
                        "root": str(keep_dir),
                        "workstream": "core",
                        "area": "code",
                        "allowlist": ["**/*.py"],
                    },
                    {
                        "id": "drop-manifest",
                        "kind": "manifest",
                        "root": str(drop_dir),
                        "workstream": "core",
                        "area": "data",
                        "allowlist": ["missing.json"],
                    },
                ],
            ),
        },
        "legacy-proj": {"root": str(home / "legacy"), "out_dir": str(home / "graph-legacy")},
    }
    before = _write_crlf_registry(target, initial)

    # First confirm the missing manifest makes refresh partial before removal.
    assert _run_entry("refresh", "synth-app", monkeypatch=monkeypatch) == 0
    partial_cap = capsys.readouterr()
    assert "PARTIAL:" in partial_cap.err
    assert "drop-manifest" in partial_cap.err

    # Unknown source ID errors clearly and changes nothing (no backup, no lock file).
    assert _run_entry("source", "remove", "synth-app", "nonexistent-source", monkeypatch=monkeypatch) == 1
    err = capsys.readouterr().err
    assert "nonexistent-source" in err
    assert target.read_bytes() == before
    assert set(target.parent.iterdir()) == {target}

    # Unknown project or legacy project without atlas errors clearly and changes nothing.
    assert _run_entry("source", "remove", "unknown-proj", "keep-code", monkeypatch=monkeypatch) == 1
    assert "unknown-proj" in capsys.readouterr().err
    assert _run_entry("source", "remove", "legacy-proj", "keep-code", monkeypatch=monkeypatch) == 1
    assert "legacy-proj" in capsys.readouterr().err
    assert target.read_bytes() == before
    assert set(target.parent.iterdir()) == {target}

    # Dry run reports what would be removed and touches nothing.
    assert _run_entry("source", "remove", "synth-app", "drop-manifest", "--dry-run", monkeypatch=monkeypatch) == 0
    dry_out = capsys.readouterr().out.strip()
    assert "Would remove" in dry_out
    assert "drop-manifest" in dry_out
    assert "synth-app" in dry_out
    assert target.read_bytes() == before
    assert set(target.parent.iterdir()) == {target}

    # Live remove writes timestamped backup with exact original bytes before atomic os.replace.
    real_replace = atomic_io.os.replace
    replaces: list[str] = []

    def watch_replace(src: str, dst: str) -> None:
        if dst == str(target):
            replaces.append(src)
            assert target.read_bytes() == before
            backup, = target.parent.glob("projects.json.*Z.bak")
            assert backup.read_bytes() == before
        real_replace(src, dst)

    monkeypatch.setattr(atomic_io.os, "replace", watch_replace)
    assert _run_entry("source", "remove", "synth-alias", "drop-manifest", monkeypatch=monkeypatch) == 0
    assert len(replaces) == 1
    out = capsys.readouterr().out.strip()
    assert "Removed" in out
    assert "drop-manifest" in out
    assert "synth-app" in out

    updated = registry.load_registry(target)
    assert [src["id"] for src in updated["synth-app"]["atlas"]["sources"]] == ["keep-code"]
    assert updated["synth-app"]["extension"] == {"keep": True}
    assert updated["legacy-proj"] == initial["legacy-proj"]
    assert len(list(target.parent.glob("projects.json.*Z.bak"))) == 1
    assert not list(target.parent.glob("*.tmp"))
    assert not list(target.parent.glob("*.lock"))

    # Subsequent refresh no longer treats the removed source as outstanding.
    assert _run_entry("refresh", "synth-app", monkeypatch=monkeypatch) == 0
    refresh_cap = capsys.readouterr()
    assert refresh_cap.err == ""
    assert "sources=" not in refresh_cap.out


def test_profile_apply_replace_versus_default_merge(
    synthetic_env: tuple[Path, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    home, target = synthetic_env
    src_a = home / "src-a"
    src_b = home / "src-b"
    src_c = home / "src-c"
    for folder in (src_a, src_b, src_c):
        folder.mkdir()

    initial = {
        "synth-proj": {
            "root": str(src_a),
            "out_dir": str(home / "graph-proj"),
            "aliases": ["proj-alias"],
            "group": "demo-group",
            "atlas": _profile_block(
                "Synth Initial",
                [
                    {
                        "id": "source-a",
                        "kind": "folder",
                        "root": str(src_a),
                        "workstream": "core",
                        "area": "code",
                        "allowlist": ["**/*.py"],
                    },
                    {
                        "id": "source-b",
                        "kind": "folder",
                        "root": str(src_b),
                        "workstream": "extra-ws",
                        "area": "notes",
                        "allowlist": ["**/*.md"],
                    },
                ],
                workstreams=[
                    {"id": "core", "label": "Core", "areas": ["code"]},
                    {"id": "extra-ws", "label": "Extra", "areas": ["notes"]},
                ],
                extra={"topic_areas": {"legacy-topic": "code"}},
            ),
        },
        "other-legacy": {"root": str(home / "other"), "out_dir": str(home / "graph-other")},
    }
    _write_crlf_registry(target, initial)

    profile_file = tmp_path / "profile.json"
    reduced_block = _profile_block(
        "Synth Replaced",
        [
            {
                "id": "source-a",
                "kind": "folder",
                "root": str(src_a),
                "workstream": "core",
                "area": "code",
                "allowlist": ["**/*.py"],
            },
            {
                "id": "source-c",
                "kind": "folder",
                "root": str(src_c),
                "workstream": "core",
                "area": "code",
                "allowlist": ["**/*.py"],
            },
        ],
        workstreams=[{"id": "core", "label": "Core", "areas": ["code"]}],
    )
    profile_file.write_text(
        json.dumps({"project_id": "synth-proj", "atlas": reduced_block}),
        encoding="utf-8",
    )

    # 1. Default mode stays merge: omitted source-b, extra-ws, and topic_areas remain registered.
    assert _run_entry("profile", "apply", str(profile_file), monkeypatch=monkeypatch) == 0
    merge_out = capsys.readouterr().out.strip()
    assert merge_out == "Applied synth-proj (Synth Replaced) | workstreams: core, extra-ws | sources: 3 (folder=3)"
    merged_atlas = registry.load_registry(target)["synth-proj"]["atlas"]
    assert [s["id"] for s in merged_atlas["sources"]] == ["source-a", "source-b", "source-c"]
    assert [w["id"] for w in merged_atlas["workstreams"]] == ["core", "extra-ws"]
    assert merged_atlas["topic_areas"] == {"legacy-topic": "code"}

    # Clean backup from merge so subsequent file checks are exact.
    for old_bak in target.parent.glob("projects.json.*.bak"):
        old_bak.unlink()
    before_replace = target.read_bytes()

    # 2. Invalid profile under --replace fails validation before backup or write.
    bad_profile = tmp_path / "bad-profile.json"
    bad_block = _profile_block(
        "Bad Replaced",
        [
            {
                "id": "source-c",
                "kind": "folder",
                "root": str(src_c),
                "workstream": "missing-ws",
                "area": "code",
                "allowlist": ["**/*.py"],
            }
        ],
        workstreams=[{"id": "core", "label": "Core", "areas": ["code"]}],
    )
    bad_profile.write_text(json.dumps({"project_id": "synth-proj", "atlas": bad_block}), encoding="utf-8")
    assert _run_entry("profile", "apply", str(bad_profile), "--replace", monkeypatch=monkeypatch) == 1
    assert "workstream" in capsys.readouterr().err
    assert target.read_bytes() == before_replace
    assert set(target.parent.iterdir()) == {target}

    # 3. --replace --dry-run prints added/removed diff without modifying registry or writing backups.
    assert _run_entry("profile", "apply", str(profile_file), "--replace", "--dry-run", monkeypatch=monkeypatch) == 0
    dry_out = capsys.readouterr().out.strip()
    assert dry_out == (
        "Would replace synth-proj (Synth Replaced) | workstreams: core | "
        "sources: 2 (folder=2) | added: none | removed: source-b"
    )
    assert target.read_bytes() == before_replace
    assert set(target.parent.iterdir()) == {target}

    # Prepare a second profile that both adds source-d and removes source-b & source-c.
    src_d = home / "src-d"
    src_d.mkdir()
    replace_block = _profile_block(
        "Synth Final",
        [
            {
                "id": "source-a",
                "kind": "folder",
                "root": str(src_a),
                "workstream": "core",
                "area": "code",
                "allowlist": ["**/*.py"],
            },
            {
                "id": "source-d",
                "kind": "folder",
                "root": str(src_d),
                "workstream": "core",
                "area": "code",
                "allowlist": ["**/*.py"],
            },
        ],
        workstreams=[{"id": "core", "label": "Core", "areas": ["code"]}],
    )
    profile_file.write_text(json.dumps({"project_id": "synth-proj", "atlas": replace_block}), encoding="utf-8")

    # 4. --replace writes backup, replaces atomically, drops whole old atlas block, and prints diff.
    assert _run_entry("profile", "apply", str(profile_file), "--replace", monkeypatch=monkeypatch) == 0
    rep_out = capsys.readouterr().out.strip()
    assert rep_out == (
        "Replaced synth-proj (Synth Final) | workstreams: core | "
        "sources: 2 (folder=2) | added: source-d | removed: source-b, source-c"
    )
    backup, = target.parent.glob("projects.json.*Z.bak")
    assert backup.read_bytes() == before_replace

    final_reg = registry.load_registry(target)
    assert final_reg["synth-proj"]["atlas"] == replace_block
    assert final_reg["synth-proj"]["aliases"] == ["proj-alias"]
    assert final_reg["synth-proj"]["group"] == "demo-group"
    assert final_reg["other-legacy"] == initial["other-legacy"]


def test_refresh_all_statuses_locks_and_exit_codes(
    synthetic_env: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    home, target = synthetic_env
    ok_dir = home / "ok-src"
    partial_dir = home / "partial-src"
    missing_dir = home / "missing-manifest-dir"
    fail_dir = home / "fail-src"
    for folder in (ok_dir, partial_dir, missing_dir, fail_dir):
        folder.mkdir()
    (ok_dir / "app.py").write_text("ok = True\n", encoding="utf-8")
    (partial_dir / "worker.py").write_text("part = 1\n", encoding="utf-8")
    (fail_dir / "broken.py").write_text("fail = 1\n", encoding="utf-8")

    projects = {
        "atlas-fail": {
            "root": str(fail_dir),
            "out_dir": str(home / "graph-fail"),
            "atlas": _profile_block(
                "Atlas Fail",
                [
                    {
                        "id": "fail-folder",
                        "kind": "folder",
                        "root": str(fail_dir),
                        "workstream": "core",
                        "area": "code",
                        "allowlist": ["**/*.py"],
                    }
                ],
            ),
        },
        "legacy-skip": {"root": str(home / "legacy"), "out_dir": str(home / "graph-legacy")},
        "atlas-ok": {
            "root": str(ok_dir),
            "out_dir": str(home / "graph-ok"),
            "atlas": _profile_block(
                "Atlas Ok",
                [
                    {
                        "id": "ok-folder",
                        "kind": "folder",
                        "root": str(ok_dir),
                        "workstream": "core",
                        "area": "code",
                        "allowlist": ["**/*.py"],
                    }
                ],
            ),
        },
        "atlas-partial": {
            "root": str(partial_dir),
            "out_dir": str(home / "graph-partial"),
            "atlas": _profile_block(
                "Atlas Partial",
                [
                    {
                        "id": "partial-folder",
                        "kind": "folder",
                        "root": str(partial_dir),
                        "workstream": "core",
                        "area": "code",
                        "allowlist": ["**/*.py"],
                    },
                    {
                        "id": "missing-inv",
                        "kind": "manifest",
                        "root": str(missing_dir),
                        "workstream": "core",
                        "area": "data",
                        "allowlist": ["inventory.json"],
                    },
                ],
            ),
        },
    }
    _write_crlf_registry(target, projects)

    # Track per-project locks sequentially and force an outright publish failure for atlas-fail.
    active_locks: list[Path] = []
    lock_history: list[tuple[str, str]] = []
    original_lock = atlas._project_lock
    original_publish = atlas._publish

    from contextlib import contextmanager

    @contextmanager
    def track_lock(path: Path, timeout: float):
        assert active_locks == [], "refresh --all must run sequentially without overlapping locks"
        active_locks.append(path)
        lock_history.append(("enter", path.parent.parent.name))
        try:
            with original_lock(path, timeout):
                yield
        finally:
            lock_history.append(("exit", path.parent.parent.name))
            active_locks.pop()

    def fail_publish_for_one(project, display, page, conn, config, generation, jobs=(), home=None):
        if project == "atlas-fail":
            raise PermissionError("simulated output failure")
        return original_publish(project, display, page, conn, config, generation, jobs, home)

    monkeypatch.setattr(atlas, "_project_lock", track_lock)
    monkeypatch.setattr(atlas, "_publish", fail_publish_for_one)

    rc = _run_entry("refresh", "--all", monkeypatch=monkeypatch)
    assert rc == 1
    cap = capsys.readouterr()
    assert cap.err == ""
    lines = cap.out.splitlines()
    assert len(lines) == 3

    assert lines[0].startswith("atlas-fail: failed | ")
    assert "No previous Atlas page is available." in lines[0]
    assert lines[1].startswith("atlas-ok: ok | ")
    assert lines[2].startswith("atlas-partial: partial | ")
    assert "missing-inv" in lines[2]

    # Every registered atlas acquired and released its own per-project lock in order; legacy entry was skipped.
    assert lock_history == [
        ("enter", "atlas-fail"),
        ("exit", "atlas-fail"),
        ("enter", "atlas-ok"),
        ("exit", "atlas-ok"),
        ("enter", "atlas-partial"),
        ("exit", "atlas-partial"),
    ]

    # When only ok + partial remain (no outright failure), exit code is 0.
    projects.pop("atlas-fail")
    _write_crlf_registry(target, projects)
    rc2 = _run_entry("refresh", "--all", monkeypatch=monkeypatch)
    assert rc2 == 0
    cap2 = capsys.readouterr()
    assert cap2.err == ""
    lines2 = cap2.out.splitlines()
    assert len(lines2) == 2
    assert lines2[0].startswith("atlas-ok: ok | ")
    assert lines2[1].startswith("atlas-partial: partial | ")
    assert "missing-inv" in lines2[1]


def test_refresh_all_respects_lock_timeout_and_cli_validation(
    synthetic_env: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    home, target = synthetic_env
    ok_dir = home / "ok-src"
    locked_dir = home / "locked-src"
    ok_dir.mkdir()
    locked_dir.mkdir()
    (ok_dir / "a.py").write_text("a = 1\n", encoding="utf-8")
    (locked_dir / "b.py").write_text("b = 1\n", encoding="utf-8")

    _write_crlf_registry(
        target,
        {
            "atlas-locked": {
                "root": str(locked_dir),
                "out_dir": str(home / "graph-locked"),
                "atlas": _profile_block(
                    "Atlas Locked",
                    [
                        {
                            "id": "locked-folder",
                            "kind": "folder",
                            "root": str(locked_dir),
                            "workstream": "core",
                            "area": "code",
                            "allowlist": ["**/*.py"],
                        }
                    ],
                ),
            },
            "atlas-ok": {
                "root": str(ok_dir),
                "out_dir": str(home / "graph-ok"),
                "atlas": _profile_block(
                    "Atlas Ok",
                    [
                        {
                            "id": "ok-folder",
                            "kind": "folder",
                            "root": str(ok_dir),
                            "workstream": "core",
                            "area": "code",
                            "allowlist": ["**/*.py"],
                        }
                    ],
                ),
            },
        },
    )

    # First build atlas-locked so we also verify timeout with an existing page counts as failed.
    assert atlas.refresh_atlas("atlas-locked", home=home).published

    lock_file = home / "projects" / "atlas-locked" / "atlas" / "refresh.lock"
    ready = home / "lock-held"
    holder_code = """
import os, sys, time
from pathlib import Path

lock_path = Path(sys.argv[1])
ready_path = Path(sys.argv[2])
lock_path.parent.mkdir(parents=True, exist_ok=True)
with lock_path.open("a+b") as handle:
    if os.name == "nt":
        import msvcrt
        handle.seek(0)
        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
    else:
        import fcntl
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    ready_path.touch()
    time.sleep(30)
"""
    with subprocess.Popen(
        [sys.executable, "-c", holder_code, str(lock_file), str(ready)],
        stdin=subprocess.DEVNULL,
    ) as holder:
        try:
            deadline = time.monotonic() + 10
            while not ready.exists() and holder.poll() is None and time.monotonic() < deadline:
                time.sleep(0.05)
            assert ready.exists(), "Child lock holder failed to start"
            items = atlas.refresh_all(home=home, lock_timeout=0.05)
        finally:
            if holder.poll() is None:
                holder.kill()
            holder.wait(timeout=10)

    assert [(item.project, item.status) for item in items] == [
        ("atlas-locked", "failed"),
        ("atlas-ok", "ok"),
    ]
    assert "timed out" in (items[0].reason or "").lower()

    # Mutually exclusive / missing refresh targets exit 2.
    with pytest.raises(SystemExit) as missing_exc:
        atlas.main(["refresh"])
    assert missing_exc.value.code == 2
    with pytest.raises(SystemExit) as both_exc:
        atlas.main(["refresh", "atlas-ok", "--all"])
    assert both_exc.value.code == 2
    capsys.readouterr()

    # Empty / no-atlas registry refreshes cleanly with exit 0 and no lines.
    _write_crlf_registry(target, {"legacy-only": {"root": str(ok_dir), "out_dir": str(home / "g")}})
    assert _run_entry("refresh", "--all", monkeypatch=monkeypatch) == 0
    assert capsys.readouterr().out == ""


def test_entry_help_documents_new_atlas_commands() -> None:
    doc = agent_broker_entry.__doc__ or ""
    assert "atlas refresh --all" in doc
    assert "atlas profile apply <profile.json> [--replace] [--dry-run]" in doc
    assert "atlas source remove <project> <source-id> [--dry-run]" in doc
