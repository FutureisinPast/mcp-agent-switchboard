"""Package attribution through the routing ledger, map importer, and gate."""

from contextlib import closing
import json
import sqlite3

import pytest

import agent_broker_mcp as broker
import project_map_events as events
import project_map_import as importer
import routing_gate


PROJECT = "sample-project"
STAMP = "2026-01-02T10:00:00Z"
MODEL = "gpt-6-astra"
WRAPPER = "[Agent Switchboard] task=implementation | budget ~6500w"


@pytest.fixture
def isolated_routes(tmp_path, monkeypatch):
    project = broker.ProjectInfo(PROJECT, str(tmp_path))
    monkeypatch.setattr(broker, "LOG_PATH", tmp_path / "broker.log")
    monkeypatch.setattr(broker, "resolve_project", lambda *_: project)
    monkeypatch.setattr(broker, "current_codex_role_model", lambda *_: MODEL)
    monkeypatch.setattr(broker, "prompt_budget_notice", lambda *_: None)
    monkeypatch.setattr(broker, "render_request_ledger", lambda *_: None)
    monkeypatch.setattr(broker, "run_git", lambda *_: None)
    monkeypatch.setattr(broker, "_MCP_CLIENT_NAME", "")
    monkeypatch.setattr(broker, "start_codex_request_worker", lambda *_: {"started": True})
    monkeypatch.setattr(broker, "start_claude_request_worker", lambda *_: {"started": True})


def _rows(query, params=()):
    with closing(broker.db_connect()) as conn:
        conn.row_factory = sqlite3.Row
        return [dict(row) for row in conn.execute(query, params)]


def _resolve_route(monkeypatch, vendor, model, effort):
    monkeypatch.setattr(broker, "resolve_model_request", lambda _: {
        "status": "resolved", "target_agent": vendor, "target_model": model,
        "effort": effort, "source": "explicit_request",
    })


def test_async_codex_route_persists_package_and_credits_gate(isolated_routes, tmp_path, monkeypatch):
    _resolve_route(monkeypatch, "codex", MODEL, "xhigh")
    args = {
        "project": PROJECT, "prompt": f"{WRAPPER}\n\nRecord the test result",
        "target_agent": "codex", "target_model": MODEL, "surface": "cli",
        "task_kind": "implementation", "effort": "xhigh", "async": True,
        "work_package_id": "WP-CODEX",
    }
    result = broker.route_agent_task(args)

    assert result["status"] == "pending"
    assert result["work_package_id"] == "WP-CODEX"
    row, = _rows("SELECT * FROM codex_requests WHERE id = ?", (result["request_id"],))
    assert (row["work_package_id"], row["effort"]) == ("WP-CODEX", "xhigh")

    monkeypatch.setattr(routing_gate, "STATE_DIR", tmp_path / "gate")
    monkeypatch.setattr(routing_gate, "log_gate_decision", lambda *args, **kwargs: None)
    credit = routing_gate._credit_switchboard_dispatch(
        "test-session", "mcp__agent-switchboard__route_agent_task",
        {"tool_input": args, "tool_response": result},
    )
    assert "Routing credit: WP-CODEX started" in credit["hookSpecificOutput"]["additionalContext"]

    other = broker.route_agent_task({**args, "work_package_id": "WP-OTHER"})
    assert other["request_id"] != result["request_id"]


@pytest.mark.parametrize("asynchronous", [False, True])
def test_claude_route_persists_package_and_effort(isolated_routes, monkeypatch, asynchronous):
    model = "claude-fable-5"
    _resolve_route(monkeypatch, "claude_code", model, "high")
    monkeypatch.setattr(broker, "await_inline_request", lambda rid, _: {"status": "pending", "id": rid})
    monkeypatch.setattr(broker, "consult_claude", lambda *_: broker.ClaudeConsultResult("ok", model, model, True))
    broker.route_agent_task({
        "project": PROJECT, "prompt": "Check the output", "target_agent": "claude", "target_model": model,
        "surface": "cli", "task_kind": "quick_check", "effort": "high", "async": asynchronous,
        "force_sync": not asynchronous, "work_package_id": "WP-CLAUDE",
    })
    table = "claude_requests" if asynchronous else "consultations"
    row, = _rows(f"SELECT work_package_id, effort FROM {table}")
    assert row == {"work_package_id": "WP-CLAUDE", "effort": "high"}


def test_decision_metadata_reaches_the_completed_consultation(isolated_routes, monkeypatch):
    monkeypatch.setattr(broker, "decision_consult_targets", lambda *_: [{"family": "codex", "model": MODEL}])
    result = broker.consult_decision({
        "project": PROJECT, "host": {"vendor": "gemini", "model": "gemini-example"},
        "work_package_id": "WP-DECISION", "complexity": "architecture",
        "brief": {"decision": "Choose the cache layout\nDetails belong in the brief."},
    })
    leg, = result["consultations"]
    monkeypatch.setattr(broker, "consult_codex", lambda *args, **kwargs: broker.CodexConsultResult(
        "ok", MODEL, MODEL, "xhigh", "xhigh", True,
    ))
    broker.run_codex_request_worker(leg["request_id"])
    row, = _rows("SELECT work_package_id, title, complexity FROM consultations")
    assert row == {"work_package_id": "WP-DECISION", "title": "Choose the cache layout", "complexity": "architecture"}
    parent, = _rows("SELECT details FROM agent_events WHERE event_type = 'flagship_consultation'")
    assert json.loads(parent["details"])["title"] == row["title"]


