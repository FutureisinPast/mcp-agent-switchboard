"""Tests for work-package envelope rendering on labour-mix Codex/Claude redirects (WP-195-MIX-ENVELOPE)."""

from __future__ import annotations

import copy
import json

import pytest

import agent_broker_mcp as broker
import owner_settings


CODEX_CATALOG = [
    {"id": "gpt-6-astra", "display": "gpt-6-astra", "aliases": ["astra"], "source": "codex-debug"},
    {"id": "gpt-6.2-astra", "display": "gpt-6.2-astra", "aliases": [], "source": "codex-debug"},
    {"id": "gpt-6-sol", "display": "gpt-6-sol", "aliases": [], "source": "codex-debug"},
    {"id": "gpt-6.2-sol", "display": "gpt-6.2-sol", "aliases": ["sol"], "source": "codex-debug"},
    {"id": "gpt-6.1-terra", "display": "gpt-6.1-terra", "aliases": ["terra"], "source": "codex-debug"},
    {"id": "gpt-6-luna", "display": "gpt-6-luna", "aliases": [], "source": "codex-debug"},
]

CLAUDE_CATALOG = [
    {"id": "claude-sonnet-5-5", "display": "claude-sonnet-5-5", "aliases": ["sonnet"], "source": "claude-code"},
    {"id": "claude-opus-5-5", "display": "claude-opus-5-5", "aliases": ["opus"], "source": "claude-code"},
    {"id": "claude-fable-5-2", "display": "claude-fable-5-2", "aliases": ["fable"], "source": "claude-code"},
]

ANTIGRAVITY_CATALOG = [
    {"id": "gemini-3.8-flash-high", "display": "Gemini 3.8 Flash (High)", "source": "antigravity-cli", "aliases": []},
    {"id": "gemini-4-hydrogen-high", "display": "Gemini 4 Hydrogen (High)", "source": "antigravity-cli", "aliases": []},
]


@pytest.fixture(autouse=True)
def _clean_mix_envelope_state():
    broker._FLAGSHIP_AVAILABILITY_LATCHES.clear()
    owner_settings.clear_cache()
    yield
    broker._FLAGSHIP_AVAILABILITY_LATCHES.clear()
    owner_settings.clear_cache()


def _install_catalogs(monkeypatch) -> None:
    monkeypatch.setattr(broker, "discover_codex_models", lambda *a, **k: list(CODEX_CATALOG))
    monkeypatch.setattr(broker, "discover_antigravity_models", lambda *a, **k: list(ANTIGRAVITY_CATALOG))
    monkeypatch.setattr(
        broker,
        "list_agent_models",
        lambda *a, **k: {
            "catalogs": {
                "codex": {"models": list(CODEX_CATALOG)},
                "claude": {"models": list(CLAUDE_CATALOG)},
                "antigravity": {"models": list(ANTIGRAVITY_CATALOG)},
            }
        },
    )
    monkeypatch.setattr(broker, "discover_antigravity_cli", lambda _cfg: True)


def _save_labour_mix(
    *,
    claude_slots: list[dict] | None = None,
    codex_slots: list[dict] | None = None,
    expected_revision: int = 0,
) -> dict:
    cfg = owner_settings.default_settings()
    if claude_slots is not None:
        cfg["labour_mix"]["hosts"]["claude"] = copy.deepcopy(claude_slots)
    if codex_slots is not None:
        cfg["labour_mix"]["hosts"]["codex"] = copy.deepcopy(codex_slots)
    return owner_settings.save(None, cfg, expected_revision=expected_revision)


def _install_dispatch_spies(monkeypatch) -> list[tuple[str, dict]]:
    calls: list[tuple[str, dict]] = []

    def fake_consult(agent: str, payload: dict) -> dict:
        calls.append((f"consult:{agent}", copy.deepcopy(payload)))
        return {
            "status": "completed",
            "outcome": "completed_verified",
            "target_agent": agent,
            "target_model": payload.get("target_model"),
            "effort": payload.get("effort"),
            "response": "ok",
        }

    def fake_queue_flash(payload: dict) -> dict:
        calls.append(("queue_flash", copy.deepcopy(payload)))
        return {
            "status": "queued",
            "request_id": "33333333-3333-3333-3333-333333333333",
            "receipt": "broker:33333333-3333-3333-3333-333333333333",
            "target_agent": "antigravity",
            "target_model": payload.get("target_model"),
            "effort": payload.get("effort"),
            "async_worker": {"started": True},
        }

    monkeypatch.setattr(broker, "consult", fake_consult)
    monkeypatch.setattr(broker, "queue_flash_request", fake_queue_flash)
    return calls


