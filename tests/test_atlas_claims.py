"""tests/test_atlas_claims.py

Tests for Project Atlas typed claims, conservative handoff extraction,
SQLite claim-chain projection, owner CLI corrections, and anti-spoofing guards.
Uses synthetic text and isolated tmp_path homes only.
"""

from __future__ import annotations

import ast
import json
from pathlib import Path
import sys
import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import agent_broker_entry  # noqa: E402
import agent_broker_mcp as broker  # noqa: E402
import project_atlas as atlas  # noqa: E402
import project_atlas_claims as claims  # noqa: E402
import project_map as pm  # noqa: E402
import project_map_events as pme  # noqa: E402
import project_map_import as pmi  # noqa: E402
import project_map_index as pidx  # noqa: E402

PROJECT = "example-atlas"
STAMP = "2026-02-01T12:00:00Z"


@pytest.fixture(autouse=True)
def _isolated_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "broker-home"
    home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("AGENT_BROKER_HOME", str(home))
    monkeypatch.delenv("AGENT_BROKER_CODE_GRAPH_HOME", raising=False)
    monkeypatch.delenv("AGENT_BROKER_CODE_GRAPH_PROJECTS", raising=False)
    monkeypatch.setenv("AGENT_BROKER_CHILD", "")
    pme._WRITERS_CACHE.clear()
    return home


def _all_events(project: str, home: Path) -> list[dict]:
    return [
        ev
        for seg in pme.list_segments(project, home=home)
        for ev, _ in pme.iter_events(seg)
    ]


def _all_segment_bytes(project: str, home: Path) -> bytes:
    return b"".join(seg.read_bytes() for seg in pme.list_segments(project, home=home))


def test_claim_schema_validation_and_helpers() -> None:
    c1 = claims.build_claim(
        claim_id="clm-req-001",
        subject="Support offline HTML export",
        kind="wanted",
        workflow_state="proposed",
        verification_state="pending",
        actor="import",
        time=STAMP,
        source_revision="rev-1111",
        anchor={"path": "./docs\\HANDOFF_alpha_2026-02-01.md", "heading": "Owner requests", "row": 1},
        reason="Handoff section: Owner requests",
    )
    assert set(c1.keys()) >= claims.REQUIRED_CLAIM_FIELDS
    assert c1["anchor"] == {
        "path": "docs/HANDOFF_alpha_2026-02-01.md",
        "heading": "Owner requests",
        "row": 1,
    }

    c_row = claims.build_claim(
        claim_id="clm-row-001",
        subject="Defer multi-region sync",
        kind="hold",
        workflow_state="on_hold",
        verification_state="pending",
        actor="import",
        time=STAMP,
        source_revision="rev-2222",
        anchor="docs/HANDOFF_alpha_2026-02-01.md#row:4",
        reason="Waiting on key rotation design",
    )
    assert c_row["anchor"] == {"path": "docs/HANDOFF_alpha_2026-02-01.md", "row": "4"}

    # Hold requires non-empty reason
    with pytest.raises(ValueError, match="reason"):
        claims.build_claim(
            subject="Deferred item",
            kind="hold",
            workflow_state="on_hold",
            verification_state="pending",
            actor="import",
            time=STAMP,
            source_revision="rev-1",
            anchor={"path": "docs/a.md", "heading": "On hold"},
            reason="   ",
        )

    # Invalid kind / workflow_state / verification_state / anchor rejected
    with pytest.raises(ValueError):
        claims.build_claim(
            subject="Bad kind",
            kind="opinion",
            actor="import",
            source_revision="r1",
            anchor={"path": "a.md", "heading": "H"},
        )
    with pytest.raises(ValueError):
        claims.build_claim(
            subject="Bad workflow",
            kind="wanted",
            workflow_state="archived",
            actor="import",
            source_revision="r1",
            anchor={"path": "a.md", "heading": "H"},
        )
    with pytest.raises(ValueError):
        claims.build_claim(
            subject="Bad verification",
            kind="wanted",
            verification_state="approved",
            actor="import",
            source_revision="r1",
            anchor={"path": "a.md", "heading": "H"},
        )
    with pytest.raises(ValueError):
        claims.build_claim(
            subject="Missing heading or row",
            kind="wanted",
            actor="import",
            source_revision="r1",
            anchor={"path": "a.md"},
        )


