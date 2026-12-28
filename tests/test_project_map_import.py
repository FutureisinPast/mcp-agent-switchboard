"""tests/test_project_map_import.py

Tests for project_map_import using isolated tmp_path directories only.
"""

from __future__ import annotations

import ast
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import project_map_events as pme  # noqa: E402
import project_map_import as pmi  # noqa: E402
import project_notes  # noqa: E402


@pytest.fixture(autouse=True)
def _isolate_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGENT_BROKER_HOME", str(tmp_path / "broker-home"))
    pme._WRITERS_CACHE.clear()


def _read_all_events(project: str, home: Path) -> list[dict]:
    events: list[dict] = []
    for seg in pme.list_segments(project, home=home):
        for ev, _ in pme.iter_events(seg):
            assert "_corrupt" not in ev
            events.append(ev)
    return events


def _read_all_segment_bytes(project: str, home: Path) -> bytes:
    chunks: list[bytes] = []
    for seg in pme.list_segments(project, home=home):
        chunks.append(seg.read_bytes())
    return b"".join(chunks)


def _snapshot_tree_hashes(root: Path) -> dict[str, str]:
    hashes: dict[str, str] = {}
    for p in sorted(root.rglob("*"), key=lambda x: x.as_posix()):
        if p.is_file():
            hashes[p.relative_to(root).as_posix()] = hashlib.sha256(p.read_bytes()).hexdigest()
    return hashes


# ---------------------------------------------------------------------------
# AC1: make_event_id property-style tests, load_config, assign_area
# ---------------------------------------------------------------------------


def test_ac1_make_event_id_deterministic_and_valid() -> None:
    prefixes = ["git", "cfg-area", "topic", "handoff", "sb", "sb-consult", "q", "note", "", "p/r@e fix"]
    parts_samples = [
        ("",),
        ("a",),
        ("x", "y"),
        ("a" * 40, "main"),
        ("a" * 40, "feature/x"),
        ("a" * 40, "user@domain/topic"),
        ("a" * 40, "branch with spaces"),
        ("a" * 40, "unicode-\u00e9-\u4e2d\u6587-\U0001f680"),
        ("a" * 200, "b" * 200),
        ("flash_requests", "req-001", "start"),
        ("pkg:with:colons", "part/slash"),
    ]
    for prefix in prefixes:
        for parts in parts_samples:
            ev1 = pmi.make_event_id(prefix, *parts)
            ev2 = pmi.make_event_id(prefix, *parts)
            assert ev1 == ev2
            assert pme.EVENT_ID_REGEX.fullmatch(ev1), f"Invalid event id {ev1!r} for {(prefix, parts)!r}"
            assert 8 <= len(ev1) <= 120

    # Sanitized inputs must not collide with raw-equivalent names.
    id_slash = pmi.make_event_id("git", "a" * 40, "feature/x")
    id_dash = pmi.make_event_id("git", "a" * 40, "feature-x")
    id_at = pmi.make_event_id("git", "a" * 40, "feature@x")
    assert len({id_slash, id_dash, id_at}) == 3


def test_ac1_load_config_validation_and_passthrough(tmp_path: Path) -> None:
    cfg_dict = {
        "areas": [
            {"name": "core", "path_globs": ["src/**/*.py"], "description": "Core code"},
            {"name": "docs", "path_globs": ["*.md"], "branch": "main", "deploy_target": "pages"},
            {"name": "empty-area", "path_globs": []},
        ],
        "exclude_globs": ["**/*.pyc", "dist/**"],
        "topic_areas": {"importer": "core"},
        "git": {"repo": str(tmp_path / "repo"), "branches": ["main", "feature/x"], "max_commits_per_branch": 25},
        "handoff_globs": [str(tmp_path / "handoffs" / "HANDOFF_*.md")],
        "switchboard": {
            "state_db": str(tmp_path / "state.sqlite"),
            "quarantine_dir": str(tmp_path / "quarantine"),
            "notes_projects": ["proj-a"],
            "match": {
                "projects": ["proj-a"],
                "root_prefixes": [str(tmp_path / "repo")],
                "topics_regex": r"^pmap",
            },
        },
        "demo_aliases": {"secret-proj": "demo-proj"},
        "hide_terms": ["internal-codename"],
    }
    cfg_file = tmp_path / "cfg.json"
    cfg_file.write_text(json.dumps(cfg_dict), encoding="utf-8")

    loaded = pmi.load_config(cfg_file)
    assert loaded["demo_aliases"] == {"secret-proj": "demo-proj"}
    assert loaded["hide_terms"] == ["internal-codename"]
    assert len(loaded["areas"]) == 3

    # Validation errors
    for bad in (
        {"unknown_key": 1},
        {"areas": [{"name": "a"}]},  # missing path_globs
        {"areas": [{"name": "dup", "path_globs": []}, {"name": "dup", "path_globs": []}]},
        {"git": {"repo": "r", "branches": ["main"], "max_commits_per_branch": 0}},
        {"git": {"repo": "r", "branches": ["main"], "max_commits_per_branch": True}},
        {"switchboard": {"match": {"topics_regex": "[unclosed"}}},
    ):
        with pytest.raises(ValueError):
            pmi.load_config(bad)


