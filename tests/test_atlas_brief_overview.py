"""tests/test_atlas_brief_overview.py

Tests for WP-1082-F43-BRIEF-ALIASES:
- Redesigned brief overview (header counts, 5 sections with top-N, per-section omitted,
  <=140-char item lines with IDs, even shrinking under small max_chars, existing fields).
- Alias support and clear bad_args messages for search (text) and why (issue, event_id).
Uses synthetic temporary homes and synthetic fixtures only.
"""

from __future__ import annotations

import ast
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import re
import sys

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import project_atlas_claims as claims  # noqa: E402
import project_atlas_memory as atlas_memory  # noqa: E402
import project_map as pm  # noqa: E402
import project_map_events as pme  # noqa: E402
import project_notes  # noqa: E402
import project_resolver  # noqa: E402

PROJECT = "synth-overview"
DISPLAY = "Synthetic Overview"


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


def _iso_ago(now: datetime, *, days: int = 0, hours: int = 0) -> str:
    return (now - timedelta(days=days, hours=hours)).strftime("%Y-%m-%dT%H:%M:%SZ")


def _build_rich_project(home: Path) -> dict[str, object]:
    now = datetime.now(timezone.utc)
    repo_root = home / "workspace" / "overview-repo"
    repo_root.mkdir(parents=True, exist_ok=True)

    redact_file = home / "code-graph" / "redact_terms.json"
    redact_file.parent.mkdir(parents=True, exist_ok=True)
    redact_file.write_text(json.dumps(["HiddenCodename"]), encoding="utf-8")

    reg_file = home / "code-graph" / "projects.json"
    reg_file.write_text(
        json.dumps(
            {
                PROJECT: {
                    "root": str(repo_root),
                    "out_dir": str(home / "code-graph" / "out"),
                    "atlas": {
                        "schema_version": 1,
                        "display_name": DISPLAY,
                        "workstreams": [{"id": "core", "label": "Core", "areas": ["api", "db"]}],
                        "sources": [],
                    },
                }
            }
        ),
        encoding="utf-8",
    )

    pm.declare_area(PROJECT, "api", ["src/api/*.py"], actor="tester", home=home)
    pm.declare_area(PROJECT, "db", ["src/db/*.py"], actor="tester", home=home)

    writer = pme.EventWriter(PROJECT, home=home, host="cli")

    # 7 open issues (with 1 very long title to test 140-char capping) + 2 closed issues
    open_issue_ids: list[str] = []
    open_issue_event_ids: list[str] = []
    for i in range(7):
        iid = f"iss-open-{i:02d}"
        ts = _iso_ago(now, hours=10 - i)
        title = (
            f"Very long open issue {i} about HiddenCodename timeout handling across multi-stage cache eviction retries and upstream queue backpressure "
            + ("extra " * 12)
            if i == 6
            else f"Open issue {i} title"
        )
        res = pm.record(
            PROJECT,
            "issue.opened",
            {"title": title, "text": f"Details for issue {i}", "kind": "issue", "status": "open", "area": "api"},
            refs={"issue": iid, "area": "api"},
            ts=ts,
            home=home,
        )
        open_issue_ids.append(iid)
        open_issue_event_ids.append(res["id"])

    for i in range(2):
        iid = f"iss-closed-{i:02d}"
        pm.record(
            PROJECT,
            "issue.opened",
            {"title": f"Closed issue {i}", "kind": "issue", "status": "open", "area": "api"},
            refs={"issue": iid, "area": "api"},
            ts=_iso_ago(now, days=2),
            home=home,
        )
        pm.record(
            PROJECT,
            "issue.closed",
            {"title": f"Closed issue {i}", "resolution": "done"},
            refs={"issue": iid, "area": "api"},
            ts=_iso_ago(now, days=1),
            home=home,
        )

    # 6 open ideas + 1 closed idea
    for i in range(6):
        pm.record(
            PROJECT,
            "issue.opened",
            {"title": f"Idea {i} improve batching", "kind": "idea", "status": "open", "area": "db"},
            refs={"issue": f"iss-idea-{i:02d}", "area": "db"},
            ts=_iso_ago(now, hours=20 - i),
            home=home,
        )
    pm.record(
        PROJECT,
        "issue.opened",
        {"title": "Closed idea", "kind": "idea", "status": "closed", "area": "db"},
        refs={"issue": "iss-idea-closed", "area": "db"},
        ts=_iso_ago(now, days=3),
        home=home,
    )

    # 6 items on hold with reasons (3 issues on hold + 3 hold claims, all pending claims)
    for i in range(3):
        pm.record(
            PROJECT,
            "issue.opened",
            {
                "title": f"Held issue {i}",
                "kind": "issue",
                "status": "on_hold",
                "text": f"Waiting on dependency {i}",
                "area": "api",
            },
            refs={"issue": f"iss-hold-{i:02d}", "area": "api"},
            ts=_iso_ago(now, hours=30 - i),
            home=home,
        )
    hold_claim_ids: list[str] = []
    hold_claim_ev_ids: list[str] = []
    for i in range(3):
        cid = f"clm-hold-{i:02d}"
        clm = claims.build_claim(
            claim_id=cid,
            subject=f"Hold subject {i}",
            kind="hold",
            workflow_state="on_hold",
            verification_state="pending",
            actor="agent",
            time=_iso_ago(now, hours=15 - i),
            source_revision="rev-1",
            anchor={"path": "docs/handoff.md", "heading": "On hold", "row": i + 1},
            reason=f"Blocked by upstream freeze {i}",
        )
        res = writer.append(
            "claim.recorded",
            clm,
            refs={"claim": cid, "issue": open_issue_ids[0], "area": "api"},
            trust="pending",
            ts=clm["time"],
        )
        hold_claim_ids.append(cid)
        hold_claim_ev_ids.append(res["id"])

    # Pending + verified + superseded claims to verify exact pending_claims count:
    # Above: 3 pending hold claims. Add 2 more pending claims (wanted, discussed), 1 superseded pending claim, and 2 verified claims.
    c_old_pending = claims.build_claim(
        claim_id="clm-sup-old",
        subject="Old pending claim to supersede",
        kind="decision",
        workflow_state="proposed",
        verification_state="pending",
        actor="agent",
        time=_iso_ago(now, days=40),
        source_revision="rev-0",
        anchor={"path": "src/api/router.py", "heading": "Cache"},
        reason="Initial",
    )
    writer.append(
        "claim.recorded",
        c_old_pending,
        refs={"claim": c_old_pending["id"], "issue": open_issue_ids[0], "area": "api"},
        trust="pending",
        ts=c_old_pending["time"],
    )
    sup_ev, c_new_verified = claims.supersede_claim(
        c_old_pending,
        reason="Verified new approach",
        actor="reviewer",
        workflow_state="done",
        verification_state="verified",
        time=_iso_ago(now, days=4),
        new_claim_id="clm-sup-new",
    )
    writer.append(
        "claim.superseded",
        sup_ev,
        refs={"claim": c_old_pending["id"], "issue": open_issue_ids[0], "area": "api"},
        trust="verified",
        ts=c_new_verified["time"],
    )
    writer.append(
        "claim.recorded",
        c_new_verified,
        refs={"claim": c_new_verified["id"], "issue": open_issue_ids[0], "area": "api"},
        trust="verified",
        ts=c_new_verified["time"],
    )

    # 2 pending wanted/discussed claims (also show up in open_issues_and_ideas)
    for idx, kind_name in enumerate(("wanted", "discussed")):
        cid = f"clm-open-{idx:02d}"
        clm = claims.build_claim(
            claim_id=cid,
            subject=f"Pending {kind_name} claim {idx}",
            kind=kind_name,
            workflow_state="proposed",
            verification_state="pending",
            actor="agent",
            time=_iso_ago(now, hours=5 - idx),
            source_revision="rev-1",
            anchor={"path": "docs/handoff.md", "heading": "Requests", "row": idx + 1},
            reason=f"Requested in handoff {idx}",
        )
        writer.append(
            "claim.recorded",
            clm,
            refs={"claim": cid, "issue": open_issue_ids[1], "area": "api"},
            trust="pending",
            ts=clm["time"],
        )

    # Decisions: 5 recent (<= 30 days) + 1 verified claim decision from above (c_new_verified, 4 days ago) = 6 in last 30d;
    # plus 2 older (> 30 days: 45d and 60d ago) -> total 8 decisions, decisions_30d == 6.
    decision_ev_ids: list[str] = []
    for i in range(5):
        target_iss = open_issue_ids[0] if i == 0 else open_issue_ids[2]
        res = pm.record(
            PROJECT,
            "decision.recorded",
            {
                "verdict": "approved" if i % 2 == 0 else "revised",
                "final_model": "astra" if i % 2 == 0 else "fable",
                "effort": "xhigh",
                "title": f"Recent decision {i} on API caching",
                "summary": f"Decision summary {i}",
            },
            refs={"decision": f"dec-recent-{i:02d}", "issue": target_iss, "area": "api"},
            trust="verified",
            ts=_iso_ago(now, days=i + 1),
            home=home,
        )
        decision_ev_ids.append(res["id"])
    for i, age_days in enumerate((45, 60)):
        pm.record(
            PROJECT,
            "decision.recorded",
            {
                "verdict": "approved",
                "final_model": "astra",
                "title": f"Old decision {i}",
                "summary": f"Old summary {i}",
            },
            refs={"decision": f"dec-old-{i:02d}", "area": "api"},
            trust="verified",
            ts=_iso_ago(now, days=age_days),
            home=home,
        )

    # Attempts: 4 within last 7 days (2 workhorse/completed, 1 workhorse/running, 1 brain/failed)
    # + 2 older than 7 days (10d, 14d ago)
    attempt_ev_ids: list[str] = []
    recent_specs = [
        ("att-7d-1", "workhorse", "completed", 1),
        ("att-7d-2", "workhorse", "completed", 2),
        ("att-7d-3", "workhorse", "running", 3),
        ("att-7d-4", "brain", "failed", 5),
    ]
    for aid, lane, status, age_d in recent_specs:
        target_iss = open_issue_ids[0] if aid == "att-7d-1" else open_issue_ids[2]
        r_start = pm.record(
            PROJECT,
            "attempt.started",
            {"lane": lane, "model": "hydrogen", "effort": "high", "goal": f"Attempt {aid}"},
            refs={"attempt": aid, "issue": target_iss, "area": "api"},
            ts=_iso_ago(now, days=age_d, hours=1),
            home=home,
        )
        attempt_ev_ids.append(r_start["id"])
        if status != "running":
            pm.record(
                PROJECT,
                "attempt.finished",
                {"status": status, "summary": f"Finished {aid} with {status}"},
                refs={"attempt": aid, "issue": target_iss, "area": "api"},
                ts=_iso_ago(now, days=age_d),
                home=home,
            )

    for idx, age_d in enumerate((10, 14)):
        aid = f"att-old-{idx}"
        pm.record(
            PROJECT,
            "attempt.started",
            {"lane": "workhorse", "model": "hydrogen", "effort": "high", "goal": f"Old attempt {idx}"},
            refs={"attempt": aid, "area": "db"},
            ts=_iso_ago(now, days=age_d, hours=1),
            home=home,
        )
        pm.record(
            PROJECT,
            "attempt.finished",
            {"status": "completed", "summary": f"Old finished {idx}"},
            refs={"attempt": aid, "area": "db"},
            ts=_iso_ago(now, days=age_d),
            home=home,
        )

    # Regressions and improvements: 3 regressions + 2 improvements (all verified so pending_claims stays exact; total 5)
    for i in range(3):
        clm = claims.build_claim(
            claim_id=f"clm-reg-{i:02d}",
            subject=f"Regression {i} latency spike",
            kind="regression",
            workflow_state="active",
            verification_state="verified",
            actor="tester",
            time=_iso_ago(now, hours=8 - i),
            source_revision="rev-2",
            anchor={"path": "src/api/router.py", "heading": "Perf", "row": i + 1},
            reason="Latency regression detected",
            evidence=f"test_latency_{i} failed",
        )
        writer.append("claim.recorded", clm, refs={"claim": clm["id"], "area": "api"}, trust="verified", ts=clm["time"])
    for i in range(2):
        clm = claims.build_claim(
            claim_id=f"clm-imp-{i:02d}",
            subject=f"Improvement {i} index hit rate",
            kind="improvement",
            workflow_state="done",
            verification_state="verified",
            actor="tester",
            time=_iso_ago(now, hours=12 - i),
            source_revision="rev-2",
            anchor={"path": "src/db/index.py", "heading": "Perf", "row": i + 1},
            reason="Cache speedup",
            evidence=f"p95 dropped from 180ms to {30 + i}ms",
        )
        writer.append("claim.recorded", clm, refs={"claim": clm["id"], "area": "db"}, trust="verified", ts=clm["time"])

    # Pitfalls: 7 verified pitfalls with verbose evidence/applies_when (must be title-only in brief!) + 2 pending notes
    for i in range(7):
        project_notes.add_note(
            PROJECT,
            "pitfall" if i % 2 == 0 else "failed",
            f"Verified pitfall {i} short title HiddenCodename",
            applies_when=f"VERBOSE_APPLIES_WHEN_MARKER_{i} " + ("w" * 120),
            evidence=f"VERBOSE_PITFALL_EVIDENCE_MARKER_{i} " + ("e" * 120),
            author="owner",
            status="verified",
            now=_iso_ago(now, hours=24 - i),
        )
    for i in range(2):
        project_notes.add_note(
            PROJECT,
            "pitfall",
            f"PENDING_NOTE_MUST_NOT_APPEAR_{i}",
            author="agent",
            status="pending",
            now=_iso_ago(now, hours=2),
        )

    return {
        "open_issue_ids": open_issue_ids,
        "open_issue_event_ids": open_issue_event_ids,
        "hold_claim_ids": hold_claim_ids,
        "hold_claim_ev_ids": hold_claim_ev_ids,
        "decision_ev_ids": decision_ev_ids,
        "attempt_ev_ids": attempt_ev_ids,
    }


