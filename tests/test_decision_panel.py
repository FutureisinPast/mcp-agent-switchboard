"""Tests for multi-evaluator decision panel ('Ask all') in consult_decision (WP-192-D2)."""

from __future__ import annotations

import copy
import json

import pytest

import agent_broker_mcp as broker
import labour_mix
import owner_settings


CODEX_CATALOG = [
    {"id": "gpt-6.2-astra", "display": "gpt-6.2-astra", "aliases": ["astra"], "source": "codex-debug"},
    {"id": "gpt-6.2-sol", "display": "gpt-6.2-sol", "aliases": ["sol"], "source": "codex-debug"},
]

CLAUDE_CATALOG = [
    {"id": "claude-sonnet-5-5", "display": "claude-sonnet-5-5", "aliases": ["sonnet"], "source": "claude-code"},
    {"id": "claude-opus-5-5", "display": "claude-opus-5-5", "aliases": ["opus"], "source": "claude-code"},
    {"id": "claude-fable-5-2", "display": "claude-fable-5-2", "aliases": ["fable"], "source": "claude-code"},
]

ANTIGRAVITY_CATALOG = [
    {"id": "gemini-3.9-neon-xhigh", "display": "Gemini 3.9 Neon (XHigh)", "source": "antigravity-cli", "aliases": []},
    {"id": "gemini-4.1-carbon-high", "display": "Gemini 4.1 Carbon (High)", "source": "antigravity-cli", "aliases": []},
]


@pytest.fixture(autouse=True)
def _clean_panel_state():
    broker._FLAGSHIP_AVAILABILITY_LATCHES.clear()
    broker._DECISION_EVALUATOR_REVIEWS.clear()
    owner_settings.clear_cache()
    yield
    broker._FLAGSHIP_AVAILABILITY_LATCHES.clear()
    broker._DECISION_EVALUATOR_REVIEWS.clear()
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


def _brief(title: str = "Choose routing approach") -> dict:
    return {
        "decision": title,
        "constraints": ["Preserve compatibility."],
        "options": [{"id": "A", "summary": "Option A"}, {"id": "B", "summary": "Option B"}],
        "proposed_choice": "A",
        "questions": ["Is Option A safe?"],
        "evidence": [{"ref": "router.py:10", "claim": "Existing route verified."}],
    }


def _make_settings(
    *,
    evaluators: list[dict],
    evaluator_mode: str | None = "all",
    complexity: str = "bounded",
    fable: str = "on_request",
    expensive_models: dict | None = None,
    verdicts: list[dict] | None = None,
) -> dict:
    cfg = owner_settings.default_settings()
    cfg["decision"][complexity]["evaluators"] = copy.deepcopy(evaluators)
    if evaluator_mode is not None:
        cfg["decision"][complexity]["evaluator_mode"] = evaluator_mode
    if verdicts is not None:
        cfg["decision"][complexity]["verdicts"] = copy.deepcopy(verdicts)
    cfg["decision"]["fable"] = fable
    if expensive_models is not None:
        cfg["expensive_models"] = copy.deepcopy(expensive_models)
    return cfg


def _review(verdict: str, issue: str, suggestion: str) -> dict:
    return {
        "verdict": verdict,
        "issues": [issue] if issue else [],
        "missing_evidence": [],
        "suggested_change": suggestion,
    }


def _ok_consult_factory(consult_calls: list[tuple[str, dict]]):
    def _fake_consult(agent: str, payload: dict) -> dict:
        consult_calls.append((agent, copy.deepcopy(payload)))
        return {
            "status": "completed",
            "response": f"Verdict from {agent}",
            "effort": payload.get("effort"),
            "actual_effort": payload.get("effort"),
            "actual_model": payload.get("target_model"),
            "model_attested": True,
        }

    return _fake_consult


def test_split_mode_and_missing_or_unknown_mode_unchanged(monkeypatch):
    _install_catalogs(monkeypatch)
    monkeypatch.delenv("AGENT_BROKER_DECISION_EVALUATOR_MODEL", raising=False)
    monkeypatch.setattr(broker, "_MCP_CLIENT_NAME", "claude-code")

    for idx, mode_value in enumerate((None, "split", "invalid")):
        queued: list[dict] = []
        consult_calls: list[tuple[str, dict]] = []
        cfg = _make_settings(
            evaluators=[
                {"id": "neon-ev", "agent": "antigravity", "model": "neon", "effort": "xhigh", "percent": 50},
                {"id": "carb-ev", "agent": "antigravity", "model": "carbon", "effort": "high", "percent": 50},
            ],
            evaluator_mode=mode_value,
        )
        monkeypatch.setattr(owner_settings, "load", lambda *_a, _c=cfg, **_k: copy.deepcopy(_c))
        monkeypatch.setattr(
            broker,
            "queue_decision_evaluator",
            lambda model, brief, **kw: queued.append({"model": model, **kw}) or {
                "request_id": f"split-req-{len(queued)}",
                "reused": False,
            },
        )
        monkeypatch.setattr(broker, "consult", _ok_consult_factory(consult_calls))

        res = broker.consult_decision({
            "project": "p",
            "topic": "t",
            "session_id": f"s-split-{idx}",
            "work_package_id": f"WP-SPLIT-{idx}",
            "host": {"vendor": "claude", "model": "claude-opus-5-5"},
            "complexity": "bounded",
            "brief": _brief("Split mode test"),
        })
        assert res["status"] == "pending"
        assert len(queued) == 1
        assert len(res["consultations"]) == 1
        assert res["decision_mix"] == {
            "complexity": "bounded",
            "evaluator_slot": res["decision_mix"]["evaluator_slot"],
            "verdict_slot": "astra",
            "revision": 0,
            "reused": False,
        }
        assert "evaluator_mode" not in res["decision_mix"]
        assert consult_calls == []


