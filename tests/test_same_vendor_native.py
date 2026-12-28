"""Same-vendor native routing decision and its route-level wiring (WP-203)."""

from __future__ import annotations

import copy

import pytest

import agent_broker_mcp as broker
import owner_settings
import run_ledger
import same_vendor_native as svn

CODEX_CATALOG = [
    {"id": "gpt-6.2-sol", "display": "gpt-6.2-sol", "aliases": ["sol"], "source": "codex-debug"},
    {"id": "gpt-6-luna", "display": "gpt-6-luna", "aliases": ["luna"], "source": "codex-debug"},
]
CLAUDE_CATALOG = [
    {"id": "claude-sonnet-5-5", "display": "claude-sonnet-5-5", "aliases": ["sonnet"], "source": "claude-code"},
    {"id": "claude-opus-5-5", "display": "claude-opus-5-5", "aliases": ["opus"], "source": "claude-code"},
]
ANTIGRAVITY_CATALOG = [
    {"id": "gemini-3.8-flash-high", "display": "Gemini 3.8 Flash (High)", "source": "antigravity-cli", "aliases": []},
]


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    monkeypatch.setenv("AGENT_BROKER_SAME_VENDOR_NATIVE", "1")
    broker._FLAGSHIP_AVAILABILITY_LATCHES.clear()
    owner_settings.clear_cache()
    yield
    broker._FLAGSHIP_AVAILABILITY_LATCHES.clear()
    owner_settings.clear_cache()


@pytest.fixture
def agents_dir(tmp_path):
    d = tmp_path / "agents"
    d.mkdir()
    (d / "explorer.toml").write_text(
        'name = "explorer"\nmodel = "gpt-6-luna"\nmodel_reasoning_effort = "low"\nsandbox_mode = "read-only"\n',
        encoding="utf-8",
    )
    (d / "worker.toml").write_text(
        'name = "worker"\nmodel = "gpt-6.2-sol"\nmodel_reasoning_effort = "medium"\n',
        encoding="utf-8",
    )
    return d


def _decide(tmp_path, **kw):
    base = dict(
        caller_host="claude",
        slot_agent="claude",
        slot_model="claude-sonnet-5-5",
        slot_effort="medium",
        task_kind="research",
        mode="plan",
        has_writes=False,
        home=tmp_path / "home",
    )
    base.update(kw)
    return svn.decide(**base)


def test_claude_read_only_goes_native(tmp_path):
    d = _decide(tmp_path)
    assert d["native"] is True
    assert (d["native_role"], d["native_model"], d["native_effort"], d["role"]) == (
        "Explore", "sonnet", "medium", "reader",
    )
    assert d["why"] == (
        "same-vendor native: claude slot claude-sonnet-5-5/medium -> Explore sonnet/medium (read-only)"
    )


def test_claude_bare_alias_and_unmappable_and_effort(tmp_path):
    assert _decide(tmp_path, slot_model="opus", slot_effort="xhigh")["native_model"] == "opus"
    assert _decide(tmp_path, slot_model="gpt-6")["why_not"] == "cannot map gpt-6 to a Claude alias"
    assert _decide(tmp_path, slot_effort="ultra")["why_not"] == "effort ultra cannot be pinned on a Claude subagent"


def test_writes_and_non_read_only_kinds_stay_on_cli(tmp_path):
    writes = "writes stay on Switchboard until native containment is proven (WP-203)"
    assert _decide(tmp_path, mode="accept-edits")["why_not"] == writes
    assert _decide(tmp_path, mode="acceptEdits")["why_not"] == writes
    assert _decide(tmp_path, mode="Workspace-Write")["why_not"] == writes
    assert _decide(tmp_path, has_writes=True)["why_not"] == writes
    assert _decide(tmp_path, task_kind="implementation")["why_not"] == "task kind implementation is not read-only"


