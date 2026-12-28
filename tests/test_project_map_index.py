"""tests/test_project_map_index.py

Tests for project_map_index module using isolated tmp_path homes only.
"""

from __future__ import annotations

import ast
import json
import multiprocessing
from pathlib import Path
import sqlite3
import subprocess
import sys
import time
import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import project_map_events as pme  # noqa: E402
import project_map_index as pmi  # noqa: E402


@pytest.fixture(autouse=True)
def _isolate_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGENT_BROKER_HOME", str(tmp_path))
    pme._WRITERS_CACHE.clear()


def _mp_writer_worker(home_str: str, project: str, host: str, count: int, prefix: str) -> int:
    writer = pme.EventWriter(project=project, home=home_str, host=host)
    for i in range(count):
        writer.append(
            "issue.opened",
            {"title": f"{prefix}-issue-{i}", "area": "core", "status": "open"},
            refs={"issue": f"{prefix}-{i}"},
            actor={"host": host},
            event_id=f"{prefix}-{i:05d}",
        )
        time.sleep(0.002)
    return count


def _mp_catchup_worker(
    home_str: str,
    project: str,
    stop_event: Any,
    iterations: int,
) -> dict[str, int]:
    calls = 0
    total_new = 0
    while calls < iterations and not stop_event.is_set():
        res = pmi.catch_up(project, home=home_str)
        calls += 1
        total_new += res["new_events"]
        time.sleep(0.003)
    res = pmi.catch_up(project, home=home_str)
    calls += 1
    total_new += res["new_events"]
    return {"calls": calls, "total_new": total_new}