def test_ac1_assign_area_dominance_ties_and_excludes() -> None:
    cfg = pmi.load_config(
        {
            "areas": [
                {"name": "api", "path_globs": ["src/api/**/*.py"]},
                {"name": "core", "path_globs": ["src/**/*.py"]},
                {"name": "docs", "path_globs": ["docs/**/*.md", "*.md"]},
            ],
            "exclude_globs": ["**/*.log", "src/api/generated/*"],
        }
    )

    # Excluded files drop first; tie (1 api vs 1 core) breaks by list order -> api wins.
    area, counts = pmi.assign_area(
        ["src/api/generated/stub.py", "debug.log", "src/api/routes.py", "src/engine.py"],
        cfg,
    )
    assert area == "api"
    assert counts == {"api": 1, "core": 1}

    # Dominance wins over list order (2 docs vs 1 api)
    area2, counts2 = pmi.assign_area(
        ["src/api/routes.py", "docs/guide.md", "docs/sub/ref.md"],
        cfg,
    )
    assert area2 == "docs"
    assert counts2 == {"api": 1, "docs": 2}

    # All excluded -> (None, {})
    assert pmi.assign_area(["a.log", "src/api/generated/x.py"], cfg) == (None, {})


# ---------------------------------------------------------------------------
# AC2: import_git with real temp git repo (2 branches including feature/x)
# ---------------------------------------------------------------------------


def _run_git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )
    return proc.stdout.strip()


def _build_temp_git_repo(repo: Path) -> dict[str, str]:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main", str(repo)], check=True, capture_output=True, text=True)
    _run_git(repo, "config", "user.name", "SecretAuthorName")
    _run_git(repo, "config", "user.email", "secret.author@example.com")

    (repo / "src").mkdir()
    (repo / "docs").mkdir()
    (repo / "src" / "app.py").write_text("print('v1')\n", encoding="utf-8")
    _run_git(repo, "add", ".")
    _run_git(repo, "commit", "-m", "Initial app commit", "-m", "Extended body should not appear")
    sha_c1 = _run_git(repo, "rev-parse", "HEAD")

    # Branch feature/x sharing c1, then adding a commit touching >50 files
    _run_git(repo, "checkout", "-b", "feature/x")
    bulk = repo / "docs" / "bulk"
    bulk.mkdir(parents=True)
    for i in range(55):
        (bulk / f"file_{i:02d}.md").write_text(f"doc {i}\n", encoding="utf-8")
    (repo / "ignored.tmp").write_text("skip\n", encoding="utf-8")
    _run_git(repo, "add", ".")
    _run_git(repo, "commit", "-m", f"Add 55 docs in {repo}")
    sha_fx = _run_git(repo, "rev-parse", "HEAD")

    # Commit on main with only excluded file -> should be skipped
    _run_git(repo, "checkout", "main")
    (repo / "only_excluded.tmp").write_text("excluded\n", encoding="utf-8")
    _run_git(repo, "add", ".")
    _run_git(repo, "commit", "-m", "Excluded only commit")
    sha_main_excl = _run_git(repo, "rev-parse", "HEAD")

    # Second normal commit on main
    (repo / "src" / "app.py").write_text("print('v2')\n", encoding="utf-8")
    _run_git(repo, "add", ".")
    _run_git(repo, "commit", "-m", "Update app v2")
    sha_main2 = _run_git(repo, "rev-parse", "HEAD")

    return {"c1": sha_c1, "fx": sha_fx, "main_excl": sha_main_excl, "main2": sha_main2}