def test_ask_all_two_members_pending_reuse_then_verdict_and_no_requeue(monkeypatch):
    _install_catalogs(monkeypatch)
    monkeypatch.delenv("AGENT_BROKER_DECISION_EVALUATOR_MODEL", raising=False)
    monkeypatch.setattr(broker, "_MCP_CLIENT_NAME", "claude-code")

    cfg = _make_settings(
        evaluators=[
            {"id": "neon-ev", "agent": "antigravity", "model": "neon", "effort": "xhigh", "percent": 50},
            {"id": "carb-ev", "agent": "antigravity", "model": "carbon", "effort": "high", "percent": 50},
        ],
        evaluator_mode="all",
        expensive_models={
            "neon": {"allowed": True, "weekly_cap": 1},
            "carbon": {"allowed": True, "weekly_cap": 1},
        },
    )
    monkeypatch.setattr(owner_settings, "load", lambda *_a, **_k: copy.deepcopy(cfg))

    queued: list[dict] = []
    consult_calls: list[tuple[str, dict]] = []
    orig_queue = broker.queue_decision_evaluator

    def spy_queue(model, brief, **kw):
        queued.append({"model": model, **kw})
        return orig_queue(model, brief, **kw)

    monkeypatch.setattr(broker, "queue_decision_evaluator", spy_queue)
    monkeypatch.setattr(broker, "start_flash_request_worker", lambda _rid: {"started": True, "pid": 101})
    monkeypatch.setattr(broker, "consult", _ok_consult_factory(consult_calls))

    args = {
        "project": "p",
        "topic": "t",
        "session_id": "s-panel-1",
        "work_package_id": "WP-PANEL-1",
        "host": {"vendor": "claude", "model": "claude-opus-5-5"},
        "complexity": "bounded",
        "brief": _brief("Panel flow"),
    }

    # First call: queues both members once each and returns pending.
    first = broker.consult_decision(args)
    assert first["status"] == "pending"
    assert len(queued) == 2
    assert queued[0]["package_id"] == "WP-PANEL-1__neon-ev"
    assert queued[1]["package_id"] == "WP-PANEL-1__carb-ev"
    assert labour_mix.weekly_usage(None, "neon") == 1
    assert labour_mix.weekly_usage(None, "carbon") == 1
    assert len(first["consultations"]) == 2
    for item in first["consultations"]:
        assert item["lane"] == "switchboard_evaluator"
        assert item["status"] == "pending"
        assert item["request_id"]
        assert item["poll"] == {
            "tool": "request_result",
            "request_id": item["request_id"],
            "wait_seconds": 180,
        }
    assert {c["resolved_model"] for c in first["consultations"]} == {
        "gemini-3.9-neon-xhigh",
        "gemini-4.1-carbon-high",
    }
    assert consult_calls == []

    neon_rid = first["consultations"][0]["request_id"]
    carb_rid = first["consultations"][1]["request_id"]

    # Complete only neon; repeat call while carbon is still pending -> still pending, no requeue, no double-charge.
    neon_review = _review("agree", "Neon minor note", "Keep rollback check.")
    with monkeypatch.context() as m:
        m.setattr(
            broker,
            "_run_decision_evaluator",
            lambda model, brief, **_k: {"status": "completed", "review": dict(neon_review)},
        )
        broker.run_decision_evaluator_worker(neon_rid)

    second = broker.consult_decision(args)
    assert second["status"] == "pending"
    assert len(queued) == 2
    assert labour_mix.weekly_usage(None, "neon") == 1
    assert labour_mix.weekly_usage(None, "carbon") == 1
    assert [c["status"] for c in second["consultations"]] == ["completed", "pending"]
    assert second["consultations"][0]["request_id"] == neon_rid
    assert second["consultations"][1]["request_id"] == carb_rid
    assert consult_calls == []

    # Complete carbon; next call runs single verdict with both labelled reviews.
    carb_review = _review("modify", "Carbon concern", "Add boundary test.")
    with monkeypatch.context() as m:
        m.setattr(
            broker,
            "_run_decision_evaluator",
            lambda model, brief, **_k: {"status": "completed", "review": dict(carb_review)},
        )
        broker.run_decision_evaluator_worker(carb_rid)

    third = broker.consult_decision(args)
    assert third["status"] == "complete"
    assert len(queued) == 2
    assert len(consult_calls) == 1
    assert consult_calls[0][0] == "codex"
    verdict_prompt = consult_calls[0][1]["prompt"]
    assert "gemini-3.9-neon-xhigh" in verdict_prompt
    assert "gemini-4.1-carbon-high" in verdict_prompt
    assert "Neon minor note" in verdict_prompt
    assert "Carbon concern" in verdict_prompt

    eval_entries = [c for c in third["consultations"] if c.get("lane") == "switchboard_evaluator"]
    assert [c["request_id"] for c in eval_entries] == [neon_rid, carb_rid]
    assert broker.request_result(neon_rid)["state"] == "completed"
    assert "Neon minor note" in broker.request_result(neon_rid)["response"]
    assert broker.request_result(carb_rid)["state"] == "completed"
    assert "Carbon concern" in broker.request_result(carb_rid)["response"]

    # Repeat call after completion does not requeue or re-reserve either evaluator.
    fourth = broker.consult_decision(args)
    assert fourth["status"] == "complete"
    assert len(queued) == 2
    assert labour_mix.weekly_usage(None, "neon") == 1
    assert labour_mix.weekly_usage(None, "carbon") == 1


