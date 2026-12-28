"""Hermetic tests for WP-DASH-WIRING-1: owner settings & labour mix wiring."""

from __future__ import annotations

import copy
import json
import sys
from pathlib import Path
from unittest import mock

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import agent_broker_mcp as broker  # noqa: E402
import labour_mix  # noqa: E402
import owner_settings  # noqa: E402
import routing_gate  # noqa: E402


def _save_settings(
    *,
    claude_slots: list[dict] | None = None,
    codex_slots: list[dict] | None = None,
    gemini_slots: list[dict] | None = None,
    enabled: bool = True,
    review_mix: dict | None = None,
    claude_review_slots: list[dict] | None = None,
    decision: dict | None = None,
    expensive_models: dict | None = None,
    expected_revision: int = 0,
) -> dict:
    cfg = owner_settings.default_settings()
    cfg["labour_mix"]["enabled"] = enabled
    if claude_slots is not None:
        cfg["labour_mix"]["hosts"]["claude"] = copy.deepcopy(claude_slots)
    if codex_slots is not None:
        cfg["labour_mix"]["hosts"]["codex"] = copy.deepcopy(codex_slots)
    if gemini_slots is not None:
        cfg["labour_mix"]["hosts"]["gemini"] = copy.deepcopy(gemini_slots)
    if review_mix is not None:
        cfg["review_mix"] = copy.deepcopy(review_mix)
    if claude_review_slots is not None:
        cfg["review_mix"]["hosts"]["claude"] = copy.deepcopy(claude_review_slots)
    if decision is not None:
        for key, value in decision.items():
            cfg["decision"][key] = copy.deepcopy(value)
    if expensive_models is not None:
        cfg["expensive_models"] = copy.deepcopy(expensive_models)
    return owner_settings.save(None, cfg, expected_revision=expected_revision)


def _passthrough_resolve(args: dict) -> dict:
    agent = str(args.get("target_agent") or "antigravity")
    family = broker.model_family_for(agent, args.get("target_model"))
    if family == "antigravity":
        resolved_agent = "antigravity_cli"
    elif family == "codex":
        resolved_agent = "codex_cli"
    elif family == "claude":
        resolved_agent = "claude_code"
    else:
        resolved_agent = agent
    res = {
        "status": "resolved",
        "project": "default",
        "topic": args.get("topic"),
        "model_family": family,
        "target_agent": resolved_agent,
        "target_model": str(args.get("target_model") or ""),
        "effort": args.get("effort"),
        "source": "explicit_request",
    }
    if args.get("model_policy"):
        res["model_policy"] = args["model_policy"]
    return res


def _install_capture_dispatch(monkeypatch):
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
            "request_id": "11111111-1111-1111-1111-111111111111",
            "receipt": "broker:11111111-1111-1111-1111-111111111111",
            "target_agent": "antigravity",
            "target_model": payload.get("target_model"),
            "effort": payload.get("effort"),
            "async_worker": {"started": True},
        }

    monkeypatch.setattr(broker, "consult", fake_consult)
    monkeypatch.setattr(broker, "queue_flash_request", fake_queue_flash)
    monkeypatch.setattr(broker, "discover_antigravity_cli", lambda cfg: True)
    return calls


def _install_fail_dispatch(monkeypatch):
    def fail_dispatch(*_args, **_kwargs):
        raise AssertionError("dispatch must not be called for assigned_native")

    monkeypatch.setattr(broker, "consult", fail_dispatch)
    monkeypatch.setattr(broker, "queue_flash_request", fail_dispatch)
    monkeypatch.setattr(broker, "queue_antigravity_request", fail_dispatch)
    monkeypatch.setattr(broker, "queue_codex_request", fail_dispatch)
    monkeypatch.setattr(broker, "queue_claude_request", fail_dispatch)


def _set_live_antigravity_catalog(monkeypatch) -> None:
    catalog = [
        {"id": "gemini-3.8-flash-high", "display": "Gemini 3.8 Flash (High)", "source": "antigravity-cli", "aliases": []},
        {"id": "gemini-3.8-flash-medium", "display": "Gemini 3.8 Flash (Medium)", "source": "antigravity-cli", "aliases": []},
        {"id": "gemini-3.9-neon-high", "display": "Gemini 3.9 Neon (High)", "source": "antigravity-cli", "aliases": []},
        {"id": "gemini-3.9-neon-xhigh", "display": "Gemini 3.9 Neon (XHigh)", "source": "antigravity-cli", "aliases": []},
        {"id": "gemini-4-carbon-high", "display": "Gemini 4 Carbon (High)", "source": "antigravity-cli", "aliases": []},
    ]
    monkeypatch.setattr(broker, "discover_antigravity_models", lambda *a, **k: list(catalog))


