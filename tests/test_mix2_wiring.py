"""Schema-2 owner_settings wiring tests for route_agent_task and consult_decision (WP-MIX2-WIRING-1)."""

from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest

import agent_broker_mcp as broker
import labour_mix
import owner_settings
import routing_gate


CODEX_CATALOG = [
    {"id": "gpt-6-astra", "display": "gpt-6-astra", "aliases": ["astra"], "source": "codex-debug"},
    {"id": "gpt-6.2-astra", "display": "gpt-6.2-astra", "aliases": [], "source": "codex-debug"},
    {"id": "gpt-6-sol", "display": "gpt-6-sol", "aliases": [], "source": "codex-debug"},
    {"id": "gpt-6.2-sol", "display": "gpt-6.2-sol", "aliases": [], "source": "codex-debug"},
    {"id": "gpt-6-luna", "display": "gpt-6-luna", "aliases": [], "source": "codex-debug"},
]

CLAUDE_CATALOG = [
    {"id": "claude-sonnet-5-5", "display": "claude-sonnet-5-5", "aliases": ["sonnet"], "source": "claude-code"},
    {"id": "claude-opus-5-4", "display": "claude-opus-5-4", "aliases": [], "source": "claude-code"},
    {"id": "claude-opus-5-5", "display": "claude-opus-5-5", "aliases": ["opus"], "source": "claude-code"},
    {"id": "claude-fable-5-1", "display": "claude-fable-5-1", "aliases": [], "source": "claude-code"},
    {"id": "claude-fable-5-2", "display": "claude-fable-5-2", "aliases": ["fable"], "source": "claude-code"},
]

ANTIGRAVITY_CATALOG = [
    {"id": "gemini-3.8-flash-high", "display": "Gemini 3.8 Flash (High)", "source": "antigravity-cli", "aliases": []},
    {"id": "gemini-3.9-neon-high", "display": "Gemini 3.9 Neon (High)", "source": "antigravity-cli", "aliases": []},
    {"id": "gemini-3.9-neon-xhigh", "display": "Gemini 3.9 Neon (XHigh)", "source": "antigravity-cli", "aliases": []},
    {"id": "gemini-4-carbon-high", "display": "Gemini 4 Carbon (High)", "source": "antigravity-cli", "aliases": []},
    {"id": "gemini-4.1-carbon-high", "display": "Gemini 4.1 Carbon (High)", "source": "antigravity-cli", "aliases": []},
]


@pytest.fixture(autouse=True)
def _clean_mix2_state(tmp_path):
    broker._FLAGSHIP_AVAILABILITY_LATCHES.clear()
    owner_settings.clear_cache()
    yield
    broker._FLAGSHIP_AVAILABILITY_LATCHES.clear()
    owner_settings.clear_cache()


def _install_catalogs(monkeypatch) -> None:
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


def _save_schema2(
    *,
    labour_claude: list[dict] | None = None,
    labour_codex: list[dict] | None = None,
    review_claude: list[dict] | None = None,
    review_codex: list[dict] | None = None,
    decision: dict | None = None,
    expensive_models: dict | None = None,
    expected_revision: int = 0,
) -> dict:
    cfg = owner_settings.default_settings()
    if labour_claude is not None:
        cfg["labour_mix"]["hosts"]["claude"] = copy.deepcopy(labour_claude)
    if labour_codex is not None:
        cfg["labour_mix"]["hosts"]["codex"] = copy.deepcopy(labour_codex)
    if review_claude is not None:
        cfg["review_mix"]["hosts"]["claude"] = copy.deepcopy(review_claude)
    if review_codex is not None:
        cfg["review_mix"]["hosts"]["codex"] = copy.deepcopy(review_codex)
    if decision is not None:
        for key, value in decision.items():
            cfg["decision"][key] = copy.deepcopy(value)
    if expensive_models is not None:
        cfg["expensive_models"] = copy.deepcopy(expensive_models)
    return owner_settings.save(None, cfg, expected_revision=expected_revision)


def _brief(title: str = "Pick approach") -> dict:
    return {
        "decision": title,
        "constraints": ["Keep schema 2 intact"],
        "options": [{"id": "A", "summary": "Option A"}, {"id": "B", "summary": "Option B"}],
        "proposed_choice": "A",
        "questions": ["Is Option A safe?"],
        "evidence": [{"ref": "agent_broker_mcp.py:1", "claim": "verified"}],
    }


def _install_route_spies(monkeypatch) -> tuple[list[tuple[str, dict]], list[dict]]:
    calls: list[tuple[str, dict]] = []
    resolve_inputs: list[dict] = []
    real_resolve = broker.resolve_model_request

    def spy_resolve(args: dict) -> dict:
        resolve_inputs.append(copy.deepcopy(args))
        return real_resolve(args)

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
            "request_id": "22222222-2222-2222-2222-222222222222",
            "receipt": "broker:22222222-2222-2222-2222-222222222222",
            "target_agent": "antigravity",
            "target_model": payload.get("target_model"),
            "effort": payload.get("effort"),
            "async_worker": {"started": True},
        }

    monkeypatch.setattr(broker, "resolve_model_request", spy_resolve)
    monkeypatch.setattr(broker, "consult", fake_consult)
    monkeypatch.setattr(broker, "queue_flash_request", fake_queue_flash)
    return calls, resolve_inputs


def _install_fail_all_dispatch(monkeypatch) -> None:
    def boom(*_a, **_kw):
        raise AssertionError("dispatch should not be called")

    monkeypatch.setattr(broker, "consult", boom)
    monkeypatch.setattr(broker, "queue_flash_request", boom)
    monkeypatch.setattr(broker, "queue_antigravity_request", boom)
    monkeypatch.setattr(broker, "queue_codex_request", boom)
    monkeypatch.setattr(broker, "queue_claude_request", boom)
    monkeypatch.setattr(broker, "queue_decision_evaluator", boom)


def test_hermetic_tmp_home_and_no_settings_file_initially(tmp_path):
    assert Path(broker.BROKER_DIR).resolve() == (tmp_path / "broker-home").resolve()
    assert not (Path(broker.BROKER_DIR) / owner_settings.SETTINGS_FILE).exists()
    assert owner_settings.load() is None


def test_claude_host_codex_sol_medium_labour_slot(monkeypatch):
    _install_catalogs(monkeypatch)
    calls, resolve_inputs = _install_route_spies(monkeypatch)
    monkeypatch.setenv("AGENT_BROKER_CALLER", "claude-code")
    _save_schema2(
        labour_claude=[
            {"id": "codex-sol", "agent": "codex", "model": "sol", "effort": "medium", "percent": 100}
        ],
    )

    result = broker.route_agent_task({
        "prompt": "Summarize implementation plan",
        "target_agent": "antigravity",
        "target_model": "hydrogen",
        "surface": "extension",
        "task_kind": "research",
        "research_questions": ["How is route_agent_task wired?"],
        "work_package_id": "WP-MIX2-LAB-1",
    })

    assert resolve_inputs[-1]["target_agent"] == "codex"
    assert resolve_inputs[-1]["target_model"] == "sol"
    assert resolve_inputs[-1]["effort"] == "medium"
    assert "model_policy" not in resolve_inputs[-1]

    assert len(calls) == 1
    kind, payload = calls[0]
    assert kind == "consult:codex"
    assert payload["target_model"] == "gpt-6.2-sol"
    assert payload["effort"] == "medium"
    assert result["route"] == "codex_cli"
    assert result["surface"] == "cli"
    assert result.get("outcome") != "assigned_native"
    assert "model_policy" not in result["model_resolution"]
    assert result["labour_mix"]["slot_id"] == "codex-sol"


def test_codex_host_claude_opus_high_labour_slot(monkeypatch):
    _install_catalogs(monkeypatch)
    calls, resolve_inputs = _install_route_spies(monkeypatch)
    monkeypatch.setenv("AGENT_BROKER_CALLER", "codex")
    _save_schema2(
        labour_codex=[
            {"id": "claude-opus", "agent": "claude", "model": "opus", "effort": "high", "percent": 100}
        ],
    )

    result = broker.route_agent_task({
        "prompt": "Implement module handler",
        "target_agent": "antigravity",
        "target_model": "hydrogen",
        "surface": "cli",
        "task_kind": "implementation",
        "work_package_id": "WP-MIX2-LAB-2",
    })

    assert resolve_inputs[-1]["target_agent"] == "claude"
    assert resolve_inputs[-1]["target_model"] == "opus"
    assert resolve_inputs[-1]["effort"] == "high"
    assert "model_policy" not in resolve_inputs[-1]

    assert len(calls) == 1
    kind, payload = calls[0]
    assert kind == "consult:claude"
    assert payload["target_model"] == "claude-opus-5-5"
    assert payload["effort"] == "high"
    assert result["route"] == "claude_code"
    assert result["surface"] == "cli"
    assert result.get("outcome") != "assigned_native"
    assert "model_policy" not in result["model_resolution"]
    assert result["labour_mix"]["slot_id"] == "claude-opus"


def test_review_slots_neon_hydrogen_native_codex_sol_and_owner_named(monkeypatch):
    _install_catalogs(monkeypatch)
    calls, resolve_inputs = _install_route_spies(monkeypatch)
    monkeypatch.setenv("AGENT_BROKER_CALLER", "claude-code")

    # 1. Antigravity neon slot: runs neon on review & sanity_check across generic aliases, records neon usage.
    rev = _save_schema2(
        review_claude=[{"id": "rev-neon", "agent": "antigravity", "model": "neon", "effort": "xhigh", "percent": 100}],
    )
    res_neon = broker.route_agent_task({
        "prompt": "Review patch A",
        "target_agent": "antigravity",
        "target_model": "hydrogen",
        "surface": "cli",
        "task_kind": "sanity_check",
        "work_package_id": "WP-MIX2-REV-1",
    })
    assert res_neon["status"] == "completed"
    assert resolve_inputs[-1]["target_model"] == "neon"
    assert resolve_inputs[-1]["effort"] == "xhigh"
    assert calls[-1][0] == "consult:antigravity"
    assert calls[-1][1]["target_model"] == "gemini-3.9-neon-xhigh"
    assert calls[-1][1]["effort"] == "xhigh"
    assert res_neon["labour_mix"] == {
        "host": "claude",
        "lane": "review",
        "slot_id": "rev-neon",
        "slot_percent": 100,
        "slot_reason": "review mix slot rev-neon (100%) chosen by weighted rotation",
        "assignment_id": res_neon["labour_mix"]["assignment_id"],
        "revision": rev["revision"],
        "reused": False,
        "caller_effort": None,
        "slot_effort": "xhigh",
        "effective_effort": "xhigh",
    }
    assert labour_mix.weekly_usage(None, "neon") == 1

    # owner_named_model=True bypasses review_mix allocation.
    res_named = broker.route_agent_task({
        "prompt": "Use explicitly named model",
        "target_agent": "antigravity",
        "target_model": "hydrogen",
        "effort": "high",
        "surface": "cli",
        "task_kind": "review",
        "owner_named_model": True,
        "work_package_id": "WP-MIX2-REV-OWNER",
    })
    assert resolve_inputs[-1]["target_model"] == "hydrogen"
    assert calls[-1][1]["target_model"] == "gemini-3.8-flash-high"
    assert "labour_mix" not in res_named
    assert labour_mix.weekly_usage(None, "neon") == 1

    # 2. Antigravity hydrogen slot: rewrites neon -> hydrogen without incrementing neon.
    rev = _save_schema2(
        review_claude=[{"id": "rev-hydro", "agent": "antigravity", "model": "hydrogen", "effort": "high", "percent": 100}],
        expected_revision=rev["revision"],
    )
    res_h = broker.route_agent_task({
        "prompt": "Review patch B",
        "target_agent": "antigravity",
        "target_model": "neon",
        "surface": "cli",
        "task_kind": "review",
        "work_package_id": "WP-MIX2-REV-2",
    })
    assert calls[-1][0] == "consult:antigravity"
    assert resolve_inputs[-1]["target_model"] == "hydrogen"
    assert calls[-1][1]["target_model"] == "gemini-3.8-flash-high"
    assert calls[-1][1]["effort"] == "high"
    assert res_h["labour_mix"]["lane"] == "review"
    assert res_h["labour_mix"]["slot_id"] == "rev-hydro"
    assert labour_mix.weekly_usage(None, "neon") == 1

    # 3. Codex sol review slot on claude host -> cross-vendor consult("codex") with gpt-6.2-sol + medium.
    rev = _save_schema2(
        review_claude=[{"id": "rev-sol", "agent": "codex", "model": "sol", "effort": "medium", "percent": 100}],
        expected_revision=rev["revision"],
    )
    res_sol = broker.route_agent_task({
        "prompt": "Review patch C",
        "target_agent": "antigravity",
        "target_model": "flash",
        "surface": "cli",
        "task_kind": "review",
        "work_package_id": "WP-MIX2-REV-3",
    })
    assert calls[-1][0] == "consult:codex"
    assert calls[-1][1]["target_model"] == "gpt-6.2-sol"
    assert calls[-1][1]["effort"] == "medium"
    assert "model_policy" not in res_sol["model_resolution"]
    assert res_sol["labour_mix"]["lane"] == "review"
    assert res_sol["labour_mix"]["slot_id"] == "rev-sol"

    # 4. Native review slot -> assigned_native workhorse without dispatching.
    _save_schema2(
        review_claude=[{"id": "rev-nat", "agent": "native", "role": "workhorse", "percent": 100}],
        expected_revision=rev["revision"],
    )
    _install_fail_all_dispatch(monkeypatch)
    res_nat = broker.route_agent_task({
        "prompt": "Review patch D",
        "target_agent": "antigravity",
        "target_model": "",
        "surface": "cli",
        "task_kind": "review",
        "work_package_id": "WP-MIX2-REV-4",
    })
    assert res_nat["outcome"] == "assigned_native"
    assert res_nat["role"] == "workhorse"
    assert res_nat["native_role"] == "economy-worker"
    assert res_nat["labour_mix"]["lane"] == "review"
    assert res_nat["labour_mix"]["slot_id"] == "rev-nat"