def test_ask_all_mocked_queue_pending_reuse_and_even_byte_truncation(monkeypatch):
    _install_catalogs(monkeypatch)
    monkeypatch.delenv("AGENT_BROKER_DECISION_EVALUATOR_MODEL", raising=False)
    monkeypatch.setattr(broker, "_MCP_CLIENT_NAME", "claude-code")

    cfg = _make_settings(
        evaluators=[
            {"id": "neon-ev", "agent": "antigravity", "model": "neon", "effort": "xhigh", "percent": 50},
            {"id": "carb-ev", "agent": "antigravity", "model": "carbon", "effort": "high", "percent": 50},
        ],
        evaluator_mode="all",
    )
    monkeypatch.setattr(owner_settings, "load", lambda *_a, **_k: copy.deepcopy(cfg))

    queued: list[dict] = []
    consult_calls: list[tuple[str, dict]] = []

    def fake_queue(model, brief, **kw):
        queued.append({"model": model, **kw})
        return {"request_id": f"mock-rid-{len(queued)}", "reused": False}

    monkeypatch.setattr(broker, "queue_decision_evaluator", fake_queue)
    monkeypatch.setattr(broker, "consult", _ok_consult_factory(consult_calls))

    args = {
        "project": "p",
        "topic": "t",
        "session_id": "s-mock-q",
        "work_package_id": "WP-MOCK-TRUNC",
        "host": {"vendor": "claude", "model": "claude-opus-5-5"},
        "complexity": "bounded",
        "brief": _brief("Truncation test"),
    }

    first = broker.consult_decision(args)
    assert first["status"] == "pending"
    assert len(queued) == 2

    # Repeat while still pending -> stays pending without calling queue_decision_evaluator again.
    again = broker.consult_decision(args)
    assert again["status"] == "pending"
    assert len(queued) == 2
    assert [c["request_id"] for c in again["consultations"]] == ["mock-rid-1", "mock-rid-2"]

    # Both reviews are large (~900 chars each) so combined exceeds DECISION_EVALUATOR_REVIEW_MAX_CHARS (1200).
    long_neon = _review("modify", "N" * 190, "S" * 290)
    long_neon["missing_evidence"] = ["M" * 190, "Q" * 190]
    long_carb = _review("reject", "C" * 190, "T" * 290)
    long_carb["missing_evidence"] = ["R" * 190, "Z" * 190]
    broker._decision_evaluator_store_review(
        "s-mock-q", "WP-MOCK-TRUNC__neon-ev", "gemini-3.9-neon-xhigh", long_neon
    )
    broker._decision_evaluator_store_review(
        "s-mock-q", "WP-MOCK-TRUNC__carb-ev", "gemini-4.1-carbon-high", long_carb
    )

    done = broker.consult_decision(args)
    assert done["status"] == "complete"
    assert len(queued) == 2
    assert len(consult_calls) == 1
    verdict_prompt = consult_calls[0][1]["prompt"]
    assert "Evaluator reviews:\n" in verdict_prompt
    after_header = verdict_prompt.split("Evaluator reviews:\n", 1)[1].split("\nGive the final verdict.", 1)[0]
    assert len(after_header.encode("utf-8")) <= broker.DECISION_EVALUATOR_REVIEW_MAX_CHARS
    lines = after_header.splitlines()
    assert len(lines) == 2
    assert lines[0].startswith("[gemini-3.9-neon-xhigh] ")
    assert lines[1].startswith("[gemini-4.1-carbon-high] ")
    assert "[truncated]" in lines[0]
    assert "[truncated]" in lines[1]
    assert len(lines[0].encode("utf-8")) <= 600
    assert len(lines[1].encode("utf-8")) <= 600
    # Full member responses and request ids remain on consultations.
    eval_entries = [c for c in done["consultations"] if c.get("lane") == "switchboard_evaluator"]
    assert [c["request_id"] for c in eval_entries] == ["mock-rid-1", "mock-rid-2"]
    assert "N" * 190 in eval_entries[0]["response"]
    assert "C" * 190 in eval_entries[1]["response"]