def test_codex_needs_read_only_role_pinning_model_and_effort(tmp_path, agents_dir):
    kw = dict(caller_host="codex", slot_agent="codex", codex_agents_dir=agents_dir)
    miss = _decide(tmp_path, slot_model="gpt-6.2-sol", slot_effort="xhigh", task_kind="review", **kw)
    assert miss["native"] is False
    assert miss["why_not"] == "no read-only Codex role pins gpt-6.2-sol/xhigh"
    # worker.toml matches model/effort but has no read-only sandbox.
    assert _decide(tmp_path, slot_model="gpt-6.2-sol", slot_effort="medium", **kw)["native"] is False
    hit = _decide(tmp_path, slot_model="gpt-6-luna", slot_effort="low", **kw)
    assert hit["native"] is True
    assert (hit["native_role"], hit["native_model"], hit["native_effort"], hit["role"]) == (
        "explorer", "gpt-6-luna", "low", "reader",
    )


def test_latched_env_off_and_not_applicable(tmp_path, monkeypatch):
    home = tmp_path / "home"
    real_latched = run_ledger.native_latched
    monkeypatch.setattr(run_ledger, "native_latched", lambda **kw: kw["host"] == "claude" and kw["model"] == "sonnet")
    d = _decide(tmp_path, home=home)
    assert d == {"native": False, "why_not": "native claude:sonnet latched after a model mismatch"}
    monkeypatch.setattr(run_ledger, "native_latched", real_latched)
    monkeypatch.setenv("AGENT_BROKER_SAME_VENDOR_NATIVE", "off")
    assert _decide(tmp_path)["why_not"] == "disabled by AGENT_BROKER_SAME_VENDOR_NATIVE"
    monkeypatch.delenv("AGENT_BROKER_SAME_VENDOR_NATIVE")
    na = {"native": False, "why_not": None}
    assert _decide(tmp_path, caller_host="antigravity", slot_agent="antigravity", slot_model="hydrogen") == na
    assert _decide(tmp_path, caller_host="claude", slot_agent="codex", slot_model="gpt-6.2-sol") == na


def test_unset_env_is_off_by_default_and_routes_to_cli(tmp_path, monkeypatch):
    monkeypatch.delenv("AGENT_BROKER_SAME_VENDOR_NATIVE", raising=False)
    off = (
        "same-vendor native is off by default (decision WP-211); "
        "set AGENT_BROKER_SAME_VENDOR_NATIVE=1 to opt in"
    )
    assert _decide(tmp_path) == {"native": False, "why_not": off}
    monkeypatch.setenv("AGENT_BROKER_SAME_VENDOR_NATIVE", "maybe")
    assert _decide(tmp_path)["why_not"] == off
    monkeypatch.setenv("AGENT_BROKER_SAME_VENDOR_NATIVE", "YES")
    assert _decide(tmp_path)["native"] is True
    # Other hosts keep a null why_not even when the flag is unset.
    monkeypatch.delenv("AGENT_BROKER_SAME_VENDOR_NATIVE")
    assert _decide(tmp_path, caller_host="antigravity", slot_agent="antigravity")["why_not"] is None

    _install_catalogs(monkeypatch)
    monkeypatch.setenv("AGENT_BROKER_CALLER", "claude-code")
    monkeypatch.setattr(broker, "_MCP_CLIENT_NAME", "claude-code")
    _save(labour=[{"id": "cl-son", "agent": "claude", "model": "claude-sonnet-5-5", "effort": "medium", "percent": 100}])
    monkeypatch.setattr(
        broker,
        "_route_agent_task_dispatch",
        lambda *a, **k: {"status": "ok", "route": "claude_code"},
    )
    res = broker.route_agent_task({
        "project": str(tmp_path),
        "prompt": "Find the call sites",
        "target_agent": "antigravity",
        "target_model": "hydrogen",
        "surface": "cli",
        "task_kind": "research",
        "mode": "plan",
        "research_questions": ["Where is X called?"],
        "work_package_id": "WP-SVN-OFF",
    })
    assert res["route"] == "claude_code"
    assert res["same_vendor_native"] == {"used": False, "why_not": off}


def test_never_raises(tmp_path, monkeypatch):
    def boom(**_kw):
        raise RuntimeError("x")

    monkeypatch.setattr(run_ledger, "native_latched", boom)
    assert _decide(tmp_path)["why_not"] == "same-vendor check failed: RuntimeError"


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