def test_native_100_percent_slot_claude_returns_assigned_native_and_skips_dispatch(monkeypatch):
    _install_fail_dispatch(monkeypatch)
    monkeypatch.setenv("AGENT_BROKER_CALLER", "claude-code")
    _save_settings(
        claude_slots=[{"id": "nat-wh", "agent": "native", "role": "workhorse", "percent": 100}],
    )

    result = broker.route_agent_task({
        "prompt": "Implement WP-MIX-1 bounded fix",
        "target_agent": "antigravity",
        "target_model": "hydrogen",
        "surface": "cli",
        "task_kind": "implementation",
        "work_package_id": "WP-MIX-1",
    })

    assert result["status"] == "assigned_native"
    assert result["outcome"] == "assigned_native"
    assert result["accepted"] is False
    assert result["credit_eligible"] is False
    assert result["work_package_id"] == "WP-MIX-1"
    assert result["receipt"].startswith("mix:")
    assert result["role"] == "workhorse"
    assert result["native_role"] == "economy-worker"
    assert result["flash_skip_line"] == f"flash_skip: mix-assigned:{result['receipt']}"
    assert "economy-worker" in result["note"]
    assert result["flash_skip_line"] in result["note"]
    assert "hydrogen" in result["note"].lower()
    assert result["labour_mix"]["host"] == "claude"
    assert result["labour_mix"]["slot_id"] == "nat-wh"
    assert result["labour_mix"]["reused"] is False

    # Same work_package_id in the same session reuses the assignment.
    second = broker.route_agent_task({
        "prompt": "Implement WP-MIX-1 bounded fix",
        "target_agent": "antigravity",
        "target_model": "hydrogen",
        "surface": "cli",
        "task_kind": "implementation",
        "work_package_id": "WP-MIX-1",
    })
    assert second["receipt"] == result["receipt"]
    assert second["labour_mix"]["reused"] is True


@pytest.mark.parametrize(("caller", "task_kind", "slot_role", "expected_native"), [
    ("claude-code", "research", "reader", "Explore"),
    ("codex", "research", "reader", "explorer"),
    ("codex", "implementation", "workhorse", "worker"),
])
def test_native_role_mapping_by_host_and_role(monkeypatch, caller, task_kind, slot_role, expected_native):
    _install_fail_dispatch(monkeypatch)
    monkeypatch.setenv("AGENT_BROKER_CALLER", caller)
    host_key = "claude" if "claude" in caller else "codex"
    slots = [{"id": f"nat-{slot_role}", "agent": "native", "role": slot_role, "percent": 100}]
    _save_settings(
        claude_slots=slots if host_key == "claude" else None,
        codex_slots=slots if host_key == "codex" else None,
    )

    result = broker.route_agent_task({
        "prompt": "Investigate WP-ROLE-1",
        "target_agent": "antigravity",
        "target_model": "hydrogen",
        "surface": "cli",
        "task_kind": task_kind,
        "mode": "plan",
        "work_package_id": "WP-ROLE-1",
    })
    assert result["outcome"] == "assigned_native"
    assert result["role"] == slot_role
    assert result["native_role"] == expected_native


def test_antigravity_slot_flash_medium_dispatch_and_live_resolution(monkeypatch):
    calls = _install_capture_dispatch(monkeypatch)
    monkeypatch.setattr(broker, "resolve_model_request", _passthrough_resolve)
    monkeypatch.setenv("AGENT_BROKER_CALLER", "claude-code")
    _save_settings(
        claude_slots=[{
            "id": "flash-med",
            "agent": "antigravity",
            "model": "flash",
            "effort": "medium",
            "role": "workhorse",
            "percent": 100,
        }],
    )

    result = broker.route_agent_task({
        "prompt": "Search codebase",
        "target_agent": "antigravity",
        "target_model": "hydrogen",
        "surface": "cli",
        "task_kind": "research",
        "research_questions": ["Where is the entry point?"],
        "work_package_id": "WP-FLASH-MED",
    })

    assert len(calls) == 1
    kind, dispatched = calls[0]
    assert kind == "queue_flash"
    assert dispatched["target_model"] == "flash"
    assert dispatched["effort"] == "medium"
    assert result["labour_mix"]["host"] == "claude"
    assert result["labour_mix"]["slot_id"] == "flash-med"
    assert result["labour_mix"]["reused"] is False