def test_ask_all_dedupes_by_agent_and_model_and_caps_at_three(monkeypatch):
    _install_catalogs(monkeypatch)
    monkeypatch.delenv("AGENT_BROKER_DECISION_EVALUATOR_MODEL", raising=False)
    monkeypatch.setattr(broker, "_MCP_CLIENT_NAME", "gemini")

    cfg = _make_settings(
        evaluators=[
            {"id": "neon-1", "agent": "antigravity", "model": "neon", "effort": "xhigh", "percent": 20},
            {"id": "neon-dup", "agent": "antigravity", "model": "Neon", "effort": "high", "percent": 20},
            {"id": "carb-1", "agent": "antigravity", "model": "carbon", "effort": "high", "percent": 20},
            {"id": "sol-1", "agent": "codex", "model": "sol", "effort": "medium", "percent": 20},
            {"id": "sonnet-1", "agent": "claude", "model": "sonnet", "effort": "medium", "percent": 20},
        ],
        evaluator_mode="all",
    )
    monkeypatch.setattr(owner_settings, "load", lambda *_a, **_k: copy.deepcopy(cfg))

    queued: list[dict] = []
    consult_calls: list[tuple[str, dict]] = []
    monkeypatch.setattr(
        broker,
        "queue_decision_evaluator",
        lambda model, brief, **kw: queued.append({"model": model, **kw}) or {
            "request_id": f"dedupe-rid-{len(queued)}",
            "reused": False,
        },
    )
    monkeypatch.setattr(
        broker,
        "consult",
        lambda agent, payload: consult_calls.append((agent, copy.deepcopy(payload))) or {
            "status": "completed",
            "response": json.dumps(_review("agree", f"{agent} ok", "none")),
            "request_id": f"cv-rid-{len(consult_calls)}",
            "actual_model": payload.get("target_model"),
            "model_attested": True,
        },
    )

    res = broker.consult_decision({
        "project": "p",
        "topic": "t",
        "session_id": "s-dedupe",
        "work_package_id": "WP-DEDUPE",
        "host": {"vendor": "gemini", "model": "gemini-3.8-flash-high"},
        "complexity": "bounded",
        "brief": _brief("Dedupe & cap 3"),
    })
    assert res["status"] == "pending"
    # Kept neon-1, carb-1, sol-1 (deduped neon-dup, truncated before sonnet-1 at max 3).
    assert [q["package_id"] for q in queued] == ["WP-DEDUPE__neon-1", "WP-DEDUPE__carb-1"]
    assert [agent for agent, _ in consult_calls] == ["codex"]
    assert len(res["consultations"]) == 3
    assert res["decision_mix"]["evaluator_slots"] == ["neon-1", "carb-1", "sol-1"]