def test_handoff_extraction_mappings_ambiguity_and_idempotent_replay(_isolated_home: Path, tmp_path: Path) -> None:
    home = _isolated_home
    docs = tmp_path / "docs"
    docs.mkdir()
    handoff = docs / "HANDOFF_alpha_2026-02-01.md"
    handoff.write_text(
        "\n".join(
            [
                "# Alpha Handoff",
                "",
                "## Owner requests",
                "- Export one self-contained HTML artifact",
                "- Maybe add dark mode later?",
                "",
                "## 2. Plan",
                "1. Ship claim schema before viewer changes",
                "",
                "## Decisions",
                "- Store events in append-only JSONL segments",
                "- Should we switch storage engines?",
                "",
                "## On hold",
                "- Multi-region replication waiting on schema freeze",
                "",
                "## Deferred",
                "- Background compaction scheduler",
                "",
                "## Later work",
                "- Cross-project search index",
                "",
                "## Operating rules",
                "- Never emit local machine paths in event payloads",
                "",
                "## Process",
                "- Run pytest with stdin closed before finishing",
                "",
                "## Improved results",
                "- Cut refresh latency from 240ms to 38ms in benchmark",
                "- Improved general responsiveness",
                "",
                "## Fixed",
                "- Resolved parser crash in commit a1b2c3d4 (pytest tests/test_parser.py: 12 passed)",
                "- Fixed the issue",
                "",
                "## Regressions",
                "- Retry loop times out when cache is empty (test_retry_timeout failed)",
                "- Possibly slower on cold start",
                "",
                "## Discussed",
                "- Evaluated SQLite WAL mode versus plain JSON snapshots",
                "",
                "## General notes",
                "- This ambiguous section must be skipped",
                "- TBD",
                "",
                "## Held",
                "Plain narrative paragraph without bullets should not invent claims.",
                "- Paused telemetry upload until retention policy is written",
                "- Either option A or option B could work",
                "- Unclear if telemetry is needed",
                "",
                "```markdown",
                "## Wanted",
                "- Code fence bullet must be ignored",
                "```",
            ]
        ),
        encoding="utf-8",
    )

    cfg = pmi.load_config(
        {
            "topic_areas": {"alpha": "core"},
            "handoff_globs": [str(docs / "HANDOFF_*.md")],
        }
    )

    res1 = pmi.import_handoffs(PROJECT, cfg, home=home)
    assert res1["errors"] == []

    all_evs = _all_events(PROJECT, home)
    claim_evs = [ev for ev in all_evs if ev["type"] == "claim.recorded"]
    assert len(claim_evs) == 13

    # Every extracted prose claim starts pending (both verification_state and event trust)
    assert all(ev["trust"] == "pending" for ev in claim_evs)
    assert all(ev["payload"]["verification_state"] == "pending" for ev in claim_evs)
    assert all(ev["payload"]["actor"] == "import" for ev in claim_evs)
    assert all(ev["v"] == pme.SCHEMA_VERSION for ev in claim_evs)

    by_kind: dict[str, list[dict]] = {}
    for ev in claim_evs:
        by_kind.setdefault(ev["payload"]["kind"], []).append(ev["payload"])

    assert [c["subject"] for c in by_kind["wanted"]] == [
        "Export one self-contained HTML artifact",
        "Ship claim schema before viewer changes",
    ]
    assert [c["subject"] for c in by_kind["decision"]] == [
        "Store events in append-only JSONL segments",
    ]
    assert len(by_kind["hold"]) == 4
    for hold_claim in by_kind["hold"]:
        assert hold_claim["workflow_state"] == "on_hold"
        assert hold_claim["reason"] == hold_claim["subject"]
    assert [c["subject"] for c in by_kind["process"]] == [
        "Never emit local machine paths in event payloads",
        "Run pytest with stdin closed before finishing",
    ]
    assert [c["subject"] for c in by_kind["improvement"]] == [
        "Cut refresh latency from 240ms to 38ms in benchmark",
        "Resolved parser crash in commit a1b2c3d4 (pytest tests/test_parser.py: 12 passed)",
    ]
    assert [c["subject"] for c in by_kind["regression"]] == [
        "Retry loop times out when cache is empty (test_retry_timeout failed)",
    ]
    assert [c["subject"] for c in by_kind["discussed"]] == [
        "Evaluated SQLite WAL mode versus plain JSON snapshots",
    ]

    # Ambiguous text and un-evidenced improvement claims must not appear
    subjects = {c["payload"]["subject"] for c in claim_evs}
    for skipped_text in (
        "Maybe add dark mode later?",
        "Should we switch storage engines?",
        "Improved general responsiveness",
        "Fixed the issue",
        "Possibly slower on cold start",
        "This ambiguous section must be skipped",
        "TBD",
        "Plain narrative paragraph without bullets should not invent claims.",
        "Either option A or option B could work",
        "Unclear if telemetry is needed",
        "Code fence bullet must be ignored",
    ):
        assert skipped_text not in subjects

    # Replay idempotency: both cursor-based and cursor-deleted replays emit 0 new events
    bytes_before = _all_segment_bytes(PROJECT, home)
    assert str(tmp_path).encode("utf-8") not in bytes_before

    res2 = pmi.import_handoffs(PROJECT, cfg, home=home)
    assert res2["emitted"] == 0
    assert _all_segment_bytes(PROJECT, home) == bytes_before

    state_file = home / "projects" / PROJECT / "map" / "import_state.json"
    state_file.unlink()
    res3 = pmi.import_handoffs(PROJECT, cfg, home=home)
    assert res3["emitted"] == 0
    assert res3["skipped_existing"] == len(all_evs)
    assert _all_segment_bytes(PROJECT, home) == bytes_before

    # Modifying the file produces a new source_revision key
    handoff.write_text(
        handoff.read_text(encoding="utf-8") + "\n## Decisions\n- Add incremental claim revision test\n",
        encoding="utf-8",
    )
    res4 = pmi.import_handoffs(PROJECT, cfg, home=home)
    assert res4["emitted"] > 0
    new_claims = [ev["payload"] for ev in _all_events(PROJECT, home) if ev["type"] == "claim.recorded"]
    assert any(c["subject"] == "Add incremental claim revision test" for c in new_claims)


