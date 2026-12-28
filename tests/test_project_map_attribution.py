"""Synthetic coverage for Switchboard attribution and attempt rollups."""

from contextlib import closing
import json
from pathlib import Path
import sqlite3

import pytest

import project_map_events as pme
import project_map_export as pmx
import project_map_import as pmi
import project_map_index as pidx


PROJECT = "juniper-map"
ALIAS = "juniper-old"
OTHER = "spruce-map"
STAMP = "2026-01-02T10:00:00Z"


@pytest.fixture(autouse=True)
def isolate_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGENT_BROKER_HOME", str(tmp_path))


def _events(home: Path) -> dict[str, dict]:
    return {
        event["id"]: event
        for segment in pme.list_segments(PROJECT, home=home)
        for event, _ in pme.iter_events(segment)
    }


def test_import_preserves_project_and_package_and_replays(tmp_path: Path) -> None:
    registry = tmp_path / "code-graph" / "projects.json"
    registry.parent.mkdir()
    registry.write_text(json.dumps({OTHER: {"root": "other-repo", "out_dir": "other-index"}}), encoding="utf-8")
    db = tmp_path / "source.sqlite"
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute(
            "CREATE TABLE flash_requests (id TEXT, project TEXT, topic TEXT, root_path TEXT, "
            "work_package_id TEXT, prompt TEXT, status TEXT, created_at TEXT, completed_at TEXT)"
        )
        conn.executemany(
            "INSERT INTO flash_requests VALUES (?, ?, ?, ?, ?, ?, 'failed', ?, ?)",
            [
                ("alias", ALIAS, "build", None, "WP-COLUMN", "Package ID: WP-PROMPT", STAMP, STAMP),
                ("canonical", PROJECT, None, None, None, "Package ID: WP-LEGACY\nReview src/build.py", STAMP, STAMP),
                ("elsewhere", OTHER, "build", "example-repo", "WP-FOREIGN", "Example", STAMP, STAMP),
                ("unattributed", None, None, "example-repo-other", "WP-WITHOUT-PROJECT", "Review src/build.py", STAMP, STAMP),
                ("by-root", "legacy-workstream", None, "example-repo/subdir", "WP-ROOT", "Review src/build.py", STAMP, STAMP),
                ("by-topic", None, "build", None, "WP-TOPIC", "Example", STAMP, STAMP),
            ],
        )

    bundles = tmp_path / "quarantine"
    for name, manifest, details in (
        ("same-1234567890ab", {"project": ALIAS, "package_id": "WP-MANIFEST", "topic": "build"}, {}),
        ("other-1234567890ab", {"project": OTHER, "topic": "build"}, {}),
        ("missing-1234567890ab", {}, {"work_package_id": "WP-UNKNOWN"}),
        ("structured-1234567890ab", {}, {"payload": {"project": PROJECT, "work_package_id": "WP-NESTED"}}),
    ):
        bundle = bundles / "20260102" / name
        bundle.mkdir(parents=True)
        (bundle / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
        (bundle / "structured_output.json").write_text(json.dumps(details), encoding="utf-8")

    config = pmi.load_config({
        "areas": [{"name": "tools", "path_globs": ["src/*.py"]}],
        "topic_areas": {"build": "tools"},
        "switchboard": {
            "state_db": str(db),
            "quarantine_dir": str(bundles),
            "match": {"projects": [ALIAS], "root_prefixes": ["example-repo"]},
        },
    })
    sources = ["switchboard", "quarantine"]
    result = pmi.run_import(PROJECT, config, sources=sources, home=tmp_path)
    assert result["errors"] == []
    assert result["emitted"] == 13
    assert result["skipped_other_project"] == 2
    assert all(result["sources"][source]["skipped_other_project"] == 1 for source in sources)

    events = _events(tmp_path)
    expected = {
        "alias": (ALIAS, "WP-COLUMN", "tools", "WP-PROMPT"),
        "canonical": (PROJECT, "WP-LEGACY", "tools", "WP-LEGACY"),
        "unattributed": (None, "WP-WITHOUT-PROJECT", "_unassigned", "flash_requests-4"),
        "by-root": ("legacy-workstream", "WP-ROOT", "tools", "flash_requests-5"),
        "by-topic": (None, "WP-TOPIC", "tools", "flash_requests-6"),
    }
    for row_id, (project, package, area, attempt) in expected.items():
        for phase in ("start", "finish"):
            refs = events[pmi.make_event_id("sb", "flash_requests", row_id, phase)]["refs"]
            assert refs.get("project") == project
            assert refs["package"] == package
            assert refs["area"] == area
            assert refs["attempt"] == attempt

    quarantined = {e["refs"]["attempt"]: e["refs"] for e in events.values() if e["actor"]["lane"] == "quarantine"}
    assert quarantined["same"] == {"attempt": "same", "project": ALIAS, "package": "WP-MANIFEST", "area": "tools"}
    assert quarantined["missing"] == {"attempt": "missing", "package": "WP-UNKNOWN", "area": "_unassigned"}
    assert quarantined["structured"]["project"] == PROJECT
    assert quarantined["structured"]["package"] == "WP-NESTED"
    assert pmi.make_event_id("q", "same-1234567890ab") in events

    ledger_replay = pmi.import_switchboard(PROJECT, config, home=tmp_path, state={})
    assert ledger_replay["emitted"] == 0
    assert ledger_replay["skipped_existing"] == 10
    assert ledger_replay["skipped_other_project"] == 1
    replay = pmi.run_import(PROJECT, config, sources=sources, home=tmp_path)
    assert replay["emitted"] == 0
    assert replay["sources"]["quarantine"]["skipped_existing"] == 3
    assert _events(tmp_path) == events


def test_projection_resolves_areas_for_already_indexed_attempts(tmp_path: Path) -> None:
    writer = pme.EventWriter(PROJECT, home=tmp_path)
    writer.append("attempt.finished", {"status": "refused"}, {"attempt": "older"}, ts=STAMP)
    writer.append("attempt.started", {}, {"attempt": "assigned", "area": "tools", "issue": "sample-issue"}, ts=STAMP)
    writer.append("attempt.finished", {"status": "failed"}, {"attempt": "assigned"}, ts=STAMP)
    writer.append("attempt.finished", {"status": "failed"}, {"attempt": "linked", "issue": "sample-issue"}, ts=STAMP)
    writer.append("issue.opened", {"title": "Sample", "area": "build"}, {"issue": "sample-issue"}, ts=STAMP)
    original = writer.segment_path.read_bytes()

    pidx.catch_up(PROJECT, home=tmp_path)
    with closing(pidx.open_projection(PROJECT, home=tmp_path, catch_up=False)) as conn, conn:
        conn.execute("UPDATE nodes SET area = NULL WHERE id = 'attempt:older'")
        conn.execute("UPDATE nodes SET area = '_unassigned' WHERE id = 'attempt:linked'")
        conn.execute("DELETE FROM nodes WHERE id = 'area:_unassigned'")

    assert pidx.catch_up(PROJECT, home=tmp_path)["new_events"] == 0
    assert pidx.get_node(PROJECT, "attempt:older", home=tmp_path)["area"] == "_unassigned"
    assert pidx.get_node(PROJECT, "attempt:assigned", home=tmp_path)["area"] == "tools"
    assert pidx.get_node(PROJECT, "attempt:linked", home=tmp_path)["area"] == "build"
    hub = pidx.get_node(PROJECT, "area:_unassigned", home=tmp_path)
    assert (hub["kind"], hub["area"], hub["label"]) == ("area", "_unassigned", "Unassigned")
    assert writer.segment_path.read_bytes() == original

    writer.append("issue.updated", {"area": "release"}, {"issue": "sample-issue"}, ts=STAMP)
    assert pidx.get_node(PROJECT, "attempt:linked", home=tmp_path)["area"] == "release"
    assert pidx.get_node(PROJECT, "attempt:assigned", home=tmp_path)["area"] == "tools"


@pytest.mark.parametrize("mode", ["demo", "local"])
def test_export_rolls_up_only_unlinked_failures(tmp_path: Path, mode: str) -> None:
    writer = pme.EventWriter(PROJECT, home=tmp_path)
    for i in range(23):
        refs = {"attempt": f"refused-{i:02d}"}
        writer.append("attempt.started", {"lane": "flash", "model": "example-model", "branch": "sample"}, refs, ts=STAMP)
        writer.append("attempt.finished", {"status": "refused", "changed_files": ["src/build.py"]}, refs, ts=STAMP)
    for attempt, status, lane, area in (
        ("flash-tools", "refused", "flash", "tools"),
        ("bundle", "refused", "quarantine", "_unassigned"),
        ("failed", "failed", "flash", "_unassigned"),
        ("rejected", "rejected", "flash", "_unassigned"),
        ("error", "error", "flash", "_unassigned"),
    ):
        writer.append("attempt.finished", {"status": status}, {"attempt": attempt, "area": area}, actor={"lane": lane}, ts=STAMP)
    writer.append("attempt.started", {}, {"attempt": "linked", "issue": "sample-issue"}, ts=STAMP)
    writer.append("attempt.finished", {"status": "failed"}, {"attempt": "linked"}, ts=STAMP)
    writer.append("attempt.finished", {"status": "error"}, {"attempt": "finish-linked", "issue": "sample-issue"}, ts=STAMP)
    writer.append("issue.opened", {"title": "Sample", "area": "release"}, {"issue": "sample-issue"}, ts=STAMP)
    writer.append("attempt.finished", {"status": "completed"}, {"attempt": "success"}, ts=STAMP)

    graph = pmx.build_graph(PROJECT, home=tmp_path, mode=mode)
    assert set(graph) == {"meta", "areas", "nodes", "links"}
    assert set(graph["meta"]) == {"project", "generated_at", "counts", "time_range", "mode", "truncated", "attempt_rollup_removed"}
    assert graph["meta"]["attempt_rollup_removed"] == 22
    assert graph["meta"]["counts"]["attempt"] == 9
    assert graph["meta"]["time_range"] == {"min": STAMP, "max": STAMP}
    assert graph["meta"]["mode"] == mode

    nodes = {n["id"]: n for n in graph["nodes"]}
    assert {"attempt:success", "attempt:linked", "attempt:finish-linked", "issue:sample-issue"} <= nodes.keys()
    assert nodes["attempt:linked"]["area"] == nodes["attempt:finish-linked"]["area"] == "release"
    assert {"name": "release", "id": "area:release", "count": 3} in graph["areas"]
    assert nodes["area:_unassigned"]["label"] == "Unassigned"
    success = nodes["attempt:success"]
    assert set(success) == {"id", "kind", "label", "area", "status", "trust", "ts", "last_ts", "degree", "details"}
    assert success["details"] == pmx._empty_details()
    assert success["status"] == "completed"
    groups = {(n["area"], n["details"]["lane"], n["status"]): n for n in nodes.values() if "count" in n["details"]}
    assert set(groups) == {
        ("tools", "flash", "refused"), ("_unassigned", "quarantine", "refused"),
        *(("_unassigned", "flash", status) for status in ("refused", "failed", "rejected", "error")),
    }
    rollup = groups[("_unassigned", "flash", "refused")]
    assert rollup["label"] == "23 refused · flash"
    assert rollup["details"]["count"] == 23
    assert rollup["details"]["attempt_ids"] == [f"attempt:refused-{i:02d}" for i in range(20)]
    assert rollup["details"]["models"] == ["example-model"]
    assert rollup["details"]["branches"] == ["sample"]
    assert "attempt:refused-00" not in nodes
    assert {
        "source": rollup["id"], "target": "component:src/build.py", "kind": "changed",
        "trust": "machine", "weight": 23,
    } in graph["links"]