def test_ask_all_capped_or_disallowed_neon_skipped_without_substitution_and_carbon_runs(monkeypatch):
    _install_catalogs(monkeypatch)
    monkeypatch.delenv("AGENT_BROKER_DECISION_EVALUATOR_MODEL", raising=False)
    monkeypatch.setattr(broker, "_MCP_CLIENT_NAME", "claude-code")

    labour_mix.record_expensive_call(None, "neon")
    cfg = _make_settings(
        evaluators=[
            {"id": "neon-ev", "agent": "antigravity", "model": "neon", "effort": "xhigh", "percent": 50},
            {"id": "carb-ev", "agent": "antigravity", "model": "carbon", "effort": "high", "percent": 50},
        ],
        evaluator_mode="all",
        expensive_models={
            "neon": {"allowed": True, "weekly_cap": 1},
            "carbon": {"allowed": True, "weekly_cap": None},
        },
    )
    monkeypatch.setattr(owner_settings, "load", lambda *_a, **_k: copy.deepcopy(cfg))

    queued: list[dict] = []
    consult_calls: list[tuple[str, dict]] = []
    monkeypatch.setattr(
        broker,
        "queue_decision_evaluator",
        lambda model, brief, **kw: queued.append({"model": model, **kw}) or {
            "request_id": f"cap-rid-{len(queued)}",
            "reused": False,
        },
    )
    monkeypatch.setattr(broker, "consult", _ok_consult_factory(consult_calls))

    res = broker.consult_decision({
        "project": "p",
        "topic": "t",
        "session_id": "s-cap-skip",
        "work_package_id": "WP-CAP-SKIP",
        "host": {"vendor": "claude", "model": "claude-opus-5-5"},
        "complexity": "bounded",
        "brief": _brief("Capped neon skip"),
    })
    assert res["status"] == "pending"
    assert [q["model"] for q in queued] == ["gemini-4.1-carbon-high"]
    assert all("hydrogen" not in q["model"] and "flash" not in q["model"] for q in queued)
    assert any(
        "Decision evaluator neon skipped by the owner dashboard (disabled or weekly cap reached)." in n
        for n in res["handoff_notices"]
    )
    assert labour_mix.weekly_usage(None, "neon") == 1
    assert labour_mix.weekly_usage(None, "carbon") == 1

    # Also test disallowed Carbon.
    cfg2 = _make_settings(
        evaluators=[
            {"id": "neon-ev", "agent": "antigravity", "model": "neon", "effort": "xhigh", "percent": 50},
            {"id": "carb-ev", "agent": "antigravity", "model": "carbon", "effort": "high", "percent": 50},
        ],
        evaluator_mode="all",
        expensive_models={
            "neon": {"allowed": True, "weekly_cap": 5},
            "carbon": {"allowed": False, "weekly_cap": None},
        },
    )
    monkeypatch.setattr(owner_settings, "load", lambda *_a, **_k: copy.deepcopy(cfg2))
    queued.clear()
    res2 = broker.consult_decision({
        "project": "p",
        "topic": "t",
        "session_id": "s-disallow-skip",
        "work_package_id": "WP-DISALLOW-SKIP",
        "host": {"vendor": "claude", "model": "claude-opus-5-5"},
        "complexity": "bounded",
        "brief": _brief("Disallowed carbon skip"),
    })
    assert res2["status"] == "pending"
    assert [q["model"] for q in queued] == ["gemini-3.9-neon-xhigh"]
    assert any(
        "Decision evaluator carbon skipped by the owner dashboard (disabled or weekly cap reached)." in n
        for n in res2["handoff_notices"]
    )


def test_ask_all_same_vendor_member_skipped_with_notice(monkeypatch):
    _install_catalogs(monkeypatch)
    monkeypatch.delenv("AGENT_BROKER_DECISION_EVALUATOR_MODEL", raising=False)
    monkeypatch.setattr(broker, "_MCP_CLIENT_NAME", "codex")

    cfg = _make_settings(
        evaluators=[
            {"id": "sol-ev", "agent": "codex", "model": "sol", "effort": "medium", "percent": 50},
            {"id": "neon-ev", "agent": "antigravity", "model": "neon", "effort": "xhigh", "percent": 50},
        ],
        evaluator_mode="all",
    )
    monkeypatch.setattr(owner_settings, "load", lambda *_a, **_k: copy.deepcopy(cfg))

    queued: list[dict] = []
    consult_calls: list[tuple[str, dict]] = []
    monkeypatch.setattr(
        broker,
        "queue_decision_evaluator",
        lambda model, brief, **kw: queued.append({"model": model, **kw}) or {
            "request_id": "sv-neon-1",
            "reused": False,
        },
    )
    monkeypatch.setattr(broker, "consult", _ok_consult_factory(consult_calls))

    res = broker.consult_decision({
        "project": "p",
        "topic": "t",
        "session_id": "s-same-vendor",
        "work_package_id": "WP-SAME-VENDOR",
        "host": {"vendor": "codex", "model": "gpt-6.2-astra"},
        "complexity": "bounded",
        "brief": _brief("Same-vendor skip"),
    })
    assert res["status"] == "pending"
    assert consult_calls == []
    assert [q["model"] for q in queued] == ["gemini-3.9-neon-xhigh"]
    assert any(
        "Decision evaluator sol is the host's own vendor; skipped" in n
        for n in res["handoff_notices"]
    )