def test_case_a_mix_codex_slot_receives_work_package_envelope(monkeypatch):
    _install_catalogs(monkeypatch)
    calls = _install_dispatch_spies(monkeypatch)
    monkeypatch.setenv("AGENT_BROKER_CALLER", "claude-code")
    _save_labour_mix(
        claude_slots=[
            {"id": "cx-terra", "agent": "codex", "model": "gpt-6.1-terra", "effort": "max", "percent": 100}
        ]
    )

    caller_args = {
        "prompt": "Implement the requested fix",
        "target_agent": "antigravity",
        "target_model": "hydrogen",
        "effort": "high",
        "surface": "cli",
        "mode": "accept-edits",
        "task_kind": "implementation",
        "work_package_id": "WP-T",
        "allowed_writes": ["a.py"],
        "acceptance_criteria": ["x passes"],
        "forbidden_actions": ["no deploy"],
    }
    res = broker.route_agent_task(caller_args)

    assert res["route"] == "codex_cli"
    assert len(calls) == 1
    kind, payload = calls[0]
    assert kind == "consult:codex"
    sent_prompt = payload["prompt"]
    assert sent_prompt.startswith("Implement the requested fix\n\nWork package envelope (from Switchboard):\n")
    assert "Package ID: WP-T" in sent_prompt
    assert "a.py" in sent_prompt
    assert "1. x passes" in sent_prompt
    assert "no deploy" in sent_prompt
    assert "BLOCKED:" in sent_prompt
    assert caller_args["prompt"] == "Implement the requested fix"


def test_case_a_end_to_end_codex_cli_stdin_receives_envelope(monkeypatch, tmp_path):
    _install_catalogs(monkeypatch)
    monkeypatch.setattr(broker, "discover_codex", lambda *_a, **_kw: "stub-codex")
    captured_stdin: list[str] = []

    def fake_run_process(command, _cwd, stdin_text, timeout=None):
        captured_stdin.append(stdin_text)
        stdout = "\n".join([
            json.dumps({"type": "thread.started", "thread_id": "th-env-1"}),
            json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "done"}}),
        ])
        return 0, stdout, ""

    rollout_file = tmp_path / "rollout.jsonl"
    rollout_file.write_text("{}\n", encoding="utf-8")
    monkeypatch.setattr(broker, "run_process", fake_run_process)
    monkeypatch.setattr(broker, "_codex_rollout_path_by_thread_id", lambda _tid: rollout_file)
    monkeypatch.setattr(broker, "_codex_turn_context_model_effort", lambda _path: ("gpt-6.1-terra", "max"))
    monkeypatch.setattr(broker, "start_codex_request_worker", lambda rid: broker.run_codex_request_worker(rid))

    monkeypatch.setenv("AGENT_BROKER_CALLER", "codex")
    monkeypatch.setattr(broker, "_MCP_CLIENT_NAME", "codex")
    _save_labour_mix(
        codex_slots=[
            {"id": "codex-gpt-6-1-terra", "agent": "codex", "model": "gpt-6.1-terra", "effort": "max", "percent": 100}
        ]
    )

    res = broker.route_agent_task({
        "project": str(tmp_path),
        "prompt": "Implement WP-T end to end",
        "target_agent": "antigravity",
        "target_model": "hydrogen",
        "surface": "cli",
        "mode": "accept-edits",
        "task_kind": "implementation",
        "work_package_id": "WP-T",
        "allowed_writes": ["a.py"],
        "acceptance_criteria": ["x passes"],
        "forbidden_actions": ["no deploy"],
    })

    assert res["status"] == "ok"
    assert res["route"] == "codex_cli"
    assert len(captured_stdin) == 1
    cli_prompt = captured_stdin[0]
    assert "Work package envelope (from Switchboard):" in cli_prompt
    assert "Package ID: WP-T" in cli_prompt
    assert "a.py" in cli_prompt
    assert "1. x passes" in cli_prompt
    assert "no deploy" in cli_prompt
    assert "BLOCKED:" in cli_prompt