def test_antigravity_slot_flash_medium_with_live_catalog(monkeypatch):
    calls = _install_capture_dispatch(monkeypatch)
    _set_live_antigravity_catalog(monkeypatch)
    monkeypatch.setenv("AGENT_BROKER_CALLER", "codex")
    _save_settings(
        codex_slots=[{
            "id": "flash-med",
            "agent": "antigravity",
            "model": "flash",
            "effort": "medium",
            "role": "workhorse",
            "percent": 100,
        }],
    )

    broker.route_agent_task({
        "prompt": "Quick check on bug",
        "target_agent": "antigravity",
        "target_model": "flash",
        "surface": "cli",
        "task_kind": "quick_check",
        "work_package_id": "WP-FLASH-LIVE",
    })
    assert len(calls) == 1
    _, dispatched = calls[0]
    assert dispatched["target_model"] == "gemini-3.8-flash-medium"
    assert dispatched["effort"] == "medium"


def test_cross_vendor_codex_slot_clears_target_model_sets_policy_and_cli(monkeypatch):
    calls = _install_capture_dispatch(monkeypatch)
    monkeypatch.setattr(broker, "resolve_model_request", _passthrough_resolve)
    monkeypatch.setenv("AGENT_BROKER_CALLER", "claude-code")
    _save_settings(
        claude_slots=[{
            "id": "codex-reader",
            "agent": "codex",
            "model": "luna",
            "effort": "low",
            "percent": 100,
        }],
    )

    result = broker.route_agent_task({
        "prompt": "Read module outline",
        "target_agent": "antigravity",
        "target_model": "hydrogen",
        "surface": "extension",
        "task_kind": "search",
        "work_package_id": "WP-XVEN-1",
    })

    assert len(calls) == 1
    kind, dispatched = calls[0]
    assert kind == "consult:codex"
    assert result["route"] == "codex_cli"
    assert result["surface"] == "cli"
    assert "model_policy" not in result["model_resolution"]
    assert dispatched["target_model"] == "luna"
    assert dispatched["effort"] == "low"
    assert result["labour_mix"]["slot_id"] == "codex-reader"


def test_owner_named_model_and_versioned_slug_bypass_allocation(monkeypatch):
    calls = _install_capture_dispatch(monkeypatch)
    monkeypatch.setattr(broker, "resolve_model_request", _passthrough_resolve)
    monkeypatch.setenv("AGENT_BROKER_CALLER", "claude-code")
    _save_settings(
        claude_slots=[{"id": "nat-wh", "agent": "native", "role": "workhorse", "percent": 100}],
    )

    r_named = broker.route_agent_task({
        "prompt": "Run bounded check",
        "target_agent": "antigravity",
        "target_model": "hydrogen",
        "surface": "cli",
        "task_kind": "research",
        "research_questions": ["Check line 1"],
        "owner_named_model": True,
        "work_package_id": "WP-BYPASS-1",
    })
    assert "labour_mix" not in r_named
    assert r_named["status"] == "queued"

    r_slug = broker.route_agent_task({
        "prompt": "Run bounded check on explicit version",
        "target_agent": "antigravity",
        "target_model": "gemini-3.8-flash-high",
        "surface": "cli",
        "task_kind": "research",
        "research_questions": ["Check line 2"],
        "work_package_id": "WP-BYPASS-2",
    })
    assert "labour_mix" not in r_slug
    assert len(calls) == 2
    assert calls[1][1]["target_model"] == "gemini-3.8-flash-high"

    # Input schema documents owner_named_model.
    route_tool = next(t for t in broker.TOOLS if t["name"] == "route_agent_task")
    owner_prop = route_tool["inputSchema"]["properties"]["owner_named_model"]
    assert owner_prop["type"] == "boolean"
    assert "owner named the model in chat" in owner_prop["description"]