def test_ac1_all_event_types_and_connection_pragmas(tmp_path: Path) -> None:
    project = "proj-ac1"
    w = pme.EventWriter(project, home=tmp_path, host="cli")

    # 1. area.declared
    w.append(
        "area.declared",
        {
            "name": "auth",
            "path_globs": ["src/auth/*.py"],
            "branch": "main",
            "description": "Authentication subsystem",
            "tags": ["security"],
        },
        ts="2026-11-25T10:00:00Z",
    )

    # 2. issue.opened (with area -> in_area edge)
    ev_issue_open = w.append(
        "issue.opened",
        {"title": "Login token refresh bug", "text": "Token expires early", "area": "auth"},
        refs={"issue": "iss-1"},
        ts="2026-11-25T10:01:00Z",
    )

    # 3. issue.updated (only updates status, keeps title & area)
    w.append(
        "issue.updated",
        {"status": "in_progress"},
        refs={"issue": "iss-1"},
        ts="2026-11-25T10:02:00Z",
    )

    # 4. anchor.proposed & 5. anchor.verified (path normalization + touches)
    w.append(
        "anchor.proposed",
        {"anchor_kind": "file", "path": "./src\\auth\\login.py"},
        refs={"issue": "iss-1"},
        trust="pending",
        ts="2026-11-25T10:03:00Z",
    )
    w.append(
        "anchor.verified",
        {"anchor_kind": "sym", "path": "./src\\auth\\login.py", "qualname": "refresh_token"},
        refs={"issue": "iss-1"},
        trust="verified",
        ts="2026-11-25T10:04:00Z",
    )
    w.append(
        "anchor.verified",
        {"anchor_kind": "test", "test_id": "tests/test_auth.py::test_refresh"},
        refs={"issue": "iss-1"},
        ts="2026-11-25T10:04:10Z",
    )
    w.append(
        "anchor.proposed",
        {"anchor_kind": "endpoint", "endpoint": "POST /v1/token"},
        refs={"issue": "iss-1"},
        ts="2026-11-25T10:04:20Z",
    )
    w.append(
        "anchor.proposed",
        {"anchor_kind": "check", "check_name": "pytest-auth"},
        refs={"issue": "iss-1"},
        ts="2026-11-25T10:04:30Z",
    )

    # 6. attempt.started (for, on_branch, allowed)
    w.append(
        "attempt.started",
        {
            "model": "hydrogen",
            "effort": "high",
            "lane": "workhorse",
            "branch": "fix/token-refresh",
            "base_commit": "abc000",
            "dirty": False,
            "allowed_files": ["./src\\auth\\login.py", "tests/test_auth.py"],
            "goal": "Fix refresh expiry",
            "work_package_id": "WP-1",
        },
        refs={"attempt": "att-1", "issue": "iss-1"},
        ts="2026-11-25T10:05:00Z",
    )

    # 7. commit.recorded (label truncated to 80 chars, on_branch, changed, produced)
    long_first_line = "Fix token refresh edge case " + ("x" * 100)
    w.append(
        "commit.recorded",
        {
            "sha": "deadbeef1234",
            "branch": "fix/token-refresh",
            "files": ["./src\\auth\\login.py"],
            "message": f"{long_first_line}\n\nDetailed body line",
        },
        refs={"attempt": "att-1"},
        ts="2026-11-25T10:06:00Z",
    )

    # 8. attempt.finished (produced, changed file/sym, regressed test & issue:)
    w.append(
        "attempt.finished",
        {
            "status": "completed",
            "result_commit": "deadbeef1234",
            "changed_files": ["src/auth/login.py"],
            "changed_symbols": ["./src\\auth\\login.py::refresh_token"],
            "checks": ["pytest -q"],
            "risks": ["low"],
            "regressions": ["test_old_token", "issue:iss-99"],
            "summary": "Fixed refresh token check",
        },
        refs={"attempt": "att-1"},
        ts="2026-11-25T10:07:00Z",
    )

    # 9. deploy.recorded (deploys, in_area)
    w.append(
        "deploy.recorded",
        {
            "target": "staging",
            "release_id": "rel-2026-11-25",
            "rollback": "rel-2026-11-24",
            "status": "succeeded",
        },
        refs={"commit": "deadbeef1234", "area": "auth"},
        ts="2026-11-25T10:08:00Z",
    )

    # 10. decision.recorded (about issue & attempt)
    w.append(
        "decision.recorded",
        {"verdict": "approved", "summary": "Keep 15m TTL", "complexity": "bounded"},
        refs={"decision": "dec-1", "issue": "iss-1", "attempt": "att-1"},
        ts="2026-11-25T10:09:00Z",
    )

    # 11. handoff.stage (records issue, attempt, commit)
    w.append(
        "handoff.stage",
        {
            "path": "./docs/handoff.md",
            "anchor": "auth-fix",
            "stage_kind": "review",
            "summary": "Ready for verification",
            "status": "open",
        },
        refs={"issue": "iss-1", "attempt": "att-1", "commit": "deadbeef1234"},
        ts="2026-11-25T10:10:00Z",
    )

    # 12. note.linked (about issue & attempt)
    w.append(
        "note.linked",
        {"note_id": "n_010203040506", "kind": "worked", "status": "verified", "summary": "Verified fix"},
        refs={"issue": "iss-1", "attempt": "att-1"},
        ts="2026-11-25T10:11:00Z",
    )

    # 13. capture.gap
    ev_gap = w.append(
        "capture.gap",
        {"source": "git-hook", "reason": "hook disabled", "count": 2},
        ts="2026-11-25T10:12:00Z",
    )

    # 14. issue.closed
    w.append(
        "issue.closed",
        {"resolution": "fixed"},
        refs={"issue": "iss-1"},
        ts="2026-11-25T10:13:00Z",
    )

    # 15. correction
    w.append(
        "correction",
        {"reason": "clarify title", "fields": {"label": "Token refresh expiry bug"}},
        refs={"target_event": ev_issue_open["id"]},
        ts="2026-11-25T10:14:00Z",
    )

    # Also test skipped event (issue.updated lacking refs.issue)
    ev_skipped = w.append(
        "issue.updated",
        {"status": "blocked"},
        refs={},
        ts="2026-11-25T10:15:00Z",
    )

    summary = pmi.catch_up(project, home=tmp_path)
    assert summary["new_events"] == 19
    assert summary["duplicates"] == 0
    assert summary["corrupt"] == 0
    assert summary["torn_tails"] == 0

    map_dir = tmp_path / "projects" / project / "map"
    assert (map_dir / "CURRENT").read_text(encoding="utf-8").strip() == "gen-000001.sqlite"
    assert (map_dir / "gen-000001.sqlite").is_file()

    # Verify connection pragmas
    conn = pmi.open_projection(project, home=tmp_path, catch_up=False)
    try:
        assert conn.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
        assert conn.execute("PRAGMA busy_timeout").fetchone()[0] == 10000
        assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        skipped_row = conn.execute(
            "SELECT event_id, reason FROM skipped WHERE event_id = ?", (ev_skipped["id"],)
        ).fetchone()
        assert skipped_row is not None
        assert conn.execute("SELECT 1 FROM events WHERE id = ?", (ev_skipped["id"],)).fetchone() is not None
    finally:
        conn.close()

    # Check nodes & edges per type
    area_node = pmi.get_node(project, "area:auth", home=tmp_path, catch_up=False)
    assert area_node is not None
    assert area_node["kind"] == "area"
    assert area_node["data"]["path_globs"] == ["src/auth/*.py"]

    issue_node = pmi.get_node(project, "issue:iss-1", home=tmp_path, catch_up=False)
    assert issue_node is not None
    assert issue_node["status"] == "closed"
    assert issue_node["label"] == "Token refresh expiry bug"
    assert {(e["dst"], e["kind"]) for e in issue_node["edges"] if e["src"] == "issue:iss-1"} >= {
        ("area:auth", "in_area"),
        ("file:src/auth/login.py", "touches"),
        ("sym:src/auth/login.py::refresh_token", "touches"),
        ("test:tests/test_auth.py::test_refresh", "touches"),
        ("endpoint:POST /v1/token", "touches"),
        ("check:pytest-auth", "touches"),
    }

    attempt_node = pmi.get_node(project, "attempt:att-1", home=tmp_path, catch_up=False)
    assert attempt_node is not None
    assert attempt_node["status"] == "completed"
    assert attempt_node["data"]["summary"] == "Fixed refresh token check"
    assert {(e["dst"], e["kind"]) for e in attempt_node["edges"] if e["src"] == "attempt:att-1"} >= {
        ("issue:iss-1", "for"),
        ("branch:fix/token-refresh", "on_branch"),
        ("file:src/auth/login.py", "allowed"),
        ("file:tests/test_auth.py", "allowed"),
        ("commit:deadbeef1234", "produced"),
        ("file:src/auth/login.py", "changed"),
        ("sym:src/auth/login.py::refresh_token", "changed"),
        ("test:test_old_token", "regressed"),
        ("issue:iss-99", "regressed"),
    }

    commit_node = pmi.get_node(project, "commit:deadbeef1234", home=tmp_path, catch_up=False)
    assert commit_node is not None
    assert len(commit_node["label"]) == 80
    assert commit_node["label"] == long_first_line[:80]
    assert {(e["dst"], e["kind"]) for e in commit_node["edges"] if e["src"] == "commit:deadbeef1234"} >= {
        ("branch:fix/token-refresh", "on_branch"),
        ("file:src/auth/login.py", "changed"),
    }

    deploy_node = pmi.get_node(project, "deploy:rel-2026-11-25", home=tmp_path, catch_up=False)
    assert deploy_node is not None
    assert deploy_node["data"]["target"] == "staging"
    assert deploy_node["data"]["rollback"] == "rel-2026-11-24"
    assert {(e["dst"], e["kind"]) for e in deploy_node["edges"]} == {
        ("commit:deadbeef1234", "deploys"),
        ("area:auth", "in_area"),
    }

    dec_node = pmi.get_node(project, "decision:dec-1", home=tmp_path, catch_up=False)
    assert dec_node is not None
    assert {(e["dst"], e["kind"]) for e in dec_node["edges"]} == {
        ("issue:iss-1", "about"),
        ("attempt:att-1", "about"),
    }

    handoff_node = pmi.get_node(project, "handoff:docs/handoff.md#auth-fix", home=tmp_path, catch_up=False)
    assert handoff_node is not None
    assert {(e["dst"], e["kind"]) for e in handoff_node["edges"]} == {
        ("issue:iss-1", "records"),
        ("attempt:att-1", "records"),
        ("commit:deadbeef1234", "records"),
    }

    note_node = pmi.get_node(project, "note:n_010203040506", home=tmp_path, catch_up=False)
    assert note_node is not None
    assert {(e["dst"], e["kind"]) for e in note_node["edges"]} == {
        ("issue:iss-1", "about"),
        ("attempt:att-1", "about"),
    }

    gap_node = pmi.get_node(project, f"gap:{ev_gap['id']}", home=tmp_path, catch_up=False)
    assert gap_node is not None
    assert gap_node["kind"] == "gap"

    # Also check neighbors helper filters by kind
    att_neighbors = pmi.neighbors(project, "attempt:att-1", kinds=["regressed"], home=tmp_path, catch_up=False)
    assert {n["id"] for n in att_neighbors} == {"test:test_old_token", "issue:iss-99"}