def test_case_b_mix_claude_slot_receives_work_package_envelope(monkeypatch):
    _install_catalogs(monkeypatch)
    calls = _install_dispatch_spies(monkeypatch)
    monkeypatch.setenv("AGENT_BROKER_CALLER", "codex")
    _save_labour_mix(
        codex_slots=[
            {"id": "cl-sonnet", "agent": "claude", "model": "sonnet", "effort": "high", "percent": 100}
        ]
    )

    res = broker.route_agent_task({
        "prompt": "Implement module handler",
        "target_agent": "antigravity",
        "target_model": "hydrogen",
        "effort": "high",
        "surface": "cli",
        "mode": "accept-edits",
        "task_kind": "implementation",
        "work_package_id": "WP-T",
        "allowed_writes": ["a.py"],
        "acceptance_criteria": ["x passes"],
        "forbidden_actions": ["no deploy"],
    })

    assert res["route"] == "claude_code"
    assert len(calls) == 1
    kind, payload = calls[0]
    assert kind == "consult:claude"
    sent_prompt = payload["prompt"]
    assert sent_prompt.startswith("Implement module handler\n\nWork package envelope (from Switchboard):\n")
    assert "Package ID: WP-T" in sent_prompt
    assert "a.py" in sent_prompt
    assert "1. x passes" in sent_prompt
    assert "no deploy" in sent_prompt
    assert "BLOCKED:" in sent_prompt


def test_case_c_direct_cli_paths_carry_envelope_and_antigravity_prompt_unchanged(monkeypatch):
    _install_catalogs(monkeypatch)
    calls = _install_dispatch_spies(monkeypatch)
    monkeypatch.setenv("AGENT_BROKER_CALLER", "claude-code")
    rev = _save_labour_mix(
        claude_slots=[
            {"id": "cx-sol", "agent": "codex", "model": "sol", "effort": "medium", "percent": 100}
        ]
    )

    # Direct codex call (no labour mix redirect) even with package fields present.
    direct_res = broker.route_agent_task({
        "prompt": "Direct Codex check",
        "target_agent": "codex",
        "target_model": "gpt-6.2-sol",
        "effort": "medium",
        "surface": "cli",
        "mode": "accept-edits",
        "task_kind": "implementation",
        "work_package_id": "WP-DIRECT",
        "allowed_writes": ["a.py"],
        "acceptance_criteria": ["x passes"],
        "forbidden_actions": ["no deploy"],
    })
    assert direct_res["route"] == "codex_cli"
    assert "labour_mix" not in direct_res
    kind, payload = calls[-1]
    assert kind == "consult:codex"
    assert payload["prompt"].startswith("Direct Codex check")
    assert payload["prompt"].count("Work package envelope (from Switchboard):") == 1
    assert "1. x passes" in payload["prompt"]

    # Direct claude call (no labour mix redirect) carries the envelope too.
    monkeypatch.setenv("AGENT_BROKER_CALLER", "codex")
    direct_claude = broker.route_agent_task({
        "prompt": "Direct Claude check",
        "target_agent": "claude",
        "target_model": "claude-opus-5-5",
        "effort": "high",
        "surface": "cli",
        "mode": "accept-edits",
        "task_kind": "implementation",
        "work_package_id": "WP-DIRECT-CL",
        "allowed_writes": ["a.py"],
        "acceptance_criteria": ["x passes"],
    })
    assert direct_claude["route"] == "claude_code"
    assert "labour_mix" not in direct_claude
    assert calls[-1][0] == "consult:claude"
    assert calls[-1][1]["prompt"].startswith("Direct Claude check")
    assert calls[-1][1]["prompt"].count("Work package envelope (from Switchboard):") == 1
    assert "1. x passes" in calls[-1][1]["prompt"]

    # Antigravity mix slot must also keep raw prompt unchanged.
    monkeypatch.setenv("AGENT_BROKER_CALLER", "claude-code")
    rev = _save_labour_mix(
        claude_slots=[
            {
                "id": "ag-hydro",
                "agent": "antigravity",
                "model": "hydrogen",
                "effort": "high",
                "role": "workhorse",
                "percent": 100,
            }
        ],
        expected_revision=rev["revision"],
    )

    ag_res = broker.route_agent_task({
        "prompt": "Antigravity task",
        "target_agent": "antigravity",
        "target_model": "hydrogen",
        "surface": "cli",
        "mode": "accept-edits",
        "task_kind": "implementation",
        "work_package_id": "WP-AG",
        "allowed_writes": ["a.py"],
        "acceptance_criteria": ["x passes"],
    })
    assert ag_res["route"] == "antigravity_cli"
    assert calls[-1][0] == "queue_flash"
    assert calls[-1][1]["prompt"] == "Antigravity task"

    # Native mix slot returns assigned_native without dispatching or modifying prompt.
    _save_labour_mix(
        claude_slots=[
            {"id": "nat-wh", "agent": "native", "role": "workhorse", "percent": 100}
        ],
        expected_revision=rev["revision"],
    )
    nat_calls_before = len(calls)
    nat_res = broker.route_agent_task({
        "prompt": "Native task",
        "target_agent": "antigravity",
        "target_model": "hydrogen",
        "surface": "cli",
        "mode": "accept-edits",
        "task_kind": "implementation",
        "work_package_id": "WP-NAT",
        "allowed_writes": ["a.py"],
        "acceptance_criteria": ["x passes"],
    })
    assert nat_res["status"] == "assigned_native"
    assert len(calls) == nat_calls_before