def test_ac2_import_git_two_branches_and_rerun(tmp_path: Path) -> None:
    if shutil.which("git") is None:
        pytest.skip("git CLI not installed")

    home = tmp_path / "home"
    repo = tmp_path / "repo"
    shas = _build_temp_git_repo(repo)

    cfg = pmi.load_config(
        {
            "areas": [
                {"name": "src", "path_globs": ["src/**/*.py"]},
                {"name": "docs", "path_globs": ["docs/**/*.md"]},
            ],
            "exclude_globs": ["*.tmp"],
            "git": {"repo": str(repo), "branches": ["main", "feature/x"]},
        }
    )

    res1 = pmi.import_git("proj-git", cfg, home=home)
    assert res1["errors"] == []
    # main: c1 + main2 (main_excl skipped) = 2; feature/x: c1 + fx = 2 -> total 4
    assert res1["emitted"] == 4

    events = _read_all_events("proj-git", home)
    assert len(events) == 4
    assert all(ev["type"] == "commit.recorded" for ev in events)

    by_pair = {(ev["payload"]["sha"], ev["payload"]["branch"]): ev for ev in events}
    assert (shas["c1"], "main") in by_pair
    assert (shas["c1"], "feature/x") in by_pair
    assert (shas["main2"], "main") in by_pair
    assert (shas["fx"], "feature/x") in by_pair
    assert (shas["main_excl"], "main") not in by_pair

    fx_ev = by_pair[(shas["fx"], "feature/x")]
    assert len(fx_ev["payload"]["files"]) == 50
    assert fx_ev["refs"]["area"] == "docs"
    assert fx_ev["refs"]["commit"] == shas["fx"]
    assert fx_ev["refs"]["branch"] == "feature/x"
    assert str(repo) not in fx_ev["payload"]["message"]
    assert "<local>" in fx_ev["payload"]["message"]

    c1_ev = by_pair[(shas["c1"], "main")]
    assert c1_ev["payload"]["message"] == "Initial app commit"
    assert "Extended body" not in c1_ev["payload"]["message"]
    assert c1_ev["refs"]["area"] == "src"

    seg_bytes = _read_all_segment_bytes("proj-git", home)
    assert b"SecretAuthorName" not in seg_bytes
    assert b"secret.author@example.com" not in seg_bytes

    # Re-run emits 0 new events
    res2 = pmi.import_git("proj-git", cfg, home=home)
    assert res2["emitted"] == 0
    assert res2["errors"] == []
    assert _read_all_segment_bytes("proj-git", home) == seg_bytes


def test_ac2_import_git_injected_runner_since_and_max_commits(tmp_path: Path) -> None:
    home = tmp_path / "home"
    seen_cmds: list[list[str]] = []

    def fake_runner(cmd: list[str]) -> str:
        seen_cmds.append(cmd)
        sha1 = "a" * 40
        sha2 = "b" * 40
        return (
            f"{sha1}\x1f2026-11-20T10:00:00+02:00\x1fNewest commit\n\nsrc/a.py\n"
            f"{sha2}\x1f2026-11-19T10:00:00Z\x1fOlder commit\n\nsrc/b.py\n"
        )

    cfg = pmi.load_config(
        {
            "areas": [{"name": "src", "path_globs": ["src/**/*.py"]}],
            "git": {
                "repo": str(tmp_path / "fake-repo"),
                "branches": ["main"],
                "since": "2026-11-01",
                "max_commits_per_branch": 2,
            },
        }
    )
    res = pmi.import_git("proj-git-fake", cfg, home=home, runner=fake_runner)
    assert res["emitted"] == 2
    assert res["errors"] == []
    assert len(seen_cmds) == 1
    assert "--since=2026-11-01" in seen_cmds[0]
    assert "-n" in seen_cmds[0] and "2" in seen_cmds[0]
    events = _read_all_events("proj-git-fake", home)
    assert events[0]["ts"] == "2026-11-20T08:00:00Z"


# ---------------------------------------------------------------------------
# AC3: import_handoffs
# ---------------------------------------------------------------------------