def test_brief_overview_header_counts_sections_and_140_char_lines(_isolate_home: Path) -> None:
    home = _isolate_home
    _build_rich_project(home)

    # Large budget shows full top-N (5, 5, 5, 3, 5)
    res = pm.dispatch("brief", project=PROJECT, max_chars=6000, home=home)
    assert res["ok"] is True
    assert res["op"] == "brief"
    assert len(json.dumps(res, ensure_ascii=True)) <= 6000

    # Existing fields preserved
    for key in ("summary", "items", "evidence_ids", "omitted", "truncated", "pending_count"):
        assert key in res
    assert res["truncated"] is True
    assert len(res["evidence_ids"]) >= 5

    # Exact header counts:
    # - open_issues: 7 issue nodes + 2 pending wanted/discussed claims = 9
    # - ideas: 6 idea nodes
    # - on_hold: 3 held issues + 3 hold claims = 6
    # - pending_claims: 3 hold claims + 2 wanted/discussed claims = 5 (superseded old claim excluded)
    # - decisions_30d: 5 recent decision nodes + 1 verified decision claim (4d ago) = 6 (2 older excluded)
    # - attempts_7d: 4 total -> brain/failed=1, workhorse/completed=2, workhorse/running=1
    counts = res["counts"]
    assert counts["open_issues"] == 9
    assert counts["ideas"] == 6
    assert counts["on_hold"] == 6
    assert counts["pending_claims"] == 5
    assert counts["decisions_30d"] == 6
    assert counts["attempts_7d"] == {
        "total": 4,
        "by_lane_status": {
            "brain/failed": 1,
            "workhorse/completed": 2,
            "workhorse/running": 1,
        },
    }

    # Per-section top-N and omitted counts
    sections = res["sections"]
    assert sections == {
        "open_issues_and_ideas": {"total": 15, "shown": 5, "omitted": 10},
        "on_hold": {"total": 6, "shown": 5, "omitted": 1},
        "recent_decisions": {"total": 8, "shown": 5, "omitted": 3},
        "regressions_and_improvements": {"total": 5, "shown": 3, "omitted": 2},
        "verified_pitfalls": {"total": 7, "shown": 5, "omitted": 2},
    }
    assert res["omitted"] == 10 + 1 + 3 + 2 + 2
    assert len(res["items"]) == 5 + 5 + 5 + 3 + 5

    summary = res["summary"]
    lines = summary.splitlines()
    assert DISPLAY in lines[0]
    assert res["as_of_revision"] in lines[0]
    assert res["as_of_time"] in lines[0]
    assert "open_issues=9" in summary
    assert "ideas=6" in summary
    assert "on_hold=6" in summary
    assert "pending_claims=5" in summary
    assert "decisions_30d=6" in summary
    assert "workhorse/completed=2" in summary
    assert "workhorse/running=1" in summary
    assert "brain/failed=1" in summary

    # Every section heading present with its omitted count
    assert "## Open Issues & Ideas (10 omitted)" in summary
    assert "## On Hold (1 omitted)" in summary
    assert "## Recent Decisions (3 omitted)" in summary
    assert "## Regressions & Improvements (2 omitted)" in summary
    assert "## Verified Pitfalls (2 omitted)" in summary

    # Every line <= 140 chars; every item line carries its id
    assert all(len(line) <= 140 for line in lines)
    item_lines = [line for line in lines if line.startswith("- ")]
    assert len(item_lines) == len(res["items"])
    for item, line in zip(res["items"], item_lines):
        assert len(line) <= 140
        assert item["id"] in line
        assert set(item.keys()) <= atlas_memory.ALLOWED_ITEM_FIELDS

    # Section-specific contents: hold reasons, decision model+verdict, pitfall title-only, redaction
    assert "reason: Blocked by upstream freeze" in summary or "Waiting on dependency" in summary
    assert "model=" in summary and "verdict=" in summary
    assert "VERBOSE_PITFALL_EVIDENCE_MARKER" not in summary
    assert "VERBOSE_APPLIES_WHEN_MARKER" not in summary
    assert "PENDING_NOTE_MUST_NOT_APPEAR" not in summary
    assert "HiddenCodename" not in json.dumps(res)


