"""Soft per-item text limits, with strict count and aggregate limits."""

from __future__ import annotations

import copy
import sys
from pathlib import Path
from unittest import mock

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import agent_broker_mcp as broker  # noqa: E402


def _route_args(question: str, *, asynchronous: bool) -> dict:
    return {
        "prompt": "Investigate the bounded question.",
        "target_agent": "antigravity",
        "target_model": "gemini flash",
        "surface": "cli",
        "mode": "plan",
        "task_kind": "research",
        "research_questions": [question],
        "async": asynchronous,
    }


@pytest.fixture
def route_environment(monkeypatch):
    monkeypatch.setattr(broker, "_effective_owner_settings", lambda: None)
    monkeypatch.setattr(broker, "load_config", lambda: {})
    monkeypatch.setattr(broker, "_safe_ledger_call", lambda *args: None)
    monkeypatch.setattr(broker, "prompt_budget_notice", lambda *args: None)
    monkeypatch.setattr(
        broker,
        "resolve_model_request",
        lambda args: {
            "status": "resolved",
            "target_agent": "antigravity_cli",
            "target_model": "gemini-3.8-flash-high",
            "effort": "high",
            "source": "explicit_request",
        },
    )


def test_research_target_and_hard_boundary():
    warnings = []
    assert broker._bounded_research_questions(["x" * 500], warnings) == ["x" * 500]
    assert warnings == []
    assert broker._bounded_research_questions(["x" * 592], warnings) == ["x" * 592]
    assert warnings == [
        "research_questions item 1 is 592 characters, over the 500 target; accepted (limit 750)"
    ]
    assert broker._bounded_research_questions(["x" * 750]) == ["x" * 750]
    with pytest.raises(ValueError, match=r"item 1 is 751 characters; the limit is 750 \(target 500\).*Split it into smaller"):
        broker._bounded_research_questions(["x" * 751])


@pytest.mark.parametrize("status,asynchronous", [("completed", False), ("queued", True), ("running", True)])
def test_route_reports_warnings_without_forwarding_them(route_environment, monkeypatch, status, asynchronous):
    forwarded = []

    def deliver(payload):
        package = broker.prepare_flash_work_package(payload, "research", payload["prompt"])
        forwarded.append((copy.deepcopy(payload), broker.wrap_flash_workhorse_prompt(payload["prompt"], package)))
        return {"status": status, "response": "x" * 10000}

    monkeypatch.setattr(broker, "consult", lambda model, args: deliver(args))
    monkeypatch.setattr(broker, "queue_flash_request", deliver)
    monkeypatch.setattr(broker, "store_shared_context", lambda *args, **kwargs: {"ref": "test:response"})
    args = _route_args("q" * 592, asynchronous=asynchronous)
    result = broker.route_agent_task(args)
    assert result["size_warnings"] == [
        "research_questions item 1 is 592 characters, over the 500 target; accepted (limit 750)"
    ]
    assert "size_warnings" not in forwarded[0][0]
    assert "over the 500 target" not in forwarded[0][1]
    assert forwarded[0][0]["research_questions"] == args["research_questions"]


def test_route_has_no_empty_warnings(route_environment, monkeypatch):
    monkeypatch.setattr(broker, "consult", lambda *args: {"status": "completed"})
    assert "size_warnings" not in broker.route_agent_task(_route_args("short", asynchronous=False))


@pytest.fixture
def decision_environment(monkeypatch):
    monkeypatch.setenv("AGENT_BROKER_CHILD", "")
    monkeypatch.setattr(broker, "_token_encoder", lambda: None)
    monkeypatch.setattr(broker, "_effective_owner_settings", lambda: None)
    monkeypatch.setattr(broker, "_decision_fable_mode", lambda settings: "ask")
    monkeypatch.setattr(broker, "_decision_session_key", lambda *args: "test-session")