def test_ac3_import_handoffs_stages_dates_commits_and_cursor(tmp_path: Path) -> None:
    home = tmp_path / "home"
    hdir = tmp_path / "handoffs"
    hdir.mkdir()
    hfile = hdir / "HANDOFF_auth_flow_2026-11-10.md"
    long_body = ("Investigated token validation across C:\\Users\\alice\\repo\\auth.py.   " + "word " * 80).strip()
    hfile.write_text(
        "\n".join(
            [
                "# Handoff auth_flow",
                "",
                "## 2026-11-11 Deploy live auth service",
                "Promoted build at `a1b2c3d4` to production.",
                "",
                "## Decision on session model",
                "We decided to keep stateless tokens per commit deadbeef1234.",
                "",
                "## Rollback after failure",
                "Had to revert because staging broke.",
                "",
                "## Fix header parsing",
                long_body,
                "",
                "## General notes",
                "### Subsection detail",
                "Routine progress check.",
            ]
        ),
        encoding="utf-8",
    )

    cfg = pmi.load_config(
        {
            "topic_areas": {"auth_flow": "auth"},
            "handoff_globs": [str(hdir / "HANDOFF_*.md")],
        }
    )

    res1 = pmi.import_handoffs("proj-handoff", cfg, home=home)
    assert res1["errors"] == []
    assert res1["emitted"] == 6  # 1 issue.opened + 5 handoff.stage

    events = _read_all_events("proj-handoff", home)
    issues = [e for e in events if e["type"] == "issue.opened"]
    stages = [e for e in events if e["type"] == "handoff.stage"]
    assert len(issues) == 1
    assert len(stages) == 5

    assert issues[0]["refs"]["issue"] == "topic-auth_flow"
    assert issues[0]["refs"]["area"] == "auth"
    assert issues[0]["payload"]["kind"] == "topic"
    assert issues[0]["ts"] == "2026-11-10T00:00:00Z"

    kinds = [s["payload"]["stage_kind"] for s in stages]
    assert kinds == ["deploy", "decision", "failed", "fix", "progress"]
    assert stages[0]["ts"] == "2026-11-11T00:00:00Z"
    assert stages[1]["ts"] == "2026-11-10T00:00:00Z"
    assert stages[0]["refs"]["commit"] == "a1b2c3d4"
    assert stages[1]["refs"]["commit"] == "deadbeef1234"
    for st in stages:
        assert st["payload"]["path"] == "HANDOFF_auth_flow_2026-11-10.md"
        assert len(st["payload"]["summary"]) <= 300
        assert st["refs"]["issue"] == "topic-auth_flow"
        assert st["refs"]["area"] == "auth"

    # Re-run on unchanged file skips it completely
    before = _read_all_segment_bytes("proj-handoff", home)
    res2 = pmi.import_handoffs("proj-handoff", cfg, home=home)
    assert res2["emitted"] == 0
    assert _read_all_segment_bytes("proj-handoff", home) == before

    # Appending a new section picks up only the new section
    with open(hfile, "a", encoding="utf-8") as f:
        f.write("\n## Final release check\nReleased cleanly.\n")
    res3 = pmi.import_handoffs("proj-handoff", cfg, home=home)
    assert res3["emitted"] == 1
    assert res3["skipped_existing"] == 6


# ---------------------------------------------------------------------------
# AC4: import_switchboard
# ---------------------------------------------------------------------------


