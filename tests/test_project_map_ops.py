"""tests/test_project_map_ops.py

Tests for project_map operations layer using isolated tmp_path homes.
"""

from __future__ import annotations

import ast
import json
from pathlib import Path
import sys
import types
import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import project_map as pm  # noqa: E402
import project_map_events as pme  # noqa: E402
import project_map_index as pmi  # noqa: E402


@pytest.fixture(autouse=True)
def _isolate_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGENT_BROKER_HOME", str(tmp_path))
    pme._WRITERS_CACHE.clear()


def test_no_forbidden_imports_and_ops_schema_coverage() -> None:
    source = (REPO_ROOT / "project_map.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module.split(".")[0])

    assert "agent_broker_mcp" not in imported
    expected_ops = {
        "declare_area",
        "open_issue",
        "intake",
        "record",
        "verify_anchor",
        "relate",
        "timeline",
        "health",
        "import_history",
        "export",
        "brief",
        "search",
        "why",
    }
    assert set(pm.OPS_SCHEMA.keys()) == expected_ops
    for op_name, schema in pm.OPS_SCHEMA.items():
        assert isinstance(schema.get("description"), str) and schema["description"]
        params = schema.get("parameters")
        assert isinstance(params, dict) and params.get("type") == "object"
        assert isinstance(params.get("properties"), dict)
        assert "project" in params["properties"]
        assert op_name in pm._OPS


def test_ac1_two_issues_same_symbol_direct_pending_then_confirmed(tmp_path: Path) -> None:
    project = "proj-sym"
    sym_anchor = {"anchor_kind": "sym", "path": "src/auth.py", "qualname": "verify_token", "symbol_kind": "function"}

    res1 = pm.open_issue(project, "Token expiry off-by-one", area="auth", anchors=[sym_anchor], actor="alice", home=tmp_path)
    iss1 = res1["issue_id"]
    assert iss1.startswith("iss-")
    assert res1["relate"]["direct"] == []

    # Open second issue on same symbol: open_issue immediately returns relate with DIRECT (pending)
    res2 = pm.open_issue(project, "Token refresh fails at boundary", area="auth", anchors=[sym_anchor], actor="bob", home=tmp_path)
    iss2 = res2["issue_id"]
    rel2 = res2["relate"]
    assert rel2["tier"] == "direct"
    assert len(rel2["direct"]) == 1
    item = rel2["direct"][0]
    assert item["id"] == f"issue:{iss1}"
    assert item["tier"] == "direct"
    assert item["trust"] == "pending"
    assert [f"issue:{iss2}", "touches", "sym:src/auth.py::verify_token"] in item["path"]
    assert [f"issue:{iss1}", "touches", "sym:src/auth.py::verify_token"] in item["path"]

    # Verify only first issue -> still pending because second issue's anchor edge is pending
    pm.verify_anchor(project, iss1, sym_anchor, actor={"author": "reviewer", "host": "cli"}, home=tmp_path)
    rel_half = pm.relate(project, issue_id=iss2, home=tmp_path)
    assert rel_half["direct"][0]["trust"] == "pending"

    # Verify second issue -> now confirmed
    pm.verify_anchor(project, iss2, sym_anchor, actor={"author": "reviewer", "host": "cli"}, home=tmp_path)
    rel_confirmed = pm.relate(project, issue_id=iss2, home=tmp_path)
    assert rel_confirmed["direct"][0]["trust"] == "confirmed"


def test_ac2_shared_file_is_direct_and_shared_decision_is_layered(tmp_path: Path) -> None:
    project = "proj-layered"
    pm.declare_area(project, "core", ["src/core/*.py"], branch="main", actor="alice", home=tmp_path)

    file_anchor = {"anchor_kind": "file", "path": "src/core/router.py"}
    res_iss = pm.open_issue(
        project,
        "Router drops query params",
        area="core",
        anchors=[file_anchor],
        actor="alice",
        home=tmp_path,
    )
    iss1 = res_iss["issue_id"]
    pm.verify_anchor(project, iss1, file_anchor, actor="alice", home=tmp_path)

    # Another attempt with a commit changing the shared component (file:src/core/router.py)
    pm.record(
        project,
        "attempt.started",
        {"goal": "Refactor router", "branch": "main"},
        refs={"attempt": "att-other", "branch": "main"},
        home=tmp_path,
    )
    pm.record(
        project,
        "commit.recorded",
        {"sha": "deadbeef1234", "branch": "main", "files": ["src/core/router.py"], "message": "Fix route parsing"},
        refs={"attempt": "att-other", "branch": "main"},
        home=tmp_path,
    )

    # Decision shared between target issue and a second attempt -> LAYERED within 2 hops
    pm.record(
        project,
        "decision.recorded",
        {"verdict": "approve", "summary": "Keep URL params intact"},
        refs={"decision": "dec-1", "issue": iss1},
        home=tmp_path,
    )
    pm.record(
        project,
        "decision.recorded",
        {"verdict": "approve", "summary": "Keep URL params intact"},
        refs={"decision": "dec-1", "attempt": "att-dec"},
        home=tmp_path,
    )

    # Another issue in same area + same branch, with no shared anchor/component -> must NOT be reached via area: or branch:
    pm.open_issue(project, "Unrelated core issue", area="core", actor="alice", home=tmp_path)
    pm.record(
        project,
        "attempt.started",
        {"goal": "Branch-only attempt", "branch": "main"},
        refs={"attempt": "att-branch-only", "branch": "main"},
        home=tmp_path,
    )
    pm.record(
        project,
        "attempt.started",
        {"goal": "Target attempt", "branch": "main"},
        refs={"attempt": "att-target", "issue": iss1, "branch": "main"},
        home=tmp_path,
    )

    # Pending edge past the first hop: att-target has a pending anchor on file:src/core/pending_only.py,
    # and commit:pending999 changed that file; must NOT cross pending edge at hop 2.
    pm.record(
        project,
        "anchor.proposed",
        {"anchor_kind": "file", "path": "src/core/pending_only.py"},
        refs={"attempt": "att-target"},
        trust="pending",
        home=tmp_path,
    )
    pm.record(
        project,
        "commit.recorded",
        {"sha": "pending999999", "files": ["src/core/pending_only.py"], "message": "Should not cross pending hop 2"},
        home=tmp_path,
    )

    rel = pm.relate(project, issue_id=iss1, home=tmp_path)
    direct_ids = {item["id"] for item in rel["direct"]}
    layered_ids = {item["id"] for item in rel["layered"]}

    assert "decision:dec-1" in direct_ids
    assert "attempt:att-target" in direct_ids
    assert "commit:deadbeef1234" in direct_ids
    assert "attempt:att-dec" in layered_ids
    # Excluded intermediates: area:, branch:, and pending edge past hop 1
    assert "attempt:att-branch-only" not in direct_ids | layered_ids
    assert "commit:pending999999" not in direct_ids | layered_ids
    assert all(item["id"].startswith(("issue:", "attempt:", "commit:", "decision:", "handoff:")) for item in rel["layered"])


def test_ac2_hub_component_100_edges_blocked(tmp_path: Path) -> None:
    project = "proj-hub"
    hub_file = {"anchor_kind": "file", "path": "src/hub_utils.py"}
    res_iss = pm.open_issue(project, "Issue touching hub", anchors=[hub_file], actor="alice", home=tmp_path)
    iss1 = res_iss["issue_id"]
    pm.verify_anchor(project, iss1, hub_file, actor="alice", home=tmp_path)

    # Create 100 commits touching src/hub_utils.py so its degree > max(60, p98)
    for i in range(100):
        pm.record(
            project,
            "commit.recorded",
            {"sha": f"sha{i:08d}", "files": ["src/hub_utils.py"], "message": f"commit {i}"},
            home=tmp_path,
        )

    rel = pm.relate(project, issue_id=iss1, home=tmp_path)
    assert rel["direct"] == []
    assert rel["layered"] == []


def test_ac2_pending_edge_past_first_hop_blocked(tmp_path: Path) -> None:
    project = "proj-pending-hop"
    comp = {"anchor_kind": "file", "path": "src/service.py"}
    res_iss = pm.open_issue(project, "Issue 1", anchors=[comp], actor="alice", home=tmp_path)
    iss1 = res_iss["issue_id"]
    pm.verify_anchor(project, iss1, comp, actor="alice", home=tmp_path)

    # Second attempt only has a PENDING proposed anchor to src/service.py -> hop 2 is pending, must not traverse in LAYERED
    pm.record(
        project,
        "attempt.started",
        {"goal": "Pending attempt"},
        refs={"attempt": "att-pending"},
        home=tmp_path,
    )
    pm.record(
        project,
        "anchor.proposed",
        comp,
        refs={"attempt": "att-pending"},
        trust="pending",
        home=tmp_path,
    )

    rel = pm.relate(project, issue_id=iss1, home=tmp_path)
    assert "attempt:att-pending" not in {x["id"] for x in rel["layered"]}


def test_ac3_different_area_unknown_and_adhoc_writes_nothing(tmp_path: Path) -> None:
    project = "proj-areas"
    pm.declare_area(project, "billing", ["src/billing/*.py"], actor="alice", home=tmp_path)
    pm.declare_area(project, "auth", ["src/auth/*.py"], actor="alice", home=tmp_path)

    b1 = pm.open_issue(project, "Invoice rounding", area="billing", actor="alice", home=tmp_path)
    pm.open_issue(project, "Tax calc", area="billing", actor="alice", home=tmp_path)
    pm.record(project, "attempt.started", {"goal": "Fix rounding"}, refs={"attempt": "att-b1", "issue": b1["issue_id"]}, home=tmp_path)

    a1 = pm.open_issue(project, "Login rate limit", area="auth", actor="alice", home=tmp_path)
    diff = a1["relate"]["different_area"]
    assert diff == {"billing": {"issues": 2, "attempts": 1}}

    # Target with no anchors, no edges, and no area -> tier unknown with reason
    empty_issue = pm.open_issue(project, "Mystery problem", actor="alice", home=tmp_path)
    assert empty_issue["relate"]["tier"] == "unknown"
    assert isinstance(empty_issue["relate"].get("reason"), str) and empty_issue["relate"]["reason"]

    # Ad-hoc relate with issue_id=None writes nothing (segment bytes unchanged)
    segs_before = {p: p.read_bytes() for p in pme.list_segments(project, home=tmp_path)}
    adhoc_unknown = pm.relate(project, issue_id=None, home=tmp_path)
    assert adhoc_unknown["tier"] == "unknown"
    assert adhoc_unknown["reason"]

    adhoc_area = pm.relate(project, issue_id=None, area="auth", home=tmp_path)
    assert adhoc_area["different_area"] == {"billing": {"issues": 2, "attempts": 1}}

    segs_after = {p: p.read_bytes() for p in pme.list_segments(project, home=tmp_path)}
    assert segs_before == segs_after


def test_ac4_events_written_by_declare_area_open_issue_record_verify_anchor(tmp_path: Path) -> None:
    project = "proj-events"
    da = pm.declare_area(project, "api", ["src/api/*.py"], branch="main", worktree="/wt/api", deploy_target="prod", description="HTTP API", actor="alice", home=tmp_path)
    assert da["type"] == "area.declared"
    assert da["area"] == "api"

    anchor = {"anchor_kind": "endpoint", "endpoint": "POST /v1/orders"}
    oi = pm.open_issue(project, "500 on empty body", text="Traceback", area="api", anchors=[anchor], actor="alice", home=tmp_path)
    iss_id = oi["issue_id"]
    assert iss_id.startswith("iss-")

    va = pm.verify_anchor(project, iss_id, anchor, actor="bob", home=tmp_path)
    assert va["type"] == "anchor.verified"

    rec = pm.record(
        project,
        "note.linked",
        {"note_id": "n-1", "kind": "worked", "summary": "Validated schema"},
        refs={"issue": iss_id, "note": "n-1"},
        home=tmp_path,
    )
    assert rec["id"]

    tl = pm.timeline(project, issue=iss_id, home=tmp_path)
    types_seen = [ev["type"] for ev in tl["events"]]
    assert "issue.opened" in types_seen
    assert "anchor.proposed" in types_seen
    assert "anchor.verified" in types_seen
    assert "note.linked" in types_seen

    opened_ev = next(ev for ev in tl["events"] if ev["type"] == "issue.opened")
    assert opened_ev["refs"]["issue"] == "iss-" + opened_ev["id"]
    proposed_ev = next(ev for ev in tl["events"] if ev["type"] == "anchor.proposed")
    assert proposed_ev["trust"] == "pending"
    assert proposed_ev["refs"]["issue"] == iss_id
    verified_ev = next(ev for ev in tl["events"] if ev["type"] == "anchor.verified")
    assert verified_ev["trust"] == "verified"


def test_ac5_max_chars_bounding_and_dispatch_codes(tmp_path: Path) -> None:
    project = "proj-bound"
    sym = {"anchor_kind": "sym", "path": "src/big.py", "qualname": "process"}
    target = pm.open_issue(project, "Target issue", anchors=[sym], actor="alice", home=tmp_path)
    target_id = target["issue_id"]
    pm.verify_anchor(project, target_id, sym, actor="alice", home=tmp_path)

    for i in range(25):
        other = pm.open_issue(project, f"Related issue {i} " + ("x" * 60), anchors=[sym], actor="alice", home=tmp_path)
        pm.verify_anchor(project, other["issue_id"], sym, actor="alice", home=tmp_path)

    rel_small = pm.relate(project, issue_id=target_id, limit=25, max_chars=500, home=tmp_path)
    raw_rel = json.dumps(rel_small)
    assert len(raw_rel) <= 500
    assert json.loads(raw_rel)["truncated"] is True
    assert len(rel_small["direct"]) < 25

    tl_small = pm.timeline(project, limit=30, max_chars=600, home=tmp_path)
    raw_tl = json.dumps(tl_small)
    assert len(raw_tl) <= 600
    assert json.loads(raw_tl)["truncated"] is True

    # dispatch success & error codes (never raises)
    ok_res = pm.dispatch("health", project=project, home=tmp_path, max_chars=500)
    assert ok_res["ok"] is True
    assert ok_res["op"] == "health"
    assert len(json.dumps(ok_res)) <= 500

    bad_op = pm.dispatch("nonexistent_op", project=project)
    assert bad_op["ok"] is False and bad_op["code"] == "bad_op"

    bad_op_unhashable = pm.dispatch(["bad"])  # type: ignore[arg-type]
    assert bad_op_unhashable["ok"] is False and bad_op_unhashable["code"] == "bad_op"

    bad_args_missing = pm.dispatch("open_issue", project=project)
    assert bad_args_missing["ok"] is False and bad_args_missing["code"] == "bad_args"

    bad_args_val = pm.dispatch("record", project="BAD PROJECT ID", type="issue.opened", payload={"title": "x"}, home=tmp_path)
    assert bad_args_val["ok"] is False and bad_args_val["code"] == "bad_args"

    not_found_issue = pm.dispatch("relate", project=project, issue_id="iss-missing", home=tmp_path)
    assert not_found_issue["ok"] is False and not_found_issue["code"] == "not_found"

    not_found_cfg = pm.dispatch("import_history", project=project, config=str(tmp_path / "missing.json"), home=tmp_path)
    assert not_found_cfg["ok"] is False and not_found_cfg["code"] == "not_found"

    # Simulate io_error via OSError in stubbed sibling module
    fake_export = types.ModuleType("project_map_export")

    def _boom(*args, **kwargs):
        raise PermissionError("disk read-only")

    fake_export.write_viewer = _boom  # type: ignore[attr-defined]
    old_mod = sys.modules.get("project_map_export")
    sys.modules["project_map_export"] = fake_export
    try:
        io_err = pm.dispatch("export", project=project, home=tmp_path)
        assert io_err["ok"] is False and io_err["code"] == "io_error"
    finally:
        if old_mod is None:
            sys.modules.pop("project_map_export", None)
        else:
            sys.modules["project_map_export"] = old_mod


def test_ac6_import_history_and_export_lazy_siblings_with_map_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = "proj-siblings"
    proj_dir = pme._resolve_project_dir(project, home=tmp_path)
    proj_dir.mkdir(parents=True, exist_ok=True)

    cfg_path = proj_dir / "map_config.json"
    cfg_data = {
        "sources": ["git", "notes"],
        "demo_aliases": {"auth": "Identity"},
        "hide_terms": ["secret-codename"],
    }
    cfg_path.write_text(json.dumps(cfg_data), encoding="utf-8")

    calls: list[tuple[str, Any]] = []
    fake_import = types.ModuleType("project_map_import")

    def _load_config(path_or_dict):
        calls.append(("load_config", path_or_dict))
        if isinstance(path_or_dict, (str, Path)):
            return json.loads(Path(path_or_dict).read_text(encoding="utf-8"))
        return dict(path_or_dict)

    def _run_import(proj, config, home=None, sources=None):
        calls.append(("run_import", proj, config, home, sources))
        w = pme.get_writer(proj, home=home, host="importer")
        w.append("issue.opened", {"title": "Imported issue", "area": "auth"}, refs={"issue": "iss-imp"})
        return {"events_written": 1, "sources": sources or config.get("sources", [])}

    fake_import.load_config = _load_config  # type: ignore[attr-defined]
    fake_import.run_import = _run_import  # type: ignore[attr-defined]

    fake_export = types.ModuleType("project_map_export")

    def _write_viewer(proj, out_path, mode="local", title=None, **kw):
        calls.append(("write_viewer", proj, Path(out_path), mode, title, kw))
        return {"path": str(out_path), "mode": mode, "bytes": 123}

    fake_export.write_viewer = _write_viewer  # type: ignore[attr-defined]

    monkeypatch.setitem(sys.modules, "project_map_import", fake_import)
    monkeypatch.setitem(sys.modules, "project_map_export", fake_export)

    imp_res = pm.import_history(project, sources=["git"], home=tmp_path)
    assert imp_res["counts"]["events_written"] == 1
    assert imp_res["catch_up"]["new_events"] == 1
    assert imp_res["health"]["nodes"] >= 1
    assert calls[0] == ("load_config", cfg_path)
    assert calls[1] == ("run_import", project, cfg_data, tmp_path, ["git"])

    exp_res = pm.export(project, mode="demo", title="Demo Map", home=tmp_path)
    expected_out = proj_dir / "map" / "viewer-demo.html"
    assert exp_res["path"] == str(expected_out)
    assert exp_res["mode"] == "demo"
    write_call = calls[2]
    assert write_call[0] == "write_viewer"
    assert write_call[1] == project
    assert write_call[2] == expected_out
    assert write_call[3] == "demo"
    assert write_call[4] == "Demo Map"
    assert write_call[5]["demo_aliases"] == {"auth": "Identity"}
    assert write_call[5]["hide_terms"] == ["secret-codename"]
    assert write_call[5]["home"] == tmp_path