def test_ac2_duplicate_event_id_deduplicated_and_no_double_projection(tmp_path: Path) -> None:
    project = "proj-ac2"
    w1 = pme.EventWriter(project, home=tmp_path, host="host-a")
    w2 = pme.EventWriter(project, home=tmp_path, host="host-b")

    w1.append(
        "issue.opened",
        {"title": "Original title", "area": "core"},
        refs={"issue": "iss-dup"},
        event_id="det-event-0001",
        ts="2026-11-25T10:00:00Z",
    )
    # Same deterministic id appended a second time with altered payload
    w2.append(
        "issue.opened",
        {"title": "Should be ignored", "area": "other"},
        refs={"issue": "iss-dup"},
        event_id="det-event-0001",
        ts="2026-11-25T10:05:00Z",
    )

    res = pmi.catch_up(project, home=tmp_path)
    assert res["new_events"] == 1
    assert res["duplicates"] == 1

    conn = pmi.open_projection(project, home=tmp_path, catch_up=False)
    try:
        cnt = conn.execute("SELECT COUNT(*) FROM events WHERE id = 'det-event-0001'").fetchone()[0]
        assert cnt == 1
        ne_cnt = conn.execute("SELECT COUNT(*) FROM node_events WHERE event_id = 'det-event-0001'").fetchone()[0]
        assert ne_cnt == 1
    finally:
        conn.close()

    node = pmi.get_node(project, "issue:iss-dup", home=tmp_path, catch_up=False)
    assert node is not None
    assert node["label"] == "Original title"
    assert node["area"] == "core"