def test_ask_all_all_failed_and_all_skipped_still_run_verdict_with_notice(monkeypatch):
    _install_catalogs(monkeypatch)
    monkeypatch.delenv("AGENT_BROKER_DECISION_EVALUATOR_MODEL", raising=False)
    monkeypatch.setattr(broker, "_MCP_CLIENT_NAME", "claude-code")

    cfg_fail = _make_settings(
        evaluators=[
            {"id": "neon-ev", "agent": "antigravity", "model": "neon", "effort": "xhigh", "percent": 50},
            {"id": "carb-ev", "agent": "antigravity", "model": "carbon", "effort": "high", "percent": 50},
        ],
        evaluator_mode="all",
    )
    monkeypatch.setattr(owner_settings, "load", lambda *_a, **_k: copy.deepcopy(cfg_fail))

    consult_calls: list[tuple[str, dict]] = []
    monkeypatch.setattr(
        broker,
        "queue_decision_evaluator",
        lambda model, brief, **kw: {"failed": True, "reason": f"{model} boom"},
    )
    monkeypatch.setattr(broker, "consult", _ok_consult_factory(consult_calls))

    res_fail = broker.consult_decision({
        "project": "p",
        "topic": "t",
        "session_id": "s-all-fail",
        "work_package_id": "WP-ALL-FAIL",
        "host": {"vendor": "claude", "model": "claude-opus-5-5"},
        "complexity": "bounded",
        "brief": _brief("All evaluators fail"),
    })
    assert res_fail["status"] == "partial"
    assert len(consult_calls) == 1
    assert consult_calls[0][0] == "codex"
    assert "Evaluator review" not in consult_calls[0][1]["prompt"]
    assert sum(1 for n in res_fail["handoff_notices"] if "did not produce a review" in n) == 2

    # All skipped (same-vendor claude + capped neon).
    consult_calls.clear()
    labour_mix.record_expensive_call(None, "neon")
    cfg_skip = _make_settings(
        evaluators=[
            {"id": "sonnet-ev", "agent": "claude", "model": "sonnet", "effort": "medium", "percent": 50},
            {"id": "neon-ev", "agent": "antigravity", "model": "neon", "effort": "xhigh", "percent": 50},
        ],
        evaluator_mode="all",
        expensive_models={
            "neon": {"allowed": True, "weekly_cap": 1},
            "carbon": {"allowed": True, "weekly_cap": None},
        },
    )
    monkeypatch.setattr(owner_settings, "load", lambda *_a, **_k: copy.deepcopy(cfg_skip))
    res_skip = broker.consult_decision({
        "project": "p",
        "topic": "t",
        "session_id": "s-all-skip",
        "work_package_id": "WP-ALL-SKIP",
        "host": {"vendor": "claude", "model": "claude-opus-5-5"},
        "complexity": "bounded",
        "brief": _brief("All evaluators skipped"),
    })
    assert res_skip["status"] == "complete"
    assert len(consult_calls) == 1
    assert "Evaluator review" not in consult_calls[0][1]["prompt"]
    assert any("own vendor; skipped" in n for n in res_skip["handoff_notices"])
    assert any("weekly cap reached" in n for n in res_skip["handoff_notices"])


def test_ask_all_preserves_fable_ask_mode_and_needs_native_consultation(monkeypatch):
    _install_catalogs(monkeypatch)
    monkeypatch.delenv("AGENT_BROKER_DECISION_EVALUATOR_MODEL", raising=False)
    monkeypatch.setattr(broker, "_MCP_CLIENT_NAME", "codex")

    cfg = _make_settings(
        evaluators=[
            {"id": "neon-ev", "agent": "antigravity", "model": "neon", "effort": "xhigh", "percent": 50},
            {"id": "carb-ev", "agent": "antigravity", "model": "carbon", "effort": "high", "percent": 50},
        ],
        evaluator_mode="all",
        fable="ask",
    )
    monkeypatch.setattr(owner_settings, "load", lambda *_a, **_k: copy.deepcopy(cfg))

    queued: list[dict] = []
    consult_calls: list[tuple[str, dict]] = []
    monkeypatch.setattr(
        broker,
        "queue_decision_evaluator",
        lambda model, brief, **kw: queued.append({"model": model, **kw}) or {
            "request_id": f"nat-rid-{len(queued)}",
            "reused": False,
        },
    )
    monkeypatch.setattr(broker, "consult", _ok_consult_factory(consult_calls))

    # 1. Fable ask mode prompts owner BEFORE reserving or queueing any evaluator.
    ask_res = broker.consult_decision({
        "project": "p",
        "topic": "t",
        "session_id": "s-ask-nat",
        "work_package_id": "WP-ASK-NAT",
        "host": {"vendor": "codex", "model": "gpt-6.2-sol"},
        "complexity": "bounded",
        "brief": _brief("Fable ask + native"),
    })
    assert ask_res["status"] == "needs_owner_choice"
    assert queued == []
    assert labour_mix.weekly_usage(None, "neon") == 0

    # 2. With include_fable=True -> queues both evaluators, returns pending.
    pend_res = broker.consult_decision({
        "project": "p",
        "topic": "t",
        "session_id": "s-ask-nat",
        "work_package_id": "WP-ASK-NAT",
        "host": {"vendor": "codex", "model": "gpt-6.2-sol"},
        "complexity": "bounded",
        "include_fable": True,
        "brief": _brief("Fable ask + native"),
    })
    assert pend_res["status"] == "pending"
    assert len(queued) == 2

    # Complete both evaluators.
    broker._decision_evaluator_store_review(
        "s-ask-nat",
        "WP-ASK-NAT__neon-ev",
        "gemini-3.9-neon-xhigh",
        _review("agree", "Neon ok", "None"),
    )
    broker._decision_evaluator_store_review(
        "s-ask-nat",
        "WP-ASK-NAT__carb-ev",
        "gemini-4.1-carbon-high",
        _review("modify", "Carbon check", "Add test"),
    )

    # 3. Evaluators done -> needs_native_consultation for Astra with both labelled reviews.
    nat_res = broker.consult_decision({
        "project": "p",
        "topic": "t",
        "session_id": "s-ask-nat",
        "work_package_id": "WP-ASK-NAT",
        "host": {"vendor": "codex", "model": "gpt-6.2-sol"},
        "complexity": "bounded",
        "include_fable": True,
        "brief": _brief("Fable ask + native"),
    })
    assert nat_res["status"] == "needs_native_consultation"
    assert nat_res["native_request"]["model"] == "gpt-6.2-astra"
    assert "gemini-3.9-neon-xhigh" in nat_res["native_request"]["adviser_instructions"]
    assert "gemini-4.1-carbon-high" in nat_res["native_request"]["adviser_instructions"]
    assert "include_fable=true" in nat_res["native_request"]["instruction"]
    assert len(queued) == 2

    # 4. Native Astra returned -> cross-vendor Fable receives both reviews and 250-word limit, no requeue.
    final_res = broker.consult_decision({
        "project": "p",
        "topic": "t",
        "session_id": "s-ask-nat",
        "work_package_id": "WP-ASK-NAT",
        "host": {"vendor": "codex", "model": "gpt-6.2-sol"},
        "complexity": "bounded",
        "include_fable": True,
        "native_consultation": {
            "family": "codex",
            "model": "gpt-6.2-astra",
            "status": "completed",
            "attestation": "verified",
            "summary": "Proceed with A.",
        },
        "brief": _brief("Fable ask + native"),
    })
    assert final_res["status"] == "complete"
    assert len(queued) == 2
    assert [a for a, _ in consult_calls] == ["claude"]
    fable_prompt = consult_calls[0][1]["prompt"]
    assert "gemini-3.9-neon-xhigh" in fable_prompt
    assert "gemini-4.1-carbon-high" in fable_prompt
    assert broker.FABLE_ANSWER_LIMIT in fable_prompt
    assert [c["lane"] for c in final_res["consultations"]] == [
        "native_same_vendor",
        "switchboard_evaluator",
        "switchboard_evaluator",
        "switchboard_cross_vendor",
    ]