def _create_synthetic_state_db(db_path: Path, repo_root: Path) -> None:
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute(
            """
            CREATE TABLE flash_requests (
                id TEXT PRIMARY KEY,
                project TEXT NOT NULL,
                root_path TEXT,
                topic TEXT,
                prompt TEXT NOT NULL,
                status TEXT NOT NULL,
                response TEXT,
                created_at TEXT NOT NULL,
                completed_at TEXT,
                responder_model TEXT,
                target_model TEXT
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE codex_requests (
                id TEXT PRIMARY KEY,
                project TEXT NOT NULL,
                root_path TEXT,
                topic TEXT,
                prompt TEXT NOT NULL,
                status TEXT NOT NULL,
                response TEXT,
                created_at TEXT NOT NULL,
                completed_at TEXT,
                responder_model TEXT,
                target_model TEXT
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE claude_requests (
                id TEXT PRIMARY KEY,
                project TEXT NOT NULL,
                root_path TEXT,
                topic TEXT,
                prompt TEXT NOT NULL,
                status TEXT NOT NULL,
                response TEXT,
                created_at TEXT NOT NULL,
                completed_at TEXT,
                responder_model TEXT,
                target_model TEXT
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE consultations (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                project TEXT NOT NULL,
                root_path TEXT,
                branch TEXT,
                commit_sha TEXT,
                consulted_model TEXT NOT NULL,
                mode TEXT NOT NULL,
                prompt TEXT NOT NULL,
                response TEXT,
                status TEXT NOT NULL,
                started_at TEXT NOT NULL,
                finished_at TEXT NOT NULL
            )
            """
        )
        # Matching by project
        conn.execute(
            "INSERT INTO flash_requests VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                "fl-1",
                "target-proj",
                None,
                None,
                "Package ID: WP-FLASH-1\nInspect src/api/handler.py for errors\nPROMPT_SECRET_MARKER_111",
                "completed",
                "RESPONSE_SECRET_MARKER_222",
                "2026-11-20T10:00:00Z",
                "2026-11-20T10:02:00Z",
                "gemini-hydrogen-high",
                "hydrogen",
            ),
        )
        # Matching by root_prefix only (different project name), incomplete (no completed_at)
        conn.execute(
            "INSERT INTO codex_requests VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                "cx-1",
                "other-proj",
                str(repo_root / "subdir"),
                None,
                "Implement caching layer\nPROMPT_SECRET_MARKER_333",
                "running",
                "RESPONSE_SECRET_MARKER_444",
                "2026-11-20T11:00:00Z",
                None,
                None,
                "gpt-6.2-sol",
            ),
        )
        # Matching by topic regex
        conn.execute(
            "INSERT INTO claude_requests VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                "cl-1",
                "unrelated",
                "/unrelated/path",
                "pmap-import",
                "Package ID: WP-CLAUDE-1\nReview C:\\Users\\dev\\secret.py\nPROMPT_SECRET_MARKER_555",
                "completed",
                "RESPONSE_SECRET_MARKER_666",
                "2026-11-20T12:00:00Z",
                "2026-11-20T12:05:00Z",
                "claude-sonnet",
                "sonnet",
            ),
        )
        # Non-matching row -> must be filtered out
        conn.execute(
            "INSERT INTO flash_requests VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                "fl-other",
                "other-proj",
                "/other/workspace",
                "other-topic",
                "Package ID: WP-SKIP\nDo not import",
                "completed",
                "resp",
                "2026-11-20T09:00:00Z",
                "2026-11-20T09:01:00Z",
                "m",
                "m",
            ),
        )
        # Consultation matching
        conn.execute(
            "INSERT INTO consultations (project, root_path, branch, commit_sha, consulted_model, mode, prompt, response, status, started_at, finished_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                "target-proj",
                None,
                "feature/x",
                "abcdef1234567",
                "gpt-6.2-astra",
                "review",
                "CONSULT_PROMPT_SECRET_777",
                "CONSULT_RESPONSE_SECRET_888",
                "approved",
                "2026-11-20T13:00:00Z",
                "2026-11-20T13:01:00Z",
            ),
        )
        # Non-matching consultation
        conn.execute(
            "INSERT INTO consultations (project, root_path, branch, commit_sha, consulted_model, mode, prompt, response, status, started_at, finished_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                "other-proj",
                "/other/workspace",
                "main",
                "9999999",
                "gpt-6.2-astra",
                "review",
                "skip",
                "skip",
                "rejected",
                "2026-11-20T13:00:00Z",
                "2026-11-20T13:01:00Z",
            ),
        )
        conn.commit()
    finally:
        conn.close()