def test_ac3_incremental_catch_up(tmp_path: Path) -> None:
    project = "proj-ac3"
    w = pme.EventWriter(project, home=tmp_path, host="cli")
    w.append("area.declared", {"name": "api"}, event_id="ev-inc-0001")

    r1 = pmi.catch_up(project, home=tmp_path)
    assert r1["new_events"] == 1
    assert r1["segments"] == 1

    conn = pmi.open_projection(project, home=tmp_path, catch_up=False)
    try:
        offset1 = conn.execute(
            "SELECT offset FROM segments WHERE name = ?", (w.segment_path.name,)
        ).fetchone()[0]
        assert offset1 == w.segment_path.stat().st_size
    finally:
        conn.close()

    # Immediate second call finds 0 new events
    r2 = pmi.catch_up(project, home=tmp_path)
    assert r2["new_events"] == 0
    assert r2["duplicates"] == 0

    # Append later -> picked up
    w.append("issue.opened", {"title": "New API issue", "area": "api"}, event_id="ev-inc-0002")
    r3 = pmi.catch_up(project, home=tmp_path)
    assert r3["new_events"] == 1

    conn = pmi.open_projection(project, home=tmp_path, catch_up=False)
    try:
        offset2 = conn.execute(
            "SELECT offset FROM segments WHERE name = ?", (w.segment_path.name,)
        ).fetchone()[0]
        assert offset2 > offset1
        assert offset2 == w.segment_path.stat().st_size
    finally:
        conn.close()