def test_no_settings_file_and_unknown_host_behave_unchanged(monkeypatch):
    calls = _install_capture_dispatch(monkeypatch)
    monkeypatch.setattr(broker, "resolve_model_request", _passthrough_resolve)
    monkeypatch.setenv("AGENT_BROKER_CALLER", "claude-code")

    r_no_settings = broker.route_agent_task({
        "prompt": "Research something",
        "target_agent": "antigravity",
        "target_model": "hydrogen",
        "surface": "cli",
        "task_kind": "research",
        "research_questions": ["Q1"],
        "work_package_id": "WP-NOSETTINGS",
    })
    assert "labour_mix" not in r_no_settings
    assert len(calls) == 1

    # With settings enabled but unknown caller host -> no allocation.
    _save_settings(
        claude_slots=[{"id": "nat-wh", "agent": "native", "role": "workhorse", "percent": 100}],
    )
    monkeypatch.delenv("AGENT_BROKER_CALLER", raising=False)
    monkeypatch.setattr(broker, "_MCP_CLIENT_NAME", "")
    r_unknown = broker.route_agent_task({
        "prompt": "Research unknown host",
        "target_agent": "antigravity",
        "target_model": "hydrogen",
        "surface": "cli",
        "task_kind": "research",
        "research_questions": ["Q1"],
        "work_package_id": "WP-UNKNOWNHOST",
    })
    assert "labour_mix" not in r_unknown
    assert len(calls) == 2


def test_reader_only_split_with_implementation_gives_no_eligible_slot(monkeypatch):
    calls = _install_capture_dispatch(monkeypatch)
    monkeypatch.setattr(broker, "resolve_model_request", _passthrough_resolve)
    monkeypatch.setenv("AGENT_BROKER_CALLER", "claude-code")
    _save_settings(
        claude_slots=[{"id": "nat-reader", "agent": "native", "role": "reader", "percent": 100}],
    )

    result = broker.route_agent_task({
        "prompt": "Implement change",
        "target_agent": "antigravity",
        "target_model": "hydrogen",
        "effort": "high",
        "surface": "cli",
        "task_kind": "implementation",
        "work_package_id": "WP-NOELIG-1",
    })
    assert result["labour_mix"] == {"status": "no_eligible_slot"}
    assert len(calls) == 1
    assert calls[0][1]["target_model"] == "hydrogen"

    # Research in plan mode DOES match the reader slot.
    res_reader = broker.route_agent_task({
        "prompt": "Read files",
        "target_agent": "antigravity",
        "target_model": "hydrogen",
        "surface": "cli",
        "task_kind": "research",
        "mode": "plan",
        "work_package_id": "WP-ELIG-READER",
    })
    assert res_reader["outcome"] == "assigned_native"
    assert res_reader["native_role"] == "Explore"


def test_review_lane_hydrogen_native_and_neon_cap(monkeypatch):
    calls = _install_capture_dispatch(monkeypatch)
    monkeypatch.setattr(broker, "resolve_model_request", _passthrough_resolve)
    monkeypatch.setenv("AGENT_BROKER_CALLER", "claude-code")

    # 1. review_mix antigravity hydrogen slot rewrites neon -> hydrogen with slot effort.
    rev = _save_settings(
        claude_review_slots=[{
            "id": "hydrogen",
            "agent": "antigravity",
            "model": "hydrogen",
            "effort": "high",
            "percent": 100,
        }],
    )
    res_h = broker.route_agent_task({
        "prompt": "Review this diff",
        "target_agent": "antigravity",
        "target_model": "neon",
        "surface": "cli",
        "task_kind": "review",
        "work_package_id": "WP-REV-H",
    })
    assert res_h["status"] == "completed"
    assert calls[-1][0] == "consult:antigravity"
    assert calls[-1][1]["target_model"] == "hydrogen"
    assert calls[-1][1]["effort"] == "high"
    assert res_h["labour_mix"]["lane"] == "review"
    assert labour_mix.weekly_usage(None, "neon") == 0

    # 2. review_mix antigravity neon slot dispatches to neon and increments neon usage until cap reached.
    rev = _save_settings(
        claude_review_slots=[{
            "id": "neon",
            "agent": "antigravity",
            "model": "neon",
            "effort": "xhigh",
            "percent": 100,
        }],
        expensive_models={
            "neon": {"allowed": True, "weekly_cap": 1},
            "carbon": {"allowed": True, "weekly_cap": None},
        },
        expected_revision=rev["revision"],
    )
    broker.route_agent_task({
        "prompt": "Sanity check 1",
        "target_agent": "antigravity",
        "target_model": "neon",
        "surface": "cli",
        "task_kind": "sanity_check",
        "work_package_id": "WP-REV-NEON-1",
    })
    assert calls[-1][1]["target_model"] == "neon"
    assert labour_mix.weekly_usage(None, "neon") == 1

    # Second neon review hits weekly_cap=1 -> falls back to hydrogen + slot effort with note.
    res_cap = broker.route_agent_task({
        "prompt": "Review 2 after cap",
        "target_agent": "antigravity",
        "target_model": "neon",
        "surface": "cli",
        "task_kind": "review",
        "work_package_id": "WP-REV-NEON-2",
    })
    assert calls[-1][1]["target_model"] == "hydrogen"
    assert calls[-1][1]["effort"] == "xhigh"
    assert res_cap["labour_mix"]["lane"] == "review"
    assert res_cap["labour_mix"]["note"] == "neon capped by the owner dashboard; reviewed by hydrogen"
    assert labour_mix.weekly_usage(None, "neon") == 1

    # 3. review_mix native workhorse slot returns assigned_native for workhorse without dispatching.
    _save_settings(
        claude_review_slots=[{
            "id": "native-workhorse",
            "agent": "native",
            "role": "workhorse",
            "percent": 100,
        }],
        expected_revision=rev["revision"],
    )
    _install_fail_dispatch(monkeypatch)
    res_nat = broker.route_agent_task({
        "prompt": "Review natively",
        "target_agent": "antigravity",
        "target_model": "neon",
        "surface": "cli",
        "task_kind": "review",
        "work_package_id": "WP-REV-NAT",
    })
    assert res_nat["outcome"] == "assigned_native"
    assert res_nat["role"] == "workhorse"
    assert res_nat["native_role"] == "economy-worker"
    assert res_nat["labour_mix"]["slot_id"] == "native-workhorse"
    assert res_nat["labour_mix"]["lane"] == "review"


