"""Tests for routing_gate lifecycle run-ledger integration and native latching."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

import project_map
import project_map_events as pme
import project_resolver
import routing_gate
import run_ledger

PROJECT = "gate-ledger-project"


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    broker_home = tmp_path / "broker-home"
    user_home = tmp_path / "user-home"
    project_root = tmp_path / "synthetic-repo"
    out_dir = tmp_path / "synthetic-out"
    for d in (broker_home, user_home, project_root, out_dir):
        d.mkdir(parents=True, exist_ok=True)

    reg_path = broker_home / "code-graph" / "projects.json"
    reg_path.parent.mkdir(parents=True, exist_ok=True)
    reg_path.write_text(
        json.dumps({PROJECT: {"root": str(project_root), "out_dir": str(out_dir)}}),
        encoding="utf-8",
    )
    pme.get_writer(PROJECT, home=broker_home).append("area.declared", {"name": "core"})

    monkeypatch.setenv("AGENT_BROKER_HOME", str(broker_home))
    monkeypatch.setenv("AGENT_BROKER_CODE_GRAPH_HOME", str(broker_home / "code-graph"))
    monkeypatch.setenv("AGENT_BROKER_CODE_GRAPH_PROJECTS", str(reg_path))
    monkeypatch.setenv("AGENT_BROKER_RUN_LEDGER", "1")
    monkeypatch.setenv("AGENT_BROKER_NATIVE_FLASH_SKIP", "enforce")
    monkeypatch.setenv("AGENT_BROKER_CHILD", "")
    monkeypatch.setenv("HOME", str(user_home))
    monkeypatch.setenv("USERPROFILE", str(user_home))

    monkeypatch.setattr(routing_gate, "BROKER_HOME", broker_home)
    monkeypatch.setattr(routing_gate, "STATE_DIR", broker_home / "routing-gate")
    monkeypatch.setattr(routing_gate, "EVIDENCE_DIR", broker_home / "context-evidence")
    monkeypatch.setattr(routing_gate, "DB_PATH", broker_home / "state.sqlite")
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: user_home))

    project_resolver.clear_cache()
    with project_map_events_lock():
        pme._WRITERS_CACHE.clear()
    try:
        yield {
            "broker_home": broker_home,
            "user_home": user_home,
            "project_root": project_root,
        }
    finally:
        project_resolver.clear_cache()
        with project_map_events_lock():
            pme._WRITERS_CACHE.clear()


def project_map_events_lock():
    return pme._WRITERS_LOCK


def _events(broker_home: Path, kind: str) -> list[dict]:
    evs = project_map.timeline(PROJECT, limit=100, home=broker_home)["events"]
    return [e for e in evs if e["type"] == kind]


def test_start_then_stop_writes_one_start_and_one_finish_event(env):
    broker_home = env["broker_home"]
    repo = str(env["project_root"])
    sid = "sess-start-stop"

    assert (
        routing_gate.pre_tool_use(
            {
                "session_id": sid,
                "tool_use_id": "tu-1",
                "tool_name": "Agent",
                "cwd": repo,
                "_switchboard_host": "claude",
                "tool_input": {
                    "subagent_type": "economy-worker",
                    "model": "sonnet",
                    "effort": "medium",
                    "prompt": "Check tool\nflash_skip: host-tools: mcp__custom__lookup",
                },
            }
        )
        == {}
    )
    assert (
        routing_gate.subagent_start(
            {
                "session_id": sid,
                "tool_use_id": "tu-1",
                "agent_id": "ag-1",
                "agent_type": "economy-worker",
                "turn_id": "t-1",
                "cwd": repo,
                "_switchboard_host": "claude",
            }
        )
        == {}
    )
    long_msg = "A" * 350
    assert (
        routing_gate.subagent_stop(
            {
                "session_id": sid,
                "agent_id": "ag-1",
                "agent_type": "economy-worker",
                "turn_id": "t-1",
                "model": "claude-sonnet-5-5",
                "last_assistant_message": long_msg,
                "_switchboard_host": "claude",
            }
        )
        == {}
    )

    started = _events(broker_home, "attempt.started")
    finished = _events(broker_home, "attempt.finished")
    assert len(started) == 1
    assert len(finished) == 1

    st_payload = started[0]["payload"]
    assert st_payload["ticket"] == "native-ag-1"
    assert st_payload["lane"] == "native"
    assert st_payload["model"] == "sonnet"
    assert st_payload["effort"] == "medium"
    assert st_payload["host"] == "claude"
    assert st_payload["why"] == "host-tools: mcp__custom__lookup"

    fin_payload = finished[0]["payload"]
    assert fin_payload["ticket"] == "native-ag-1"
    assert fin_payload["status"] == "completed"
    assert fin_payload["observed_model"] == "claude-sonnet-5-5"
    assert fin_payload["attestation"] == "payload"
    assert fin_payload["summary"] == long_msg[:300]
    assert len(fin_payload["summary"]) == 300


def test_configured_role_model_and_transcript_and_none_attestation(env, tmp_path):
    broker_home = env["broker_home"]
    user_home = env["user_home"]
    repo = str(env["project_root"])

    role_file = user_home / ".codex" / "agents" / "worker.toml"
    role_file.parent.mkdir(parents=True, exist_ok=True)
    role_file.write_text(
        'name = "worker"\nmodel = "gpt-6.2-sol"\nmodel_reasoning_effort = "medium"\n',
        encoding="utf-8",
    )

    transcript = tmp_path / "agent-transcript.jsonl"
    transcript.write_text(
        json.dumps({"role": "assistant", "model": "gpt-6.2-sol"}) + "\n",
        encoding="utf-8",
    )

    sid = "sess-role-cfg"
    routing_gate.subagent_start(
        {
            "session_id": sid,
            "agent_id": "ag-cfg-1",
            "agent_type": "worker",
            "turn_id": "t-1",
            "cwd": repo,
            "_switchboard_host": "codex",
        }
    )
    routing_gate.subagent_stop(
        {
            "session_id": sid,
            "agent_id": "ag-cfg-1",
            "agent_type": "worker",
            "turn_id": "t-1",
            "agent_transcript_path": str(transcript),
            "last_assistant_message": "done via transcript",
            "_switchboard_host": "codex",
        }
    )

    routing_gate.subagent_start(
        {
            "session_id": sid,
            "agent_id": "ag-none-1",
            "agent_type": "worker",
            "turn_id": "t-1",
            "cwd": repo,
            "_switchboard_host": "codex",
        }
    )
    routing_gate.subagent_stop(
        {
            "session_id": sid,
            "agent_id": "ag-none-1",
            "agent_type": "worker",
            "turn_id": "t-1",
            "last_assistant_message": "done without model",
            "_switchboard_host": "codex",
        }
    )

    started = {e["payload"]["ticket"]: e["payload"] for e in _events(broker_home, "attempt.started")}
    finished = {e["payload"]["ticket"]: e["payload"] for e in _events(broker_home, "attempt.finished")}
    assert started["native-ag-cfg-1"]["model"] == "gpt-6.2-sol"
    assert started["native-ag-cfg-1"]["effort"] == "medium"
    assert finished["native-ag-cfg-1"]["observed_model"] == "gpt-6.2-sol"
    assert finished["native-ag-cfg-1"]["attestation"] == "transcript"
    assert finished["native-ag-cfg-1"]["status"] == "completed"

    assert finished["native-ag-none-1"]["attestation"] == "none"
    assert "observed_model" not in finished["native-ag-none-1"]
    assert finished["native-ag-none-1"]["status"] == "completed"

    claude_role = user_home / ".claude" / "agents" / "economy-worker.md"
    claude_role.parent.mkdir(parents=True, exist_ok=True)
    claude_role.write_text(
        "---\n# agent-switchboard:managed sha256=deadbeef\nname: economy-worker\nmodel: sonnet\neffort: medium\n---\nBody\n",
        encoding="utf-8",
    )
    routing_gate.subagent_start(
        {
            "session_id": sid,
            "agent_id": "ag-claude-cfg",
            "agent_type": "economy-worker",
            "turn_id": "t-2",
            "cwd": repo,
            "_switchboard_host": "claude",
        }
    )
    started_after = {e["payload"]["ticket"]: e["payload"] for e in _events(broker_home, "attempt.started")}
    assert started_after["native-ag-claude-cfg"]["model"] == "sonnet"
    assert started_after["native-ag-claude-cfg"]["effort"] == "medium"


def test_stop_in_later_turn_closes_without_flagship_receipt(env):
    broker_home = env["broker_home"]
    repo = str(env["project_root"])
    sid = "sess-later-turn"

    # Case 1: turn_id changes between start and stop.
    routing_gate.subagent_start(
        {
            "session_id": sid,
            "agent_id": "ag-astra-cross",
            "agent_type": "default",
            "turn_id": "turn-1",
            "model": "gpt-6.2-astra",
            "cwd": repo,
            "_switchboard_host": "codex",
        }
    )
    routing_gate.subagent_stop(
        {
            "session_id": sid,
            "agent_id": "ag-astra-cross",
            "agent_type": "default",
            "turn_id": "turn-2",
            "model": "gpt-6.2-astra",
            "last_assistant_message": "cross-turn verdict",
            "_switchboard_host": "codex",
        }
    )

    st = routing_gate._read_state(sid)
    assert st["native_agents"]["ag-astra-cross"]["completed"] is True
    assert st["native_agents"]["ag-astra-cross"]["status"] == "completed"
    assert not st.get("decision_receipts")
    assert routing_gate._native_receipt_valid(sid, "ag-astra-cross") is False

    # Case 2: UserPromptSubmit / reset_turn_state also runs between start and stop.
    routing_gate.subagent_start(
        {
            "session_id": sid,
            "agent_id": "ag-astra-reset",
            "agent_type": "default",
            "turn_id": "turn-2",
            "model": "gpt-6.2-astra",
            "cwd": repo,
            "_switchboard_host": "codex",
        }
    )
    routing_gate.reset_turn_state(sid)
    routing_gate.subagent_stop(
        {
            "session_id": sid,
            "agent_id": "ag-astra-reset",
            "agent_type": "default",
            "turn_id": "turn-3",
            "model": "gpt-6.2-astra",
            "last_assistant_message": "post-reset verdict",
            "_switchboard_host": "codex",
        }
    )

    st_after = routing_gate._read_state(sid)
    assert st_after["native_agents"]["ag-astra-reset"]["completed"] is True
    assert not st_after.get("decision_receipts")

    # Control: same-turn flagship stop credits decision_receipts.
    routing_gate.subagent_start(
        {
            "session_id": sid,
            "agent_id": "ag-astra-same",
            "agent_type": "default",
            "turn_id": "turn-3",
            "model": "gpt-6.2-astra",
            "cwd": repo,
            "_switchboard_host": "codex",
        }
    )
    routing_gate.subagent_stop(
        {
            "session_id": sid,
            "agent_id": "ag-astra-same",
            "agent_type": "default",
            "turn_id": "turn-3",
            "model": "gpt-6.2-astra",
            "last_assistant_message": "same-turn verdict",
            "_switchboard_host": "codex",
        }
    )
    assert routing_gate._read_state(sid)["decision_receipts"] == ["native:ag-astra-same"]

    finished = {e["payload"]["ticket"]: e["payload"] for e in _events(broker_home, "attempt.finished")}
    assert set(finished) == {
        "native-ag-astra-cross",
        "native-ag-astra-reset",
        "native-ag-astra-same",
    }
    assert all(p["status"] == "completed" for p in finished.values())


def test_pending_native_spawn_receipt_expires(env):
    sid = "sess-pending-spawn-ttl"
    stale_receipt = "mix:" + "c" * 32
    fresh_receipt = "mix:" + "d" * 32

    def add_pending(receipt, ts):
        assert routing_gate._update_state(
            sid,
            lambda state: routing_gate._append_pending_native_spawn(
                state, {}, {}, host="codex", agent_type="worker",
                mix_receipt=receipt, now_ts=ts,
            ),
        ) is not None

    def start(agent_id):
        assert routing_gate.subagent_start(
            {
                "session_id": sid,
                "agent_id": agent_id,
                "agent_type": "worker",
                "cwd": str(env["project_root"]),
                "_switchboard_host": "codex",
            }
        ) == {}

    add_pending(stale_receipt, routing_gate.time.time() - 901)
    start("ag-after-stale")
    state = routing_gate._read_state(sid)
    assert "mix_receipt" not in state["native_agents"]["ag-after-stale"]
    assert state["pending_native_spawns"] == []

    add_pending(fresh_receipt, routing_gate.time.time())
    start("ag-after-fresh")
    state = routing_gate._read_state(sid)
    assert state["native_agents"]["ag-after-fresh"]["mix_receipt"] == fresh_receipt
    assert state["pending_native_spawns"] == []


def test_mix_assigned_links_to_broker_ticket_without_second_ticket(env):
    broker_home = env["broker_home"]
    repo = str(env["project_root"])
    sid = "sess-mix-link"
    mix_receipt = "mix:" + "a" * 32

    broker_ticket = run_ledger.open_run(
        project=PROJECT,
        lane="native",
        work_package_id="WP-MIX-LINK",
        model="opus",
        effort="high",
        host="claude",
        receipt=mix_receipt,
        home=broker_home,
    )
    assert broker_ticket is not None

    assigned_response = {
        "status": "assigned_native",
        "outcome": "assigned_native",
        "work_package_id": "WP-MIX-LINK",
        "receipt": mix_receipt,
        "role": "workhorse",
        "native_role": "economy-worker",
        "native_model": "opus",
        "native_effort": "high",
    }
    routing_gate.post_tool_use(
        {
            "session_id": sid,
            "tool_name": "mcp__agent_switchboard__route_agent_task",
            "tool_input": {"target_agent": "antigravity", "work_package_id": "WP-MIX-LINK"},
            "tool_response": json.dumps(assigned_response),
        }
    )
    assert (
        routing_gate.pre_tool_use(
            {
                "session_id": sid,
                "tool_use_id": "tu-mix-1",
                "tool_name": "Agent",
                "cwd": repo,
                "_switchboard_host": "claude",
                "tool_input": {
                    "subagent_type": "economy-worker",
                    "model": "opus",
                    "effort": "high",
                    "prompt": f"Implement\nflash_skip: mix-assigned:{mix_receipt}",
                },
            }
        )
        == {}
    )
    routing_gate.subagent_start(
        {
            "session_id": sid,
            "tool_use_id": "tu-mix-1",
            "agent_id": "ag-mix-ok",
            "agent_type": "economy-worker",
            "turn_id": "t-1",
            "cwd": repo,
            "_switchboard_host": "claude",
        }
    )

    assert run_ledger.find(agent_id="ag-mix-ok", home=broker_home) == broker_ticket
    assert len(_events(broker_home, "attempt.started")) == 1

    routing_gate.subagent_stop(
        {
            "session_id": sid,
            "agent_id": "ag-mix-ok",
            "agent_type": "economy-worker",
            "turn_id": "t-1",
            "model": "claude-opus-5-5",
            "last_assistant_message": "finished on opus",
            "_switchboard_host": "claude",
        }
    )
    finished = _events(broker_home, "attempt.finished")
    assert len(finished) == 1
    assert finished[0]["payload"]["ticket"] == broker_ticket
    assert finished[0]["payload"]["status"] == "completed"
    assert run_ledger.native_latched(host="claude", model="opus", home=broker_home) is False


def test_mix_model_mismatch_rejects_and_latches(env):
    broker_home = env["broker_home"]
    repo = str(env["project_root"])
    sid = "sess-mix-mismatch"
    mix_receipt = "mix:" + "b" * 32

    broker_ticket = run_ledger.open_run(
        project=PROJECT,
        lane="native",
        work_package_id="WP-MIX-BAD",
        model="opus",
        effort="high",
        host="claude",
        receipt=mix_receipt,
        home=broker_home,
    )
    assigned_response = {
        "status": "assigned_native",
        "outcome": "assigned_native",
        "work_package_id": "WP-MIX-BAD",
        "receipt": mix_receipt,
        "role": "workhorse",
        "native_role": "economy-worker",
        "native_model": "opus",
        "native_effort": "high",
    }
    routing_gate.post_tool_use(
        {
            "session_id": sid,
            "tool_name": "mcp__agent_switchboard__route_agent_task",
            "tool_input": {"target_agent": "antigravity", "work_package_id": "WP-MIX-BAD"},
            "tool_response": json.dumps(assigned_response),
        }
    )
    assert (
        routing_gate.pre_tool_use(
            {
                "session_id": sid,
                "tool_use_id": "tu-mix-bad",
                "tool_name": "Agent",
                "cwd": repo,
                "_switchboard_host": "claude",
                "tool_input": {
                    "subagent_type": "economy-worker",
                    "model": "opus",
                    "effort": "high",
                    "prompt": f"Implement\nflash_skip: mix-assigned:{mix_receipt}",
                },
            }
        )
        == {}
    )
    routing_gate.subagent_start(
        {
            "session_id": sid,
            "tool_use_id": "tu-mix-bad",
            "agent_id": "ag-mix-bad",
            "agent_type": "economy-worker",
            "turn_id": "t-1",
            "cwd": repo,
            "_switchboard_host": "claude",
        }
    )
    routing_gate.subagent_stop(
        {
            "session_id": sid,
            "agent_id": "ag-mix-bad",
            "agent_type": "economy-worker",
            "turn_id": "t-1",
            "model": "claude-sonnet-5-5",
            "last_assistant_message": "ran on sonnet instead",
            "_switchboard_host": "claude",
        }
    )

    finished = _events(broker_home, "attempt.finished")
    assert len(finished) == 1
    assert finished[0]["payload"]["ticket"] == broker_ticket
    assert finished[0]["payload"]["status"] == "rejected"
    assert "claude-sonnet-5-5" in finished[0]["payload"]["why"]
    assert "opus" in finished[0]["payload"]["why"]

    latch_path = broker_home / "run-ledger" / "native-latch.json"
    assert latch_path.is_file()
    assert run_ledger.native_latched(host="claude", model="opus", home=broker_home) is True
    assert run_ledger.native_latched(host="claude", model="sonnet", home=broker_home) is False

    # Verify TTL behavior on native_latched.
    latch_data = json.loads(latch_path.read_text(encoding="utf-8"))
    ts = latch_data["claude:opus"]["ts"]
    assert run_ledger.native_latched(host="claude", model="opus", now=ts + 86399, home=broker_home) is True
    assert run_ledger.native_latched(host="claude", model="opus", now=ts + 86401, home=broker_home) is False


def test_empty_last_message_closes_as_failed(env):
    broker_home = env["broker_home"]
    repo = str(env["project_root"])
    sid = "sess-empty-msg"

    routing_gate.subagent_start(
        {
            "session_id": sid,
            "agent_id": "ag-empty",
            "agent_type": "worker",
            "turn_id": "t-1",
            "model": "gpt-6.2-sol",
            "cwd": repo,
            "_switchboard_host": "codex",
        }
    )
    routing_gate.subagent_stop(
        {
            "session_id": sid,
            "agent_id": "ag-empty",
            "agent_type": "worker",
            "turn_id": "t-1",
            "model": "gpt-6.2-sol",
            "last_assistant_message": "   ",
            "_switchboard_host": "codex",
        }
    )

    finished = _events(broker_home, "attempt.finished")
    assert len(finished) == 1
    assert finished[0]["payload"]["status"] == "failed"
    assert finished[0]["payload"]["why"] == "no final message"
    assert "summary" not in finished[0]["payload"]


def test_child_and_ledger_off_write_nothing(env, monkeypatch):
    broker_home = env["broker_home"]
    repo = str(env["project_root"])

    # 1. AGENT_BROKER_CHILD=1
    monkeypatch.setenv("AGENT_BROKER_CHILD", "1")
    routing_gate.subagent_start(
        {
            "session_id": "sess-child",
            "agent_id": "ag-child",
            "agent_type": "worker",
            "turn_id": "t-1",
            "cwd": repo,
        }
    )
    routing_gate.subagent_stop(
        {
            "session_id": "sess-child",
            "agent_id": "ag-child",
            "agent_type": "worker",
            "turn_id": "t-1",
            "last_assistant_message": "child output",
        }
    )
    assert not (broker_home / "run-ledger").exists()
    assert _events(broker_home, "attempt.started") == []
    assert _events(broker_home, "attempt.finished") == []

    # 2. AGENT_BROKER_RUN_LEDGER=0
    monkeypatch.setenv("AGENT_BROKER_CHILD", "")
    monkeypatch.setenv("AGENT_BROKER_RUN_LEDGER", "0")
    routing_gate.subagent_start(
        {
            "session_id": "sess-off",
            "agent_id": "ag-off",
            "agent_type": "worker",
            "turn_id": "t-1",
            "cwd": repo,
        }
    )
    routing_gate.subagent_stop(
        {
            "session_id": "sess-off",
            "agent_id": "ag-off",
            "agent_type": "worker",
            "turn_id": "t-1",
            "last_assistant_message": "ledger off output",
        }
    )
    assert routing_gate._read_state("sess-off")["native_agents"]["ag-off"]["completed"] is True
    assert not (broker_home / "run-ledger").exists()
    assert _events(broker_home, "attempt.started") == []
    assert _events(broker_home, "attempt.finished") == []


@pytest.mark.parametrize(
    "req,obs,expected",
    [
        ("best", "claude-opus-5-5", True),
        ("sonnet", "claude-opus-5-5", False),
        ("opus", "claude-opus-5-5", True),
        ("default", "gpt-6.2-sol", True),
        ("luna", "gpt-6.2-sol", False),
        ("flash", "gemini-4-hydrogen-high", False),
        ("hydrogen", "gemini-4-hydrogen-high", True),
    ],
)
def test_model_matches_bare_aliases_and_family_mismatches(req, obs, expected):
    assert run_ledger.model_matches(req, obs) is expected


def test_ledger_errors_never_break_hooks(env, monkeypatch):
    repo = str(env["project_root"])
    sid = "sess-boom"

    def boom(*_a, **_kw):
        raise RuntimeError("ledger unavailable")

    monkeypatch.setattr(run_ledger, "open_run", boom)
    monkeypatch.setattr(run_ledger, "find", boom)

    assert (
        routing_gate.subagent_start(
            {
                "session_id": sid,
                "agent_id": "ag-boom",
                "agent_type": "worker",
                "turn_id": "t-1",
                "cwd": repo,
            }
        )
        == {}
    )
    assert (
        routing_gate.subagent_stop(
            {
                "session_id": sid,
                "agent_id": "ag-boom",
                "agent_type": "worker",
                "turn_id": "t-1",
                "last_assistant_message": "still ok",
            }
        )
        == {}
    )
    assert routing_gate._read_state(sid)["native_agents"]["ag-boom"]["completed"] is True


def test_native_stop_sums_transcript_usage_and_records_none_without_it(env, tmp_path):
    broker_home = env["broker_home"]
    repo = str(env["project_root"])
    transcript = tmp_path / "usage-transcript.jsonl"
    lines = [
        {"type": "assistant", "message": {"id": "m1", "role": "assistant", "usage": {
            "input_tokens": 10, "output_tokens": 4, "cache_read_input_tokens": 100, "service_tier": "x"}}},
        # same message id repeated per content block is counted once
        {"type": "assistant", "message": {"id": "m1", "role": "assistant", "usage": {
            "input_tokens": 10, "output_tokens": 4, "cache_read_input_tokens": 100}}},
        {"type": "user", "message": {"role": "user", "usage": {"input_tokens": 999}}},
        {"type": "assistant", "message": {"id": "m2", "role": "assistant", "usage": {
            "input_tokens": 5, "output_tokens": 6, "cache_creation_input_tokens": 8}}},
    ]
    transcript.write_text("\n".join(json.dumps(x) for x in lines) + "\nnot json\n", encoding="utf-8")

    sid = "sess-usage"
    for aid, tpath in (("ag-use-1", str(transcript)), ("ag-use-2", None)):
        routing_gate.subagent_start(
            {
                "session_id": sid,
                "agent_id": aid,
                "agent_type": "worker",
                "turn_id": "t-1",
                "cwd": repo,
                "_switchboard_host": "codex",
            }
        )
        stop = {
            "session_id": sid,
            "agent_id": aid,
            "agent_type": "worker",
            "turn_id": "t-1",
            "last_assistant_message": "done",
            "_switchboard_host": "codex",
        }
        if tpath:
            stop["agent_transcript_path"] = tpath
        routing_gate.subagent_stop(stop)

    finished = {e["payload"]["ticket"]: e["payload"] for e in _events(broker_home, "attempt.finished")}
    assert finished["native-ag-use-1"]["usage"] == {
        "input_tokens": 15,
        "output_tokens": 10,
        "cache_read_input_tokens": 100,
        "cache_creation_input_tokens": 8,
    }
    assert "usage" not in finished["native-ag-use-2"]