def test_ac4_import_switchboard_readonly_cursor_match_and_redaction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    repo_root = tmp_path / "myrepo"
    db_path = tmp_path / "state.sqlite"
    _create_synthetic_state_db(db_path, repo_root)
    db_hash_before = hashlib.sha256(db_path.read_bytes()).hexdigest()

    seen_uris: list[tuple[str, bool]] = []
    real_connect = sqlite3.connect

    def spy_connect(database, *args, **kwargs):
        seen_uris.append((str(database), bool(kwargs.get("uri"))))
        conn = real_connect(database, *args, **kwargs)
        # Verify the opened connection itself cannot mutate the DB.
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            conn.execute("CREATE TABLE _should_fail (x INT)")
        return conn

    monkeypatch.setattr(sqlite3, "connect", spy_connect)

    cfg = pmi.load_config(
        {
            "areas": [{"name": "api", "path_globs": ["src/api/**/*.py"]}],
            "topic_areas": {"pmap-import": "importer"},
            "switchboard": {
                "state_db": str(db_path),
                "match": {
                    "projects": ["target-proj"],
                    "root_prefixes": [str(repo_root)],
                    "topics_regex": r"^pmap-",
                },
            },
        }
    )

    res1 = pmi.import_switchboard("proj-sb", cfg, home=home)
    assert res1["errors"] == []
    # fl-1 (start+finish=2) + cx-1 (start=1) + cl-1 (start+finish=2) + consult (1) = 6
    assert res1["emitted"] == 6
    assert seen_uris and all("mode=ro" in u and is_uri for u, is_uri in seen_uris)
    assert hashlib.sha256(db_path.read_bytes()).hexdigest() == db_hash_before

    events = _read_all_events("proj-sb", home)
    assert len(events) == 6
    seg_bytes = _read_all_segment_bytes("proj-sb", home)
    for marker in (
        b"PROMPT_SECRET_MARKER_111",
        b"RESPONSE_SECRET_MARKER_222",
        b"PROMPT_SECRET_MARKER_333",
        b"RESPONSE_SECRET_MARKER_444",
        b"PROMPT_SECRET_MARKER_555",
        b"RESPONSE_SECRET_MARKER_666",
        b"CONSULT_PROMPT_SECRET_777",
        b"CONSULT_RESPONSE_SECRET_888",
        b"WP-SKIP",
    ):
        assert marker not in seg_bytes

    starts = {e["refs"]["attempt"]: e for e in events if e["type"] == "attempt.started"}
    assert "WP-FLASH-1" in starts
    assert starts["WP-FLASH-1"]["payload"]["model"] == "gemini-hydrogen-high"
    assert starts["WP-FLASH-1"]["payload"]["lane"] == "flash"
    assert starts["WP-FLASH-1"]["refs"]["area"] == "api"

    assert "codex_requests-1" in starts
    assert starts["codex_requests-1"]["payload"]["model"] == "gpt-6.2-sol"
    assert starts["codex_requests-1"]["payload"]["lane"] == "codex"

    assert "WP-CLAUDE-1" in starts
    assert starts["WP-CLAUDE-1"]["refs"]["area"] == "importer"
    assert "<local>" in starts["WP-CLAUDE-1"]["payload"]["goal"]

    decisions = [e for e in events if e["type"] == "decision.recorded"]
    assert len(decisions) == 1
    assert decisions[0]["payload"]["final_model"] == "gpt-6.2-astra"
    assert decisions[0]["payload"]["verdict"] == "approved"
    assert decisions[0]["refs"]["commit"] == "abcdef1234567"
    assert decisions[0]["refs"]["branch"] == "feature/x"

    # Re-run with no DB changes emits 0
    res2 = pmi.import_switchboard("proj-sb", cfg, home=home)
    assert res2["emitted"] == 0

    # Complete cx-1 and add a new consultation -> cursor picks up both
    monkeypatch.undo()
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute(
            "UPDATE codex_requests SET status = 'completed', completed_at = '2026-11-20T11:05:00Z' WHERE id = 'cx-1'"
        )
        conn.execute(
            "INSERT INTO consultations (project, root_path, branch, commit_sha, consulted_model, mode, prompt, response, status, started_at, finished_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            ("target-proj", None, "main", "1112223", "gpt-6.2-astra", "review", "p", "r", "needs_changes", "2026-11-20T14:00:00Z", "2026-11-20T14:01:00Z"),
        )
        conn.commit()
    finally:
        conn.close()

    res3 = pmi.import_switchboard("proj-sb", cfg, home=home)
    assert res3["emitted"] == 2
    assert res3["errors"] == []


def test_ac4_import_switchboard_paging_and_lost_cursor_dedupe(tmp_path: Path) -> None:
    home = tmp_path / "home"
    db_path = tmp_path / "paged.sqlite"
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute(
            """
            CREATE TABLE flash_requests (
                id TEXT PRIMARY KEY,
                project TEXT NOT NULL,
                root_path TEXT,
                topic TEXT,
                prompt TEXT NOT NULL,
                status TEXT NOT NULL,
                response TEXT,
                created_at TEXT NOT NULL,
                completed_at TEXT,
                responder_model TEXT,
                target_model TEXT
            )
            """
        )
        rows = [
            (
                f"req-{i:04d}",
                "paged-proj",
                None,
                None,
                f"Package ID: WP-P-{i:04d}\nRun step {i}",
                "completed",
                "ok",
                "2026-11-20T10:00:00Z",
                "2026-11-20T10:01:00Z",
                "hydrogen",
                "hydrogen",
            )
            for i in range(505)
        ]
        conn.executemany(
            "INSERT INTO flash_requests VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", rows
        )
        conn.commit()
    finally:
        conn.close()

    cfg = pmi.load_config(
        {
            "switchboard": {
                "state_db": str(db_path),
                "match": {"projects": ["paged-proj"]},
            }
        }
    )

    res1 = pmi.import_switchboard("proj-paged", cfg, home=home)
    assert res1["errors"] == []
    assert res1["emitted"] == 1010

    # Delete cursor file and verify deterministic ids still dedupe everything
    state_file = home / "projects" / "proj-paged" / "map" / "import_state.json"
    state_file.unlink()

    res2 = pmi.import_switchboard("proj-paged", cfg, home=home)
    assert res2["emitted"] == 0
    assert res2["skipped_existing"] == 1010
    assert res2["errors"] == []