def test_decision_evaluator_settings_off_cap_fable_and_usage(monkeypatch):
    monkeypatch.setenv("AGENT_BROKER_DECISION_EVALUATOR_MODEL", "gemini-3.9-neon-xhigh")
    _set_live_antigravity_catalog(monkeypatch)

    # Dashboard 'off' beats env var.
    rev = _save_settings(
        decision={
            "bounded": {
                "evaluators": [{"id": "off", "agent": "off", "percent": 100}],
                "verdicts": [{"id": "astra", "agent": "codex", "model": "astra", "effort": "high", "percent": 100}],
            },
            "architecture": {
                "evaluators": [{"id": "auto", "agent": "auto", "percent": 100}],
                "verdicts": [{"id": "astra", "agent": "codex", "model": "astra", "effort": "xhigh", "percent": 100}],
            },
            "fable": "never",
        },
    )
    assert broker._decision_evaluator_model("bounded") is None
    assert broker._decision_evaluator_model("architecture") == "gemini-3.9-neon-xhigh"

    # 'neon' on bounded hits neon weekly_cap -> skipped with exact handoff notice, and fable=never disables fable.
    labour_mix.record_expensive_call(None, "neon")
    rev = _save_settings(
        decision={
            "bounded": {
                "evaluators": [{"id": "neon", "agent": "antigravity", "model": "neon", "effort": "xhigh", "percent": 100}],
                "verdicts": [{"id": "astra", "agent": "codex", "model": "astra", "effort": "high", "percent": 100}],
            },
            "architecture": {
                "evaluators": [{"id": "carbon", "agent": "antigravity", "model": "carbon", "effort": "high", "percent": 100}],
                "verdicts": [{"id": "astra", "agent": "codex", "model": "astra", "effort": "xhigh", "percent": 100}],
            },
            "fable": "never",
        },
        expensive_models={
            "neon": {"allowed": True, "weekly_cap": 1},
            "carbon": {"allowed": True, "weekly_cap": None},
        },
        expected_revision=rev["revision"],
    )

    queued_calls: list[dict] = []
    consult_calls: list[tuple[str, dict]] = []
    monkeypatch.setattr(
        broker,
        "queue_decision_evaluator",
        lambda model, brief, **_kw: queued_calls.append({"model": model}) or {"request_id": "eval-1", "reused": False},
    )
    monkeypatch.setattr(
        broker,
        "consult",
        lambda agent, payload: consult_calls.append((agent, copy.deepcopy(payload)))
        or {
            "status": "ok",
            "response": '{"recommendation":"A"}',
            "effort": payload.get("effort"),
            "actual_effort": payload.get("effort"),
            "actual_model": payload.get("target_model"),
            "model_attested": True,
        },
    )
    monkeypatch.setattr(broker, "_MCP_CLIENT_NAME", "claude-code")

    bounded_res = broker.consult_decision({
        "project": "p",
        "topic": "t",
        "session_id": "s-eval-1",
        "work_package_id": "WP-EVAL-CAP",
        "host": {"vendor": "claude", "model": "claude-opus-5-5"},
        "complexity": "bounded",
        "include_fable": True,
        "brief": {
            "decision": "Pick",
            "constraints": ["None"],
            "options": [{"id": "A", "summary": "Opt A"}],
            "proposed_choice": "A",
            "questions": ["Ok?"],
            "evidence": [{"ref": "a.py:1", "claim": "ok"}],
        },
    })
    assert queued_calls == []
    assert [agent for agent, _ in consult_calls] == ["codex"]
    assert any(
        "Decision evaluator neon skipped by the owner dashboard (disabled or weekly cap reached)." in n
        for n in (bounded_res.get("handoff_notices") or [])
    )
    assert any("decision.fable=never" in n for n in (bounded_res.get("handoff_notices") or []))

    # Architecture complexity selects carbon evaluator and records expensive call when dispatched.
    assert labour_mix.weekly_usage(None, "carbon") == 0
    arch_res = broker.consult_decision({
        "project": "p",
        "topic": "t",
        "session_id": "s-eval-2",
        "work_package_id": "WP-EVAL-CARB",
        "host": {"vendor": "claude", "model": "claude-opus-5-5"},
        "complexity": "architecture",
        "brief": {
            "decision": "Pick arch",
            "constraints": ["None"],
            "options": [{"id": "A", "summary": "Opt A"}],
            "proposed_choice": "A",
            "questions": ["Ok?"],
            "evidence": [{"ref": "a.py:1", "claim": "ok"}],
        },
    })
    assert arch_res["status"] == "pending"
    assert queued_calls == [{"model": "gemini-4-carbon-high"}]
    assert labour_mix.weekly_usage(None, "carbon") == 1

    # Disallowed neon evaluator skips cleanly without dispatching.
    _save_settings(
        decision={
            "bounded": {
                "evaluators": [{"id": "neon", "agent": "antigravity", "model": "neon", "effort": "xhigh", "percent": 100}],
                "verdicts": [{"id": "astra", "agent": "codex", "model": "astra", "effort": "high", "percent": 100}],
            },
            "architecture": {
                "evaluators": [{"id": "auto", "agent": "auto", "percent": 100}],
                "verdicts": [{"id": "astra", "agent": "codex", "model": "astra", "effort": "xhigh", "percent": 100}],
            },
            "fable": "on_request",
        },
        expensive_models={
            "neon": {"allowed": False, "weekly_cap": None},
            "carbon": {"allowed": True, "weekly_cap": None},
        },
        expected_revision=rev["revision"],
    )
    disallowed_res = broker.consult_decision({
        "project": "p",
        "topic": "t",
        "session_id": "s-eval-3",
        "work_package_id": "WP-EVAL-DISALLOW",
        "host": {"vendor": "claude", "model": "claude-opus-5-5"},
        "complexity": "bounded",
        "brief": {
            "decision": "Pick disabled",
            "constraints": ["None"],
            "options": [{"id": "A", "summary": "Opt A"}],
            "proposed_choice": "A",
            "questions": ["Ok?"],
            "evidence": [{"ref": "a.py:1", "claim": "ok"}],
        },
    })
    assert queued_calls == [{"model": "gemini-4-carbon-high"}]
    assert any(
        "Decision evaluator neon skipped by the owner dashboard (disabled or weekly cap reached)." in n
        for n in (disallowed_res.get("handoff_notices") or [])
    )