def test_ac4_torn_tail_and_corrupt_lines(tmp_path: Path) -> None:
    project = "proj-ac4"
    w = pme.EventWriter(project, home=tmp_path, host="cli")
    w.append("issue.opened", {"title": "First valid"}, refs={"issue": "iss-1"}, event_id="ev-valid-001")

    # Append a corrupt complete line, another valid line, and a torn tail (no trailing newline)
    valid2 = json.dumps(
        {
            "v": 1,
            "id": "ev-valid-002",
            "ts": "2026-11-25T10:02:00Z",
            "project": project,
            "type": "issue.opened",
            "actor": {},
            "refs": {"issue": "iss-2"},
            "causes": [],
            "trust": "machine",
            "payload": {"title": "Second valid"},
        }
    )
    partial_line = json.dumps(
        {
            "v": 1,
            "id": "ev-torn-0003",
            "ts": "2026-11-25T10:03:00Z",
            "project": project,
            "type": "issue.opened",
            "actor": {},
            "refs": {"issue": "iss-3"},
            "causes": [],
            "trust": "machine",
            "payload": {"title": "Completed later"},
        }
    )
    half1, half2 = partial_line[:45], partial_line[45:] + "\n"

    with open(w.segment_path, "ab") as f:
        f.write(b"{not-valid-json\n")
        f.write((valid2 + "\n").encode("utf-8"))
        f.write(half1.encode("utf-8"))

    r1 = pmi.catch_up(project, home=tmp_path)
    assert r1["new_events"] == 2
    assert r1["corrupt"] == 1
    assert r1["torn_tails"] == 1

    assert pmi.get_node(project, "issue:iss-1", home=tmp_path, catch_up=False) is not None
    assert pmi.get_node(project, "issue:iss-2", home=tmp_path, catch_up=False) is not None
    assert pmi.get_node(project, "issue:iss-3", home=tmp_path, catch_up=False) is None

    conn = pmi.open_projection(project, home=tmp_path, catch_up=False)
    try:
        seg_row = conn.execute(
            "SELECT torn_tail, corrupt, events FROM segments WHERE name = ?", (w.segment_path.name,)
        ).fetchone()
        assert seg_row["torn_tail"] == 1
        assert seg_row["corrupt"] == 1
        assert seg_row["events"] == 2
        corrupt_rows = conn.execute("SELECT segment, offset, reason FROM corrupt").fetchall()
        assert len(corrupt_rows) == 1
        assert corrupt_rows[0]["segment"] == w.segment_path.name
    finally:
        conn.close()

    # Complete the torn tail
    with open(w.segment_path, "ab") as f:
        f.write(half2.encode("utf-8"))

    r2 = pmi.catch_up(project, home=tmp_path)
    assert r2["new_events"] == 1
    assert r2["torn_tails"] == 0
    assert pmi.get_node(project, "issue:iss-3", home=tmp_path, catch_up=False) is not None

    conn = pmi.open_projection(project, home=tmp_path, catch_up=False)
    try:
        seg_row = conn.execute(
            "SELECT torn_tail FROM segments WHERE name = ?", (w.segment_path.name,)
        ).fetchone()
        assert seg_row["torn_tail"] == 0
    finally:
        conn.close()


def test_ac5_concurrent_writers_and_catchup_processes(tmp_path: Path) -> None:
    project = "proj-ac5"
    ctx = multiprocessing.get_context("spawn")
    stop_event = ctx.Event()

    w1 = ctx.Process(target=_mp_writer_worker, args=(str(tmp_path), project, "host-1", 40, "w1"))
    w2 = ctx.Process(target=_mp_writer_worker, args=(str(tmp_path), project, "host-2", 40, "w2"))
    c1 = ctx.Process(target=_mp_catchup_worker, args=(str(tmp_path), project, stop_event, 60))
    c2 = ctx.Process(target=_mp_catchup_worker, args=(str(tmp_path), project, stop_event, 60))

    w1.start()
    w2.start()
    c1.start()
    c2.start()

    w1.join(timeout=30)
    w2.join(timeout=30)
    stop_event.set()
    c1.join(timeout=30)
    c2.join(timeout=30)

    assert w1.exitcode == 0
    assert w2.exitcode == 0
    assert c1.exitcode == 0
    assert c2.exitcode == 0

    pmi.catch_up(project, home=tmp_path)

    segments = pme.list_segments(project, home=tmp_path)
    assert len(segments) == 2
    lines_written = sum(len(seg.read_text(encoding="utf-8").splitlines()) for seg in segments)
    assert lines_written == 80

    conn = pmi.open_projection(project, home=tmp_path, catch_up=False)
    try:
        ev_count = conn.execute("SELECT COUNT(*) FROM events").fetchone()[0]
        distinct_ids = conn.execute("SELECT COUNT(DISTINCT id) FROM events").fetchone()[0]
        assert ev_count == lines_written
        assert distinct_ids == lines_written
    finally:
        conn.close()