def test_review_neon_capped_or_disallowed_falls_back_to_hydrogen_with_note(monkeypatch):
    _install_catalogs(monkeypatch)
    calls, resolve_inputs = _install_route_spies(monkeypatch)
    monkeypatch.setenv("AGENT_BROKER_CALLER", "claude-code")

    rev = _save_schema2(
        review_claude=[{"id": "rev-neon", "agent": "antigravity", "model": "neon", "effort": "xhigh", "percent": 100}],
        expensive_models={
            "neon": {"allowed": True, "weekly_cap": 1},
            "carbon": {"allowed": True, "weekly_cap": None},
        },
    )

    first = broker.route_agent_task({
        "prompt": "Review 1",
        "target_agent": "antigravity",
        "target_model": "neon",
        "surface": "cli",
        "task_kind": "review",
        "work_package_id": "WP-REV-CAP-1",
    })
    assert resolve_inputs[-1]["target_model"] == "neon"
    assert calls[-1][1]["target_model"] == "gemini-3.9-neon-xhigh"
    assert "note" not in first["labour_mix"]
    assert labour_mix.weekly_usage(None, "neon") == 1

    second = broker.route_agent_task({
        "prompt": "Review 2 (capped)",
        "target_agent": "antigravity",
        "target_model": "neon",
        "surface": "cli",
        "task_kind": "sanity_check",
        "work_package_id": "WP-REV-CAP-2",
    })
    assert resolve_inputs[-1]["target_model"] == "hydrogen"
    assert resolve_inputs[-1]["effort"] == "xhigh"
    assert calls[-1][1]["target_model"] == "gemini-3.8-flash-high"
    assert calls[-1][1]["effort"] == "high"
    assert second["labour_mix"]["lane"] == "review"
    assert second["labour_mix"]["note"] == "neon capped by the owner dashboard; reviewed by hydrogen"
    assert labour_mix.weekly_usage(None, "neon") == 1

    # Also test disallowed neon.
    _save_schema2(
        review_claude=[{"id": "rev-neon", "agent": "antigravity", "model": "neon", "effort": "high", "percent": 100}],
        expensive_models={
            "neon": {"allowed": False, "weekly_cap": None},
            "carbon": {"allowed": True, "weekly_cap": None},
        },
        expected_revision=rev["revision"],
    )
    disallowed = broker.route_agent_task({
        "prompt": "Review 3 (disallowed)",
        "target_agent": "antigravity",
        "target_model": "hydrogen",
        "surface": "cli",
        "task_kind": "review",
        "work_package_id": "WP-REV-DISALLOW",
    })
    assert resolve_inputs[-1]["target_model"] == "hydrogen"
    assert calls[-1][1]["target_model"] == "gemini-3.8-flash-high"
    assert calls[-1][1]["effort"] == "high"
    assert disallowed["labour_mix"]["note"] == "neon capped by the owner dashboard; reviewed by hydrogen"
    assert labour_mix.weekly_usage(None, "neon") == 1


def test_decision_evaluator_auto_off_carbon_codex_sol_and_same_vendor_skip(monkeypatch):
    _install_catalogs(monkeypatch)
    monkeypatch.delenv("AGENT_BROKER_DECISION_EVALUATOR_MODEL", raising=False)
    monkeypatch.setattr(broker, "_MCP_CLIENT_NAME", "claude-code")

    queued_evals: list[dict] = []
    consult_calls: list[tuple[str, dict]] = []

    monkeypatch.setattr(
        broker,
        "queue_decision_evaluator",
        lambda model, brief, **kw: queued_evals.append({"model": model, **kw}) or {"request_id": f"eval-{len(queued_evals)}", "reused": False},
    )
    monkeypatch.setattr(
        broker,
        "consult",
        lambda agent, payload: consult_calls.append((agent, copy.deepcopy(payload)))
        or {
            "status": "completed",
            "response": '{"recommendation": "A", "confidence": "high"}' if payload.get("task_kind") == "consult" and payload.get("max_response_chars") == broker.DECISION_EVALUATOR_REVIEW_MAX_CHARS else "Verdict A confirmed",
            "effort": payload.get("effort"),
            "actual_effort": payload.get("effort"),
            "actual_model": payload.get("target_model"),
            "model_attested": True,
        },
    )

    # 1. auto evaluator: bounded -> neon xhigh; architecture -> carbon high.
    rev = _save_schema2()
    res_auto_b = broker.consult_decision({
        "project": "p", "topic": "t", "session_id": "s-eval-auto-1",
        "work_package_id": "WP-EVAL-AUTO-B",
        "host": {"vendor": "claude", "model": "claude-opus-5-5"},
        "complexity": "bounded",
        "brief": _brief("Auto bounded"),
    })
    assert res_auto_b["status"] == "pending"
    assert queued_evals[-1]["model"] == "gemini-3.9-neon-xhigh"
    assert labour_mix.weekly_usage(None, "neon") == 1

    res_auto_a = broker.consult_decision({
        "project": "p", "topic": "t", "session_id": "s-eval-auto-2",
        "work_package_id": "WP-EVAL-AUTO-A",
        "host": {"vendor": "claude", "model": "claude-opus-5-5"},
        "complexity": "architecture",
        "brief": _brief("Auto architecture"),
    })
    assert res_auto_a["status"] == "pending"
    assert queued_evals[-1]["model"] == "gemini-4.1-carbon-high"
    assert labour_mix.weekly_usage(None, "carbon") == 1

    # 2. off evaluator beats env override and skips evaluator cleanly.
    monkeypatch.setenv("AGENT_BROKER_DECISION_EVALUATOR_MODEL", "gemini-3.9-neon-xhigh")
    rev = _save_schema2(
        decision={
            "bounded": {
                "evaluators": [{"id": "off", "agent": "off", "percent": 100}],
                "verdicts": [{"id": "astra", "agent": "codex", "model": "astra", "effort": "high", "percent": 100}],
            }
        },
        expected_revision=rev["revision"],
    )
    eval_count_before_off = len(queued_evals)
    res_off = broker.consult_decision({
        "project": "p", "topic": "t", "session_id": "s-eval-off",
        "work_package_id": "WP-EVAL-OFF",
        "host": {"vendor": "claude", "model": "claude-opus-5-5"},
        "complexity": "bounded",
        "brief": _brief("Off evaluator"),
    })
    assert len(queued_evals) == eval_count_before_off
    assert res_off["status"] == "complete"
    assert consult_calls[-1][0] == "codex"
    assert res_off["decision_mix"]["evaluator_slot"] == "off"

    # 3. carbon evaluator on bounded: queues newest carbon and records carbon usage.
    monkeypatch.delenv("AGENT_BROKER_DECISION_EVALUATOR_MODEL", raising=False)
    rev = _save_schema2(
        decision={
            "bounded": {
                "evaluators": [{"id": "carb", "agent": "antigravity", "model": "carbon", "effort": "high", "percent": 100}],
                "verdicts": [{"id": "astra", "agent": "codex", "model": "astra", "effort": "high", "percent": 100}],
            }
        },
        expected_revision=rev["revision"],
    )
    res_carb = broker.consult_decision({
        "project": "p", "topic": "t", "session_id": "s-eval-carb",
        "work_package_id": "WP-EVAL-CARB",
        "host": {"vendor": "claude", "model": "claude-opus-5-5"},
        "complexity": "bounded",
        "brief": _brief("Carbon evaluator"),
    })
    assert res_carb["status"] == "pending"
    assert queued_evals[-1]["model"] == "gemini-4.1-carbon-high"
    assert labour_mix.weekly_usage(None, "carbon") == 2

    # 4. codex sol cross-vendor evaluator from claude host -> calls consult("codex") with gpt-6.2-sol + medium.
    consult_calls.clear()
    eval_count_before_cv = len(queued_evals)
    rev = _save_schema2(
        decision={
            "bounded": {
                "evaluators": [{"id": "sol-eval", "agent": "codex", "model": "sol", "effort": "medium", "percent": 100}],
                "verdicts": [{"id": "astra", "agent": "codex", "model": "astra", "effort": "high", "percent": 100}],
            }
        },
        expected_revision=rev["revision"],
    )
    res_cv = broker.consult_decision({
        "project": "p", "topic": "t", "session_id": "s-eval-cv",
        "work_package_id": "WP-EVAL-SOL-CV",
        "host": {"vendor": "claude", "model": "claude-opus-5-5"},
        "complexity": "bounded",
        "brief": _brief("Cross-vendor sol evaluator"),
    })
    assert len(queued_evals) == eval_count_before_cv
    assert res_cv["status"] == "complete"
    assert len(consult_calls) == 2
    eval_agent, eval_payload = consult_calls[0]
    verdict_agent, verdict_payload = consult_calls[1]
    assert eval_agent == "codex"
    assert eval_payload["target_model"] == "gpt-6.2-sol"
    assert eval_payload["effort"] == "medium"
    assert verdict_agent == "codex"
    assert verdict_payload["target_model"] == "gpt-6.2-astra"
    assert "Evaluator review (codex)" in verdict_payload["prompt"]
    assert res_cv["decision_mix"]["evaluator_slot"] == "sol-eval"

    # 5. Same-vendor evaluator on codex host -> skipped with exact handoff notice.
    monkeypatch.setattr(broker, "_MCP_CLIENT_NAME", "codex")
    consult_calls.clear()
    res_same = broker.consult_decision({
        "project": "p", "topic": "t", "session_id": "s-eval-same",
        "work_package_id": "WP-EVAL-SOL-SAME",
        "host": {"vendor": "codex", "model": "gpt-6.2-astra"},
        "complexity": "bounded",
        "brief": _brief("Same-vendor sol evaluator"),
    })
    assert any(
        "Decision evaluator sol is the host's own vendor; skipped (pick a cross-vendor evaluator in the dashboard)." in n
        for n in (res_same.get("handoff_notices") or [])
    )
    assert consult_calls == []
    assert res_same["status"] == "needs_native_consultation"
    assert res_same["native_request"]["model"] == "gpt-6.2-astra"