def _save(labour=None, review=None, mode=None) -> None:
    cfg = owner_settings.default_settings()
    if labour is not None:
        cfg["labour_mix"]["hosts"]["claude"] = copy.deepcopy(labour)
    if review is not None:
        cfg["review_mix"]["hosts"]["claude"] = copy.deepcopy(review)
    if mode is not None:
        cfg["review_mix"].setdefault("modes", {})["claude"] = mode
    owner_settings.save(None, cfg, expected_revision=0)


def test_labour_mix_single_slot_read_only_returns_assigned_native(monkeypatch, tmp_path):
    _install_catalogs(monkeypatch)
    monkeypatch.setenv("AGENT_BROKER_CALLER", "claude-code")
    monkeypatch.setattr(broker, "_MCP_CLIENT_NAME", "claude-code")
    _save(labour=[{"id": "cl-son", "agent": "claude", "model": "claude-sonnet-5-5", "effort": "medium", "percent": 100}])
    res = broker.route_agent_task({
        "project": str(tmp_path),
        "prompt": "Find the call sites",
        "target_agent": "antigravity",
        "target_model": "hydrogen",
        "surface": "cli",
        "task_kind": "research",
        "mode": "plan",
        "research_questions": ["Where is X called?"],
        "work_package_id": "WP-SVN-LAB",
    })
    assert res["status"] == "assigned_native"
    assert res["role"] == "reader"
    assert (res["native_role"], res["native_model"], res["native_effort"]) == ("Explore", "sonnet", "medium")
    assert res["same_vendor_native"]["used"] is True
    assert "same-vendor native: claude slot" in res["note"]
    assert res["flash_skip_line"] == f"flash_skip: mix-assigned:{res['receipt']}"


def test_labour_mix_with_writes_keeps_cli_and_records_why_not(monkeypatch, tmp_path):
    _install_catalogs(monkeypatch)
    monkeypatch.setenv("AGENT_BROKER_CALLER", "claude-code")
    monkeypatch.setattr(broker, "_MCP_CLIENT_NAME", "claude-code")
    _save(labour=[{"id": "cl-son", "agent": "claude", "model": "claude-sonnet-5-5", "effort": "medium", "percent": 100}])
    monkeypatch.setattr(
        broker,
        "_route_agent_task_dispatch",
        lambda *a, **k: {"status": "ok", "route": "claude_code"},
    )
    res = broker.route_agent_task({
        "project": str(tmp_path),
        "prompt": "Edit the module",
        "target_agent": "antigravity",
        "target_model": "hydrogen",
        "surface": "cli",
        "task_kind": "implementation",
        "work_package_id": "WP-SVN-WRITE",
    })
    assert res["route"] == "claude_code"
    assert res["same_vendor_native"] == {
        "used": False,
        "why_not": "task kind implementation is not read-only",
    }


def test_review_panel_converts_same_vendor_slot_to_native_member(monkeypatch, tmp_path):
    _install_catalogs(monkeypatch)
    monkeypatch.setenv("AGENT_BROKER_CALLER", "claude-code")
    monkeypatch.setattr(broker, "_MCP_CLIENT_NAME", "claude-code")
    _save(
        review=[{"id": "rev-son", "agent": "claude", "model": "claude-sonnet-5-5", "effort": "high", "percent": 100}],
        mode="all",
    )
    res = broker.route_agent_task({
        "project": str(tmp_path),
        "prompt": "Review the patch",
        "target_agent": "antigravity",
        "target_model": "neon",
        "surface": "cli",
        "task_kind": "review",
        "work_package_id": "WP-SVN-PANEL",
    })
    assert res["status"] == "panel_running"
    nat = res["native_reviews_needed"]
    assert len(nat) == 1
    assert (nat[0]["native_role"], nat[0]["native_model"], nat[0]["native_effort"], nat[0]["role"]) == (
        "Explore", "sonnet", "high", "reader",
    )
    assert res["members"][0]["status"] == "assigned_native"