def test_ac6_rebuild_generations_and_open_old_reader(tmp_path: Path) -> None:
    project = "proj-ac6"
    w = pme.EventWriter(project, home=tmp_path, host="cli")
    w.append("area.declared", {"name": "core"}, event_id="ev-reb-0001", ts="2026-11-25T10:00:00Z")
    w.append(
        "issue.opened",
        {"title": "Before rebuild", "area": "core"},
        refs={"issue": "iss-1"},
        event_id="ev-reb-0002",
        ts="2026-11-25T10:01:00Z",
    )
    w.append(
        "anchor.verified",
        {"anchor_kind": "file", "path": "core.py"},
        refs={"issue": "iss-1"},
        event_id="ev-reb-0003",
        ts="2026-11-25T10:02:00Z",
    )

    pmi.catch_up(project, home=tmp_path)
    map_dir = tmp_path / "projects" / project / "map"
    gen1_path = map_dir / "gen-000001.sqlite"
    assert gen1_path.is_file()

    # Open reader on generation 1 and keep it open across rebuilds
    old_conn = pmi.open_projection(project, home=tmp_path, catch_up=False)
    try:
        old_nodes = {
            tuple(r)
            for r in old_conn.execute(
                "SELECT id, kind, label, area, status, trust, first_ts, last_ts, data FROM nodes ORDER BY id"
            ).fetchall()
        }
        old_edges = {
            tuple(r)
            for r in old_conn.execute(
                "SELECT src, dst, kind, trust, event_id, ts FROM edges ORDER BY src, dst, kind"
            ).fetchall()
        }

        # Rebuild -> generation 2
        reb2 = pmi.rebuild(project, home=tmp_path)
        assert reb2["generation"] == 2
        assert (map_dir / "CURRENT").read_text(encoding="utf-8").strip() == "gen-000002.sqlite"
        assert (map_dir / "gen-000002.sqlite").is_file()
        assert gen1_path.is_file()

        new_conn = pmi.open_projection(project, home=tmp_path, catch_up=False)
        try:
            new_nodes = {
                tuple(r)
                for r in new_conn.execute(
                    "SELECT id, kind, label, area, status, trust, first_ts, last_ts, data FROM nodes ORDER BY id"
                ).fetchall()
            }
            new_edges = {
                tuple(r)
                for r in new_conn.execute(
                    "SELECT src, dst, kind, trust, event_id, ts FROM edges ORDER BY src, dst, kind"
                ).fetchall()
            }
            assert new_nodes == old_nodes
            assert new_edges == old_edges
        finally:
            new_conn.close()

        # Rebuild -> generation 3 while gen-1 is still held open (PermissionError ignored on Windows)
        reb3 = pmi.rebuild(project, home=tmp_path)
        assert reb3["generation"] == 3
        assert (map_dir / "CURRENT").read_text(encoding="utf-8").strip() == "gen-000003.sqlite"
        assert (map_dir / "gen-000002.sqlite").is_file()  # immediate previous kept

        # Old reader on generation 1 still answers queries and file was never renamed
        assert gen1_path.is_file()
        assert old_conn.execute("SELECT label FROM nodes WHERE id = 'issue:iss-1'").fetchone()[0] == "Before rebuild"
    finally:
        old_conn.close()

    # Now gen-1 is closed; rebuilding to gen-4 cleans up gen-1 and gen-2, keeps gen-3 & gen-4
    reb4 = pmi.rebuild(project, home=tmp_path)
    assert reb4["generation"] == 4
    assert (map_dir / "gen-000003.sqlite").is_file()
    assert (map_dir / "gen-000004.sqlite").is_file()
    assert not gen1_path.exists()
    assert not (map_dir / "gen-000002.sqlite").exists()


def test_ac7_correction_updates_allowed_fields_only_and_keeps_original_event(tmp_path: Path) -> None:
    project = "proj-ac7"
    w = pme.EventWriter(project, home=tmp_path, host="cli")
    orig = w.append(
        "issue.opened",
        {"title": "Original label", "area": "old-area", "status": "open", "text": "Original body"},
        refs={"issue": "iss-corr"},
        trust="machine",
        event_id="ev-orig-0001",
        ts="2026-11-25T10:00:00Z",
    )

    w.append(
        "correction",
        {
            "reason": "fix metadata",
            "fields": {
                "label": "Corrected label",
                "status": "triaged",
                "area": "new-area",
                "summary": "Short corrected summary",
                "trust": "verified",
                "kind": "deploy",
                "unexpected": "must_be_ignored",
            },
        },
        refs={"target_event": orig["id"]},
        event_id="ev-corr-0002",
        ts="2026-11-25T10:01:00Z",
    )

    pmi.catch_up(project, home=tmp_path)
    node = pmi.get_node(project, "issue:iss-corr", home=tmp_path, catch_up=False)
    assert node is not None
    assert node["label"] == "Corrected label"
    assert node["status"] == "triaged"
    assert node["area"] == "new-area"
    assert node["data"]["summary"] == "Short corrected summary"
    assert node["trust"] == "machine"  # ignored
    assert node["kind"] == "issue"     # ignored
    assert "unexpected" not in node["data"]

    conn = pmi.open_projection(project, home=tmp_path, catch_up=False)
    try:
        corr_row = conn.execute(
            "SELECT event_id, target_event, reason, fields FROM corrections WHERE event_id = 'ev-corr-0002'"
        ).fetchone()
        assert corr_row is not None
        assert corr_row["target_event"] == "ev-orig-0001"
        assert corr_row["reason"] == "fix metadata"

        ev_row = conn.execute("SELECT json FROM events WHERE id = 'ev-orig-0001'").fetchone()
        assert ev_row is not None
        stored_ev = json.loads(ev_row["json"])
        assert stored_ev["payload"]["title"] == "Original label"
        assert stored_ev["payload"]["area"] == "old-area"
        assert stored_ev["payload"]["status"] == "open"
    finally:
        conn.close()