def test_decision_verdicts_claude_codex_fable_and_no_step_down(monkeypatch):
    _install_catalogs(monkeypatch)
    monkeypatch.delenv("AGENT_BROKER_DECISION_EVALUATOR_MODEL", raising=False)
    consult_calls: list[tuple[str, dict]] = []

    def fake_consult(agent: str, payload: dict) -> dict:
        consult_calls.append((agent, copy.deepcopy(payload)))
        return {
            "status": "completed",
            "response": "Final verdict: A",
            "effort": payload.get("effort"),
            "actual_effort": payload.get("effort"),
            "actual_model": payload.get("target_model"),
            "model_attested": True,
        }

    monkeypatch.setattr(broker, "consult", fake_consult)

    # 1. claude host with astra verdict + custom effort 'medium' (replaces bounded 'high') -> codex CLI.
    monkeypatch.setattr(broker, "_MCP_CLIENT_NAME", "claude-code")
    rev = _save_schema2(
        decision={
            "bounded": {
                "evaluators": [{"id": "off", "agent": "off", "percent": 100}],
                "verdicts": [{"id": "astra-med", "agent": "codex", "model": "astra", "effort": "medium", "percent": 100}],
            }
        },
    )
    res_cl_astra = broker.consult_decision({
        "project": "p", "topic": "t", "session_id": "s-v-1",
        "work_package_id": "WP-VER-1",
        "host": {"vendor": "claude", "model": "claude-opus-5-5"},
        "complexity": "bounded",
        "brief": _brief("Claude -> Astra"),
    })
    assert res_cl_astra["status"] == "complete"
    assert consult_calls[-1][0] == "codex"
    assert consult_calls[-1][1]["target_model"] == "gpt-6.2-astra"
    assert consult_calls[-1][1]["effort"] == "medium"
    assert res_cl_astra["decision_mix"] == {
        "complexity": "bounded",
        "evaluator_slot": "off",
        "verdict_slot": "astra-med",
        "revision": rev["revision"],
        "reused": False,
    }

    # 2. claude host with opus verdict -> needs_native_consultation naming claude-opus-5-5 & slot effort.
    consult_calls.clear()
    rev = _save_schema2(
        decision={
            "bounded": {
                "evaluators": [{"id": "off", "agent": "off", "percent": 100}],
                "verdicts": [{"id": "opus-xh", "agent": "claude", "model": "opus", "effort": "xhigh", "percent": 100}],
            }
        },
        expected_revision=rev["revision"],
    )
    res_cl_opus = broker.consult_decision({
        "project": "p", "topic": "t", "session_id": "s-v-2",
        "work_package_id": "WP-VER-2",
        "host": {"vendor": "claude", "model": "claude-opus-5-5"},
        "complexity": "bounded",
        "brief": _brief("Claude -> Opus native"),
    })
    assert consult_calls == []
    assert res_cl_opus["status"] == "needs_native_consultation"
    assert res_cl_opus["native_request"]["family"] == "claude"
    assert res_cl_opus["native_request"]["model"] == "claude-opus-5-5"
    assert res_cl_opus["native_request"]["effort"] == "xhigh"
    assert res_cl_opus["decision_mix"]["verdict_slot"] == "opus-xh"

    # Submitting native_consultation completes cleanly without cross-vendor call.
    res_cl_opus_done = broker.consult_decision({
        "project": "p", "topic": "t", "session_id": "s-v-2",
        "work_package_id": "WP-VER-2",
        "host": {"vendor": "claude", "model": "claude-opus-5-5"},
        "complexity": "bounded",
        "native_consultation": {
            "family": "claude",
            "model": "claude-opus-5-5",
            "status": "completed",
            "attestation": "claude-opus-5-5",
            "summary": "Opus recommends Option A.",
        },
        "brief": _brief("Claude -> Opus native"),
    })
    assert res_cl_opus_done["status"] == "complete"
    assert consult_calls == []
    assert res_cl_opus_done["decision_mix"]["reused"] is True

    # 3. claude host with drawn fable slot counts as owner's explicit choice even when include_fable=False.
    rev = _save_schema2(
        decision={
            "bounded": {
                "evaluators": [{"id": "off", "agent": "off", "percent": 100}],
                "verdicts": [{"id": "fable-hi", "agent": "claude", "model": "fable", "effort": "high", "percent": 100}],
            },
            "fable": "on_request",
        },
        expected_revision=rev["revision"],
    )
    res_fable = broker.consult_decision({
        "project": "p", "topic": "t", "session_id": "s-v-3",
        "work_package_id": "WP-VER-3",
        "host": {"vendor": "claude", "model": "claude-opus-5-5"},
        "complexity": "bounded",
        "include_fable": False,
        "brief": _brief("Drawn fable"),
    })
    assert res_fable["status"] == "needs_native_consultation"
    assert res_fable["native_request"]["model"] == "claude-fable-5-2"

    # decision.fable == 'never' blocks drawn fable without dispatching.
    rev = _save_schema2(
        decision={
            "bounded": {
                "evaluators": [{"id": "off", "agent": "off", "percent": 100}],
                "verdicts": [{"id": "fable-hi", "agent": "claude", "model": "fable", "effort": "high", "percent": 100}],
            },
            "fable": "never",
        },
        expected_revision=rev["revision"],
    )
    res_fable_never = broker.consult_decision({
        "project": "p", "topic": "t", "session_id": "s-v-4",
        "work_package_id": "WP-VER-4",
        "host": {"vendor": "claude", "model": "claude-opus-5-5"},
        "complexity": "bounded",
        "brief": _brief("Blocked fable"),
    })
    assert any("decision.fable=never" in n for n in (res_fable_never.get("handoff_notices") or []))
    assert res_fable_never["status"] != "complete"
    assert consult_calls == []

    # 4. codex host with opus verdict -> claude CLI dispatch.
    monkeypatch.setattr(broker, "_MCP_CLIENT_NAME", "codex")
    rev = _save_schema2(
        decision={
            "bounded": {
                "evaluators": [{"id": "off", "agent": "off", "percent": 100}],
                "verdicts": [{"id": "opus-hi", "agent": "claude", "model": "opus", "effort": "high", "percent": 100}],
            },
            "fable": "on_request",
        },
        expected_revision=rev["revision"],
    )
    res_cx_opus = broker.consult_decision({
        "project": "p", "topic": "t", "session_id": "s-v-5",
        "work_package_id": "WP-VER-5",
        "host": {"vendor": "codex", "model": "gpt-6.2-astra"},
        "complexity": "bounded",
        "brief": _brief("Codex -> Opus CLI"),
    })
    assert res_cx_opus["status"] == "complete"
    assert consult_calls[-1][0] == "claude"
    assert consult_calls[-1][1]["target_model"] == "claude-opus-5-5"
    assert consult_calls[-1][1]["effort"] == "high"

    # 5. Unavailable chosen verdict latches & emits handoff notice, never steps down or redraws.
    rev = _save_schema2(
        decision={
            "bounded": {
                "evaluators": [{"id": "off", "agent": "off", "percent": 100}],
                "verdicts": [
                    {"id": "sol-slot", "agent": "codex", "model": "sol", "effort": "high", "percent": 50},
                    {"id": "opus-slot", "agent": "claude", "model": "opus", "effort": "high", "percent": 50},
                ],
            },
            "fable": "on_request",
        },
        expected_revision=rev["revision"],
    )
    monkeypatch.setattr(broker, "_MCP_CLIENT_NAME", "claude-code")
    fail_calls: list[tuple[str, dict]] = []

    def quota_fail(agent: str, payload: dict) -> dict:
        fail_calls.append((agent, copy.deepcopy(payload)))
        return {
            "status": "error",
            "response": "insufficient credits on this account",
            "error": "insufficient credits",
        }

    monkeypatch.setattr(broker, "consult", quota_fail)
    res_unavail = broker.consult_decision({
        "project": "p", "topic": "t", "session_id": "s-v-latch",
        "work_package_id": "WP-VER-LATCH",
        "host": {"vendor": "claude", "model": "claude-opus-5-5"},
        "complexity": "bounded",
        "brief": _brief("Latch test"),
    })
    assert len(fail_calls) == 1
    assert fail_calls[0][1]["target_model"] == "gpt-6.2-sol"
    assert res_unavail["status"] != "complete"
    assert res_unavail["decision_mix"]["verdict_slot"] == "sol-slot"
    assert any("gpt-6.2-sol" in n for n in (res_unavail.get("handoff_notices") or []))
    # Retrying with same work_package_id sees the latch and skips without redrawing opus-slot.
    fail_calls.clear()
    res_latched = broker.consult_decision({
        "project": "p", "topic": "t", "session_id": "s-v-latch",
        "work_package_id": "WP-VER-LATCH",
        "host": {"vendor": "claude", "model": "claude-opus-5-5"},
        "complexity": "bounded",
        "brief": _brief("Latch test 2"),
    })
    assert fail_calls == []
    assert res_latched["decision_mix"]["verdict_slot"] == "sol-slot"
    assert res_latched["decision_mix"]["reused"] is True


def test_two_consult_calls_with_same_work_package_id_reuse_evaluator_and_verdict_draw(monkeypatch):
    _install_catalogs(monkeypatch)
    monkeypatch.delenv("AGENT_BROKER_DECISION_EVALUATOR_MODEL", raising=False)
    monkeypatch.setattr(broker, "_MCP_CLIENT_NAME", "claude-code")
    monkeypatch.setattr(
        broker,
        "queue_decision_evaluator",
        lambda model, brief, **kw: {"request_id": "eval-reuse-1", "reused": False},
    )
    monkeypatch.setattr(
        broker,
        "consult",
        lambda agent, payload: {
            "status": "completed",
            "response": '{"recommendation": "A"}' if payload.get("max_response_chars") == broker.DECISION_EVALUATOR_REVIEW_MAX_CHARS else "Verdict A",
            "effort": payload.get("effort"),
            "actual_effort": payload.get("effort"),
            "actual_model": payload.get("target_model"),
            "model_attested": True,
        },
    )

    rev = _save_schema2(
        decision={
            "bounded": {
                "evaluators": [
                    {"id": "sol-eval", "agent": "codex", "model": "sol", "effort": "medium", "percent": 50},
                    {"id": "off-eval", "agent": "off", "percent": 50},
                ],
                "verdicts": [
                    {"id": "astra-v", "agent": "codex", "model": "astra", "effort": "high", "percent": 50},
                    {"id": "opus-v", "agent": "claude", "model": "opus", "effort": "high", "percent": 50},
                ],
            }
        },
    )

    args_same = {
        "project": "p", "topic": "t", "session_id": "s-reuse",
        "work_package_id": "WP-SAME-DEC",
        "host": {"vendor": "claude", "model": "claude-opus-5-5"},
        "complexity": "bounded",
        "brief": _brief("Reuse test"),
    }
    first = broker.consult_decision(copy.deepcopy(args_same))
    second = broker.consult_decision(copy.deepcopy(args_same))

    assert first["decision_mix"] == {
        "complexity": "bounded",
        "evaluator_slot": "sol-eval",
        "verdict_slot": "astra-v",
        "revision": rev["revision"],
        "reused": False,
    }
    assert second["decision_mix"] == {
        "complexity": "bounded",
        "evaluator_slot": "sol-eval",
        "verdict_slot": "astra-v",
        "revision": rev["revision"],
        "reused": True,
    }

    third = broker.consult_decision({
        "project": "p", "topic": "t", "session_id": "s-reuse",
        "work_package_id": "WP-OTHER-DEC",
        "host": {"vendor": "claude", "model": "claude-opus-5-5"},
        "complexity": "bounded",
        "brief": _brief("Next SWRR test"),
    })
    assert third["decision_mix"]["reused"] is False
    assert third["decision_mix"]["evaluator_slot"] == "off-eval"
    assert third["decision_mix"]["verdict_slot"] == "opus-v"


def test_no_settings_file_preserves_pre_1084_behavior(monkeypatch, tmp_path):
    _install_catalogs(monkeypatch)
    # Pin the Codex role cache to the test catalog so the default decision model does not follow
    # the machine's live model list.
    monkeypatch.setattr(
        broker,
        "current_codex_roles",
        lambda refresh=False: broker.codex_roles_from_models(list(CODEX_CATALOG)),
    )
    monkeypatch.delenv("AGENT_BROKER_DECISION_EVALUATOR_MODEL", raising=False)
    calls, resolve_inputs = _install_route_spies(monkeypatch)
    queued_evals: list[str] = []
    monkeypatch.setattr(
        broker,
        "queue_decision_evaluator",
        lambda model, brief, **kw: queued_evals.append(model) or {"request_id": "eval-legacy-1", "reused": False},
    )
    monkeypatch.setenv("AGENT_BROKER_CALLER", "claude-code")
    monkeypatch.setattr(broker, "_MCP_CLIENT_NAME", "claude-code")
    assert not (Path(broker.BROKER_DIR) / owner_settings.SETTINGS_FILE).exists()

    route_res = broker.route_agent_task({
        "prompt": "Review without settings",
        "target_agent": "antigravity",
        "target_model": "neon",
        "effort": "xhigh",
        "surface": "cli",
        "task_kind": "review",
        "work_package_id": "WP-NO-CFG-1",
    })
    assert "labour_mix" not in route_res
    assert resolve_inputs[-1]["target_model"] == "neon"
    assert calls[-1][0] == "consult:antigravity"
    assert calls[-1][1]["target_model"] == "gemini-3.9-neon-xhigh"

    pending_res = broker.consult_decision({
        "project": "p", "topic": "t", "session_id": "s-no-cfg-eval",
        "work_package_id": "WP-NO-CFG-EVAL",
        "host": {"vendor": "claude", "model": "claude-opus-5-5"},
        "complexity": "bounded",
        "brief": _brief("No settings auto evaluator"),
    })
    assert pending_res["status"] == "pending"
    assert "decision_mix" not in pending_res
    assert queued_evals == ["gemini-3.9-neon-xhigh"]

    monkeypatch.setenv("AGENT_BROKER_DECISION_EVALUATOR_MODEL", "off")
    consult_res = broker.consult_decision({
        "project": "p", "topic": "t", "session_id": "s-no-cfg",
        "work_package_id": "WP-NO-CFG-2",
        "host": {"vendor": "claude", "model": "claude-opus-5-5"},
        "complexity": "bounded",
        "brief": _brief("No settings consult"),
    })
    assert consult_res["status"] == "complete"
    assert "decision_mix" not in consult_res
    assert calls[-1][0] == "consult:codex"
    assert calls[-1][1]["target_model"] == "gpt-6.2-astra"
    assert calls[-1][1]["effort"] == "high"
    assert not (Path(broker.BROKER_DIR) / labour_mix.DB_FILE).exists()


