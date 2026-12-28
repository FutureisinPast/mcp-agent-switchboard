"""tests/test_atlas_memory.py

Tests for WP-ATLAS-P3-M: ATLAS.md memory generation and project_map brief/search/why ops.
Uses synthetic temporary homes and synthetic project fixtures only.
"""

from __future__ import annotations

import ast
from contextlib import closing
import json
import os
from pathlib import Path
import re
import sqlite3
import sys

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import agent_broker_mcp as broker  # noqa: E402
import project_atlas as atlas  # noqa: E402
import project_atlas_claims as claims  # noqa: E402
import project_atlas_memory as atlas_memory  # noqa: E402
import project_map as pm  # noqa: E402
import project_map_events as pme  # noqa: E402
import project_map_index as pmi  # noqa: E402
import project_notes  # noqa: E402
import project_resolver  # noqa: E402

PROJECT = "synth-atlas"
DISPLAY = "Synthetic Atlas"
STAMP = "2026-03-10T10:00:00Z"


@pytest.fixture(autouse=True)
def _isolate_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "broker-home"
    home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("AGENT_BROKER_HOME", str(home))
    monkeypatch.delenv("AGENT_BROKER_CODE_GRAPH_HOME", raising=False)
    monkeypatch.delenv("AGENT_BROKER_CODE_GRAPH_PROJECTS", raising=False)
    pme._WRITERS_CACHE.clear()
    project_resolver.clear_cache()
    return home


def _read_page_graph(page: Path) -> dict:
    raw = page.read_text(encoding="utf-8")
    return json.loads(re.search(r'<script id="map-data" type="application/json">(.*?)</script>', raw)[1])


def _read_page_generation(page: Path) -> dict:
    raw = page.read_text(encoding="utf-8")
    return json.loads(re.search(r'<script id="atlas-generation" type="application/json">(.*?)</script>', raw)[1])