def test_ac8_trust_monotonicity_for_edges_and_nodes(tmp_path: Path) -> None:
    project = "proj-ac8"
    w = pme.EventWriter(project, home=tmp_path, host="cli")

    w.append(
        "anchor.proposed",
        {"anchor_kind": "file", "path": "a.py"},
        refs={"issue": "iss-trust"},
        trust="pending",
        event_id="ev-t-0001",
        ts="2026-11-25T10:00:00Z",
    )
    pmi.catch_up(project, home=tmp_path)

    n1 = pmi.get_node(project, "file:a.py", home=tmp_path, catch_up=False)
    assert n1 is not None
    assert n1["trust"] == "pending"
    assert n1["edges"][0]["trust"] == "pending"

    # Upgrade to verified
    w.append(
        "anchor.verified",
        {"anchor_kind": "file", "path": "a.py"},
        refs={"issue": "iss-trust"},
        trust="verified",
        event_id="ev-t-0002",
        ts="2026-11-25T10:01:00Z",
    )
    pmi.catch_up(project, home=tmp_path)

    n2 = pmi.get_node(project, "file:a.py", home=tmp_path, catch_up=False)
    assert n2 is not None
    assert n2["trust"] == "verified"
    assert n2["edges"][0]["trust"] == "verified"

    # Later proposed does NOT downgrade edge or node
    w.append(
        "anchor.proposed",
        {"anchor_kind": "file", "path": "a.py"},
        refs={"issue": "iss-trust"},
        trust="pending",
        event_id="ev-t-0003",
        ts="2026-11-25T10:02:00Z",
    )
    pmi.catch_up(project, home=tmp_path)

    n3 = pmi.get_node(project, "file:a.py", home=tmp_path, catch_up=False)
    assert n3 is not None
    assert n3["trust"] == "verified"
    assert n3["edges"][0]["trust"] == "verified"

    # Separate node trust lattice: pending -> machine -> verified -> pending
    w.append(
        "issue.opened",
        {"title": "Lattice"},
        refs={"issue": "iss-lat"},
        trust="pending",
        event_id="ev-lat-001",
        ts="2026-11-25T10:03:00Z",
    )
    pmi.catch_up(project, home=tmp_path)
    assert pmi.get_node(project, "issue:iss-lat", home=tmp_path, catch_up=False)["trust"] == "pending"

    w.append(
        "issue.updated",
        {"status": "triaged"},
        refs={"issue": "iss-lat"},
        trust="machine",
        event_id="ev-lat-002",
        ts="2026-11-25T10:04:00Z",
    )
    pmi.catch_up(project, home=tmp_path)
    assert pmi.get_node(project, "issue:iss-lat", home=tmp_path, catch_up=False)["trust"] == "machine"

    w.append(
        "issue.updated",
        {"status": "verified"},
        refs={"issue": "iss-lat"},
        trust="verified",
        event_id="ev-lat-003",
        ts="2026-11-25T10:05:00Z",
    )
    w.append(
        "issue.updated",
        {"status": "reopened"},
        refs={"issue": "iss-lat"},
        trust="pending",
        event_id="ev-lat-004",
        ts="2026-11-25T10:06:00Z",
    )
    pmi.catch_up(project, home=tmp_path)
    assert pmi.get_node(project, "issue:iss-lat", home=tmp_path, catch_up=False)["trust"] == "verified"