def test_schema1_settings_file_migrated_in_memory_and_honored(monkeypatch):
    _install_catalogs(monkeypatch)
    calls, resolve_inputs = _install_route_spies(monkeypatch)
    monkeypatch.delenv("AGENT_BROKER_DECISION_EVALUATOR_MODEL", raising=False)
    monkeypatch.setenv("AGENT_BROKER_CALLER", "claude-code")
    monkeypatch.setattr(broker, "_MCP_CLIENT_NAME", "claude-code")

    settings_path = Path(broker.BROKER_DIR) / owner_settings.SETTINGS_FILE
    settings_path.parent.mkdir(parents=True, exist_ok=True)
    v1_payload = {
        "schema": 1,
        "revision": 3,
        "labour_mix": {
            "enabled": True,
            "hosts": {
                "claude": [{"id": "cx-cheap", "agent": "codex", "policy": "cheap_read", "percent": 100}],
                "codex": [{"id": "hydro", "agent": "antigravity", "model": "hydrogen", "effort": "high", "role": "workhorse", "percent": 100}],
                "gemini": [{"id": "hydro", "agent": "antigravity", "model": "hydrogen", "effort": "high", "role": "workhorse", "percent": 100}],
            },
        },
        "review": {"model": "hydrogen", "effort": "high"},
        "decision": {"bounded_evaluator": "off", "architecture_evaluator": "auto", "fable": "never"},
        "expensive_models": {
            "neon": {"allowed": True, "weekly_cap": None},
            "carbon": {"allowed": True, "weekly_cap": None},
        },
    }
    settings_path.write_text(json.dumps(v1_payload), encoding="utf-8")

    # Migrated schema-1 codex cheap_read slot -> luna/low without model_policy.
    lab_res = broker.route_agent_task({
        "prompt": "Find symbols",
        "target_agent": "antigravity",
        "target_model": "hydrogen",
        "surface": "cli",
        "task_kind": "search",
        "work_package_id": "WP-V1-MIG-1",
    })
    assert calls[-1][0] == "consult:codex"
    assert calls[-1][1]["target_model"] == "gpt-6-luna"
    assert calls[-1][1]["effort"] == "low"
    assert lab_res["labour_mix"]["slot_id"] == "cx-cheap"

    # Migrated review -> hydrogen/high on review_mix.
    rev_res = broker.route_agent_task({
        "prompt": "Review v1 migrated",
        "target_agent": "antigravity",
        "target_model": "neon",
        "surface": "cli",
        "task_kind": "review",
        "work_package_id": "WP-V1-MIG-2",
    })
    assert resolve_inputs[-1]["target_model"] == "hydrogen"
    assert calls[-1][0] == "consult:antigravity"
    assert calls[-1][1]["target_model"] == "gemini-3.8-flash-high"
    assert calls[-1][1]["effort"] == "high"
    assert rev_res["labour_mix"]["lane"] == "review"

    # Migrated decision: bounded evaluator=off, fable=never.
    dec_res = broker.consult_decision({
        "project": "p", "topic": "t", "session_id": "s-v1-mig",
        "work_package_id": "WP-V1-MIG-3",
        "host": {"vendor": "claude", "model": "claude-opus-5-5"},
        "complexity": "bounded",
        "include_fable": True,
        "brief": _brief("V1 migrated decision"),
    })
    assert dec_res["status"] == "complete"
    assert dec_res["decision_mix"]["evaluator_slot"] == "off"
    assert any("decision.fable=never" in n for n in (dec_res.get("handoff_notices") or []))
    # Disk file remained untouched as schema 1 (migration happened in memory).
    assert json.loads(settings_path.read_text(encoding="utf-8"))["schema"] == 1


def test_claude_native_opus_and_fable_slots_and_reader_workhorse_unchanged(monkeypatch):
    _install_fail_all_dispatch(monkeypatch)
    monkeypatch.setenv("AGENT_BROKER_CALLER", "claude-code")

    # 1. Labour mix native opus -> assigned_native with native_model='opus' and spawn model note.
    rev = _save_schema2(
        labour_claude=[{"id": "nat-opus", "agent": "native", "model": "opus", "percent": 100}],
    )
    res_opus = broker.route_agent_task({
        "prompt": "Implement WP-NAT-OPUS",
        "target_agent": "antigravity",
        "target_model": "hydrogen",
        "surface": "cli",
        "task_kind": "implementation",
        "work_package_id": "WP-NAT-OPUS",
    })
    assert res_opus["status"] == "assigned_native"
    assert res_opus["outcome"] == "assigned_native"
    assert res_opus["role"] == "workhorse"
    assert res_opus["native_role"] == "economy-worker"
    assert res_opus["native_model"] == "opus"
    assert "model='opus'" in res_opus["note"]
    assert res_opus["flash_skip_line"] in res_opus["note"]

    # 2. Review mix native fable -> assigned_native with native_model='fable' and spawn model note.
    rev = _save_schema2(
        review_claude=[{"id": "rev-fable", "agent": "native", "model": "fable", "percent": 100}],
        expected_revision=rev["revision"],
    )
    res_fable = broker.route_agent_task({
        "prompt": "Review WP-NAT-FABLE",
        "target_agent": "antigravity",
        "target_model": "neon",
        "surface": "cli",
        "task_kind": "review",
        "work_package_id": "WP-NAT-FABLE",
    })
    assert res_fable["status"] == "assigned_native"
    assert res_fable["role"] == "workhorse"
    assert res_fable["native_role"] == "economy-worker"
    assert res_fable["native_model"] == "fable"
    assert "model='fable'" in res_fable["note"]
    assert res_fable["labour_mix"]["lane"] == "review"

    # 3. Native reader / workhorse slots (including review reader) keep today's result with no native_model.
    rev = _save_schema2(
        labour_claude=[{"id": "nat-wh", "agent": "native", "model": "workhorse", "percent": 100}],
        review_claude=[{"id": "rev-rd", "agent": "native", "role": "reader", "percent": 100}],
        expected_revision=rev["revision"],
    )
    res_wh = broker.route_agent_task({
        "prompt": "Implement plain workhorse",
        "target_agent": "antigravity",
        "target_model": "hydrogen",
        "surface": "cli",
        "task_kind": "implementation",
        "work_package_id": "WP-NAT-PLAIN-WH",
    })
    assert res_wh["status"] == "assigned_native"
    assert res_wh["role"] == "workhorse"
    assert res_wh["native_role"] == "economy-worker"
    assert "native_model" not in res_wh
    assert "model=" not in res_wh["note"]

    res_rd = broker.route_agent_task({
        "prompt": "Review plain reader",
        "target_agent": "antigravity",
        "target_model": "neon",
        "surface": "cli",
        "task_kind": "review",
        "work_package_id": "WP-NAT-PLAIN-RD",
    })
    assert res_rd["status"] == "assigned_native"
    assert res_rd["role"] == "reader"
    assert res_rd["native_role"] == "Explore"
    assert "native_model" not in res_rd
    assert res_rd["labour_mix"]["lane"] == "review"


def test_antigravity_slot_family_word_base_slug_and_suffixed_slug_resolution(monkeypatch):
    stub_catalog = [
        {"id": "gemini-3.8-flash-high", "display": "Gemini 3.8 Flash (High)", "source": "antigravity-cli", "aliases": []},
        {"id": "gemini-3.8-flash-medium", "display": "Gemini 3.8 Flash (Medium)", "source": "antigravity-cli", "aliases": []},
        {"id": "gemini-3.1-pro-high", "display": "Gemini 3.1 Pro (High)", "source": "antigravity-cli", "aliases": []},
        {"id": "gemini-3.1-pro-low", "display": "Gemini 3.1 Pro (Low)", "source": "antigravity-cli", "aliases": []},
        {"id": "gemini-4.2-argon-medium", "display": "Gemini 4.2 Argon (Medium)", "source": "antigravity-cli", "aliases": []},
        {"id": "gemini-3.9-neon-xhigh", "display": "Gemini 3.9 Neon (XHigh)", "source": "antigravity-cli", "aliases": []},
    ]
    monkeypatch.setattr(broker, "discover_antigravity_models", lambda *a, **k: list(stub_catalog))
    monkeypatch.setattr(
        broker,
        "list_agent_models",
        lambda *a, **k: {
            "catalogs": {
                "codex": {"models": list(CODEX_CATALOG)},
                "claude": {"models": list(CLAUDE_CATALOG)},
                "antigravity": {"models": list(stub_catalog)},
            }
        },
    )
    monkeypatch.setattr(broker, "discover_antigravity_cli", lambda _cfg: True)
    calls, resolve_inputs = _install_route_spies(monkeypatch)
    monkeypatch.setenv("AGENT_BROKER_CALLER", "claude-code")

    # 1. Family word other than hydrogen/neon/flash ('pro' / 'argon') resolves via _newest_live_gemini(word, effort).
    rev = _save_schema2(
        labour_claude=[
            {"id": "slot-argon", "agent": "antigravity", "model": "argon", "effort": "medium", "role": "workhorse", "percent": 100}
        ],
    )
    broker.route_agent_task({
        "prompt": "Check argon",
        "target_agent": "antigravity",
        "target_model": "hydrogen",
        "surface": "cli",
        "task_kind": "quick_check",
        "work_package_id": "WP-AG-FAM-1",
    })
    assert resolve_inputs[-1]["target_model"] == "gemini-4.2-argon-medium"
    assert calls[-1][1]["target_model"] == "gemini-4.2-argon-medium"

    # 2. Base slug without effort suffix resolves to '<base>-<effort>' when live, else base unchanged.
    rev = _save_schema2(
        labour_claude=[
            {"id": "slot-base-hit", "agent": "antigravity", "model": "gemini-3.1-pro", "effort": "low", "role": "workhorse", "percent": 100}
        ],
        expected_revision=rev["revision"],
    )
    broker.route_agent_task({
        "prompt": "Check base hit",
        "target_agent": "antigravity",
        "target_model": "hydrogen",
        "surface": "cli",
        "task_kind": "quick_check",
        "work_package_id": "WP-AG-BASE-HIT",
    })
    assert resolve_inputs[-1]["target_model"] == "gemini-3.1-pro-low"
    assert calls[-1][1]["target_model"] == "gemini-3.1-pro-low"

    rev = _save_schema2(
        labour_claude=[
            {"id": "slot-base-miss", "agent": "antigravity", "model": "gemini-3.1-pro", "effort": "medium", "role": "workhorse", "percent": 100}
        ],
        expected_revision=rev["revision"],
    )
    res_miss = broker.route_agent_task({
        "prompt": "Check base miss",
        "target_agent": "antigravity",
        "target_model": "hydrogen",
        "surface": "cli",
        "task_kind": "quick_check",
        "work_package_id": "WP-AG-BASE-MISS",
    })
    assert resolve_inputs[-1]["target_model"] == "gemini-3.1-pro-low"
    assert resolve_inputs[-1]["effort"] == "low"
    assert calls[-1][1]["target_model"] == "gemini-3.1-pro-low"
    assert calls[-1][1]["effort"] == "low"
    assert res_miss["labour_mix"]["effort_clamped_from"] == "medium"

    rev = _save_schema2(
        labour_claude=[
            {"id": "slot-base-unknown", "agent": "antigravity", "model": "gemini-9.9-unknown", "effort": "medium", "role": "workhorse", "percent": 100}
        ],
        expected_revision=rev["revision"],
    )
    broker.route_agent_task({
        "prompt": "Check unknown base",
        "target_agent": "antigravity",
        "target_model": "hydrogen",
        "surface": "cli",
        "task_kind": "quick_check",
        "work_package_id": "WP-AG-BASE-UNK",
    })
    assert resolve_inputs[-1]["target_model"] == "gemini-9.9-unknown"

    # 3. Suffixed slug passed unchanged.
    rev = _save_schema2(
        labour_claude=[
            {"id": "slot-suf", "agent": "antigravity", "model": "gemini-3.8-flash-medium", "effort": "medium", "role": "workhorse", "percent": 100}
        ],
        expected_revision=rev["revision"],
    )
    broker.route_agent_task({
        "prompt": "Check suffixed",
        "target_agent": "antigravity",
        "target_model": "hydrogen",
        "surface": "cli",
        "task_kind": "quick_check",
        "work_package_id": "WP-AG-SUF",
    })
    assert resolve_inputs[-1]["target_model"] == "gemini-3.8-flash-medium"

    # Existing hydrogen/neon/flash behaviour unchanged + pro family word + non-live base slug unchanged.
    assert broker._resolve_antigravity_slot_model("pro", "low") == "gemini-3.1-pro-low"
    assert broker._resolve_antigravity_slot_model("claude-sonnet-4-6", "high") == "claude-sonnet-4-6"
    assert broker._resolve_antigravity_slot_model("hydrogen", "high") == "hydrogen"
    assert broker._resolve_antigravity_slot_model("neon", "xhigh") == "neon"
    assert broker._resolve_antigravity_slot_model("flash", "medium") == "gemini-3.8-flash-medium"


