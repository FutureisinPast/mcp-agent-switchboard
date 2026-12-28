"""tests/test_atlas_intake.py

Tests for project_map intake, relate path_event_ids/counts, description alias,
idempotency, project/area resolution, and query-anchor redaction using
synthetic temporary homes only.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sqlite3
import sys

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import agent_broker_mcp as broker  # noqa: E402
import project_map as pm  # noqa: E402
import project_map_events as pme  # noqa: E402
import project_map_index as pmi  # noqa: E402
import project_resolver  # noqa: E402


@pytest.fixture(autouse=True)
def _isolate_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("AGENT_BROKER_HOME", str(tmp_path))
    monkeypatch.delenv("AGENT_BROKER_CODE_GRAPH_HOME", raising=False)
    monkeypatch.delenv("AGENT_BROKER_CODE_GRAPH_PROJECTS", raising=False)
    pme._WRITERS_CACHE.clear()
    project_resolver.clear_cache()
    return tmp_path


def _register_projects(home: Path, entries: dict[str, dict]) -> Path:
    reg_file = home / "code-graph" / "projects.json"
    reg_file.parent.mkdir(parents=True, exist_ok=True)
    reg_file.write_text(json.dumps(entries), encoding="utf-8")
    project_resolver.clear_cache()
    return reg_file


def _all_events(project: str, home: Path) -> list[dict]:
    return [
        ev
        for seg in pme.list_segments(project, home=home)
        for ev, _ in pme.iter_events(seg)
    ]


def _segment_bytes(project: str, home: Path) -> dict[Path, bytes]:
    return {p: p.read_bytes() for p in pme.list_segments(project, home=home)}


def test_intake_kinds_issue_idea_project_and_mcp_dispatch(tmp_path: Path) -> None:
    project = "sample-alpha"
    _register_projects(
        tmp_path,
        {
            project: {
                "root": str(tmp_path / "repos" / "alpha"),
                "out_dir": str(tmp_path / "out" / "alpha"),
                "aliases": ["alpha-alias"],
                "atlas": {
                    "schema_version": 1,
                    "display_name": "Sample Alpha",
                    "workstreams": [
                        {"id": "core", "label": "Core", "areas": ["api", "auth"]},
                    ],
                    "sources": [],
                },
            }
        },
    )

    for idx, kind in enumerate(("issue", "idea", "project")):
        res = pm.intake(
            "alpha-alias",
            title=f"Item for {kind} {idx}",
            text=f"Body for {kind}",
            kind=kind,
            area="api",
            actor="tester",
            home=tmp_path,
        )
        assert res["status"] == "recorded"
        assert res["project"] == project
        assert res["kind"] == kind
        assert res["area"] == "api"
        assert res["issue_id"].startswith("iss-")
        assert res["event_id"]
        assert "duplicate_of" not in res
        assert res["tier"] == "none"
        assert res["counts"] == {
            "direct": {"total": 0, "omitted": 0},
            "layered": {"total": 0, "omitted": 0},
        }

        node = pmi.get_node(project, f"issue:{res['issue_id']}", home=tmp_path)
        assert node is not None
        assert node["kind"] == "issue"
        assert node["data"]["kind"] == kind
        assert node["data"]["intake"] is True
        assert node["data"]["text"] == f"Body for {kind}"

    evs = [ev for ev in _all_events(project, tmp_path) if ev["type"] == "issue.opened"]
    assert len(evs) == 3
    assert {ev["payload"]["kind"] for ev in evs} == {"issue", "idea", "project"}
    assert all(ev["payload"]["intake"] is True for ev in evs)

    # Callable through MCP tool interface
    mcp_resp = broker.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "project_map",
                "arguments": {
                    "op": "intake",
                    "project": project,
                    "title": "MCP intake idea",
                    "description": "Created over MCP",
                    "kind": "idea",
                    "workstream": "core",
                    "area": "auth",
                    "home": str(tmp_path),
                },
            },
        }
    )
    payload = json.loads(mcp_resp["result"]["content"][0]["text"])
    assert payload["ok"] is True
    assert payload["op"] == "intake"
    assert payload["status"] == "recorded"
    assert payload["kind"] == "idea"
    assert payload["area"] == "auth"

    with pytest.raises(ValueError, match="kind"):
        pm.intake(project, "Invalid kind item", kind="epic", home=tmp_path)


def test_intake_tiers_path_event_ids_and_counts(tmp_path: Path) -> None:
    project = "sample-tiers"
    _register_projects(
        tmp_path,
        {
            project: {
                "root": str(tmp_path / "repos" / "tiers"),
                "out_dir": str(tmp_path / "out" / "tiers"),
            }
        },
    )
    pm.declare_area(project, "api", ["src/api/*.py"], home=tmp_path)

    # 1. tier = none when nothing else exists in project
    first = pm.intake(project, "Standalone api task", area="api", home=tmp_path)
    assert first["tier"] == "none"
    assert first["direct"] == []
    assert first["layered"] == []
    assert first["different_area"] == {}
    assert first["counts"] == {
        "direct": {"total": 0, "omitted": 0},
        "layered": {"total": 0, "omitted": 0},
    }

    # 2. tier = different_area when another area has items and target has no shared edges
    pm.declare_area(project, "billing", ["src/billing/*.py"], home=tmp_path)
    pm.intake(project, "Billing rounding bug", area="billing", home=tmp_path)
    diff_res = pm.intake(project, "Second api task", area="api", home=tmp_path)
    assert diff_res["tier"] == "different_area"
    assert diff_res["different_area"] == {"billing": {"issues": 1, "attempts": 0}}
    assert diff_res["counts"] == {
        "direct": {"total": 0, "omitted": 0},
        "layered": {"total": 0, "omitted": 0},
    }

    # 3. tier = direct with multi-event edge provenance aligned to path
    shared_file = {"anchor_kind": "file", "path": "src/api/routes.py"}
    seed_issues = []
    for i in range(4):
        opened = pm.open_issue(project, f"Route issue {i}", area="api", anchors=[shared_file], home=tmp_path)
        ver = pm.verify_anchor(project, opened["issue_id"], shared_file, actor="reviewer", home=tmp_path)
        seed_issues.append((opened["issue_id"], ver["id"]))

    # Find anchor.proposed event id for seed_issues[0] as well
    all_evs = _all_events(project, tmp_path)
    proposed_ev_0 = next(
        ev["id"]
        for ev in all_evs
        if ev["type"] == "anchor.proposed" and ev["refs"].get("issue") == seed_issues[0][0]
    )

    direct_intake = pm.intake(
        project,
        "New route timeout",
        area="api",
        anchors=[shared_file],
        limit=2,
        home=tmp_path,
    )
    assert direct_intake["tier"] == "direct"
    assert len(direct_intake["direct"]) == 2
    assert direct_intake["counts"]["direct"] == {"total": 4, "omitted": 2}
    assert direct_intake["counts"]["layered"] == {"total": 0, "omitted": 0}

    for item in direct_intake["direct"]:
        assert len(item["path"]) == len(item["path_event_ids"]) == 2
        assert all(isinstance(edge, list) and len(edge) == 3 for edge in item["path"])
        assert all(isinstance(ev_ids, list) and len(ev_ids) >= 1 for ev_ids in item["path_event_ids"])

    # Verify both anchor.proposed and anchor.verified event IDs are retained for seed_issues[0]
    rel_full = pm.relate(project, issue_id=direct_intake["issue_id"], limit=10, home=tmp_path)
    match_0 = next(item for item in rel_full["direct"] if item["id"] == f"issue:{seed_issues[0][0]}")
    assert len(match_0["path"]) == len(match_0["path_event_ids"]) == 2
    assert proposed_ev_0 in match_0["path_event_ids"][1]
    assert seed_issues[0][1] in match_0["path_event_ids"][1]

    # Ad-hoc relate using a virtual anchor has empty list on virtual hop and event IDs on projected hop
    adhoc = pm.relate(project, anchors=[shared_file], limit=2, home=tmp_path)
    assert adhoc["tier"] == "direct"
    assert adhoc["counts"]["direct"] == {"total": 5, "omitted": 3}
    for item in adhoc["direct"]:
        assert len(item["path"]) == len(item["path_event_ids"]) == 2
        assert item["path"][0] == ["target", "touches", "file:src/api/routes.py"]
        assert item["path_event_ids"][0] == []
        assert len(item["path_event_ids"][1]) >= 1

    # 4. tier = layered (claim linking target issue to commits, with no direct entities)
    layered_intake = pm.intake(project, "Layered candidate issue", area="api", home=tmp_path)
    layered_iss = layered_intake["issue_id"]
    for j in range(3):
        sha = f"{j + 1:040x}"
        pm.record(project, "commit.recorded", {"sha": sha, "message": f"Commit {j}"}, home=tmp_path)
        pm.record(
            project,
            "claim.recorded",
            {
                "id": f"clm-layer-{j}",
                "subject": f"Claim {j}",
                "kind": "decision",
                "workflow_state": "active",
                "verification_state": "verified",
                "actor": "agent",
                "time": "2026-11-28T00:00:00Z",
                "source_revision": "rev-1",
                "anchor": {"path": "docs/notes.md", "heading": "Decisions"},
                "reason": "Links issue to commit",
            },
            refs={"claim": f"clm-layer-{j}", "issue": layered_iss, "commit": sha},
            trust="machine",
            home=tmp_path,
        )

    rel_layered = pm.relate(project, issue_id=layered_iss, limit=2, home=tmp_path)
    assert rel_layered["tier"] == "layered"
    assert rel_layered["direct"] == []
    assert len(rel_layered["layered"]) == 2
    assert rel_layered["counts"] == {
        "direct": {"total": 0, "omitted": 0},
        "layered": {"total": 3, "omitted": 1},
    }
    for item in rel_layered["layered"]:
        assert len(item["path"]) == len(item["path_event_ids"]) == 2
        assert all(len(ev_ids) >= 1 for ev_ids in item["path_event_ids"])

    # Idempotent intake retry on the same issue reflects tier=layered and counts
    retry_layered = pm.intake(project, "  layered  CANDIDATE issue ", area="api", limit=2, home=tmp_path)
    assert retry_layered["status"] == "duplicate"
    assert retry_layered["tier"] == "layered"
    assert retry_layered["counts"] == {
        "direct": {"total": 0, "omitted": 0},
        "layered": {"total": 3, "omitted": 1},
    }


def test_intake_idempotency_within_24h_and_expiry_after_24h(tmp_path: Path) -> None:
    project = "sample-idemp"
    _register_projects(
        tmp_path,
        {
            project: {
                "root": str(tmp_path / "repos" / "idemp"),
                "out_dir": str(tmp_path / "out" / "idemp"),
            }
        },
    )

    first = pm.intake(
        project,
        title="Cache Warmup Fails",
        text="Initial body",
        kind="issue",
        anchors=[{"anchor_kind": "file", "path": "src/cache.py"}],
        home=tmp_path,
    )
    assert first["status"] == "recorded"
    bytes_before = _segment_bytes(project, tmp_path)

    # Retry within 24h with different whitespace, case, description, and anchors -> duplicate, zero writes
    dup = pm.intake(
        project,
        title="  cache   warmup\tFAILS  ",
        description="Completely different text",
        kind="issue",
        anchors=[{"anchor_kind": "file", "path": "src/other.py"}],
        home=tmp_path,
    )
    assert dup["status"] == "duplicate"
    assert dup["issue_id"] == first["issue_id"]
    assert dup["duplicate_of"] == first["issue_id"]
    assert "event_id" not in dup
    assert _segment_bytes(project, tmp_path) == bytes_before

    # Different kind with same normalized title is NOT a duplicate
    idea = pm.intake(
        project,
        title="cache warmup fails",
        kind="idea",
        home=tmp_path,
    )
    assert idea["status"] == "recorded"
    assert idea["issue_id"] != first["issue_id"]
    assert idea["kind"] == "idea"

    # Event older than 24 hours does NOT block creating a fresh intake item
    old_ts = (datetime.now(timezone.utc) - timedelta(hours=25)).strftime("%Y-%m-%dT%H:%M:%SZ")
    old_ev = pm.record(
        project,
        "issue.opened",
        {"title": "Stale Intake Title", "kind": "project", "intake": True, "text": "old"},
        refs={"issue": "iss-old-25h", "area": "_unassigned"},
        ts=old_ts,
        home=tmp_path,
    )
    assert old_ev["id"]

    fresh = pm.intake(
        project,
        title="  stale   intake title ",
        kind="project",
        home=tmp_path,
    )
    assert fresh["status"] == "recorded"
    assert fresh["issue_id"] != "iss-old-25h"


def test_intake_needs_project_and_unassigned_area(tmp_path: Path) -> None:
    reg_entries = {
        "proj-one": {
            "root": str(tmp_path / "repos" / "one"),
            "out_dir": str(tmp_path / "out" / "one"),
            "aliases": ["shared-alias", "one-alias"],
            "atlas": {
                "schema_version": 1,
                "display_name": "Project One",
                "workstreams": [{"id": "ws-core", "label": "Core", "areas": ["backend"]}],
                "sources": [],
            },
        },
        "proj-two": {
            "root": str(tmp_path / "repos" / "two"),
            "out_dir": str(tmp_path / "out" / "two"),
            "aliases": ["shared-alias", "two-alias"],
        },
    }
    _register_projects(tmp_path, reg_entries)

    # Unknown project writes nothing and returns needs_project with resolver candidates
    res_unknown = pm.intake("completely-unknown-proj", "Broken endpoint", home=tmp_path)
    assert res_unknown["status"] == "needs_project"
    assert sorted(res_unknown["candidates"]) == ["proj-one", "proj-two"]
    assert not (tmp_path / "projects").exists()

    # Ambiguous alias writes nothing and returns needs_project with matching candidates
    res_ambig = pm.intake("shared-alias", "Broken endpoint", home=tmp_path)
    assert res_ambig["status"] == "needs_project"
    assert res_ambig["candidates"] == ["proj-one", "proj-two"]
    assert not (tmp_path / "projects").exists()

    # Known project + unknown area -> recorded in _unassigned
    res_bad_area = pm.intake(
        "proj-one",
        "Unknown area issue",
        area="nonexistent-area",
        home=tmp_path,
    )
    assert res_bad_area["status"] == "recorded"
    assert res_bad_area["area"] == "_unassigned"
    node = pmi.get_node("proj-one", f"issue:{res_bad_area['issue_id']}", home=tmp_path)
    assert node is not None
    assert node["area"] == "_unassigned"

    # Known project + unknown workstream -> recorded in _unassigned
    res_bad_ws = pm.intake(
        "proj-one",
        "Unknown workstream idea",
        kind="idea",
        workstream="nonexistent-ws",
        area="backend",
        home=tmp_path,
    )
    assert res_bad_ws["status"] == "recorded"
    assert res_bad_ws["area"] == "_unassigned"

    # Known project + valid workstream & area -> resolves to that area
    res_good = pm.intake(
        "proj-one",
        "Known backend issue",
        workstream="ws-core",
        area="backend",
        home=tmp_path,
    )
    assert res_good["status"] == "recorded"
    assert res_good["area"] == "backend"


def test_open_issue_and_intake_description_alias(tmp_path: Path) -> None:
    project = "sample-alias"
    _register_projects(
        tmp_path,
        {
            project: {
                "root": str(tmp_path / "repos" / "alias"),
                "out_dir": str(tmp_path / "out" / "alias"),
            }
        },
    )

    oi = pm.open_issue(
        project,
        title="Open issue with description",
        description="Detailed open_issue description",
        home=tmp_path,
    )
    oi_node = pmi.get_node(project, f"issue:{oi['issue_id']}", home=tmp_path)
    assert oi_node is not None
    assert oi_node["data"]["text"] == "Detailed open_issue description"

    it = pm.intake(
        project,
        title="Intake with description",
        description="Detailed intake description",
        kind="idea",
        home=tmp_path,
    )
    assert it["status"] == "recorded"
    it_node = pmi.get_node(project, f"issue:{it['issue_id']}", home=tmp_path)
    assert it_node is not None
    assert it_node["data"]["text"] == "Detailed intake description"
    assert it_node["data"]["kind"] == "idea"
    assert it_node["data"]["intake"] is True


def test_intake_anchors_query_redaction_and_edge_events_upgrade(tmp_path: Path) -> None:
    redact_file = tmp_path / "code-graph" / "redact_terms.json"
    redact_file.parent.mkdir(parents=True, exist_ok=True)
    redact_file.write_text(json.dumps(["PrivateFolder"]), encoding="utf-8")

    project = "sample-redact"
    _register_projects(
        tmp_path,
        {
            project: {
                "root": str(tmp_path / "repos" / "redact"),
                "out_dir": str(tmp_path / "out" / "redact"),
            }
        },
    )

    # Prior commit touching a redacted path
    pm.record(
        project,
        "commit.recorded",
        {"sha": "cafebabe1234", "files": ["PrivateFolder/scripts/job.py"]},
        home=tmp_path,
    )

    res = pm.intake(
        project,
        title="Job fails on PrivateFolder input",
        description="See PrivateFolder/scripts/job.py",
        anchors=[{"anchor_kind": "file", "path": "PrivateFolder/scripts/job.py"}],
        home=tmp_path,
    )
    assert res["status"] == "recorded"
    assert res["tier"] == "direct"
    assert [item["id"] for item in res["direct"]] == ["commit:cafebabe1234"]
    assert res["direct"][0]["path"][1] == ["commit:cafebabe1234", "changed", "file:[REDACTED]/scripts/job.py"]
    assert "PrivateFolder" not in json.dumps(res)

    # Invalid anchor must not echo the redacted term
    bad = pm.dispatch(
        "intake",
        project=project,
        title="Bad anchor",
        anchors=["sym:PrivateFolder/scripts/job.py"],
        home=tmp_path,
    )
    assert bad["ok"] is False
    assert bad["code"] == "bad_args"
    assert "PrivateFolder" not in json.dumps(bad)

    # Legacy DB without edge_events table backfills on catch_up / relates cleanly
    conn = pmi.open_projection(project, home=tmp_path, catch_up=False)
    try:
        conn.execute("DROP TABLE edge_events")
    finally:
        conn.close()

    rel_after_drop = pm.relate(project, issue_id=res["issue_id"], home=tmp_path)
    assert rel_after_drop["tier"] == "direct"
    assert len(rel_after_drop["direct"][0]["path_event_ids"][0]) == 1
    assert len(rel_after_drop["direct"][0]["path_event_ids"][1]) == 1


def test_relate_max_chars_updates_counts_omitted(tmp_path: Path) -> None:
    project = "sample-trim"
    _register_projects(
        tmp_path,
        {
            project: {
                "root": str(tmp_path / "repos" / "trim"),
                "out_dir": str(tmp_path / "out" / "trim"),
            }
        },
    )
    anchor = {"anchor_kind": "file", "path": "src/big_module.py"}
    for i in range(6):
        pm.intake(project, f"Issue {i} " + ("z" * 40), anchors=[anchor], home=tmp_path)
    target = pm.intake(project, "Target issue", anchors=[anchor], limit=6, max_chars=500, home=tmp_path)
    assert target["truncated"] is True
    assert target["counts"]["direct"]["total"] == 6
    assert target["counts"]["direct"]["omitted"] == 6 - len(target["direct"])
    assert len(target["direct"]) < 6