def test_ac9_timeline_search_fts_and_like_and_health(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    project = "proj-ac9"
    w = pme.EventWriter(project, home=tmp_path, host="cli")
    w.append(
        "area.declared",
        {"name": "billing"},
        event_id="ev-tl-0001",
        ts="2026-11-25T10:00:00Z",
    )
    w.append(
        "issue.opened",
        {"title": "Invoice PDF rendering crash", "area": "billing"},
        refs={"issue": "iss-b1"},
        event_id="ev-tl-0002",
        ts="2026-11-25T10:01:00Z",
    )
    w.append(
        "issue.opened",
        {"title": "Webhook retry storm", "area": "webhooks"},
        refs={"issue": "iss-w1"},
        event_id="ev-tl-0003",
        ts="2026-11-25T10:02:00Z",
    )
    w.append(
        "issue.updated",
        {"status": "triaged", "area": "billing"},
        refs={"issue": "iss-b1"},
        event_id="ev-tl-0004",
        ts="2026-11-25T10:03:00Z",
    )
    w.append(
        "issue.updated",
        {"status": "bad"},
        refs={},  # skipped
        event_id="ev-tl-0005",
        ts="2026-11-25T10:04:00Z",
    )

    pmi.catch_up(project, home=tmp_path)

    # Timeline newest first + filters + limit
    tl_all = pmi.timeline(project, limit=3, home=tmp_path, catch_up=False)
    assert [e["id"] for e in tl_all] == ["ev-tl-0005", "ev-tl-0004", "ev-tl-0003"]

    tl_issue = pmi.timeline(project, issue="iss-b1", home=tmp_path, catch_up=False)
    assert [e["id"] for e in tl_issue] == ["ev-tl-0004", "ev-tl-0002"]

    tl_area = pmi.timeline(project, area="billing", home=tmp_path, catch_up=False)
    assert [e["id"] for e in tl_area] == ["ev-tl-0004", "ev-tl-0002", "ev-tl-0001"]

    # FTS5 search path
    h1 = pmi.health(project, home=tmp_path, catch_up=False)
    assert h1["fts"] == "on"
    fts_hits = pmi.search(project, "Invoice", home=tmp_path, catch_up=False)
    assert any(n["id"] == "issue:iss-b1" for n in fts_hits)

    # Health fields check
    for req_key in (
        "generation",
        "last_catch_up_at",
        "nodes_by_kind",
        "segments",
        "corrupt",
        "torn_tails",
        "skipped",
    ):
        assert req_key in h1
    assert h1["generation"] == 1
    assert h1["segments"] == 1
    assert h1["corrupt"] == 0
    assert h1["torn_tails"] == 0
    assert h1["skipped"] == 1
    assert h1["nodes_by_kind"]["issue"] == 2
    assert h1["nodes_by_kind"]["area"] == 2
    assert h1["last_catch_up_at"]

    # Force fts off -> LIKE fallback path
    proj_like = "proj-ac9-like"
    w_like = pme.EventWriter(proj_like, home=tmp_path, host="cli")
    w_like.append(
        "issue.opened",
        {"title": "Invoice PDF rendering crash", "area": "billing"},
        refs={"issue": "iss-like-1"},
        event_id="ev-like-0001",
    )
    monkeypatch.setattr(pmi, "_fts5_available", lambda: False)
    pmi.catch_up(proj_like, home=tmp_path)

    h_like = pmi.health(proj_like, home=tmp_path, catch_up=False)
    assert h_like["fts"] == "off"
    like_hits = pmi.search(proj_like, "PDF render", home=tmp_path, catch_up=False)
    assert [n["id"] for n in like_hits] == ["issue:iss-like-1"]

    # Also verify forcing meta fts='off' on existing DB uses LIKE
    conn = pmi.open_projection(project, home=tmp_path, catch_up=False)
    try:
        conn.execute("UPDATE meta SET value = 'off' WHERE key = 'fts'")
    finally:
        conn.close()
    like_hits_2 = pmi.search(project, "Webhook retry", home=tmp_path, catch_up=False)
    assert [n["id"] for n in like_hits_2] == ["issue:iss-w1"]


def test_ac10_no_agent_broker_mcp_import() -> None:
    src_path = REPO_ROOT / "project_map_index.py"
    tree = ast.parse(src_path.read_text(encoding="utf-8"), filename=str(src_path))
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module.split(".")[0])
    assert "agent_broker_mcp" not in imported

    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys, project_map_index; assert 'agent_broker_mcp' not in sys.modules",
        ],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