def test_import_maps_attribution_and_replays_old_and_new_rows(tmp_path):
    db = tmp_path / "ledger.sqlite"
    claude_prompt = (
        broker.model_guard_text("claude:example", strict=True) + broker.claude_effort_guard_text("high")
        + f"Shared context pack for this topic:\n\nBackground\n\nCurrent request:\n\n{WRAPPER}\n\nInspect the index"
    )
    with closing(sqlite3.connect(db)) as conn, conn:
        for lane, package, prompt, model, effort in (
            ("codex", "WP-CODEX", broker.wrap_task_prompt(f"{WRAPPER}\n\nRun checks", "implementation"),
             "codex:example [medium]", "xhigh"),
            ("claude", "WP-CLAUDE", claude_prompt, "claude:example [high]", None),
            ("flash", "WP-FLASH", "Package ID: WP-FLASH\n<bounded_request>\nReview the cache",
             "gemini-4-hydrogen-high", "high"),
        ):
            conn.execute(f"CREATE TABLE {lane}_requests (id TEXT, project TEXT, prompt TEXT, created_at TEXT, "
                         "completed_at TEXT, target_model TEXT, work_package_id TEXT, effort TEXT)")
            conn.execute(f"INSERT INTO {lane}_requests VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                         (lane, PROJECT, prompt, STAMP, STAMP, model, package, effort))
        conn.execute("INSERT INTO codex_requests (id, project, prompt, created_at, target_model) VALUES (?, ?, ?, ?, ?)",
                     ("old", PROJECT, "Preserve this goal", STAMP, "codex:old"))
        conn.execute("CREATE TABLE consultations (id INTEGER PRIMARY KEY, project TEXT, finished_at TEXT, "
                     "status TEXT, consulted_model TEXT, work_package_id TEXT, title TEXT, complexity TEXT)")
        conn.executemany("INSERT INTO consultations VALUES (?, ?, ?, ?, ?, ?, ?, ?)", [
            (1, PROJECT, STAMP, "ok", "codex:example [xhigh]", "WP-DECISION", "Choose the cache layout", "architecture"),
            (2, PROJECT, STAMP, "ok", "codex:old", None, None, None),
        ])

    class CapturingWriter(events.EventWriter):
        def __init__(self):
            super().__init__(PROJECT, home=tmp_path)
            self.payloads = {}

        def append(self, **kwargs):
            self.payloads[kwargs["event_id"]] = kwargs["payload"]
            return super().append(**kwargs)

    def read_events():
        return {event["id"]: event for segment in events.list_segments(PROJECT, home=tmp_path)
                for event, _ in events.iter_events(segment)}

    writer = CapturingWriter()
    config = importer.load_config({"switchboard": {"state_db": str(db), "match": {"projects": [PROJECT]}}})
    imported = importer.import_switchboard(PROJECT, config, writer=writer, state={})
    assert imported["errors"] == []
    assert imported["emitted"] == 9
    recorded = read_events()
    for lane, package, goal, effort in (
        ("codex", "WP-CODEX", "Run checks", "xhigh"),
        ("claude", "WP-CLAUDE", "Inspect the index", "high"),
        ("flash", "WP-FLASH", "Review the cache", "high"),
    ):
        event = recorded[importer.make_event_id("sb", f"{lane}_requests", lane, "start")]
        assert event["refs"]["package"] == event["payload"]["work_package_id"] == package
        assert event["payload"]["goal"] == goal
        assert event["payload"]["effort"] == effort
    old = recorded[importer.make_event_id("sb", "codex_requests", "old", "start")]
    assert old["payload"] == {"lane": "codex", "model": "codex:old", "goal": "Preserve this goal"}
    decision_id = importer.make_event_id("sb-consult", 1)
    decision = recorded[decision_id]
    assert decision["refs"]["package"] == writer.payloads[decision_id]["work_package_id"] == "WP-DECISION"
    assert decision["payload"]["summary"] == writer.payloads[decision_id]["title"] == "Choose the cache layout"
    assert decision["actor"]["effort"] == writer.payloads[decision_id]["effort"] == "xhigh"
    assert decision["payload"]["complexity"] == "architecture"
    for key in {"title", "work_package_id", "effort"} & events.PAYLOAD_FIELDS["decision.recorded"]:
        assert decision["payload"][key] == writer.payloads[decision_id][key]
    assert recorded[importer.make_event_id("sb-consult", 2)]["payload"] == {"final_model": "codex:old", "verdict": "ok"}
    replay = importer.import_switchboard(PROJECT, config, writer=writer, state={})
    assert (replay["emitted"], replay["skipped_existing"]) == (0, 9)
    assert read_events() == recorded