def _setup_synthetic_project(home: Path) -> tuple[Path, Path, Path]:
    repo_root = home / "workspace" / "synth-repo"
    docs_dir = repo_root / "docs"
    docs_dir.mkdir(parents=True)

    redact_file = home / "code-graph" / "redact_terms.json"
    redact_file.parent.mkdir(parents=True, exist_ok=True)
    redact_file.write_text(json.dumps(["SecretCodename"]), encoding="utf-8")

    # Handoff doc containing sections for open/wanted, decisions, holds, regressions, improvements
    handoff = docs_dir / "HANDOFF_core_2026-03-10.md"
    handoff.write_text(
        "\n".join(
            [
                "# Core Workstream Handoff",
                "",
                "## Owner requests",
                "- Build cached index exporter for SecretCodename workspace",
                "",
                "## Decisions",
                "- Use atomic staging files before replacing output",
                "",
                "## On hold",
                "- Cross-region replication waiting on schema freeze",
                "",
                "## Regressions",
                "- Cold cache retry times out (test_cold_retry failed)",
                "",
                "## Improved results",
                "- Cut refresh time from 180ms to 32ms in benchmark",
            ]
        ),
        encoding="utf-8",
    )

    # Synthetic Switchboard ledger for attempts + consultation decisions
    ledger_db = home / "synth_state.sqlite"
    with closing(sqlite3.connect(ledger_db)) as conn, conn:
        conn.execute(
            "CREATE TABLE flash_requests (id TEXT, project TEXT, topic TEXT, root_path TEXT, "
            "work_package_id TEXT, target_model TEXT, responder_model TEXT, effort TEXT, prompt TEXT, "
            "status TEXT, created_at TEXT, completed_at TEXT)"
        )
        conn.execute(
            "CREATE TABLE consultations (id INTEGER PRIMARY KEY, project TEXT, work_package_id TEXT, "
            "title TEXT, consulted_model TEXT, effort TEXT, complexity TEXT, status TEXT, "
            "started_at TEXT, finished_at TEXT)"
        )
        conn.execute(
            "INSERT INTO flash_requests VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                "req-1",
                PROJECT,
                "core",
                str(repo_root),
                "WP-CORE-1",
                "hydrogen",
                "hydrogen",
                "high",
                "Package ID: WP-CORE-1\nImplement token refresh guard",
                "completed",
                "2026-03-10T09:00:00Z",
                "2026-03-10T09:10:00Z",
            ),
        )
        conn.execute(
            "INSERT INTO flash_requests VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                "req-2",
                PROJECT,
                "core",
                str(repo_root),
                "WP-CORE-2",
                "hydrogen",
                "hydrogen",
                "xhigh",
                "Package ID: WP-CORE-2\nInvestigate pending worker queue",
                "running",
                "2026-03-10T09:30:00Z",
                None,
            ),
        )
        conn.execute(
            "INSERT INTO consultations VALUES (1, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                PROJECT,
                "WP-CORE-1",
                "Approve token refresh guard architecture",
                "astra",
                "xhigh",
                "architecture",
                "approved",
                "2026-03-10T09:11:00Z",
                "2026-03-10T09:12:00Z",
            ),
        )

    registry_file = home / "code-graph" / "projects.json"
    registry_file.write_text(
        json.dumps(
            {
                PROJECT: {
                    "root": str(repo_root),
                    "out_dir": str(home / "code-graph" / "out"),
                    "atlas": {
                        "schema_version": 1,
                        "display_name": DISPLAY,
                        "workstreams": [
                            {"id": "core-ws", "label": "Core Engine", "areas": ["auth", "storage"]},
                        ],
                        "sources": [
                            {
                                "id": "docs",
                                "kind": "docs",
                                "ref": PROJECT,
                                "workstream": "core-ws",
                                "allowlist": ["docs/HANDOFF_*.md"],
                            },
                            {
                                "id": "ledger",
                                "kind": "ledger",
                                "ref": "synth_state.sqlite",
                                "workstream": "core-ws",
                                "allowlist": [],
                            },
                        ],
                    },
                }
            }
        ),
        encoding="utf-8",
    )

    # Add project_brief verified pitfall + pending pitfall
    project_notes.add_note(
        PROJECT,
        "pitfall",
        "Never leak local paths or token=sk-ant-" "api03-FakeSecret99999 in summaries",
        applies_when="SecretCodename builds",
        evidence="test_redaction_gate passed",
        author="owner",
        status="verified",
        now=STAMP,
    )
    project_notes.add_note(
        PROJECT,
        "pitfall",
        "Unreviewed pending note must not appear as verified",
        author="agent",
        status="pending",
        now=STAMP,
    )

    # Add direct issues/ideas, linked attempt, decision, and claim chain
    pm.declare_area(PROJECT, "auth", ["src/auth/*.py"], actor="tester", home=home)
    iss_res = pm.intake(
        PROJECT,
        title="Token expiry race under SecretCodename load",
        description="See C:\\Users\\synthetic\\private\\auth.py with token=sk-ant-" "api03-FakeSecret99999 and " + ("x" * 350),
        kind="issue",
        area="auth",
        anchors=[{"anchor_kind": "file", "path": "src/auth/tokens.py"}],
        actor="tester",
        home=home,
    )
    idea_res = pm.intake(
        PROJECT,
        title="Add incremental snapshot diffing",
        description="Idea to speed up refresh",
        kind="idea",
        area="storage",
        actor="tester",
        home=home,
    )
    iss_id = iss_res["issue_id"]
    pm.verify_anchor(PROJECT, iss_id, {"anchor_kind": "file", "path": "src/auth/tokens.py"}, actor="reviewer", home=home)

    pm.record(
        PROJECT,
        "attempt.started",
        {
            "lane": "workhorse",
            "model": "hydrogen",
            "effort": "high",
            "work_package_id": "WP-AUTH-9",
            "goal": "Fix token expiry race",
        },
        refs={"attempt": "att-auth-9", "issue": iss_id, "area": "auth", "package": "WP-AUTH-9"},
        ts="2026-03-10T10:01:00Z",
        home=home,
    )
    pm.record(
        PROJECT,
        "attempt.finished",
        {
            "status": "completed",
            "changed_files": ["src/auth/tokens.py"],
            "summary": "Added monotonic check for SecretCodename token expiry",
        },
        refs={"attempt": "att-auth-9", "issue": iss_id, "area": "auth", "package": "WP-AUTH-9"},
        ts="2026-03-10T10:05:00Z",
        home=home,
    )
    pm.record(
        PROJECT,
        "decision.recorded",
        {
            "verdict": "approved",
            "final_model": "astra",
            "effort": "xhigh",
            "work_package_id": "WP-AUTH-9",
            "title": "Keep monotonic token expiry guard",
            "summary": "Verified fix on src/auth/tokens.py",
        },
        refs={"decision": "dec-auth-9", "issue": iss_id, "attempt": "att-auth-9", "package": "WP-AUTH-9", "area": "auth"},
        trust="verified",
        ts="2026-03-10T10:06:00Z",
        home=home,
    )

    # Supersession claim chain attached to iss_id and file anchor
    w = pme.EventWriter(PROJECT, home=home, host="cli")
    c1 = claims.build_claim(
        claim_id="clm-auth-1",
        subject="Use wall clock for token expiry",
        kind="decision",
        workflow_state="proposed",
        verification_state="pending",
        actor="agent",
        time="2026-03-10T10:00:00Z",
        source_revision="rev-1",
        anchor={"path": "src/auth/tokens.py", "heading": "Expiry"},
        reason="Initial proposal",
    )
    w.append("claim.recorded", c1, refs={"claim": c1["id"], "issue": iss_id, "area": "auth"}, trust="pending", ts=c1["time"])
    sup12, c2 = claims.supersede_claim(
        c1,
        reason="Switched to monotonic clock after race",
        actor="reviewer",
        workflow_state="done",
        verification_state="verified",
        time="2026-03-10T10:07:00Z",
        new_claim_id="clm-auth-2",
    )
    w.append("claim.superseded", sup12, refs={"claim": c1["id"], "issue": iss_id, "area": "auth"}, trust="verified", ts=c2["time"])
    w.append("claim.recorded", c2, refs={"claim": c2["id"], "issue": iss_id, "area": "auth"}, trust="verified", ts=c2["time"])

    # Anchor on package-linked attempt WP-CORE-1 so why(anchor=...) connects to consultation decision
    pm.record(
        PROJECT,
        "anchor.verified",
        {"anchor_kind": "file", "path": "src/core/queue.py"},
        refs={"attempt": "WP-CORE-1", "area": "auth"},
        trust="verified",
        ts="2026-03-10T09:15:00Z",
        home=home,
    )

    # Also write a dummy source file with distinctive marker content that must NEVER appear in ATLAS.md or ops
    src_file = repo_root / "src" / "auth" / "tokens.py"
    src_file.parent.mkdir(parents=True, exist_ok=True)
    src_file.write_text("RAW_FILE_BODY_MUST_NEVER_BE_RETURNED = 'secret_source_body_marker'\n", encoding="utf-8")

    page = home / "projects" / PROJECT / "atlas" / f"{DISPLAY} Project.html"
    md_path = home / "projects" / PROJECT / "atlas" / "ATLAS.md"
    return page, md_path, Path(iss_id), idea_res  # type: ignore[return-value]