def test_gate_records_mix_assignment_validates_consumes_and_grants_relief(monkeypatch):
    monkeypatch.setenv("AGENT_BROKER_NATIVE_FLASH_SKIP", "enforce")
    _install_fail_dispatch(monkeypatch)
    monkeypatch.setenv("AGENT_BROKER_CALLER", "claude-code")
    _save_settings(
        claude_slots=[{"id": "nat-wh", "agent": "native", "role": "workhorse", "percent": 100}],
    )

    assigned = broker.route_agent_task({
        "prompt": "Implement WP-GATE-1",
        "target_agent": "antigravity",
        "target_model": "hydrogen",
        "surface": "cli",
        "task_kind": "implementation",
        "work_package_id": "WP-GATE-1",
    })
    session_id = "sess-mix-gate-1"
    receipt = assigned["receipt"]
    flash_skip_line = assigned["flash_skip_line"]

    # PostToolUse records state['mix_assignments'][receipt].
    routing_gate.post_tool_use({
        "session_id": session_id,
        "tool_name": "mcp__agent_switchboard__route_agent_task",
        "tool_input": {"target_agent": "antigravity", "work_package_id": "WP-GATE-1"},
        "tool_response": json.dumps(assigned),
    })
    st_after_post = routing_gate._read_state(session_id)
    assert receipt in st_after_post["mix_assignments"]
    rec = st_after_post["mix_assignments"][receipt]
    assert rec["role"] == "workhorse"
    assert rec["native_role"] == "economy-worker"
    assert rec["work_package_id"] == "WP-GATE-1"
    assert rec["consumed"] is False
    assert isinstance(rec["time"], float) and rec["time"] > 0
    assert receipt not in (st_after_post.get("flash_receipt_records") or {})

    # Wrong role (Explore is 'reader', receipt is 'workhorse') is denied and does not consume receipt.
    wrong_role = routing_gate.pre_tool_use({
        "session_id": session_id,
        "tool_name": "Agent",
        "tool_use_id": "tu-wrong-role",
        "tool_input": {
            "subagent_type": "Explore",
            "prompt": f"Read repo\n{flash_skip_line}",
        },
    })
    assert wrong_role["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert "workhorse" in wrong_role["hookSpecificOutput"]["permissionDecisionReason"]
    assert routing_gate._read_state(session_id)["mix_assignments"][receipt]["consumed"] is False

    # Unknown mix receipt is denied.
    unknown_mix = routing_gate.pre_tool_use({
        "session_id": session_id,
        "tool_name": "Agent",
        "tool_use_id": "tu-unknown",
        "tool_input": {
            "subagent_type": "economy-worker",
            "prompt": "Implement\nflash_skip: mix-assigned:mix:00000000000000000000000000000000",
        },
    })
    assert unknown_mix["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert "unknown" in unknown_mix["hookSpecificOutput"]["permissionDecisionReason"].lower()

    # Simulate spent direct labour to verify SubagentStart grants relief.
    routing_gate._update_state(session_id, lambda s: s.__setitem__("direct_labour_since_relief", 4))

    # Matching workhorse spawn (economy-worker) is allowed, consumes receipt, sets pending_native_relief.
    ok_spawn = routing_gate.pre_tool_use({
        "session_id": session_id,
        "tool_name": "Agent",
        "tool_use_id": "tu-ok",
        "tool_input": {
            "subagent_type": "economy-worker",
            "prompt": f"Implement WP-GATE-1\n{flash_skip_line}",
        },
    })
    assert ok_spawn == {}
    st_mid = routing_gate._read_state(session_id)
    assert st_mid["mix_assignments"][receipt]["consumed"] is True
    assert st_mid["pending_native_relief"] is True

    routing_gate.subagent_start({
        "session_id": session_id,
        "agent_id": "sub-eco-1",
        "agent_type": "economy-worker",
        "turn_id": "t-1",
    })
    st_relieved = routing_gate._read_state(session_id)
    assert st_relieved["direct_labour_since_relief"] == 0
    assert st_relieved["pending_native_relief"] is False

    # Reuse of consumed receipt is denied.
    reused_spawn = routing_gate.pre_tool_use({
        "session_id": session_id,
        "tool_name": "Agent",
        "tool_use_id": "tu-reuse",
        "tool_input": {
            "subagent_type": "economy-worker",
            "prompt": f"Implement again\n{flash_skip_line}",
        },
    })
    assert reused_spawn["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert "consumed" in reused_spawn["hookSpecificOutput"]["permissionDecisionReason"].lower()


@pytest.mark.parametrize(("tool", "command"), [
    ("Bash", "agent-switchboard dashboard"),
    ("PowerShell", '& "C:\\synthetic dir\\agent-switchboard.exe" dashboard'),
    ("PowerShell", 'cmd /c "agent-switchboard dashboard"'),
    ("Bash", "true && agent-switchboard dashboard --no-browser"),
    ("PowerShell", "Start-Process agent-switchboard -ArgumentList 'dashboard'"),
    ("PowerShell", 'Start-Process -FilePath "C:\\bin\\agent-switchboard.exe" dashboard'),
    ("PowerShell", "Start-Process python -ArgumentList 'agent_broker_entry.py','dashboard'"),
    ("PowerShell", "Start-Process py -ArgumentList '-m','owner_dashboard'"),
    ("PowerShell", 'cmd /c start "Switchboard settings" "C:\\Users\\x\\.agent-broker\\agent-switchboard.exe" dashboard'),
    ("PowerShell", 'cmd.exe /d /s /c "start "t" "C:\\x\\agent-switchboard.exe" "dashboard""'),
    ("PowerShell", "start agent-switchboard dashboard"),
    ("Bash", 'cmd /c start "t" agent-switchboard "dashboard"'),
    ("PowerShell", 'start "" "C:\\x\\agent-switchboard.exe" "settings" "dashboard"'),
    ("PowerShell", 'cmd /c start "t" python agent_broker_entry.py dashboard'),
    ("PowerShell", "py -3.11 agent_broker_entry.py dashboard"),
    ("Bash", "python agent_broker_entry.py dashboard"),
    ("Bash", "python -m owner_dashboard"),
    ("Bash", "python -m dashboard"),
    ("Bash", "python -m settings_dashboard"),
    ("Bash", "python -c \"import owner_settings; owner_settings.save(None, {}, 0)\""),
    ("PowerShell", "Set-Content -Path synthetic\\settings\\owner_settings.json -Value '{}'"),
    ("Bash", "echo '{}' > synthetic/settings/owner_settings.json"),
    ("Bash", "echo '{}' >> synthetic/settings/history.jsonl"),
    ("PowerShell", "Remove-Item synthetic\\settings\\labour_mix.sqlite"),
    ("PowerShell", "Copy-Item forged.json synthetic\\settings\\owner_settings.json"),
])
def test_gate_denies_dashboard_launch_and_settings_shell_writes(tool, command):
    decision = routing_gate.pre_tool_use({"tool_name": tool, "tool_input": {"command": command}})
    assert decision["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert (
        decision["hookSpecificOutput"]["permissionDecisionReason"]
        == "Only the owner changes Switchboard settings, in the dashboard they start themselves."
    )


@pytest.mark.parametrize(("tool", "tool_input", "kind"), [
    ("Write", {"file_path": "C:\\synthetic\\.agent-broker\\settings\\owner_settings.json"}, "settings_file_write"),
    ("Edit", {"file_path": "/synthetic/.agent-broker/settings/history.jsonl"}, "settings_file_write"),
    ("apply_patch", {"input": "*** Begin Patch\n*** Update File: settings/labour_mix.sqlite\n*** End Patch"}, "settings_file_write"),
    ("Read", {"file_path": "C:\\synthetic\\.agent-broker\\settings\\owner_settings.json"}, None),
    ("Read", {"file_path": "C:\\synthetic\\.agent-broker\\settings\\history.jsonl"}, None),
    ("Grep", {"pattern": "enabled", "path": "C:\\synthetic\\.agent-broker\\settings\\owner_settings.json"}, None),
    ("Write", {"file_path": "C:\\synthetic\\docs\\settings-notes.md"}, None),
])
def test_gate_file_tools_on_settings_paths(tool, tool_input, kind):
    assert routing_gate._owner_settings_change(tool, tool_input) == kind
    if kind is not None:
        decision = routing_gate.pre_tool_use({"tool_name": tool, "tool_input": tool_input})
        assert decision["hookSpecificOutput"]["permissionDecision"] == "deny"
        assert (
            decision["hookSpecificOutput"]["permissionDecisionReason"]
            == "Only the owner changes Switchboard settings, in the dashboard they start themselves."
        )


@pytest.mark.parametrize(("tool", "command"), [
    ("Bash", "agent-switchboard settings show"),
    ("PowerShell", "agent-switchboard.exe settings show"),
    ("PowerShell", "agent-switchboard atlas list --json"),
    ("Bash", "echo run the dashboard later"),
    ("PowerShell", 'cmd /c start "t" "C:\\x\\agent-switchboard.exe" settings show'),
    ("PowerShell", "Get-Content synthetic\\settings\\owner_settings.json"),
    ("Bash", "cat synthetic/settings/history.jsonl"),
    ("PowerShell", 'Select-String -Pattern "dashboard" notes.md'),
    ("PowerShell", "py -3.11 -m pytest tests/test_owner_settings.py -q"),
    ("PowerShell", "Copy-Item synthetic\\settings\\owner_settings.json backup\\ -WhatIf"),
])
def test_gate_allows_settings_show_and_reads(tool, command):
    assert routing_gate._owner_settings_change(tool, {"command": command}) is None
    decision = routing_gate.pre_tool_use({"tool_name": tool, "tool_input": {"command": command}})
    assert decision == {}