def _decision_args(brief: dict) -> dict:
    return {
        "work_package_id": "WP-TEST",
        "host": {"vendor": "gemini", "model": "gemini-test"},
        "brief": brief,
    }


def test_consult_decision_warns_at_top_level_and_not_in_prompt(decision_environment, monkeypatch):
    brief = {
        "decision": "d" * 2500,
        "options": [{"id": "A", "summary": "s" * 1200}],
        "evidence": [{"ref": "file:L1", "claim": "c" * 600}],
        "constraints": ["x" * 600],
    }
    original = copy.deepcopy(brief)
    real_prompt = broker._decision_prompt
    with mock.patch.object(broker, "_decision_prompt", wraps=real_prompt) as prompt:
        result = broker.consult_decision(_decision_args(brief))
    assert result["status"] == "needs_owner_choice"
    assert set(result["size_warnings"]) == {
        "brief.decision is 2500 characters, over the 2000 target; accepted (limit 3000)",
        "brief options[0].summary is 1200 characters, over the 1000 target; accepted (limit 1500)",
        "brief evidence[0].claim is 600 characters, over the 500 target; accepted (limit 750)",
        "brief.constraints[0] is 600 characters, over the 500 target; accepted (limit 750)",
    }
    normalized = prompt.call_args.args[2]
    assert "size_warnings" not in normalized
    assert "over the 500 target" not in real_prompt(*prompt.call_args.args, **prompt.call_args.kwargs)
    assert brief == original
    assert "size_warnings" not in broker.consult_decision(_decision_args({"decision": "short"}))


@pytest.mark.parametrize(
    "field,target,hard",
    [
        ("decision", 2000, 3000),
        ("summary", 1000, 1500),
        ("ref", 500, 750),
        ("claim", 500, 750),
        ("excerpt", 1200, 1800),
        ("constraints", 500, 750),
        ("questions", 500, 750),
        ("uncertainties", 500, 750),
    ],
)
def test_each_brief_field_boundary(field, target, hard):
    brief = {"decision": "choose"}
    label = {
        "decision": "brief.decision",
        "summary": "brief options[0].summary",
        "ref": "brief evidence[0].ref",
        "claim": "brief evidence[0].claim",
        "excerpt": "brief evidence[0].excerpt",
    }.get(field, f"brief.{field}[0]")

    def assign(length):
        if field == "decision":
            brief[field] = "x" * length
        elif field == "summary":
            brief["options"] = [{"id": "A", "summary": "x" * length}]
        elif field in {"ref", "claim", "excerpt"}:
            brief["evidence"] = [{"ref": "r", "claim": "c", field: "x" * length}]
        else:
            brief[field] = ["x" * length]

    assign(target)
    warnings = []
    broker._normalized_decision_brief(brief, warnings=warnings)
    assert warnings == []
    assign(hard)
    broker._normalized_decision_brief(brief, warnings=warnings)
    assert warnings == [f"{label} is {hard} characters, over the {target} target; accepted (limit {hard})"]
    assign(hard + 1)
    with pytest.raises(ValueError) as error:
        broker._normalized_decision_brief(brief)
    assert str(error.value) == f"{label} is {hard + 1} characters; the limit is {hard} (target {target})"


def test_proposed_choice_warns_and_only_truncates_above_hard_limit():
    for length in (500, 700, 750, 900):
        warnings = []
        result = broker._normalized_decision_brief({"decision": "choose", "proposed_choice": "x" * length}, warnings=warnings)
        assert result["proposed_choice"] == "x" * min(length, 750)
        if length == 500:
            assert warnings == []
        elif length <= 750:
            assert warnings == [f"brief.proposed_choice is {length} characters, over the 500 target; accepted (limit 750)"]
        else:
            assert warnings == ["brief.proposed_choice is 900 characters; cut to 750"]