# ---------------------------------------------------------------------------
# AC5: import_quarantine and import_notes
# ---------------------------------------------------------------------------


def test_ac5_import_quarantine_and_notes(tmp_path: Path) -> None:
    home = tmp_path / "home"
    q_dir = tmp_path / "quarantine"
    bundle = q_dir / "20261120" / "WP-PMAP-P1-a1b2c3d4e5f6"
    (bundle / "files" / "src").mkdir(parents=True)
    (bundle / "files" / "src" / "mod.py").write_text("x = 1\n", encoding="utf-8")
    (bundle / "files" / "README.md").write_text("hi\n", encoding="utf-8")
    (bundle / "structured_output.json").write_text(
        json.dumps(
            {
                "refusal_reason": "Out of scope write to C:\\Users\\bob\\file.py " + ("z" * 350),
                "risks": ["r1", "r2", "r3", "r4", "r5", "r6"],
            }
        ),
        encoding="utf-8",
    )
    (bundle / "manifest.json").write_text(
        json.dumps({"created_at": "2026-11-20T15:00:00Z"}), encoding="utf-8"
    )
    # Bundle without structured_output.json must be skipped
    (q_dir / "20261120" / "WP-NO-SO-1234567890ab").mkdir(parents=True)

    # Create notes in home via project_notes
    prev_home = os.environ.get("AGENT_BROKER_HOME")
    os.environ["AGENT_BROKER_HOME"] = str(home)
    try:
        n1 = project_notes.add_note("notes-proj", "decision", "Use stdlib only", status="pending")
        project_notes.review_note("notes-proj", n1["id"], "verified", reviewer="owner")
        n2 = project_notes.add_note("notes-proj", "pitfall", "Avoid slow regex", status="pending")
        n3 = project_notes.add_note("notes-proj", "failed", "Old approach", status="disputed")
    finally:
        if prev_home is None:
            os.environ.pop("AGENT_BROKER_HOME", None)
        else:
            os.environ["AGENT_BROKER_HOME"] = prev_home

    cfg = pmi.load_config(
        {
            "switchboard": {
                "quarantine_dir": str(q_dir),
                "notes_projects": ["notes-proj"],
            }
        }
    )

    rq = pmi.import_quarantine("proj-qn", cfg, home=home)
    assert rq["emitted"] == 1
    assert rq["errors"] == []

    rn = pmi.import_notes("proj-qn", cfg, home=home)
    assert rn["emitted"] == 3
    assert rn["errors"] == []

    events = _read_all_events("proj-qn", home)
    q_evs = [e for e in events if e["type"] == "attempt.finished"]
    assert len(q_evs) == 1
    qe = q_evs[0]
    assert qe["refs"]["attempt"] == "WP-PMAP-P1"
    assert qe["payload"]["status"] == "refused"
    assert qe["payload"]["changed_files"] == ["README.md", "src/mod.py"]
    assert len(qe["payload"]["risks"]) == 5
    assert len(qe["payload"]["summary"]) <= 300
    assert "C:\\Users\\bob" not in qe["payload"]["summary"]

    n_evs = {e["payload"]["note_id"]: e for e in events if e["type"] == "note.linked"}
    assert n_evs[n1["id"]]["trust"] == "verified"
    assert n_evs[n1["id"]]["payload"]["kind"] == "decision"
    assert n_evs[n2["id"]]["trust"] == "pending"
    assert n_evs[n3["id"]]["trust"] == "pending"


# ---------------------------------------------------------------------------
# AC6 & AC7: full run_import twice, path safety, summary caps, byte-identical sources
# ---------------------------------------------------------------------------