def test_projection_claim_nodes_links_and_supersession_chain(_isolated_home: Path) -> None:
    home = _isolated_home
    w = pme.EventWriter(PROJECT, home=home, host="importer")

    c1 = claims.build_claim(
        claim_id="clm-chain-1",
        subject="Keep single-file HTML export",
        kind="decision",
        workflow_state="proposed",
        verification_state="pending",
        actor="import",
        time="2026-02-01T10:00:00Z",
        source_revision="rev-1",
        anchor={"path": "docs/HANDOFF_alpha.md", "heading": "Decisions", "row": 1},
        reason="Handoff section: Decisions",
    )
    w.append(
        "claim.recorded",
        c1,
        refs={"claim": c1["id"], "area": "export", "issue": "topic-alpha"},
        trust="pending",
        ts=c1["time"],
    )

    sup12, c2 = claims.supersede_claim(
        c1,
        reason="Activated during implementation",
        actor="reviewer",
        workflow_state="active",
        verification_state="pending",
        time="2026-02-01T11:00:00Z",
        new_claim_id="clm-chain-2",
    )
    w.append(
        "claim.superseded",
        sup12,
        refs={"claim": c1["id"], "area": "export", "issue": "topic-alpha"},
        trust="machine",
        ts=c2["time"],
    )
    w.append(
        "claim.recorded",
        c2,
        refs={"claim": c2["id"], "area": "export", "issue": "topic-alpha"},
        trust="pending",
        ts=c2["time"],
    )

    sup23, c3 = claims.supersede_claim(
        c2,
        reason="Verified after export tests passed",
        actor="reviewer",
        workflow_state="done",
        verification_state="verified",
        time="2026-02-01T12:00:00Z",
        new_claim_id="clm-chain-3",
    )
    w.append(
        "claim.superseded",
        sup23,
        refs={"claim": c2["id"], "area": "export", "issue": "topic-alpha"},
        trust="verified",
        ts=c3["time"],
    )
    w.append(
        "claim.recorded",
        c3,
        refs={"claim": c3["id"], "area": "export", "issue": "topic-alpha"},
        trust="verified",
        ts=c3["time"],
    )

    pidx.catch_up(PROJECT, home=home)

    # Check claim nodes & edges in graph projection
    n3 = pidx.get_node(PROJECT, "claim:clm-chain-3", home=home)
    assert n3 is not None
    assert n3["kind"] == "claim"
    assert n3["status"] == "done"
    assert n3["trust"] == "verified"
    assert n3["area"] == "export"
    edge_targets = {(e["dst"], e["kind"]) for e in n3["edges"] if e["src"] == "claim:clm-chain-3"}
    assert ("file:docs/HANDOFF_alpha.md", "anchored_at") in edge_targets
    assert ("area:export", "in_area") in edge_targets
    assert ("issue:topic-alpha", "about") in edge_targets
    assert ("claim:clm-chain-2", "supersedes") in edge_targets

    # Current state per chain exposes only latest non-superseded (c3), while history keeps all 3
    current = pidx.current_claims(PROJECT, home=home)
    assert [c["id"] for c in current] == ["clm-chain-3"]
    assert current[0]["workflow_state"] == "done"
    assert current[0]["verification_state"] == "verified"

    chain = pidx.claim_chain(PROJECT, "clm-chain-1", home=home)
    assert chain is not None
    assert chain["chain_id"] == "clm-chain-1"
    assert chain["current"]["id"] == "clm-chain-3"
    assert [item["id"] for item in chain["history"]] == ["clm-chain-1", "clm-chain-2", "clm-chain-3"]
    assert [item["verification_state"] for item in chain["history"]] == [
        "superseded",
        "superseded",
        "verified",
    ]

    # Rebuild produces identical claim state
    pidx.rebuild(PROJECT, home=home)
    assert [c["id"] for c in pidx.current_claims(PROJECT, home=home)] == ["clm-chain-3"]
    assert [c["id"] for c in pidx.claim_chain(PROJECT, "clm-chain-2", home=home)["history"]] == [
        "clm-chain-1",
        "clm-chain-2",
        "clm-chain-3",
    ]