def _single_neon_cfg(expensive: bool = False) -> dict:
    return _make_settings(
        evaluators=[
            {"id": "neon-ev", "agent": "antigravity", "model": "neon", "effort": "xhigh", "percent": 100},
        ],
        evaluator_mode="all",
        expensive_models=(
            {"neon": {"allowed": True, "weekly_cap": 5}, "carbon": {"allowed": True, "weekly_cap": None}}
            if expensive
            else None
        ),
    )


def _single_args(session: str, pkg: str) -> dict:
    return {
        "project": "p",
        "topic": "t",
        "session_id": session,
        "work_package_id": pkg,
        "host": {"vendor": "claude", "model": "claude-opus-5-5"},
        "complexity": "bounded",
        "brief": _brief("Panel fix"),
    }


def test_f1_antigravity_text_review_reloads_from_disk_without_requeue(monkeypatch):
    _install_catalogs(monkeypatch)
    monkeypatch.delenv("AGENT_BROKER_DECISION_EVALUATOR_MODEL", raising=False)
    monkeypatch.setattr(broker, "_MCP_CLIENT_NAME", "claude-code")
    cfg = _single_neon_cfg(expensive=True)
    monkeypatch.setattr(owner_settings, "load", lambda *_a, **_k: copy.deepcopy(cfg))

    queued: list[dict] = []
    reserved: list[tuple] = []
    consult_calls: list[tuple[str, dict]] = []
    monkeypatch.setattr(
        broker, "queue_decision_evaluator",
        lambda model, brief, **kw: queued.append(kw) or {"request_id": "f1-rid", "reused": False},
    )
    monkeypatch.setattr(
        labour_mix, "reserve_expensive_call", lambda *a, **k: reserved.append(a) or True
    )
    monkeypatch.setattr(broker, "consult", _ok_consult_factory(consult_calls))

    broker._decision_evaluator_store_text_review(
        "s-f1", "WP-F1__neon-ev", "gemini-3.9-neon-xhigh", "Plain text neon review", target="antigravity"
    )
    broker._DECISION_EVALUATOR_REVIEWS.clear()

    res = broker.consult_decision(_single_args("s-f1", "WP-F1"))
    assert res["status"] == "complete"
    assert queued == []
    assert reserved == []
    assert "Plain text neon review" in consult_calls[0][1]["prompt"]


