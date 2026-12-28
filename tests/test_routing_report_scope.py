"""routing-report: model in the table, whole-session vs this-turn summary."""
from __future__ import annotations

import sqlite3

import routing_gate

ROUTE = "mcp__agent_switchboard__route_agent_task"
RID = "11111111-2222-3333-4444-555555555555"


def _credit(model="gemini-4-hydrogen-xhigh", request_id=RID):
    rec = {
        "event": "PostToolUse", "tool": ROUTE, "decision": "credit",
        "receipt": f"broker:{request_id}", "request_id": request_id,
        "work_package_id": "WP-X",
    }
    if model:
        rec["model"] = model
    return rec


def _log():
    records = [
        {"event": "PreToolUse", "tool": "read", "decision": "reserve", "category": "reads"}
        for _ in range(3)
    ]
    records.append({"event": "PreToolUse", "tool": "read", "decision": "deny", "category": "reads"})
    records.append({"event": "PostToolUse", "tool": "mcp__agent_switchboard__request_result", "decision": "deny"})
    records.append({"event": "PostToolUse", "tool": "mcp__agent_switchboard__retrieve_shared_context", "decision": "deny"})
    records.append({"event": "Override", "decision": "override", "work_package_id": "WP-O", "reason": "needs host tool"})
    records.append(_credit())
    records.append(_credit(request_id="aaaa"))
    return records


def test_credit_row_model():
    facts = {RID: {"attested_model": "gemini-4-hydrogen-xhigh"}}
    with_facts = routing_gate._format_routing_audit_table("s", [_credit()], None, facts)
    assert "gemini-4-hydrogen-xhigh (attested)" in with_facts
    without = routing_gate._format_routing_audit_table("s", [_credit()])
    assert "gemini-4-hydrogen-xhigh (requested)" in without
    nomodel = routing_gate._format_routing_audit_table("s", [_credit(model=None)])
    assert "unknown" in nomodel
    for text in (with_facts, without, nomodel):
        assert "gemini flash" not in text


def test_summary_sections():
    report = routing_gate._format_routing_report("s", {"direct_labour_count": 1}, _log())
    whole, turn = report.split("This turn")
    assert "Direct labour: 3" in whole
    assert "Brain overrides: 1" in whole
    assert "WP-O: needs host tool" in whole
    assert "Gate blocks (before a call): 1 (read)" in whole
    assert "Results held back after a call: 2 (request_result, retrieve_shared_context)" in whole
    assert "credited=2" in whole
    assert "Direct labour: 1" in turn
    assert "Log denials" not in report
    assert "Log credits" not in report


def test_table_footer_matches_summary():
    records = _log()
    tallies = routing_gate._session_log_tallies(records)
    table = routing_gate._format_routing_audit_table("s", records)
    assert "reads=3" in table
    assert (
        f"gate blocks: {len(tallies['gate_blocks'])} | "
        f"results held back after a call: {len(tallies['held_back'])}"
    ) in table
    assert tallies["direct_total"] == 3
    assert len(tallies["gate_blocks"]) == 1 and len(tallies["held_back"]) == 2


def _make_db(path, consult_rows):
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE consultations(request_id TEXT, receipt_meta TEXT)")
    conn.executemany("INSERT INTO consultations VALUES (?, ?)", consult_rows)
    conn.commit()
    conn.close()


def test_read_dispatch_facts(tmp_path, monkeypatch):
    db = tmp_path / "facts.sqlite"
    _make_db(
        db,
        [("r1", '{"attested_model": "m-1"}'), ("r2", "{not json")],
    )
    monkeypatch.setattr(routing_gate, "DB_PATH", db)
    facts = routing_gate._read_dispatch_facts(["r1", "r2"])
    assert facts["r1"] == {"attested_model": "m-1"}
    assert "attested_model" not in facts.get("r2", {})

    monkeypatch.setattr(routing_gate, "DB_PATH", tmp_path / "missing.sqlite")
    assert routing_gate._read_dispatch_facts(["r1"]) == {}