def test_resolve_decision_family_model_passes_gpt_slugs_unchanged(monkeypatch):
    _install_catalogs(monkeypatch)
    assert broker._resolve_decision_family_model("codex", "gpt-5.4-mini") == "gpt-5.4-mini"
    assert broker._resolve_decision_family_model("codex", "GPT-6.2-Sol") == "GPT-6.2-Sol"
    assert broker._resolve_decision_family_model("codex", "astra") == "gpt-6.2-astra"
    assert broker._resolve_decision_family_model("codex", "sol") == "gpt-6.2-sol"

    # End-to-end consult_decision with gpt-5.4-mini evaluator & gpt-6.2-sol verdict preserves slugs.
    monkeypatch.setattr(broker, "_MCP_CLIENT_NAME", "claude-code")
    consult_calls: list[tuple[str, dict]] = []
    monkeypatch.setattr(
        broker,
        "consult",
        lambda agent, payload: consult_calls.append((agent, copy.deepcopy(payload)))
        or {
            "status": "completed",
            "response": '{"recommendation": "A"}' if payload.get("task_kind") == "consult" and payload.get("max_response_chars") == broker.DECISION_EVALUATOR_REVIEW_MAX_CHARS else "Verdict A",
            "effort": payload.get("effort"),
            "actual_effort": payload.get("effort"),
            "actual_model": payload.get("target_model"),
            "model_attested": True,
        },
    )
    _save_schema2(
        decision={
            "bounded": {
                "evaluators": [{"id": "gpt-ev", "agent": "codex", "model": "gpt-5.4-mini", "effort": "medium", "percent": 100}],
                "verdicts": [{"id": "gpt-ver", "agent": "codex", "model": "gpt-6.2-sol", "effort": "high", "percent": 100}],
            }
        },
    )
    dec_res = broker.consult_decision({
        "project": "p", "topic": "t", "session_id": "s-gpt-dec",
        "work_package_id": "WP-GPT-DEC",
        "host": {"vendor": "claude", "model": "claude-opus-5-5"},
        "complexity": "bounded",
        "brief": _brief("GPT decision slots"),
    })
    assert dec_res["status"] == "complete"
    assert consult_calls[0][1]["target_model"] == "gpt-5.4-mini"
    assert consult_calls[1][1]["target_model"] == "gpt-6.2-sol"