def test_brief_shrinks_evenly_under_small_budgets_and_keeps_all_sections(_isolate_home: Path) -> None:
    home = _isolate_home
    _build_rich_project(home)

    # At max_chars=1500 (F43 scenario), brief must NOT get consumed by verbose pitfalls;
    # all 5 sections must appear with items and per-section omitted counts.
    b_1500 = pm.dispatch("brief", project=PROJECT, max_chars=1500, home=home)
    assert b_1500["ok"] is True
    assert len(json.dumps(b_1500, ensure_ascii=True)) <= 1500
    assert b_1500["truncated"] is True
    assert b_1500["omitted"] > 0
    for key in ("summary", "items", "evidence_ids", "omitted", "truncated", "pending_count"):
        assert key in b_1500

    summary_1500 = b_1500["summary"]
    for heading in (
        "## Open Issues & Ideas (",
        "## On Hold (",
        "## Recent Decisions (",
        "## Regressions & Improvements (",
        "## Verified Pitfalls (",
    ):
        assert heading in summary_1500
        assert re.search(re.escape(heading) + r"\d+ omitted\)", summary_1500)

    # Parse per-section item counts from summary to confirm even shrinking across all 5 sections
    sec_counts_1500: list[int] = []
    cur = -1
    for line in summary_1500.splitlines():
        assert len(line) <= 140
        if line.startswith("## "):
            sec_counts_1500.append(0)
            cur += 1
        elif line.startswith("- ") and cur >= 0:
            sec_counts_1500[cur] += 1
    assert len(sec_counts_1500) == 5
    assert min(sec_counts_1500) >= 1
    assert max(sec_counts_1500) - min(sec_counts_1500) <= 1

    # Intermediate budget (2400) shrinks evenly relative to 6000 while keeping all 5 sections populated
    b_2400 = pm.brief(PROJECT, max_chars=2400, home=home)
    assert len(json.dumps(b_2400, ensure_ascii=True)) <= 2400
    shown_2400 = [b_2400["sections"][k]["shown"] for k, _, _ in atlas_memory._BRIEF_SECTIONS]
    assert min(shown_2400) >= 1
    assert max(shown_2400) - min(shown_2400) <= 1
    assert sum(shown_2400) < 23

    # Very small budget (500) shrinks to 0 items but still keeps every section + omitted counts
    b_500 = pm.dispatch("brief", project=PROJECT, max_chars=500, home=home)
    assert b_500["ok"] is True
    assert len(json.dumps(b_500, ensure_ascii=True)) <= 500
    assert b_500["truncated"] is True
    assert b_500["omitted"] > 0
    assert len(b_500["evidence_ids"]) >= 1
    assert "omitted" in b_500["summary"].lower()
    for compact_label in ("Open/Ideas", "On Hold", "Decisions", "Reg/Imp", "Pitfalls"):
        assert re.search(
            rf"{re.escape(compact_label)}(?: \(\d+ omitted\)|=\d+)",
            b_500["summary"],
        )

    # Empty project still renders header and all 5 sections with 0 omitted
    empty_res = pm.brief("empty-proj", home=home)
    assert empty_res["omitted"] == 0
    assert empty_res["pending_count"] == 0
    assert empty_res["items"] == []
    for heading in (
        "## Open Issues & Ideas (0 omitted)",
        "## On Hold (0 omitted)",
        "## Recent Decisions (0 omitted)",
        "## Regressions & Improvements (0 omitted)",
        "## Verified Pitfalls (0 omitted)",
    ):
        assert heading in empty_res["summary"]