def test_f2_empty_flash_response_is_failed_member(monkeypatch):
    _install_catalogs(monkeypatch)
    monkeypatch.delenv("AGENT_BROKER_DECISION_EVALUATOR_MODEL", raising=False)
    monkeypatch.setattr(broker, "_MCP_CLIENT_NAME", "claude-code")
    cfg = _single_neon_cfg()
    monkeypatch.setattr(owner_settings, "load", lambda *_a, **_k: copy.deepcopy(cfg))
    consult_calls: list[tuple[str, dict]] = []
    monkeypatch.setattr(broker, "start_flash_request_worker", lambda _rid: {"started": True, "pid": 102})
    monkeypatch.setattr(broker, "consult", _ok_consult_factory(consult_calls))

    first = broker.consult_decision(_single_args("s-f2", "WP-F2"))
    assert first["status"] == "pending"
    rid = first["consultations"][0]["request_id"]
    with broker.db_connect() as conn:
        conn.execute("UPDATE flash_requests SET status = 'completed', response = ? WHERE id = ?", ("   \n", rid))

    res = broker.consult_decision(_single_args("s-f2", "WP-F2"))
    assert res["status"] != "pending"
    assert broker._decision_evaluator_load_review("s-f2", "WP-F2__neon-ev") is None
    assert any("did not produce a review" in n for n in res["handoff_notices"])
    assert "Evaluator review" not in consult_calls[0][1]["prompt"]


@pytest.mark.parametrize("bad", [None, "rid-string", {}, {"request_id": "  "}, ["x"]])
def test_f3_invalid_queue_result_is_failed_member(monkeypatch, bad):
    _install_catalogs(monkeypatch)
    monkeypatch.delenv("AGENT_BROKER_DECISION_EVALUATOR_MODEL", raising=False)
    monkeypatch.setattr(broker, "_MCP_CLIENT_NAME", "claude-code")
    cfg = _single_neon_cfg()
    monkeypatch.setattr(owner_settings, "load", lambda *_a, **_k: copy.deepcopy(cfg))
    consult_calls: list[tuple[str, dict]] = []
    monkeypatch.setattr(broker, "queue_decision_evaluator", lambda model, brief, **kw: bad)
    monkeypatch.setattr(broker, "consult", _ok_consult_factory(consult_calls))

    res = broker.consult_decision(_single_args("s-f3", "WP-F3"))
    assert res["status"] != "pending"
    assert any("did not produce a review" in n for n in res["handoff_notices"])


def test_f4_none_slots_and_unique_ids(monkeypatch):
    assert broker._select_panel_evaluator_slots(None) == []
    slots = [
        {"id": "a", "agent": "antigravity", "model": "neon"},
        {"id": "a", "agent": "antigravity", "model": "carbon"},
        {"id": "a-1", "agent": "codex", "model": "sol"},
    ]
    ids = [sid for sid, _ in broker._select_panel_evaluator_slots(slots)]
    assert len(ids) == 3 and len(set(ids)) == 3

    _install_catalogs(monkeypatch)
    monkeypatch.delenv("AGENT_BROKER_DECISION_EVALUATOR_MODEL", raising=False)
    monkeypatch.setattr(broker, "_MCP_CLIENT_NAME", "claude-code")
    cfg = _single_neon_cfg()
    monkeypatch.setattr(owner_settings, "load", lambda *_a, **_k: copy.deepcopy(cfg))
    real_slots = owner_settings.decision_slots
    monkeypatch.setattr(
        owner_settings, "decision_slots",
        lambda s, c, kind: None if kind == "evaluator" else real_slots(s, c, kind),
    )
    consult_calls: list[tuple[str, dict]] = []
    monkeypatch.setattr(broker, "consult", _ok_consult_factory(consult_calls))
    res = broker.consult_decision(_single_args("s-f4", "WP-F4"))
    assert res["status"] in {"complete", "partial"}
    assert len(consult_calls) == 1
    assert res["decision_mix"]["evaluator_slots"] == []


def test_f5_plan_skip_notice_is_reported(monkeypatch):
    _install_catalogs(monkeypatch)
    monkeypatch.delenv("AGENT_BROKER_DECISION_EVALUATOR_MODEL", raising=False)
    monkeypatch.setattr(broker, "_MCP_CLIENT_NAME", "claude-code")
    cfg = _single_neon_cfg()
    monkeypatch.setattr(owner_settings, "load", lambda *_a, **_k: copy.deepcopy(cfg))
    monkeypatch.setattr(
        broker, "_resolve_decision_evaluator_plan",
        lambda *a, **k: (None, "neon", "Decision evaluator neon skipped for test."),
    )
    consult_calls: list[tuple[str, dict]] = []
    monkeypatch.setattr(broker, "consult", _ok_consult_factory(consult_calls))
    res = broker.consult_decision(_single_args("s-f5", "WP-F5"))
    assert "Decision evaluator neon skipped for test." in res["handoff_notices"]