def test_routing_gate_mix_assigned_native_model_enforcement(monkeypatch):
    monkeypatch.setenv("AGENT_BROKER_NATIVE_FLASH_SKIP", "enforce")
    _install_fail_all_dispatch(monkeypatch)
    monkeypatch.setenv("AGENT_BROKER_CALLER", "claude-code")

    # 1. assigned_native with native_model='opus' records native_model and allows matching spawn outside consult window.
    rev = _save_schema2(
        labour_claude=[{"id": "nat-opus", "agent": "native", "model": "opus", "percent": 100}],
    )
    assigned = broker.route_agent_task({
        "prompt": "Implement WP-GATE-OPUS",
        "target_agent": "antigravity",
        "target_model": "hydrogen",
        "surface": "cli",
        "task_kind": "implementation",
        "work_package_id": "WP-GATE-OPUS",
    })
    session_id = "sess-mix-native-model"
    receipt = assigned["receipt"]
    skip_line = assigned["flash_skip_line"]

    routing_gate.post_tool_use({
        "session_id": session_id,
        "tool_name": "mcp__agent_switchboard__route_agent_task",
        "tool_input": {"target_agent": "antigravity", "work_package_id": "WP-GATE-OPUS"},
        "tool_response": json.dumps(assigned),
    })
    st = routing_gate._read_state(session_id)
    assert st["mix_assignments"][receipt]["native_model"] == "opus"

    # Verify native_model survives UserPromptSubmit turn reset.
    routing_gate.reset_turn_state(session_id)
    assert routing_gate._read_state(session_id)["mix_assignments"][receipt]["native_model"] == "opus"

    # Missing model -> denied and receipt remains unconsumed.
    missing = routing_gate.pre_tool_use({
        "session_id": session_id,
        "tool_name": "Agent",
        "tool_use_id": "tu-missing",
        "_switchboard_host": "claude",
        "tool_input": {
            "subagent_type": "economy-worker",
            "prompt": f"Implement\n{skip_line}",
        },
    })
    assert missing["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert "model='opus'" in missing["hookSpecificOutput"]["permissionDecisionReason"]
    assert routing_gate._read_state(session_id)["mix_assignments"][receipt]["consumed"] is False

    # Mismatched non-flagship and flagship models -> denied and receipt remains unconsumed.
    for tu_id, bad_model in (("tu-sonnet", "sonnet"), ("tu-fable", "fable")):
        wrong = routing_gate.pre_tool_use({
            "session_id": session_id,
            "tool_name": "Agent",
            "tool_use_id": tu_id,
            "_switchboard_host": "claude",
            "tool_input": {
                "subagent_type": "economy-worker",
                "model": bad_model,
                "prompt": f"Implement\n{skip_line}",
            },
        })
        assert wrong["hookSpecificOutput"]["permissionDecision"] == "deny"
        assert "model='opus'" in wrong["hookSpecificOutput"]["permissionDecisionReason"]
        assert routing_gate._read_state(session_id)["mix_assignments"][receipt]["consumed"] is False

    # Matching model (case-insensitive) outside consult window -> allowed once and consumes receipt.
    routing_gate._update_state(session_id, lambda s: s.__setitem__("direct_labour_since_relief", 4))
    allowed = routing_gate.pre_tool_use({
        "session_id": session_id,
        "tool_name": "Agent",
        "tool_use_id": "tu-ok-opus",
        "_switchboard_host": "claude",
        "tool_input": {
            "subagent_type": "economy-worker",
            "model": "OPUS",
            "prompt": f"Implement\n{skip_line}",
        },
    })
    assert allowed == {}
    st_mid = routing_gate._read_state(session_id)
    assert st_mid["mix_assignments"][receipt]["consumed"] is True
    assert st_mid["pending_native_relief"] is True

    # Second spawn reusing the consumed receipt -> denied (one spawn only).
    reused = routing_gate.pre_tool_use({
        "session_id": session_id,
        "tool_name": "Agent",
        "tool_use_id": "tu-reuse-opus",
        "_switchboard_host": "claude",
        "tool_input": {
            "subagent_type": "economy-worker",
            "model": "opus",
            "prompt": f"Implement again\n{skip_line}",
        },
    })
    assert reused["hookSpecificOutput"]["permissionDecision"] == "deny"

    # 2. Receipt WITHOUT native_model keeps today's behaviour: denies flagship model outside consult window.
    _save_schema2(
        labour_claude=[{"id": "nat-plain", "agent": "native", "role": "workhorse", "percent": 100}],
        expected_revision=rev["revision"],
    )
    plain = broker.route_agent_task({
        "prompt": "Implement WP-GATE-PLAIN",
        "target_agent": "antigravity",
        "target_model": "hydrogen",
        "surface": "cli",
        "task_kind": "implementation",
        "work_package_id": "WP-GATE-PLAIN",
    })
    plain_receipt = plain["receipt"]
    plain_skip = plain["flash_skip_line"]
    routing_gate.post_tool_use({
        "session_id": session_id,
        "tool_name": "mcp__agent_switchboard__route_agent_task",
        "tool_input": {"target_agent": "antigravity", "work_package_id": "WP-GATE-PLAIN"},
        "tool_response": json.dumps(plain),
    })
    assert "native_model" not in routing_gate._read_state(session_id)["mix_assignments"][plain_receipt]

    denied_flagship = routing_gate.pre_tool_use({
        "session_id": session_id,
        "tool_name": "Agent",
        "tool_use_id": "tu-plain-opus",
        "_switchboard_host": "claude",
        "tool_input": {
            "subagent_type": "economy-worker",
            "model": "opus",
            "prompt": f"Implement\n{plain_skip}",
        },
    })
    assert denied_flagship["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert "consult_decision" in denied_flagship["hookSpecificOutput"]["permissionDecisionReason"]
    assert routing_gate._read_state(session_id)["mix_assignments"][plain_receipt]["consumed"] is False


def test_same_vendor_codex_mix_dispatches_end_to_end_without_native_unavailable_reason(
    monkeypatch, tmp_path
):
    codex_models = [
        {
            "id": "gpt-6.2-astra",
            "display": "gpt-6.2-astra",
            "aliases": ["astra"],
            "source": "codex-debug",
            "default_reasoning_level": "high",
            "supported_reasoning_levels": [
                {"effort": "minimal"},
                {"effort": "low"},
                {"effort": "medium"},
                {"effort": "high"},
                {"effort": "xhigh"},
                {"effort": "max"},
            ],
        },
        {
            "id": "gpt-5.4",
            "display": "gpt-5.4",
            "aliases": [],
            "source": "codex-debug",
            "default_reasoning_level": "medium",
            "supported_reasoning_levels": [
                {"effort": "minimal"},
                {"effort": "low"},
                {"effort": "medium"},
                {"effort": "high"},
            ],
        },
    ]
    monkeypatch.setattr(broker, "discover_codex_models", lambda *a, **k: list(codex_models))
    monkeypatch.setattr(broker, "discover_antigravity_models", lambda *a, **k: list(ANTIGRAVITY_CATALOG))
    monkeypatch.setattr(
        broker,
        "list_agent_models",
        lambda *a, **k: {
            "catalogs": {
                "codex": {"models": list(codex_models)},
                "claude": {"models": list(CLAUDE_CATALOG)},
                "antigravity": {"models": list(ANTIGRAVITY_CATALOG)},
            }
        },
    )
    monkeypatch.setattr(broker, "discover_codex", lambda *_a, **_kw: "stub-codex")

    cli_commands: list[list[str]] = []
    seen_model_effort: list[tuple[str, str | None]] = []

    def fake_run_process(command, _cwd, _stdin_text, timeout=None):
        cli_commands.append(list(command))
        model_idx = command.index("--model") + 1
        actual_model = command[model_idx]
        eff_val = None
        for idx, tok in enumerate(command):
            if tok == "-c" and idx + 1 < len(command) and command[idx + 1].startswith("model_reasoning_effort="):
                eff_val = command[idx + 1].split("=", 1)[1]
                break
        seen_model_effort.append((actual_model, eff_val))
        stdout = "\n".join([
            json.dumps({"type": "thread.started", "thread_id": f"th-{len(cli_commands)}"}),
            json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": f"ok:{actual_model}"}}),
        ])
        return 0, stdout, ""

    rollout_file = tmp_path / "rollout.jsonl"
    rollout_file.write_text("{}\n", encoding="utf-8")
    monkeypatch.setattr(broker, "run_process", fake_run_process)
    monkeypatch.setattr(broker, "_codex_rollout_path_by_thread_id", lambda _tid: rollout_file)
    monkeypatch.setattr(
        broker,
        "_codex_turn_context_model_effort",
        lambda _path: seen_model_effort[-1],
    )
    monkeypatch.setattr(
        broker,
        "start_codex_request_worker",
        lambda rid: broker.run_codex_request_worker(rid),
    )

    monkeypatch.setenv("AGENT_BROKER_CALLER", "codex")
    monkeypatch.setattr(broker, "_MCP_CLIENT_NAME", "codex")

    rev = _save_schema2(
        labour_codex=[
            {"id": "cx-astra", "agent": "codex", "model": "astra", "effort": "high", "percent": 100}
        ],
        review_codex=[
            {"id": "cx-rev-gpt", "agent": "codex", "model": "gpt-5.4", "effort": "minimal", "percent": 100}
        ],
    )

    # 1. Labour mix on Codex host picking 'astra' dispatches via Codex CLI without native_unavailable_reason.
    lab_res = broker.route_agent_task({
        "project": str(tmp_path),
        "prompt": "Implement bounded module change",
        "target_agent": "antigravity",
        "target_model": "hydrogen",
        "surface": "cli",
        "task_kind": "implementation",
        "work_package_id": "WP-SAME-CX-LAB",
    })
    assert lab_res["route"] == "codex_cli"
    assert lab_res["surface"] == "cli"
    assert lab_res["status"] == "ok"
    assert lab_res["labour_mix"] == {
        "host": "codex",
        "slot_id": "cx-astra",
        "slot_percent": 100,
        "slot_reason": "labour mix slot cx-astra (100%) chosen by weighted rotation",
        "assignment_id": lab_res["labour_mix"]["assignment_id"],
        "revision": rev["revision"],
        "reused": False,
        "caller_effort": None,
        "slot_effort": "high",
        "effective_effort": "high",
    }
    assert len(cli_commands) == 1
    assert "--model" in cli_commands[-1]
    assert cli_commands[-1][cli_commands[-1].index("--model") + 1] == "gpt-6.2-astra"
    assert "model_reasoning_effort=high" in cli_commands[-1]

    # 2. Review mix on Codex host picking 'gpt-5.4' with effort='minimal' dispatches via Codex CLI.
    rev_res = broker.route_agent_task({
        "project": str(tmp_path),
        "prompt": "Review bounded diff",
        "target_agent": "antigravity",
        "target_model": "neon",
        "surface": "cli",
        "task_kind": "review",
        "work_package_id": "WP-SAME-CX-REV",
    })
    assert rev_res["route"] == "codex_cli"
    assert rev_res["surface"] == "cli"
    assert rev_res["status"] == "ok"
    assert rev_res["labour_mix"]["host"] == "codex"
    assert rev_res["labour_mix"]["lane"] == "review"
    assert rev_res["labour_mix"]["slot_id"] == "cx-rev-gpt"
    assert len(cli_commands) == 2
    assert cli_commands[-1][cli_commands[-1].index("--model") + 1] == "gpt-5.4"
    assert "model_reasoning_effort=minimal" in cli_commands[-1]

    # 3. Direct / non-mix same-vendor Codex calls STILL require native_unavailable_reason (token unforgeable).
    for bad_args in (
        {
            "project": str(tmp_path),
            "prompt": "Direct codex without mix",
            "target_agent": "codex",
            "target_model": "gpt-6.2-astra",
            "surface": "cli",
            "task_kind": "consult",
        },
        {
            "project": str(tmp_path),
            "prompt": "Owner named bypasses mix",
            "target_agent": "antigravity",
            "target_model": "hydrogen",
            "surface": "cli",
            "task_kind": "implementation",
            "owner_named_model": True,
            "_mix_internal_token": True,
        },
    ):
        if bad_args.get("owner_named_model"):
            bad_args["target_agent"] = "codex"
            bad_args["target_model"] = "gpt-5.4"
        with pytest.raises(ValueError, match="native_unavailable_reason"):
            broker.route_agent_task(bad_args)

    with pytest.raises(ValueError, match="native_unavailable_reason"):
        broker.consult("codex", {
            "project": str(tmp_path),
            "prompt": "Forged token",
            "target_model": "gpt-6.2-astra",
            "_mix_internal_token": True,
        })


def test_same_vendor_claude_mix_dispatches_end_to_end_without_native_unavailable_reason(
    monkeypatch, tmp_path
):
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
    monkeypatch.setattr(
        broker,
        "find_executable",
        lambda _cfg, key, _names: "stub-claude" if key == "claude_path" else None,
    )

    cli_commands: list[list[str]] = []

    def fake_run_process(command, _cwd, _stdin_text, timeout=None):
        cli_commands.append(list(command))
        model_idx = command.index("--model") + 1
        actual_model = command[model_idx]
        stdout = "\n".join([
            json.dumps({
                "type": "assistant",
                "message": {"model": actual_model, "content": [{"type": "text", "text": f"ok:{actual_model}"}]},
            }),
            json.dumps({"type": "result", "result": f"ok:{actual_model}"}),
        ])
        return 0, stdout, ""

    monkeypatch.setattr(broker, "run_process", fake_run_process)
    monkeypatch.setattr(
        broker,
        "start_claude_request_worker",
        lambda rid: broker.run_claude_request_worker(rid),
    )

    monkeypatch.setenv("AGENT_BROKER_CALLER", "claude-code")
    monkeypatch.setattr(broker, "_MCP_CLIENT_NAME", "claude-code")

    rev = _save_schema2(
        labour_claude=[
            {"id": "cl-opus", "agent": "claude", "model": "opus", "effort": "high", "percent": 100}
        ],
        review_claude=[
            {"id": "cl-fable", "agent": "claude", "model": "fable", "effort": "xhigh", "percent": 100}
        ],
    )

    # 1. Labour mix on Claude host picking 'opus' dispatches via Claude CLI without native_unavailable_reason.
    lab_res = broker.route_agent_task({
        "project": str(tmp_path),
        "prompt": "Implement bounded module change",
        "target_agent": "antigravity",
        "target_model": "hydrogen",
        "surface": "cli",
        "task_kind": "implementation",
        "work_package_id": "WP-SAME-CL-LAB",
    })
    assert lab_res["route"] == "claude_code"
    assert lab_res["surface"] == "cli"
    assert lab_res["status"] == "ok"
    assert lab_res["labour_mix"] == {
        "host": "claude",
        "slot_id": "cl-opus",
        "slot_percent": 100,
        "slot_reason": "labour mix slot cl-opus (100%) chosen by weighted rotation",
        "assignment_id": lab_res["labour_mix"]["assignment_id"],
        "revision": rev["revision"],
        "reused": False,
        "caller_effort": None,
        "slot_effort": "high",
        "effective_effort": "high",
    }
    assert len(cli_commands) == 1
    assert cli_commands[-1][cli_commands[-1].index("--model") + 1] == "claude-opus-5-5"
    assert cli_commands[-1][cli_commands[-1].index("--effort") + 1] == "high"

    # 2a. With the opt-in on, a read-only review on a same-vendor slot is handed to a native subagent,
    # no nested CLI call.
    monkeypatch.setenv("AGENT_BROKER_SAME_VENDOR_NATIVE", "1")
    nat_res = broker.route_agent_task({
        "project": str(tmp_path),
        "prompt": "Review bounded change",
        "target_agent": "antigravity",
        "target_model": "neon",
        "surface": "cli",
        "task_kind": "review",
        "work_package_id": "WP-SAME-CL-REV-NAT",
    })
    assert nat_res["status"] == "assigned_native"
    assert nat_res["outcome"] == "assigned_native"
    assert nat_res["role"] == "reader"
    assert nat_res["native_role"] == "Explore"
    assert nat_res["native_model"] == "fable"
    assert nat_res["native_effort"] == "xhigh"
    assert nat_res["receipt"].startswith("mix:")
    assert len(cli_commands) == 1

    # 2. With the same-vendor native path off, review mix on Claude host picking 'fable'
    # dispatches via Claude CLI without native_unavailable_reason.
    monkeypatch.setenv("AGENT_BROKER_SAME_VENDOR_NATIVE", "0")
    rev_res = broker.route_agent_task({
        "project": str(tmp_path),
        "prompt": "Review bounded change",
        "target_agent": "antigravity",
        "target_model": "neon",
        "surface": "cli",
        "task_kind": "review",
        "work_package_id": "WP-SAME-CL-REV",
    })
    assert rev_res["route"] == "claude_code"
    assert rev_res["surface"] == "cli"
    assert rev_res["status"] == "ok"
    assert rev_res["labour_mix"]["host"] == "claude"
    assert rev_res["labour_mix"]["lane"] == "review"
    assert rev_res["labour_mix"]["slot_id"] == "cl-fable"
    assert len(cli_commands) == 2
    assert cli_commands[-1][cli_commands[-1].index("--model") + 1] == "claude-fable-5-2"
    assert cli_commands[-1][cli_commands[-1].index("--effort") + 1] == "xhigh"

    # 3. Direct / non-mix same-vendor Claude calls STILL require native_unavailable_reason.
    with pytest.raises(ValueError, match="native_unavailable_reason"):
        broker.route_agent_task({
            "project": str(tmp_path),
            "prompt": "Direct claude without mix",
            "target_agent": "claude",
            "target_model": "opus",
            "surface": "cli",
            "task_kind": "consult",
        })
    with pytest.raises(ValueError, match="native_unavailable_reason"):
        broker.consult("claude", {
            "project": str(tmp_path),
            "prompt": "Forged token",
            "target_model": "opus",
            "_mix_internal_token": True,
        })


def test_antigravity_slot_effort_clamping_and_metadata(monkeypatch):
    stub_catalog = [
        {"id": "gemini-3.8-flash-medium", "display": "Gemini 3.8 Flash (Medium)", "source": "antigravity-cli", "aliases": []},
        {"id": "gemini-3.8-flash-high", "display": "Gemini 3.8 Flash (High)", "source": "antigravity-cli", "aliases": []},
        {"id": "gemini-3.1-pro-low", "display": "Gemini 3.1 Pro (Low)", "source": "antigravity-cli", "aliases": []},
        {"id": "gemini-3.1-pro-high", "display": "Gemini 3.1 Pro (High)", "source": "antigravity-cli", "aliases": []},
        {"id": "gemini-4.2-argon-medium", "display": "Gemini 4.2 Argon (Medium)", "source": "antigravity-cli", "aliases": []},
        {"id": "gemini-4.2-argon-high", "display": "Gemini 4.2 Argon (High)", "source": "antigravity-cli", "aliases": []},
    ]
    monkeypatch.setattr(broker, "discover_antigravity_models", lambda *a, **k: list(stub_catalog))
    monkeypatch.setattr(
        broker,
        "list_agent_models",
        lambda *a, **k: {
            "catalogs": {
                "codex": {"models": list(CODEX_CATALOG)},
                "claude": {"models": list(CLAUDE_CATALOG)},
                "antigravity": {"models": list(stub_catalog)},
            }
        },
    )
    monkeypatch.setattr(broker, "discover_antigravity_cli", lambda _cfg: True)
    calls, resolve_inputs = _install_route_spies(monkeypatch)
    monkeypatch.setenv("AGENT_BROKER_CALLER", "claude-code")

    # 1. Base slug requesting 'max' when only [low, high] are live -> highest live below ('high').
    rev = _save_schema2(
        labour_claude=[
            {"id": "pro-max", "agent": "antigravity", "model": "gemini-3.1-pro", "effort": "max", "role": "workhorse", "percent": 100}
        ],
    )
    res_max = broker.route_agent_task({
        "prompt": "Clamp pro max",
        "target_agent": "antigravity",
        "target_model": "hydrogen",
        "surface": "cli",
        "task_kind": "quick_check",
        "work_package_id": "WP-CLAMP-AG-1",
    })
    assert resolve_inputs[-1]["target_model"] == "gemini-3.1-pro-high"
    assert calls[-1][1]["target_model"] == "gemini-3.1-pro-high"
    assert calls[-1][1]["effort"] == "high"
    assert res_max["labour_mix"]["effort_clamped_from"] == "max"

    # 2. No live tier below requested -> lowest live tier ('low' on argon [medium, high] -> 'medium').
    rev = _save_schema2(
        labour_claude=[
            {"id": "argon-low", "agent": "antigravity", "model": "gemini-4.2-argon", "effort": "low", "role": "workhorse", "percent": 100}
        ],
        expected_revision=rev["revision"],
    )
    res_low = broker.route_agent_task({
        "prompt": "Clamp argon low",
        "target_agent": "antigravity",
        "target_model": "hydrogen",
        "surface": "cli",
        "task_kind": "quick_check",
        "work_package_id": "WP-CLAMP-AG-2",
    })
    assert resolve_inputs[-1]["target_model"] == "gemini-4.2-argon-medium"
    assert calls[-1][1]["target_model"] == "gemini-4.2-argon-medium"
    assert calls[-1][1]["effort"] == "medium"
    assert res_low["labour_mix"]["effort_clamped_from"] == "low"

    # 3. Bare family word 'flash' with 'low' (only [medium, high] live) -> lowest live ('medium').
    rev = _save_schema2(
        labour_claude=[
            {"id": "flash-low", "agent": "antigravity", "model": "flash", "effort": "low", "role": "workhorse", "percent": 100}
        ],
        expected_revision=rev["revision"],
    )
    res_flash_low = broker.route_agent_task({
        "prompt": "Clamp flash low",
        "target_agent": "antigravity",
        "target_model": "hydrogen",
        "surface": "cli",
        "task_kind": "quick_check",
        "work_package_id": "WP-CLAMP-AG-3",
    })
    assert calls[-1][1]["target_model"] == "gemini-3.8-flash-medium"
    assert calls[-1][1]["effort"] == "medium"
    assert res_flash_low["labour_mix"]["effort_clamped_from"] == "low"

    # 4. Exact live match -> no clamp metadata recorded.
    _save_schema2(
        labour_claude=[
            {"id": "pro-low", "agent": "antigravity", "model": "gemini-3.1-pro", "effort": "low", "role": "workhorse", "percent": 100}
        ],
        expected_revision=rev["revision"],
    )
    res_exact = broker.route_agent_task({
        "prompt": "Exact pro low",
        "target_agent": "antigravity",
        "target_model": "hydrogen",
        "surface": "cli",
        "task_kind": "quick_check",
        "work_package_id": "WP-CLAMP-AG-4",
    })
    assert calls[-1][1]["target_model"] == "gemini-3.1-pro-low"
    assert calls[-1][1]["effort"] == "low"
    assert "effort_clamped_from" not in res_exact["labour_mix"]


def test_codex_slot_effort_clamping_and_metadata(monkeypatch):
    stub_codex = [
        {
            "id": "gpt-6.2-astra",
            "display": "gpt-6.2-astra",
            "aliases": ["astra"],
            "source": "codex-debug",
            "default_reasoning_level": "high",
            "supported_reasoning_levels": [
                {"effort": "low"},
                {"effort": "medium"},
                {"effort": "high"},
                {"effort": "xhigh"},
            ],
        },
        {
            "id": "gpt-5.4",
            "display": "gpt-5.4",
            "aliases": [],
            "source": "codex-debug",
            "default_reasoning_level": "medium",
            "supported_reasoning_levels": [
                {"effort": "low"},
                {"effort": "high"},
            ],
        },
        {
            "id": "gpt-6.2-sol",
            "display": "gpt-6.2-sol",
            "aliases": ["sol"],
            "source": "codex-debug",
        },
    ]
    monkeypatch.setattr(broker, "discover_codex_models", lambda *a, **k: list(stub_codex))
    monkeypatch.setattr(broker, "discover_antigravity_models", lambda *a, **k: list(ANTIGRAVITY_CATALOG))
    monkeypatch.setattr(
        broker,
        "list_agent_models",
        lambda *a, **k: {
            "catalogs": {
                "codex": {"models": list(stub_codex)},
                "claude": {"models": list(CLAUDE_CATALOG)},
                "antigravity": {"models": list(ANTIGRAVITY_CATALOG)},
            }
        },
    )
    calls, _resolve_inputs = _install_route_spies(monkeypatch)
    monkeypatch.setenv("AGENT_BROKER_CALLER", "codex")

    # 1. 'max' excluded by [low, medium, high, xhigh] -> highest supported below max ('xhigh').
    rev = _save_schema2(
        labour_codex=[
            {"id": "cx-max", "agent": "codex", "model": "astra", "effort": "max", "percent": 100}
        ],
    )
    res_max = broker.route_agent_task({
        "prompt": "Codex clamp max",
        "target_agent": "antigravity",
        "target_model": "hydrogen",
        "surface": "cli",
        "task_kind": "implementation",
        "work_package_id": "WP-CLAMP-CX-1",
    })
    assert calls[-1][0] == "consult:codex"
    assert calls[-1][1]["target_model"] == "gpt-6.2-astra"
    assert calls[-1][1]["effort"] == "xhigh"
    assert res_max["model_resolution"]["effort"] == "xhigh"
    assert res_max["labour_mix"]["effort_clamped_from"] == "max"

    # 2. 'minimal' excluded by [low, medium, high, xhigh] with nothing below -> model default ('high').
    rev = _save_schema2(
        labour_codex=[
            {"id": "cx-min", "agent": "codex", "model": "gpt-6.2-astra", "effort": "minimal", "percent": 100}
        ],
        expected_revision=rev["revision"],
    )
    res_min = broker.route_agent_task({
        "prompt": "Codex clamp minimal",
        "target_agent": "antigravity",
        "target_model": "hydrogen",
        "surface": "cli",
        "task_kind": "research",
        "research_questions": ["Check minimal"],
        "work_package_id": "WP-CLAMP-CX-2",
    })
    assert calls[-1][1]["target_model"] == "gpt-6.2-astra"
    assert calls[-1][1]["effort"] == "high"
    assert res_min["labour_mix"]["effort_clamped_from"] == "minimal"

    # 3. 'medium' excluded on gpt-5.4 [low, high] -> highest below medium ('low').
    rev = _save_schema2(
        review_codex=[
            {"id": "cx-54", "agent": "codex", "model": "gpt-5.4", "effort": "medium", "percent": 100}
        ],
        expected_revision=rev["revision"],
    )
    res_med = broker.route_agent_task({
        "prompt": "Codex clamp medium",
        "target_agent": "antigravity",
        "target_model": "neon",
        "surface": "cli",
        "task_kind": "review",
        "work_package_id": "WP-CLAMP-CX-3",
    })
    assert calls[-1][1]["target_model"] == "gpt-5.4"
    assert calls[-1][1]["effort"] == "low"
    assert res_med["labour_mix"]["lane"] == "review"
    assert res_med["labour_mix"]["effort_clamped_from"] == "medium"

    # 4. Supported level -> no clamp metadata.
    rev = _save_schema2(
        labour_codex=[
            {"id": "cx-ok", "agent": "codex", "model": "astra", "effort": "medium", "percent": 100}
        ],
        expected_revision=rev["revision"],
    )
    res_ok = broker.route_agent_task({
        "prompt": "Codex supported effort",
        "target_agent": "antigravity",
        "target_model": "hydrogen",
        "surface": "cli",
        "task_kind": "implementation",
        "work_package_id": "WP-CLAMP-CX-4",
    })
    assert calls[-1][1]["target_model"] == "gpt-6.2-astra"
    assert calls[-1][1]["effort"] == "medium"
    assert "effort_clamped_from" not in res_ok["labour_mix"]

    # 5. Absent supported_reasoning_levels metadata -> skips clamping cleanly.
    rev = _save_schema2(
        labour_codex=[
            {"id": "cx-nometa", "agent": "codex", "model": "gpt-6.2-sol", "effort": "minimal", "percent": 100}
        ],
        expected_revision=rev["revision"],
    )
    res_nometa = broker.route_agent_task({
        "prompt": "Codex no metadata",
        "target_agent": "antigravity",
        "target_model": "hydrogen",
        "surface": "cli",
        "task_kind": "research",
        "research_questions": ["Check no meta"],
        "work_package_id": "WP-CLAMP-CX-5",
    })
    assert calls[-1][1]["target_model"] == "gpt-6.2-sol"
    assert calls[-1][1]["effort"] == "minimal"
    assert "effort_clamped_from" not in res_nometa["labour_mix"]

    # 6. Null/absent effort on slot with restricted model never sends unsupported 'max'.
    _save_schema2(
        labour_codex=[
            {"id": "cx-null", "agent": "codex", "model": "gpt-5.4", "effort": None, "percent": 100}
        ],
        expected_revision=rev["revision"],
    )
    res_null = broker.route_agent_task({
        "prompt": "Codex null effort",
        "target_agent": "antigravity",
        "target_model": "hydrogen",
        "surface": "cli",
        "task_kind": "implementation",
        "work_package_id": "WP-CLAMP-CX-6",
    })
    assert calls[-1][1]["target_model"] == "gpt-5.4"
    assert calls[-1][1]["effort"] == "high"
    assert "effort_clamped_from" not in res_null["labour_mix"]


def test_native_slot_effort_in_assigned_native_and_null_absent_unchanged(monkeypatch):
    _install_fail_all_dispatch(monkeypatch)

    # 1. Claude labour native workhorse with effort='xhigh' (no native_model).
    monkeypatch.setenv("AGENT_BROKER_CALLER", "claude-code")
    rev = _save_schema2(
        labour_claude=[{"id": "nat-wh-xh", "agent": "native", "role": "workhorse", "effort": "xhigh", "percent": 100}],
    )
    res_cl_wh = broker.route_agent_task({
        "prompt": "Implement WP-NAT-EFF-1",
        "target_agent": "antigravity",
        "target_model": "hydrogen",
        "surface": "cli",
        "task_kind": "implementation",
        "work_package_id": "WP-NAT-EFF-1",
    })
    assert res_cl_wh["status"] == "assigned_native"
    assert res_cl_wh["native_effort"] == "xhigh"
    assert "native_model" not in res_cl_wh
    assert "effort='xhigh'" in res_cl_wh["note"]
    assert "Claude Agent tool 'effort' parameter" in res_cl_wh["note"]
    assert res_cl_wh["flash_skip_line"] in res_cl_wh["note"]

    # 2. Claude review native opus with effort='high'.
    rev = _save_schema2(
        review_claude=[{"id": "rev-opus-hi", "agent": "native", "model": "opus", "effort": "high", "percent": 100}],
        expected_revision=rev["revision"],
    )
    res_cl_opus = broker.route_agent_task({
        "prompt": "Review WP-NAT-EFF-2",
        "target_agent": "antigravity",
        "target_model": "neon",
        "surface": "cli",
        "task_kind": "review",
        "work_package_id": "WP-NAT-EFF-2",
    })
    assert res_cl_opus["native_model"] == "opus"
    assert res_cl_opus["native_effort"] == "high"
    assert "model='opus'" in res_cl_opus["note"]
    assert "effort='high'" in res_cl_opus["note"]
    assert "Claude Agent tool 'effort' parameter" in res_cl_opus["note"]
    assert res_cl_opus["labour_mix"]["lane"] == "review"

    # 3. Codex labour native workhorse with effort='xhigh' mentions Codex reasoning effort.
    monkeypatch.setenv("AGENT_BROKER_CALLER", "codex")
    rev = _save_schema2(
        labour_codex=[{"id": "cx-nat-xh", "agent": "native", "role": "workhorse", "effort": "xhigh", "percent": 100}],
        expected_revision=rev["revision"],
    )
    res_cx = broker.route_agent_task({
        "prompt": "Implement WP-NAT-EFF-3",
        "target_agent": "antigravity",
        "target_model": "hydrogen",
        "surface": "cli",
        "task_kind": "implementation",
        "work_package_id": "WP-NAT-EFF-3",
    })
    assert res_cx["native_role"] == "worker"
    assert res_cx["native_effort"] == "xhigh"
    assert "native_model" not in res_cx
    assert "reasoning effort='xhigh'" in res_cx["note"]

    # 4. Null/absent slot effort omits native_effort and leaves today's note unchanged.
    monkeypatch.setenv("AGENT_BROKER_CALLER", "claude-code")
    rev = _save_schema2(
        labour_claude=[{"id": "nat-null", "agent": "native", "role": "workhorse", "effort": None, "percent": 100}],
        expected_revision=rev["revision"],
    )
    res_null = broker.route_agent_task({
        "prompt": "Implement WP-NAT-EFF-NULL",
        "target_agent": "antigravity",
        "target_model": "hydrogen",
        "surface": "cli",
        "task_kind": "implementation",
        "work_package_id": "WP-NAT-EFF-NULL",
    })
    assert "native_effort" not in res_null
    assert res_null["note"] == (
        "Labour mix assigned this package to native subagent 'economy-worker' (role=workhorse). "
        f"Spawn 'economy-worker' directly with '{res_null['flash_skip_line']}' on its own prompt line, "
        "and do not resend this package to Hydrogen."
    )

    monkeypatch.setenv("AGENT_BROKER_CALLER", "codex")
    _save_schema2(
        labour_codex=[{"id": "cx-nat-abs", "agent": "native", "role": "reader", "percent": 100}],
        expected_revision=rev["revision"],
    )
    res_abs = broker.route_agent_task({
        "prompt": "Read WP-NAT-EFF-ABS",
        "target_agent": "antigravity",
        "target_model": "hydrogen",
        "surface": "cli",
        "task_kind": "research",
        "research_questions": ["Check absent effort"],
        "work_package_id": "WP-NAT-EFF-ABS",
    })
    assert "native_effort" not in res_abs
    assert res_abs["note"] == (
        "Labour mix assigned this package to native subagent 'explorer' (role=reader). "
        f"Spawn 'explorer' directly with '{res_abs['flash_skip_line']}' on its own prompt line, "
        "and do not resend this package to Hydrogen."
    )

    direct = broker._build_assigned_native_result(
        "codex",
        {"assignment_id": "0" * 32, "slot_id": "s1", "role": "workhorse", "revision": 1, "reused": False},
        "WP-DIRECT",
        native_effort="medium",
    )
    assert direct["native_effort"] == "medium"
    assert "reasoning effort='medium'" in direct["note"]
    direct_none = broker._build_assigned_native_result(
        "codex",
        {"assignment_id": "1" * 32, "slot_id": "s1", "role": "workhorse", "revision": 1, "reused": False},
        "WP-DIRECT-NONE",
        native_effort=None,
    )
    assert "native_effort" not in direct_none


def test_routing_gate_mix_assigned_native_effort_end_to_end(monkeypatch):
    monkeypatch.setenv("AGENT_BROKER_NATIVE_FLASH_SKIP", "enforce")
    _install_fail_all_dispatch(monkeypatch)
    monkeypatch.setenv("AGENT_BROKER_CALLER", "claude-code")

    rev = _save_schema2(
        labour_claude=[{"id": "nat-opus-xh", "agent": "native", "model": "opus", "effort": "xhigh", "percent": 100}],
    )
    assigned = broker.route_agent_task({
        "prompt": "Implement WP-GATE-EFF",
        "target_agent": "antigravity",
        "target_model": "hydrogen",
        "surface": "cli",
        "task_kind": "implementation",
        "work_package_id": "WP-GATE-EFF",
    })
    session_id = "sess-mix-native-effort"
    receipt = assigned["receipt"]
    skip_line = assigned["flash_skip_line"]

    routing_gate.post_tool_use({
        "session_id": session_id,
        "tool_name": "mcp__agent_switchboard__route_agent_task",
        "tool_input": {"target_agent": "antigravity", "work_package_id": "WP-GATE-EFF"},
        "tool_response": json.dumps(assigned),
    })
    assert routing_gate._read_state(session_id)["mix_assignments"][receipt]["native_effort"] == "xhigh"
    routing_gate.reset_turn_state(session_id)
    assert routing_gate._read_state(session_id)["mix_assignments"][receipt]["native_effort"] == "xhigh"

    # Missing effort on Claude Agent -> denied naming expected effort, receipt stays unconsumed.
    missing_eff = routing_gate.pre_tool_use({
        "session_id": session_id,
        "tool_name": "Agent",
        "tool_use_id": "tu-eff-missing",
        "_switchboard_host": "claude",
        "tool_input": {
            "subagent_type": "economy-worker",
            "model": "opus",
            "prompt": f"Implement\n{skip_line}",
        },
    })
    assert missing_eff["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert "xhigh" in missing_eff["hookSpecificOutput"]["permissionDecisionReason"]
    assert routing_gate._read_state(session_id)["mix_assignments"][receipt]["consumed"] is False

    # Different effort on Claude Task -> denied naming expected effort.
    wrong_eff = routing_gate.pre_tool_use({
        "session_id": session_id,
        "tool_name": "Task",
        "tool_use_id": "tu-eff-wrong",
        "_switchboard_host": "claude",
        "tool_input": {
            "subagent_type": "economy-worker",
            "model": "opus",
            "effort": "high",
            "prompt": f"Implement\n{skip_line}",
        },
    })
    assert wrong_eff["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert "xhigh" in wrong_eff["hookSpecificOutput"]["permissionDecisionReason"]
    assert routing_gate._read_state(session_id)["mix_assignments"][receipt]["consumed"] is False

    # Matching effort -> allowed and consumes receipt.
    ok_eff = routing_gate.pre_tool_use({
        "session_id": session_id,
        "tool_name": "Agent",
        "tool_use_id": "tu-eff-ok",
        "_switchboard_host": "claude",
        "tool_input": {
            "subagent_type": "economy-worker",
            "model": "opus",
            "effort": "xhigh",
            "prompt": f"Implement\n{skip_line}",
        },
    })
    assert ok_eff == {}
    assert routing_gate._read_state(session_id)["mix_assignments"][receipt]["consumed"] is True

    # Codex native slot with effort='xhigh' is recorded, but Codex spawn_agent is NOT effort-checked.
    monkeypatch.setenv("AGENT_BROKER_CALLER", "codex")
    _save_schema2(
        labour_codex=[{"id": "cx-nat-eff", "agent": "native", "role": "workhorse", "effort": "xhigh", "percent": 100}],
        expected_revision=rev["revision"],
    )
    cx_assigned = broker.route_agent_task({
        "prompt": "Implement WP-GATE-CX-EFF",
        "target_agent": "antigravity",
        "target_model": "hydrogen",
        "surface": "cli",
        "task_kind": "implementation",
        "work_package_id": "WP-GATE-CX-EFF",
    })
    cx_receipt = cx_assigned["receipt"]
    cx_skip = cx_assigned["flash_skip_line"]
    routing_gate.post_tool_use({
        "session_id": session_id,
        "tool_name": "mcp__agent_switchboard__route_agent_task",
        "tool_input": {"target_agent": "antigravity", "work_package_id": "WP-GATE-CX-EFF"},
        "tool_response": json.dumps(cx_assigned),
    })
    assert routing_gate._read_state(session_id)["mix_assignments"][cx_receipt]["native_effort"] == "xhigh"
    cx_allow = routing_gate.pre_tool_use({
        "session_id": session_id,
        "tool_name": "collaborationspawn_agent",
        "tool_use_id": "tu-cx-eff-ok",
        "_switchboard_host": "codex",
        "tool_input": {
            "agent_type": "worker",
            "message": f"Implement WP-GATE-CX-EFF\n{cx_skip}",
        },
    })
    assert cx_allow == {}
    assert routing_gate._read_state(session_id)["mix_assignments"][cx_receipt]["consumed"] is True


def test_fable_ask_mode_dashboard_settings_and_env(monkeypatch):
    _install_catalogs(monkeypatch)
    monkeypatch.delenv("AGENT_BROKER_DECISION_EVALUATOR_MODEL", raising=False)
    monkeypatch.setattr(broker, "_MCP_CLIENT_NAME", "claude-code")

    # 1. Dashboard settings decision.fable='ask' beats env AGENT_BROKER_FABLE_MODE='on_request'.
    cfg = owner_settings.default_settings()
    cfg["decision"]["fable"] = "ask"
    cfg["decision"]["bounded"]["evaluators"] = [{"id": "off", "agent": "off", "percent": 100}]
    monkeypatch.setattr(owner_settings, "load", lambda *_a, **_kw: copy.deepcopy(cfg))
    assert broker._decision_fable_mode(cfg) == "ask"

    orig_assign = labour_mix.assign
    orig_consult = broker.consult
    orig_queue_eval = broker.queue_decision_evaluator
    orig_queue_flash = broker.queue_flash_request
    orig_queue_agy = broker.queue_antigravity_request
    orig_queue_cx = broker.queue_codex_request
    orig_queue_cl = broker.queue_claude_request

    _install_fail_all_dispatch(monkeypatch)
    monkeypatch.setattr(
        labour_mix,
        "assign",
        lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("assign should not be called before owner choice")),
    )
    res_ask = broker.consult_decision({
        "project": "p",
        "topic": "t",
        "session_id": "s-fable-ask-1",
        "work_package_id": "WP-FABLE-ASK-1",
        "host": {"vendor": "claude", "model": "claude-opus-5-5"},
        "complexity": "bounded",
        "brief": _brief("Ask owner about Fable"),
    })
    assert res_ask["status"] == "needs_owner_choice"
    assert res_ask["question"] == "Include Fable (premium, answer under 250 words) in this decision?"
    assert "\n" not in res_ask["question"]
    inst_lower = res_ask["instructions"].lower()
    assert "ask the owner" in inst_lower
    assert "consult_decision" in inst_lower
    assert "include_fable true or false" in inst_lower
    assert "unattended" in inst_lower
    assert "false" in inst_lower

    # Restore normal labour_mix.assign and dispatchers, then mock consult for include_fable=False / True.
    monkeypatch.setattr(labour_mix, "assign", orig_assign)
    monkeypatch.setattr(broker, "consult", orig_consult)
    monkeypatch.setattr(broker, "queue_decision_evaluator", orig_queue_eval)
    monkeypatch.setattr(broker, "queue_flash_request", orig_queue_flash)
    monkeypatch.setattr(broker, "queue_antigravity_request", orig_queue_agy)
    monkeypatch.setattr(broker, "queue_codex_request", orig_queue_cx)
    monkeypatch.setattr(broker, "queue_claude_request", orig_queue_cl)

    consult_calls: list[tuple[str, dict]] = []
    monkeypatch.setattr(
        broker,
        "consult",
        lambda agent, payload: consult_calls.append((agent, copy.deepcopy(payload)))
        or {
            "status": "completed",
            "response": "Verdict A",
            "effort": payload.get("effort"),
            "actual_effort": payload.get("effort"),
            "actual_model": payload.get("target_model"),
            "model_attested": True,
        },
    )

    # include_fable=False runs without Fable (only Astra via codex).
    res_false = broker.consult_decision({
        "project": "p",
        "topic": "t",
        "session_id": "s-fable-ask-1",
        "work_package_id": "WP-FABLE-ASK-1",
        "host": {"vendor": "claude", "model": "claude-opus-5-5"},
        "complexity": "bounded",
        "include_fable": False,
        "brief": _brief("Ask owner about Fable"),
    })
    assert res_false["status"] == "complete"
    assert [a for a, _ in consult_calls] == ["codex"]
    assert res_false["decision_mix"]["reused"] is False

    # include_fable=True lets Fable join exactly as on_request does today.
    consult_calls.clear()
    res_true = broker.consult_decision({
        "project": "p",
        "topic": "t",
        "session_id": "s-fable-ask-2",
        "work_package_id": "WP-FABLE-ASK-2",
        "host": {"vendor": "claude", "model": "claude-opus-5-5"},
        "complexity": "bounded",
        "include_fable": True,
        "brief": _brief("Ask owner yes to Fable"),
    })
    assert res_true["status"] == "needs_native_consultation"
    assert res_true["native_request"]["family"] == "claude"
    assert res_true["native_request"]["model"] == "fable"
    assert res_true["native_request"]["effort"] == "high"
    assert "under 250 words" in res_true["native_request"]["adviser_instructions"]
    assert "include_fable=true" in res_true["native_request"]["instruction"]
    assert consult_calls == []

    # 2. AGENT_BROKER_FABLE_MODE='ask' with no owner_settings file.
    monkeypatch.setattr(owner_settings, "load", lambda *_a, **_kw: None)
    monkeypatch.setattr(broker, "_MCP_CLIENT_NAME", "gemini")
    monkeypatch.setenv("AGENT_BROKER_FABLE_MODE", "ask")
    monkeypatch.setenv("AGENT_BROKER_DECISION_EVALUATOR_MODEL", "off")
    assert broker._decision_fable_mode() == "ask"

    _install_fail_all_dispatch(monkeypatch)
    env_ask = broker.consult_decision({
        "project": "p",
        "topic": "t",
        "session_id": "s-fable-ask-env",
        "work_package_id": "WP-FABLE-ASK-ENV",
        "host": {"vendor": "gemini", "model": "gemini-3.8-flash-high"},
        "complexity": "bounded",
        "brief": _brief("Env ask mode"),
    })
    assert env_ask["status"] == "needs_owner_choice"
    assert env_ask["question"] == "Include Fable (premium, answer under 250 words) in this decision?"

    env_consult_calls: list[tuple[str, dict]] = []
    monkeypatch.setattr(
        broker,
        "consult",
        lambda agent, payload: env_consult_calls.append((agent, copy.deepcopy(payload)))
        or {
            "status": "completed",
            "response": "Decision advice",
            "effort": payload.get("effort"),
            "actual_effort": payload.get("effort"),
            "actual_model": payload.get("target_model"),
            "model_attested": True,
        },
    )
    env_false = broker.consult_decision({
        "project": "p",
        "topic": "t",
        "session_id": "s-fable-ask-env",
        "work_package_id": "WP-FABLE-ASK-ENV-F",
        "host": {"vendor": "gemini", "model": "gemini-3.8-flash-high"},
        "complexity": "bounded",
        "include_fable": False,
        "brief": _brief("Env ask mode false"),
    })
    assert env_false["status"] == "complete"
    assert [a for a, _ in env_consult_calls] == ["codex"]

    env_consult_calls.clear()
    env_true = broker.consult_decision({
        "project": "p",
        "topic": "t",
        "session_id": "s-fable-ask-env",
        "work_package_id": "WP-FABLE-ASK-ENV-T",
        "host": {"vendor": "gemini", "model": "gemini-3.8-flash-high"},
        "complexity": "bounded",
        "include_fable": True,
        "brief": _brief("Env ask mode true"),
    })
    assert env_true["status"] == "complete"
    assert [a for a, _ in env_consult_calls] == ["codex", "claude"]
    assert env_consult_calls[1][1]["target_model"] == "fable"