def test_search_text_alias_and_bad_args(_isolate_home: Path) -> None:
    home = _isolate_home
    _build_rich_project(home)

    # Search using alias `text` via dispatch and direct call
    res_disp = pm.dispatch("search", project=PROJECT, text="improve batching", home=home)
    assert res_disp["ok"] is True
    assert res_disp["op"] == "search"
    assert res_disp["query"] == "improve batching"
    assert res_disp["count"] >= 1
    assert any("improve batching" in item["title"].lower() for item in res_disp["results"])
    assert len(res_disp["evidence_ids"]) >= 1

    res_direct = pm.search(PROJECT, text="API caching", limit=5, home=home)
    assert res_direct["count"] >= 1
    assert res_direct["query"] == "API caching"

    # Canonical `query` continues to work
    res_query = pm.dispatch("search", project=PROJECT, query="Open issue 0", home=home)
    assert res_query["ok"] is True
    assert res_query["count"] >= 1

    # Redaction applies when `text` contains redacted terms
    res_red = pm.dispatch("search", project=PROJECT, text="HiddenCodename", home=home)
    assert res_red["ok"] is True
    assert "HiddenCodename" not in json.dumps(res_red)

    # Missing/blank/invalid input yields clear bad_args naming accepted aliases
    for bad_kwargs in (
        {"project": PROJECT, "home": home},
        {"project": PROJECT, "text": "   ", "home": home},
        {"project": PROJECT, "query": "", "home": home},
        {"project": PROJECT, "text": 123, "home": home},
        {"project": PROJECT, "query": 123, "home": home},
    ):
        err = pm.dispatch("search", **bad_kwargs)
        assert err["ok"] is False
        assert err["code"] == "bad_args"
        low = err["error"].lower()
        assert "query" in low and "text" in low