def test_atlas_correct_cli_supersedes_as_owner_and_keeps_history(
    _isolated_home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    home = _isolated_home
    docs = tmp_path / "docs"
    docs.mkdir()
    (docs / "HANDOFF_feature_2026-02-01.md").write_text(
        "## Decisions\n- Use SQLite WAL for projection\n", encoding="utf-8"
    )
    cfg = pmi.load_config(
        {
            "topic_areas": {"feature": "storage"},
            "handoff_globs": [str(docs / "HANDOFF_*.md")],
        }
    )
    pmi.import_handoffs(PROJECT, cfg, home=home)

    initial_claims = pidx.current_claims(PROJECT, home=home)
    assert len(initial_claims) == 1
    orig_id = initial_claims[0]["id"]
    assert initial_claims[0]["actor"] == "import"
    assert initial_claims[0]["verification_state"] == "pending"

    # Execute via agent_broker_entry CLI wiring
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "agent-switchboard",
            "atlas",
            "correct",
            PROJECT,
            orig_id,
            "--state",
            "on_hold",
            "--reason",
            "Owner deferred until schema review",
        ],
    )
    assert agent_broker_entry.run() == 0
    out1 = capsys.readouterr().out
    assert orig_id in out1

    cur1 = pidx.current_claims(PROJECT, home=home)
    assert len(cur1) == 1
    c2 = cur1[0]
    assert c2["id"] != orig_id
    assert c2["actor"] == "owner"
    assert c2["workflow_state"] == "on_hold"
    assert c2["verification_state"] == "pending"
    assert c2["reason"] == "Owner deferred until schema review"
    assert c2["supersedes"] == orig_id

    # Verify via atlas.main directly on the new head
    assert (
        atlas.main(
            [
                "correct",
                PROJECT,
                c2["id"],
                "--state",
                "done",
                "--reason",
                "Owner finalized decision",
                "--verify",
            ]
        )
        == 0
    )
    capsys.readouterr()

    chain = pidx.claim_chain(PROJECT, orig_id, home=home)
    assert chain is not None
    assert len(chain["history"]) == 3
    assert [h["actor"] for h in chain["history"]] == ["import", "owner", "owner"]
    assert [h["verification_state"] for h in chain["history"]] == ["superseded", "superseded", "verified"]
    assert chain["current"]["workflow_state"] == "done"
    assert chain["current"]["area"] == "storage"

    # History events all retained in log
    evs = _all_events(PROJECT, home)
    assert sum(1 for e in evs if e["type"] == "claim.recorded") == 3
    assert sum(1 for e in evs if e["type"] == "claim.superseded") == 2

    # Superseding an already-superseded claim is refused cleanly
    assert (
        atlas.main(
            [
                "correct",
                PROJECT,
                orig_id,
                "--state",
                "dropped",
                "--reason",
                "Cannot supersede stale head",
            ]
        )
        == 1
    )
    assert "already superseded" in capsys.readouterr().err