def test_atlas_md_generation_sections_mermaid_pending_redaction_and_snapshot_match(
    _isolate_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = _isolate_home
    page, md_path, iss_path, idea_res = _setup_synthetic_project(home)
    iss_id = str(iss_path)

    replace_calls: list[tuple[str, str]] = []
    real_replace = os.replace

    def watch_replace(src, dst):
        replace_calls.append((Path(src).name, Path(dst).name))
        if Path(dst) == md_path:
            assert Path(src).parent == md_path.parent
            assert Path(src).name.startswith(".atlas-stage-")
        return real_replace(src, dst)

    monkeypatch.setattr(atlas.os, "replace", watch_replace)
    res = atlas.refresh_atlas(PROJECT, home=home)
    assert res.published is True
    assert res.path == page
    assert page.is_file()
    assert md_path.is_file()
    assert not list(page.parent.glob(".atlas-stage-*.tmp"))
    assert any(dst == "ATLAS.md" for _, dst in replace_calls)
    assert any(dst == page.name for _, dst in replace_calls)

    md = md_path.read_text(encoding="utf-8")

    # Required sections present
    for heading in (
        "## Project Card",
        "## Area & Workstream Map",
        "## Claim & Decision State Flow",
        "## Open Issues and Ideas",
        "## Items on Hold",
        "## Recent Decisions",
        "## Regressions and Improvements",
        "## Current Verified Pitfalls",
        "## Recent Attempts",
        "## How to Look Deeper",
    ):
        assert heading in md

    # Project card fields
    assert DISPLAY in md
    assert "Core Engine" in md
    assert "auth" in md and "storage" in md
    assert "docs" in md and "ledger" in md

    # Snapshot generation matches HTML page
    page_graph = _read_page_graph(page)
    page_gen = _read_page_generation(page)
    expected_rev = page_graph["meta"]["atlas_revision"]
    assert expected_rev == page_gen["revision"][:12]
    assert f"`{expected_rev}`" in md
    assert f"db generation `{page_gen['db_generation']}`" in md
    assert f"events `{page_gen['event_revision']}`" in md

    # Two Mermaid diagrams present (area/workstream map + claim/decision state flow)
    mermaid_blocks = re.findall(r"```mermaid\n(.*?)```", md, re.DOTALL)
    assert len(mermaid_blocks) == 2
    assert "Core Engine" in mermaid_blocks[0]
    assert "proposed" in mermaid_blocks[1] and "superseded" in mermaid_blocks[1]

    # Open issues/ideas, holds with reasons, decisions with model & verdict, regressions/improvements with evidence
    assert iss_id in md
    assert idea_res["issue_id"] in md
    assert "Cross-region replication waiting on schema freeze" in md
    assert "Keep monotonic token expiry guard" in md
    assert "astra" in md and "approved" in md
    assert "Cold cache retry times out" in md and "test_cold_retry failed" in md
    assert "Cut refresh time from 180ms to 32ms" in md

    # Verified pitfall present; unreviewed pending note NOT listed as verified
    assert "Never leak local paths" in md
    assert "Unreviewed pending note must not appear as verified" not in md

    # Attempts summarized by lane, model, effort, status
    assert "workhorse" in md and "hydrogen" in md and "high" in md and "completed" in md

    # Pending items clearly labelled pending
    assert "[pending]" in md or "pending" in md.lower()

    # How to look deeper names all four ops
    for op_name in ("brief", "search", "why", "relate"):
        assert op_name in md

    # Redaction and no raw file contents or machine paths
    assert "SecretCodename" not in md
    assert "FakeSecret99999" not in md
    assert str(home) not in md
    assert "C:\\Users\\synthetic" not in md
    assert "RAW_FILE_BODY_MUST_NEVER_BE_RETURNED" not in md
    assert "secret_source_body_marker" not in md

    # Unchanged refresh skips republish
    prior_md = md_path.read_bytes()
    second = atlas.refresh_atlas(PROJECT, home=home)
    assert second.published is False
    assert md_path.read_bytes() == prior_md


def test_atlas_md_atomic_failure_preserves_prior_page_and_memory(
    _isolate_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = _isolate_home
    page, md_path, _, _ = _setup_synthetic_project(home)
    assert atlas.refresh_atlas(PROJECT, home=home).published is True
    prior_page = page.read_bytes()
    prior_md = md_path.read_bytes()

    # Mutate project so a refresh would publish
    pm.open_issue(PROJECT, "New issue after initial publish", area="auth", home=home)

    real_replace = os.replace

    def fail_page_replace(src, dst):
        if Path(dst) == page:
            raise PermissionError("simulated locked HTML page")
        return real_replace(src, dst)

    monkeypatch.setattr(atlas.os, "replace", fail_page_replace)
    res = atlas.refresh_atlas(PROJECT, home=home)
    assert res.reason == "publish"
    assert not res.published
    assert page.read_bytes() == prior_page
    assert md_path.read_bytes() == prior_md
    assert not list(page.parent.glob(".atlas-stage-*.tmp"))


def test_brief_op_budget_omitted_note_pending_allowlist_and_redaction(_isolate_home: Path) -> None:
    home = _isolate_home
    page, _, _, _ = _setup_synthetic_project(home)
    atlas.refresh_atlas(PROJECT, home=home)
    page_rev = _read_page_graph(page)["meta"]["atlas_revision"]

    # Default brief (max_chars=2000)
    b_default = pm.brief(PROJECT, home=home)
    assert len(json.dumps(b_default, ensure_ascii=True)) <= 2000
    assert b_default["as_of_revision"] == page_rev
    assert b_default["pending_count"] >= 1
    assert "[pending]" in b_default["summary"]
    assert len(b_default["evidence_ids"]) >= 1

    # Clamped upper limit at 6000 even if > 6000 requested
    b_large = pm.brief(PROJECT, max_chars=12000, home=home)
    assert len(json.dumps(b_large, ensure_ascii=True)) <= 6000

    # Small budget triggers omitted note and stays within max_chars
    b_small = pm.brief(PROJECT, max_chars=500, home=home)
    raw_small = json.dumps(b_small, ensure_ascii=True)
    assert len(raw_small) <= 500
    assert b_small.get("truncated") is True
    assert b_small.get("omitted", 0) > 0
    assert "omitted" in b_small["summary"].lower()
    assert "omitted" in b_small.get("omitted_note", "").lower()
    assert len(b_small["evidence_ids"]) >= 1

    # Dispatch path also respects budget
    b_disp = pm.dispatch("brief", project=PROJECT, max_chars=500, home=home)
    assert b_disp["ok"] is True
    assert b_disp["op"] == "brief"
    assert len(json.dumps(b_disp, ensure_ascii=True)) <= 500

    # Allowlist, 200-char cap, redaction, and no raw file contents
    blob = json.dumps(b_large)
    assert "SecretCodename" not in blob
    assert "FakeSecret99999" not in blob
    assert "C:\\Users\\synthetic" not in blob
    assert "RAW_FILE_BODY_MUST_NEVER_BE_RETURNED" not in blob
    for item in b_large["items"]:
        assert set(item.keys()) <= atlas_memory.ALLOWED_ITEM_FIELDS
        assert "data" not in item and "text" not in item
        for field in ("title", "summary", "reason", "evidence", "anchor"):
            if field in item:
                assert len(item[field]) <= 200


def test_search_op_fts_allowlist_redaction_and_evidence_ids(_isolate_home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = _isolate_home
    _setup_synthetic_project(home)
    atlas.refresh_atlas(PROJECT, home=home)

    # Search matches title
    res_title = pm.dispatch("search", project=PROJECT, query="incremental snapshot", home=home)
    assert res_title["ok"] is True
    assert res_title["op"] == "search"
    assert res_title["count"] >= 1
    assert any("incremental snapshot" in item["title"].lower() for item in res_title["results"])
    assert len(res_title["evidence_ids"]) >= 1

    # Search matches summary
    res_summary = pm.search(PROJECT, query="monotonic token expiry", limit=5, home=home)
    assert res_summary["count"] >= 1
    for item in res_summary["results"]:
        assert set(item.keys()) <= atlas_memory.ALLOWED_ITEM_FIELDS
        assert {"id", "kind", "title", "date", "trust", "event_ids"} <= set(item.keys())
        assert len(item["event_ids"]) >= 1
        assert "data" not in item and "text" not in item
        for field in ("title", "summary", "reason", "evidence"):
            if field in item:
                assert len(item[field]) <= 200

    # Redaction applied to both results and echoed query
    res_redact = pm.search(PROJECT, query="SecretCodename", limit=10, home=home)
    blob_redact = json.dumps(res_redact)
    assert "SecretCodename" not in blob_redact
    assert "FakeSecret99999" not in blob_redact
    assert "RAW_FILE_BODY_MUST_NEVER_BE_RETURNED" not in blob_redact

    # LIKE fallback works when FTS is disabled
    with closing(pmi.open_projection(PROJECT, home=home, catch_up=False)) as conn, conn:
        conn.execute("UPDATE meta SET value = 'off' WHERE key = 'fts'")
    res_like = pm.search(PROJECT, query="Token expiry race", home=home)
    assert res_like["count"] >= 1


def test_why_op_issue_anchor_claim_chains_allowlist_and_redaction(_isolate_home: Path) -> None:
    home = _isolate_home
    _, _, iss_path, _ = _setup_synthetic_project(home)
    atlas.refresh_atlas(PROJECT, home=home)
    iss_id = str(iss_path)

    # 1. Why by issue_id returns attempt + decision + claim supersession chain with event IDs
    why_issue = pm.dispatch("why", project=PROJECT, issue_id=iss_id, home=home)
    assert why_issue["ok"] is True
    assert why_issue["op"] == "why"
    chain_ids = {item["id"] for item in why_issue["chain"]}
    assert "attempt:att-auth-9" in chain_ids
    assert "decision:dec-auth-9" in chain_ids
    assert "claim:clm-auth-1" in chain_ids
    assert "claim:clm-auth-2" in chain_ids
    assert why_issue["counts"]["decisions"] >= 1
    assert why_issue["counts"]["attempts"] >= 1
    assert why_issue["counts"]["claims"] >= 2
    assert len(why_issue["evidence_ids"]) >= 4
    assert all(item["event_ids"] for item in why_issue["chain"])

    # 2. Why by file anchor reaches claims, attempts, and decisions
    why_anchor = pm.why(PROJECT, anchor={"anchor_kind": "file", "path": "src/auth/tokens.py"}, home=home)
    anchor_chain_ids = {item["id"] for item in why_anchor["chain"]}
    assert "claim:clm-auth-1" in anchor_chain_ids
    assert "claim:clm-auth-2" in anchor_chain_ids
    assert "attempt:att-auth-9" in anchor_chain_ids
    assert "decision:dec-auth-9" in anchor_chain_ids

    # 3. Why by claim-style heading anchor and by claim_id
    why_claim_anchor = pm.why(PROJECT, anchor="src/auth/tokens.py#Expiry", home=home)
    assert {"claim:clm-auth-1", "claim:clm-auth-2"} <= {item["id"] for item in why_claim_anchor["chain"]}

    why_claim = pm.why(PROJECT, claim_id="clm-auth-1", home=home)
    assert [item["id"] for item in why_claim["chain"] if item["kind"] == "claim"] == [
        "claim:clm-auth-1",
        "claim:clm-auth-2",
    ]
    assert "decision:dec-auth-9" in {item["id"] for item in why_claim["chain"]}

    # 4. Package-linked consultation decision and attempt connect via work_package_id
    why_pkg = pm.why(PROJECT, anchor="file:src/core/queue.py", home=home)
    pkg_ids = {item["id"] for item in why_pkg["chain"]}
    assert "attempt:WP-CORE-1" in pkg_ids
    assert "decision:consult-1" in pkg_ids
    assert len(why_pkg["evidence_ids"]) >= 2

    # 5. Missing target returns not_found without echoing redacted terms
    missing = pm.dispatch("why", project=PROJECT, issue_id="iss-missing-SecretCodename", home=home)
    assert missing["ok"] is False
    assert missing["code"] == "not_found"
    assert "SecretCodename" not in json.dumps(missing)

    # 6. Allowlist, 200-char cap, redaction, and no raw file contents
    blob = json.dumps(why_issue)
    assert "SecretCodename" not in blob
    assert "FakeSecret99999" not in blob
    assert "C:\\Users\\synthetic" not in blob
    assert "RAW_FILE_BODY_MUST_NEVER_BE_RETURNED" not in blob
    for item in why_issue["chain"]:
        assert set(item.keys()) <= atlas_memory.ALLOWED_ITEM_FIELDS
        assert "data" not in item and "text" not in item
        for field in ("title", "summary", "reason", "evidence", "anchor"):
            if field in item:
                assert len(item[field]) <= 200


def test_existing_ops_unchanged_and_no_forbidden_imports_or_frame_inspection(_isolate_home: Path) -> None:
    home = _isolate_home
    _, _, iss_path, _ = _setup_synthetic_project(home)
    iss_id = str(iss_path)

    # Existing ops continue to work identically
    rel = pm.dispatch("relate", project=PROJECT, issue_id=iss_id, home=home)
    assert rel["ok"] is True and rel["op"] == "relate" and rel["tier"] == "direct"
    tl = pm.dispatch("timeline", project=PROJECT, issue=iss_id, home=home)
    assert tl["ok"] is True and tl["op"] == "timeline" and tl["count"] >= 1
    hl = pm.dispatch("health", project=PROJECT, home=home)
    assert hl["ok"] is True and hl["op"] == "health" and hl["events"] >= 1

    # MCP tools/list exposes brief, search, why automatically from OPS_SCHEMA
    resp = broker.handle_message({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    tool = next(t for t in resp["result"]["tools"] if t["name"] == "project_map")
    assert {"brief", "search", "why"} <= set(tool["inputSchema"]["properties"]["op"]["enum"])

    # No frame inspection or agent_broker_mcp imports in edited/created modules
    forbidden_tokens = ("_" + "getframe", "co_" + "name", "inspect." + "stack")
    for rel_path in (
        "project_atlas_memory.py",
        "project_atlas.py",
        "project_map.py",
        "project_map_index.py",
    ):
        src = (REPO_ROOT / rel_path).read_text(encoding="utf-8")
        for token in forbidden_tokens:
            assert token not in src
        tree = ast.parse(src, filename=rel_path)
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                assert all(alias.name.split(".")[0] != "agent_broker_mcp" for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                assert node.module.split(".")[0] != "agent_broker_mcp"