def test_ac6_ac7_run_import_twice_preserves_sources_and_sanitizes_paths(tmp_path: Path) -> None:
    if shutil.which("git") is None:
        pytest.skip("git CLI not installed")

    home = tmp_path / "home"
    sources_dir = tmp_path / "sources"
    repo = sources_dir / "repo"
    _build_temp_git_repo(repo)

    hdir = sources_dir / "handoffs"
    hdir.mkdir(parents=True)
    (hdir / "HANDOFF_sync_2026-11-15.md").write_text(
        f"## 2026-11-16 Fix paths\nCleaned {repo}\\src\\app.py and D:\\secret\\path.txt.\n",
        encoding="utf-8",
    )

    db_path = sources_dir / "state.sqlite"
    _create_synthetic_state_db(db_path, repo)

    q_dir = sources_dir / "quarantine"
    bundle = q_dir / "20261116" / "WP-RUN-0123456789ab"
    (bundle / "files").mkdir(parents=True)
    (bundle / "files" / "x.py").write_text("pass\n", encoding="utf-8")
    (bundle / "structured_output.json").write_text(
        json.dumps({"reason": f"Failed inside {repo}"}), encoding="utf-8"
    )

    prev_home = os.environ.get("AGENT_BROKER_HOME")
    os.environ["AGENT_BROKER_HOME"] = str(home)
    try:
        project_notes.add_note("proj-all", "worked", f"Checked {repo} cleanly", status="verified")
    finally:
        if prev_home is None:
            os.environ.pop("AGENT_BROKER_HOME", None)
        else:
            os.environ["AGENT_BROKER_HOME"] = prev_home

    cfg = {
        "areas": [
            {"name": "src", "path_globs": ["src/**/*.py"]},
            {"name": "docs", "path_globs": ["docs/**/*.md"]},
        ],
        "exclude_globs": ["*.tmp"],
        "topic_areas": {"sync": "src", "pmap-import": "src"},
        "git": {"repo": str(repo), "branches": ["main", "feature/x"]},
        "handoff_globs": [str(hdir / "HANDOFF_*.md")],
        "switchboard": {
            "state_db": str(db_path),
            "quarantine_dir": str(q_dir),
            "notes_projects": ["proj-all"],
            "match": {
                "projects": ["target-proj"],
                "root_prefixes": [str(repo)],
                "topics_regex": r"^pmap-",
            },
        },
    }

    notes_file = home / "projects" / "proj-all" / "notes.jsonl"
    notes_hash_before = hashlib.sha256(notes_file.read_bytes()).hexdigest()
    sources_before = _snapshot_tree_hashes(sources_dir)

    res1 = pmi.run_import("proj-all", cfg, home=home)
    assert res1["errors"] == []
    assert res1["emitted"] > 0
    assert isinstance(res1["elapsed_ms"], float)
    assert (home / "projects" / "proj-all" / "map" / "import_state.json").is_file()

    seg_bytes_after_1 = _read_all_segment_bytes("proj-all", home)
    # AC6: No absolute local path or repo root appears in segment bytes
    assert str(repo).encode("utf-8") not in seg_bytes_after_1
    assert str(repo).replace("\\", "/").encode("utf-8") not in seg_bytes_after_1
    assert str(tmp_path).encode("utf-8") not in seg_bytes_after_1
    assert b"D:\\secret" not in seg_bytes_after_1
    assert b"C:\\Users" not in seg_bytes_after_1

    events = _read_all_events("proj-all", home)
    for ev in events:
        summary = (ev.get("payload") or {}).get("summary")
        if summary is not None:
            assert len(summary) <= 300
        for rval in (ev.get("refs") or {}).values():
            assert len(str(rval)) <= 200

    # AC7: Second run adds no events and sources remain byte-identical
    res2 = pmi.run_import("proj-all", cfg, home=home)
    assert res2["errors"] == []
    assert res2["emitted"] == 0
    assert _read_all_segment_bytes("proj-all", home) == seg_bytes_after_1
    assert _snapshot_tree_hashes(sources_dir) == sources_before
    assert hashlib.sha256(notes_file.read_bytes()).hexdigest() == notes_hash_before


# ---------------------------------------------------------------------------
# AC8: No agent_broker_mcp import
# ---------------------------------------------------------------------------


def test_ac8_no_agent_broker_mcp_import() -> None:
    src = (REPO_ROOT / "project_map_import.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module.split(".")[0])
    assert "agent_broker_mcp" not in imported