def test_owner_actor_not_spoofable_through_agent_path(
    _isolated_home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    home = _isolated_home
    w = pme.EventWriter(PROJECT, home=home, host="agent")
    base_claim = claims.build_claim(
        claim_id="clm-base-1",
        subject="Keep bounded outputs",
        kind="process",
        workflow_state="active",
        verification_state="pending",
        actor="agent",
        time=STAMP,
        source_revision="rev-1",
        anchor={"path": "docs/rules.md", "heading": "Process", "row": 1},
        reason="Documented in rules",
    )
    w.append("claim.recorded", base_claim, refs={"claim": base_claim["id"]}, trust="pending", ts=STAMP)
    before_bytes = _all_segment_bytes(PROJECT, home)

    # 1. project_atlas_claims helpers reject actor='owner'
    with pytest.raises(ValueError, match="owner"):
        claims.build_claim(
            subject="Spoofed owner claim",
            kind="decision",
            actor="owner",
            source_revision="rev-1",
            anchor={"path": "docs/a.md", "heading": "Decisions"},
            reason="Spoof",
        )
    with pytest.raises(ValueError, match="owner"):
        claims.supersede_claim(base_claim, reason="Spoof", actor="Owner")

    # 2. Direct EventWriter.append rejects 'owner' in payload or actor dict or host
    with pytest.raises(ValueError, match="owner"):
        w.append(
            "claim.recorded",
            {**base_claim, "id": "clm-spoof-1", "actor": "owner"},
            refs={"claim": "clm-spoof-1"},
        )
    with pytest.raises(ValueError, match="owner"):
        w.append(
            "claim.recorded",
            {**base_claim, "id": "clm-spoof-2"},
            actor={"host": "agent", "author": "owner"},
        )
    with pytest.raises(ValueError, match="owner"):
        w.append(
            "claim.superseded",
            {"claim_id": base_claim["id"], "superseded_by": "clm-spoof-3", "reason": "spoof", "actor": "owner"},
        )
    with pytest.raises(ValueError, match="owner"):
        pme.EventWriter(PROJECT, home=home, host="owner").append(
            "claim.recorded", {**base_claim, "id": "clm-spoof-4"}
        )

    # 3. MCP project_map tool path cannot spoof 'owner'
    for bad_args in (
        {
            "op": "record",
            "project": PROJECT,
            "type": "claim.recorded",
            "payload": {**base_claim, "id": "clm-mcp-1", "actor": "owner"},
        },
        {
            "op": "record",
            "project": PROJECT,
            "type": "claim.recorded",
            "payload": {**base_claim, "id": "clm-mcp-2"},
            "actor": {"author": "owner"},
        },
        {
            "op": "record",
            "project": PROJECT,
            "type": "claim.superseded",
            "payload": {"claim_id": base_claim["id"], "reason": "mcp spoof", "actor": "owner"},
        },
    ):
        resp = broker.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "project_map", "arguments": bad_args},
            }
        )
        parsed = json.loads(resp["result"]["content"][0]["text"])
        assert parsed["ok"] is False
        assert parsed["code"] == "bad_args"
        assert "owner" in parsed["error"].lower()

    # 4. Child-agent CLI invocation (AGENT_BROKER_CHILD=1) cannot correct as owner
    monkeypatch.setenv("AGENT_BROKER_CHILD", "1")
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "agent-switchboard",
            "atlas",
            "correct",
            PROJECT,
            base_claim["id"],
            "--state",
            "done",
            "--reason",
            "Child agent spoof attempt",
        ],
    )
    assert agent_broker_entry.run() == 1
    assert "local cli" in capsys.readouterr().err.lower()

    # Nothing spoofed was written
    assert _all_segment_bytes(PROJECT, home) == before_bytes