def test_why_issue_and_event_id_aliases_and_bad_args(_isolate_home: Path) -> None:
    home = _isolate_home
    refs = _build_rich_project(home)
    iss0 = refs["open_issue_ids"][0]  # type: ignore[index]
    iss0_ev = refs["open_issue_event_ids"][0]  # type: ignore[index]
    hold_cid = refs["hold_claim_ids"][0]  # type: ignore[index]
    hold_ev = refs["hold_claim_ev_ids"][0]  # type: ignore[index]
    dec_ev = refs["decision_ev_ids"][0]  # type: ignore[index]
    att_ev = refs["attempt_ev_ids"][0]  # type: ignore[index]

    baseline = pm.dispatch("why", project=PROJECT, issue_id=iss0, home=home)
    assert baseline["ok"] is True
    baseline_ids = {item["id"] for item in baseline["chain"]}
    assert "decision:dec-recent-00" in baseline_ids
    assert "attempt:att-7d-1" in baseline_ids
    assert f"claim:{hold_cid}" in baseline_ids

    # 1. `issue` alias (plain and prefixed)
    for val in (iss0, f"issue:{iss0}"):
        res_issue = pm.dispatch("why", project=PROJECT, issue=val, home=home)
        assert res_issue["ok"] is True
        assert res_issue["target"]["id"] == f"issue:{iss0}"
        assert {item["id"] for item in res_issue["chain"]} == baseline_ids

    # 2. `event_id` alias with issue ID, claim ID, and raw event IDs (issue.opened, claim.recorded, decision.recorded, attempt.started)
    res_ev_iss = pm.dispatch("why", project=PROJECT, event_id=iss0, home=home)
    assert res_ev_iss["ok"] is True
    assert res_ev_iss["target"]["id"] == f"issue:{iss0}"
    assert {item["id"] for item in res_ev_iss["chain"]} == baseline_ids

    res_ev_iss_raw = pm.dispatch("why", project=PROJECT, event_id=iss0_ev, home=home)
    assert res_ev_iss_raw["ok"] is True
    assert res_ev_iss_raw["target"]["id"] == f"issue:{iss0}"
    assert {item["id"] for item in res_ev_iss_raw["chain"]} == baseline_ids

    for cid_val in (hold_cid, f"claim:{hold_cid}", hold_ev):
        res_ev_clm = pm.dispatch("why", project=PROJECT, event_id=cid_val, home=home)
        assert res_ev_clm["ok"] is True
        assert res_ev_clm["target"]["id"] == f"claim:{hold_cid}"
        assert f"claim:{hold_cid}" in {item["id"] for item in res_ev_clm["chain"]}

    res_ev_dec = pm.dispatch("why", project=PROJECT, event_id=dec_ev, home=home)
    assert res_ev_dec["ok"] is True
    assert res_ev_dec["target"]["id"] == "decision:dec-recent-00"
    assert "decision:dec-recent-00" in {item["id"] for item in res_ev_dec["chain"]}

    res_ev_att = pm.dispatch("why", project=PROJECT, event_id=att_ev, home=home)
    assert res_ev_att["ok"] is True
    assert res_ev_att["target"]["id"] == "attempt:att-7d-1"
    assert "attempt:att-7d-1" in {item["id"] for item in res_ev_att["chain"]}

    # 3. `anchor` still works as before
    res_anchor = pm.dispatch("why", project=PROJECT, anchor="src/api/router.py#Cache", home=home)
    assert res_anchor["ok"] is True
    assert {"claim:clm-sup-old", "claim:clm-sup-new"} <= {item["id"] for item in res_anchor["chain"]}

    # 4. Missing or blank target returns clear bad_args naming accepted aliases
    err_missing = pm.dispatch("why", project=PROJECT, home=home)
    assert err_missing["ok"] is False
    assert err_missing["code"] == "bad_args"
    low = err_missing["error"].lower()
    for token in ("issue_id", "issue", "claim_id", "event_id", "anchor"):
        assert token in low

    err_blank_issue = pm.dispatch("why", project=PROJECT, issue="  ", home=home)
    assert err_blank_issue["ok"] is False
    assert err_blank_issue["code"] == "bad_args"
    assert "issue_id" in err_blank_issue["error"].lower() and "issue" in err_blank_issue["error"].lower()

    err_blank_event = pm.dispatch("why", project=PROJECT, event_id="", home=home)
    assert err_blank_event["ok"] is False
    assert err_blank_event["code"] == "bad_args"
    assert "event_id" in err_blank_event["error"].lower()

    # 5. Missing target returns not_found with redacted terms scrubbed
    err_nf = pm.dispatch("why", project=PROJECT, event_id="ev-missing-HiddenCodename", home=home)
    assert err_nf["ok"] is False
    assert err_nf["code"] == "not_found"
    assert "HiddenCodename" not in json.dumps(err_nf)


def test_no_forbidden_imports_or_frame_inspection() -> None:
    forbidden_tokens = ("_" + "getframe", "co_" + "name", "inspect." + "stack")
    for rel_path in ("project_atlas_memory.py", "project_map.py"):
        src = (REPO_ROOT / rel_path).read_text(encoding="utf-8")
        for token in forbidden_tokens:
            assert token not in src
        tree = ast.parse(src, filename=rel_path)
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                assert all(alias.name.split(".")[0] != "agent_broker_mcp" for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                assert node.module.split(".")[0] != "agent_broker_mcp"