def test_case_d_render_mix_slot_envelope_empty_and_research_and_fields():
    assert broker._render_mix_slot_envelope({}) == ""
    assert broker._render_mix_slot_envelope({
        "prompt": "Just text",
        "target_agent": "codex",
        "work_package_id": "   ",
        "allowed_writes": [],
        "acceptance_criteria": None,
    }) == ""

    research_rendered = broker._render_mix_slot_envelope({
        "task_kind": "research",
        "research_questions": ["First question?", "Second question?"],
        "read_context": ["src/mod.py", "tests/test_mod.py"],
    })
    assert "Task kind: research" in research_rendered
    assert "Research questions:\n1. First question?\n2. Second question?" in research_rendered
    assert "Files to read:\n- src/mod.py\n- tests/test_mod.py" in research_rendered
    assert "Edit only the allowed files. Do not call MCP or Switchboard tools, do not commit or push." in research_rendered
    assert "Finish with: files changed, checks run with their results, and pass/fail for each acceptance criterion. If you cannot proceed, start your answer with 'BLOCKED:' and the reason." in research_rendered
    for absent in ("Package ID:", "Mode:", "Workspace root:", "Allowed files to change:", "Files to create:", "Acceptance criteria:", "Forbidden actions:", "Verify commands:"):
        assert absent not in research_rendered

    full_rendered = broker._render_mix_slot_envelope({
        "work_package_id": "WP-FULL",
        "task_kind": "implementation",
        "mode": "accept-edits",
        "workspace_root": "C:/repo",
        "allowed_writes": ["a.py"],
        "allowed_files": ["a.py", "legacy.py"],
        "allowed_creates": ["new.py"],
        "acceptance_criteria": ["AC one", "AC two"],
        "forbidden_actions": ["no push"],
        "read_context": ["ctx.py"],
        "verify_commands": ["pytest -q"],
    })
    assert "Package ID: WP-FULL" in full_rendered
    assert "Mode: accept-edits" in full_rendered
    assert "Workspace root: C:/repo" in full_rendered
    assert "Allowed files to change:\n- a.py\n- legacy.py" in full_rendered
    assert "Files to create:\n- new.py" in full_rendered
    assert "Acceptance criteria:\n1. AC one\n2. AC two" in full_rendered
    assert "Forbidden actions:\n- no push" in full_rendered
    assert "Files to read:\n- ctx.py" in full_rendered
    assert "Verify commands:\n- pytest -q" in full_rendered