def test_regression_and_improvement_verification_requires_evidence(
    _isolated_home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    home = _isolated_home
    w = pme.EventWriter(PROJECT, home=home, host="agent")

    reg = claims.build_claim(
        claim_id="clm-reg-1",
        subject="Retry timeout regression on cold cache",
        kind="regression",
        workflow_state="active",
        verification_state="pending",
        actor="agent",
        time=STAMP,
        source_revision="rev-1",
        anchor={"path": "src/cache.py", "row": 42},
        reason="Observed timeout during manual check",
    )
    imp = claims.build_claim(
        claim_id="clm-imp-1",
        subject="Faster startup initialization",
        kind="improvement",
        workflow_state="done",
        verification_state="pending",
        actor="agent",
        time=STAMP,
        source_revision="rev-1",
        anchor={"path": "src/boot.py", "heading": "Startup"},
        reason="Feels faster locally",
    )
    w.append("claim.recorded", reg, refs={"claim": reg["id"]}, trust="pending", ts=STAMP)
    w.append("claim.recorded", imp, refs={"claim": imp["id"]}, trust="pending", ts=STAMP)

    # Direct verified build without evidence refused
    with pytest.raises(ValueError, match="evidence"):
        claims.build_claim(
            subject="Improved boot speed",
            kind="improvement",
            workflow_state="done",
            verification_state="verified",
            actor="agent",
            time=STAMP,
            source_revision="rev-1",
            anchor={"path": "src/boot.py", "heading": "Startup"},
            reason="Looks good",
        )
    with pytest.raises(ValueError, match="evidence"):
        w.append(
            "claim.recorded",
            {
                "id": "clm-reg-bad",
                "subject": "Cache regression",
                "kind": "regression",
                "workflow_state": "active",
                "verification_state": "verified",
                "actor": "agent",
                "time": STAMP,
                "source_revision": "rev-1",
                "anchor": {"path": "src/cache.py", "row": 1},
                "reason": "Owner thinks so",
            },
        )

    # CLI --verify refused without outcome evidence
    before_bytes = _all_segment_bytes(PROJECT, home)
    assert (
        atlas.main(
            ["correct", PROJECT, "clm-reg-1", "--state", "active", "--reason", "Confirmed manually", "--verify"]
        )
        == 1
    )
    assert "evidence" in capsys.readouterr().err.lower()
    assert (
        atlas.main(
            ["correct", PROJECT, "clm-imp-1", "--state", "done", "--reason", "Seems faster", "--verify"]
        )
        == 1
    )
    assert "evidence" in capsys.readouterr().err.lower()
    assert _all_segment_bytes(PROJECT, home) == before_bytes

    # Succeeds once concrete outcome evidence is cited
    assert (
        atlas.main(
            [
                "correct",
                PROJECT,
                "clm-reg-1",
                "--state",
                "active",
                "--reason",
                "Reproduced in pytest tests/test_cache.py: 1 failed",
                "--verify",
            ]
        )
        == 0
    )
    assert (
        atlas.main(
            [
                "correct",
                PROJECT,
                "clm-imp-1",
                "--state",
                "done",
                "--reason",
                "Startup latency dropped from 240ms to 65ms (commit a1b2c3d4)",
                "--verify",
            ]
        )
        == 0
    )
    capsys.readouterr()

    cur_ids = {c["id"]: c for c in pidx.current_claims(PROJECT, home=home)}
    assert len(cur_ids) == 2
    assert all(c["verification_state"] == "verified" and c["actor"] == "owner" for c in cur_ids.values())


def test_decision_recorded_extra_fields_redaction_and_old_events_valid(_isolated_home: Path) -> None:
    home = _isolated_home
    cg_dir = home / "code-graph"
    cg_dir.mkdir(parents=True, exist_ok=True)
    (cg_dir / "redact_terms.json").write_text(json.dumps(["HiddenCodename"]), encoding="utf-8")

    w = pme.EventWriter(PROJECT, home=home, host="cli")
    dec_res = w.append(
        "decision.recorded",
        {
            "verdict": "approved",
            "complexity": "architecture",
            "final_model": "astra",
            "work_package_id": "WP-ATLAS-P2-C",
            "title": "Typed claims schema",
            "effort": "xhigh",
            "summary": "Adopt append-only claim supersession",
        },
        refs={"decision": "dec-wp", "package": "WP-ATLAS-P2-C"},
        ts=STAMP,
    )
    assert dec_res["dropped_keys"] == []

    # Legacy v1 event remains valid alongside v3 claim event and redaction works on claims
    old_res = w.append("issue.opened", {"title": "Legacy v1 issue"}, refs={"issue": "iss-old"}, ts=STAMP)
    claim_payload = claims.build_claim(
        claim_id="clm-redact-1",
        subject="Remove token=sk-ant-" "api03-FakeSecret99999 from HiddenCodename config",
        kind="process",
        workflow_state="active",
        verification_state="pending",
        actor="agent",
        time=STAMP,
        source_revision="rev-1",
        anchor={"path": "docs/HiddenCodename/rules.md", "heading": "Operating rules", "row": 1},
        reason="Handoff section: Operating rules",
    )
    claim_res = w.append(
        "claim.recorded",
        claim_payload,
        refs={"claim": claim_payload["id"]},
        trust="pending",
        ts=STAMP,
    )
    assert claim_res["redactions"] >= 3

    events = _all_events(PROJECT, home)
    dec_ev = next(e for e in events if e["id"] == dec_res["id"])
    assert dec_ev["v"] == 1
    assert dec_ev["payload"]["work_package_id"] == "WP-ATLAS-P2-C"
    assert dec_ev["payload"]["title"] == "Typed claims schema"
    assert dec_ev["payload"]["effort"] == "xhigh"

    old_ev = next(e for e in events if e["id"] == old_res["id"])
    assert old_ev["v"] == 1
    assert pme.upcast(old_ev) is old_ev

    clm_ev = next(e for e in events if e["id"] == claim_res["id"])
    assert clm_ev["v"] == pme.SCHEMA_VERSION
    assert "FakeSecret99999" not in json.dumps(clm_ev)
    assert "HiddenCodename" not in json.dumps(clm_ev)
    assert pme.REDACTION_REPLACEMENT in clm_ev["payload"]["subject"]
    assert pme.REDACTION_REPLACEMENT in clm_ev["payload"]["anchor"]["path"]

    # v1 rejected for new claim event types; v2 remains rejected
    with pytest.raises(ValueError):
        pme.upcast({**clm_ev, "v": 1})
    with pytest.raises(ValueError):
        pme.upcast({**old_ev, "v": 2})

    assert pidx.catch_up(PROJECT, home=home)["new_events"] == 3
    assert pidx.get_node(PROJECT, "decision:dec-wp", home=home)["data"]["work_package_id"] == "WP-ATLAS-P2-C"
    assert pidx.get_node(PROJECT, "issue:iss-old", home=home)["label"] == "Legacy v1 issue"


def test_no_frame_inspection_or_forbidden_imports() -> None:
    checked_files = (
        "project_atlas_claims.py",
        "project_map_events.py",
        "project_map_import.py",
        "project_map_index.py",
        "project_atlas.py",
        "agent_broker_entry.py",
    )
    for rel in checked_files:
        src = (REPO_ROOT / rel).read_text(encoding="utf-8")
        assert "_getframe" not in src
        assert "co_name" not in src
        assert "inspect.stack" not in src
        tree = ast.parse(src, filename=rel)
        for node in ast.walk(tree):
            if rel != "agent_broker_entry.py":
                if isinstance(node, ast.Import):
                    assert all(alias.name.split(".")[0] != "agent_broker_mcp" for alias in node.names)
                elif isinstance(node, ast.ImportFrom) and node.module:
                    assert node.module.split(".")[0] != "agent_broker_mcp"