@pytest.mark.parametrize("length", [700, 900])
def test_consult_surfaces_proposed_choice_warning(decision_environment, length):
    brief = {"decision": "choose", "proposed_choice": "p" * length}
    with mock.patch.object(broker, "_decision_prompt", wraps=broker._decision_prompt) as prompt:
        result = broker.consult_decision(_decision_args(brief))
    assert len(prompt.call_args.args[2]["proposed_choice"]) == min(length, 750)
    if length == 700:
        assert result["size_warnings"] == [
            "brief.proposed_choice is 700 characters, over the 500 target; accepted (limit 750)"
        ]
    else:
        assert result["size_warnings"] == ["brief.proposed_choice is 900 characters; cut to 750"]


def test_strict_limits_and_aggregate_budgets(decision_environment):
    with pytest.raises(ValueError, match=r"options\[0\].id is 81 characters; the limit is 80"):
        broker._normalized_decision_brief({"decision": "x", "options": [{"id": "i" * 81, "summary": "x"}]})
    with pytest.raises(ValueError, match=r"brief.risk_flags\[0\] is 81 characters; the limit is 80"):
        broker.consult_decision({**_decision_args({"decision": "x"}), "risk_flags": ["x" * 81]})
    with pytest.raises(ValueError, match="risk_flags item must be at most 80"):
        broker.route_agent_task({"prompt": "test", "risk_flags": ["x" * 81]})
    with pytest.raises(ValueError, match="work_package_id must be at most 100"):
        broker.prepare_flash_work_package({"work_package_id": "x" * 101}, "quick_check", "test")
    with pytest.raises(ValueError, match="work_package_id is required and must be at most 100"):
        broker.consult_decision({**_decision_args({"decision": "x"}), "work_package_id": "x" * 101})
    with pytest.raises(ValueError, match="brief.options allows at most 4"):
        broker._normalized_decision_brief({"decision": "x", "options": [{"id": str(i), "summary": "x"} for i in range(5)]})
    with pytest.raises(ValueError, match="1-3 research_questions"):
        broker._bounded_research_questions(["a", "b", "c", "d"])
    with pytest.raises(ValueError, match="brief evidence excerpts use 4001 UTF-8 bytes; maximum is 4000"):
        broker._normalized_decision_brief({"decision": "x", "evidence": [{"ref": str(i), "claim": "c", "excerpt": "x" * n} for i, n in enumerate((1000, 1000, 1000, 1001))]})
    with pytest.raises(ValueError, match="decision brief exceeds the preflight budget"):
        broker._normalized_decision_brief({"decision": "x" * 200}, brief_max_bytes=100)
    with mock.patch.object(broker, "estimate_tokens", return_value=3001):
        with pytest.raises(ValueError, match="decision brief exceeds the preflight budget"):
            broker._normalized_decision_brief({"decision": "x"}, brief_max_tokens=3000)


def test_tool_schemas_expose_hard_limits_and_preserve_strict_limits():
    tools = {tool["name"]: tool["inputSchema"]["properties"] for tool in broker.TOOLS}
    for name in ("route_agent_task", "consult_antigravity"):
        questions = tools[name]["research_questions"]
        assert questions["items"]["maxLength"] == 750
        assert "target is 500" in questions["description"]
        assert "up to 750 is accepted with a size warning" in questions["description"]
    brief = tools["consult_decision"]["brief"]["properties"]
    assert brief["decision"]["maxLength"] == 3000
    assert brief["proposed_choice"]["maxLength"] == 750
    for field in ("constraints", "questions", "uncertainties"):
        assert brief[field]["items"]["maxLength"] == 750
    option = brief["options"]["items"]["properties"]
    assert option["id"]["maxLength"] == 80
    assert option["summary"]["maxLength"] == 1500
    evidence = brief["evidence"]["items"]["properties"]
    assert {field: evidence[field]["maxLength"] for field in evidence} == {"ref": 750, "claim": 750, "excerpt": 1800}
    assert tools["consult_decision"]["risk_flags"]["items"]["maxLength"] == 80
    assert tools["route_agent_task"]["risk_flags"]["items"]["maxLength"] == 80
