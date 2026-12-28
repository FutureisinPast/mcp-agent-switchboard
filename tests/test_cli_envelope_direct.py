"""Structured work-package fields reach nested Codex/Claude CLI workers on direct routes (WP-210)."""

from __future__ import annotations

import copy

import pytest

import agent_broker_mcp as broker
import owner_settings

CODEX_CATALOG = [
    {"id": "gpt-6.2-sol", "display": "gpt-6.2-sol", "aliases": ["sol"], "source": "codex-debug"},
]
CLAUDE_CATALOG = [
    {"id": "claude-sonnet-5-5", "display": "claude-sonnet-5-5", "aliases": ["sonnet"], "source": "claude-code"},
    {"id": "claude-opus-5-5", "display": "claude-opus-5-5", "aliases": ["opus"], "source": "claude-code"},
]
ANTIGRAVITY_CATALOG = [
    {"id": "gemini-3.8-flash-high", "display": "Gemini 3.8 Flash (High)", "source": "antigravity-cli", "aliases": []},
]
FIELDS = {"research_questions": ["Q one?", "Q two?"], "acceptance_criteria": ["AC one"]}


@pytest.fixture(autouse=True)
def _setup(monkeypatch):
    broker._FLAGSHIP_AVAILABILITY_LATCHES.clear()
    owner_settings.clear_cache()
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
    yield
    broker._FLAGSHIP_AVAILABILITY_LATCHES.clear()
    owner_settings.clear_cache()


def _capture(monkeypatch) -> list[tuple[str, dict]]:
    calls: list[tuple[str, dict]] = []

    def fake_consult(agent: str, payload: dict) -> dict:
        calls.append((agent, copy.deepcopy(payload)))
        return {"status": "completed", "outcome": "completed_verified", "response": "ok"}

    monkeypatch.setattr(broker, "consult", fake_consult)
    return calls


def _direct(agent: str, model: str, tmp_path, **extra) -> dict:
    args = {
        "project": str(tmp_path),
        "prompt": "Investigate the module",
        "target_agent": agent,
        "target_model": model,
        "surface": "cli",
        "task_kind": "research",
        "mode": "plan",
        "work_package_id": f"WP-ENV-{agent}",
        "native_unavailable_reason": "native subagent failed to start in this session",
    }
    args.update(extra)
    return broker.route_agent_task(args)


@pytest.mark.parametrize("agent,model", [("claude", "sonnet"), ("codex", "gpt-6.2-sol")])
def test_direct_route_appends_envelope(monkeypatch, tmp_path, agent, model):
    monkeypatch.setenv("AGENT_BROKER_CALLER", "gemini")
    monkeypatch.setattr(broker, "_MCP_CLIENT_NAME", "gemini")
    calls = _capture(monkeypatch)
    _direct(agent, model, tmp_path, effort="medium", **FIELDS)
    assert len(calls) == 1
    prompt = calls[0][1]["prompt"]
    assert prompt.startswith("Investigate the module")
    assert "Research questions:" in prompt
    assert "1. Q one?" in prompt
    assert "2. Q two?" in prompt
    assert "1. AC one" in prompt
    assert prompt.count("Research questions:") == 1


@pytest.mark.parametrize("agent,model", [("claude", "sonnet"), ("codex", "gpt-6.2-sol")])
def test_direct_route_without_fields_keeps_prompt(monkeypatch, tmp_path, agent, model):
    monkeypatch.setenv("AGENT_BROKER_CALLER", "gemini")
    monkeypatch.setattr(broker, "_MCP_CLIENT_NAME", "gemini")
    calls = _capture(monkeypatch)
    _direct(agent, model, tmp_path, effort="medium", task_kind="consult", work_package_id="", mode="")
    assert len(calls) == 1
    assert calls[0][1]["prompt"] == "Investigate the module"


def test_mix_dispatched_cli_slot_has_envelope_once(monkeypatch, tmp_path):
    monkeypatch.setenv("AGENT_BROKER_CALLER", "claude-code")
    monkeypatch.setattr(broker, "_MCP_CLIENT_NAME", "claude-code")
    monkeypatch.setenv("AGENT_BROKER_SAME_VENDOR_NATIVE", "0")
    calls = _capture(monkeypatch)
    cfg = owner_settings.default_settings()
    cfg["labour_mix"]["hosts"]["claude"] = [
        {"id": "cl-son", "agent": "claude", "model": "claude-sonnet-5-5", "effort": "medium", "percent": 100}
    ]
    owner_settings.save(None, cfg, expected_revision=0)
    res = broker.route_agent_task({
        "project": str(tmp_path),
        "prompt": "Investigate the module",
        "target_agent": "antigravity",
        "target_model": "hydrogen",
        "surface": "cli",
        "task_kind": "research",
        "mode": "plan",
        "work_package_id": "WP-ENV-MIX",
        **FIELDS,
    })
    assert res.get("status") != "assigned_native"
    assert len(calls) == 1
    prompt = calls[0][1]["prompt"]
    assert prompt.count("Research questions:") == 1
    assert prompt.count("Work package envelope (from Switchboard):") == 1
    assert "1. Q one?" in prompt
