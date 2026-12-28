"""Friction tests for labour/review mix effort precedence, metadata, and Codex workspace_root (WP-FRIC-MIX-2)."""

from __future__ import annotations

import copy
import json
import sqlite3
from pathlib import Path

import pytest

import agent_broker_mcp as broker
import owner_settings
import same_vendor_native


CODEX_CATALOG = [
    {"id": "gpt-6.2-astra", "display": "gpt-6.2-astra", "aliases": ["astra"], "source": "codex-debug"},
    {"id": "gpt-6.2-sol", "display": "gpt-6.2-sol", "aliases": ["sol"], "source": "codex-debug"},
    {"id": "gpt-6.1-terra", "display": "gpt-6.1-terra", "aliases": ["terra"], "source": "codex-debug"},
    {"id": "gpt-6-luna", "display": "gpt-6-luna", "aliases": ["luna"], "source": "codex-debug"},
]

CLAUDE_CATALOG = [
    {"id": "claude-sonnet-5-5", "display": "claude-sonnet-5-5", "aliases": ["sonnet"], "source": "claude-code"},
    {"id": "claude-opus-5-5", "display": "claude-opus-5-5", "aliases": ["opus"], "source": "claude-code"},
    {"id": "claude-fable-5-2", "display": "claude-fable-5-2", "aliases": ["fable"], "source": "claude-code"},
]

ANTIGRAVITY_CATALOG = [
    {"id": "gemini-4-hydrogen-medium", "display": "Gemini 4 Hydrogen (Medium)", "source": "antigravity-cli", "aliases": []},
    {"id": "gemini-4-hydrogen-high", "display": "Gemini 4 Hydrogen (High)", "source": "antigravity-cli", "aliases": []},
    {"id": "gemini-4-hydrogen-xhigh", "display": "Gemini 4 Hydrogen (XHigh)", "source": "antigravity-cli", "aliases": []},
    {"id": "gemini-3.9-neon-high", "display": "Gemini 3.9 Neon (High)", "source": "antigravity-cli", "aliases": []},
    {"id": "gemini-3.9-neon-xhigh", "display": "Gemini 3.9 Neon (XHigh)", "source": "antigravity-cli", "aliases": []},
]


@pytest.fixture(autouse=True)
def _clean_mix_friction_state():
    broker._FLAGSHIP_AVAILABILITY_LATCHES.clear()
    owner_settings.clear_cache()
    yield
    broker._FLAGSHIP_AVAILABILITY_LATCHES.clear()
    owner_settings.clear_cache()


def _install_catalogs(monkeypatch, antigravity_catalog: list[dict] | None = None) -> None:
    ag_cat = list(antigravity_catalog if antigravity_catalog is not None else ANTIGRAVITY_CATALOG)
    monkeypatch.setattr(broker, "discover_antigravity_models", lambda *a, **k: list(ag_cat))
    monkeypatch.setattr(broker, "discover_codex_models", lambda *a, **k: list(CODEX_CATALOG))
    monkeypatch.setattr(
        broker,
        "list_agent_models",
        lambda *a, **k: {
            "catalogs": {
                "codex": {"models": list(CODEX_CATALOG)},
                "claude": {"models": list(CLAUDE_CATALOG)},
                "antigravity": {"models": list(ag_cat)},
            }
        },
    )
    monkeypatch.setattr(broker, "discover_antigravity_cli", lambda _cfg: True)


def _mock_settings(
    monkeypatch,
    *,
    labour_claude: list[dict] | None = None,
    labour_codex: list[dict] | None = None,
    review_claude: list[dict] | None = None,
    review_codex: list[dict] | None = None,
    review_mode_claude: str | None = None,
    review_mode_codex: str | None = None,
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
    if review_mode_claude is not None:
        cfg["review_mix"].setdefault("modes", {})["claude"] = review_mode_claude
    if review_mode_codex is not None:
        cfg["review_mix"].setdefault("modes", {})["codex"] = review_mode_codex
    monkeypatch.setattr(owner_settings, "load", lambda *_a, **_kw: copy.deepcopy(cfg))
    return cfg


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
            "request_id": f"fl-{len(calls)}",
            "id": f"fl-{len(calls)}",
            "receipt": f"broker:fl-{len(calls)}",
            "target_agent": "antigravity",
            "target_model": payload.get("target_model"),
            "effort": payload.get("effort"),
            "async_worker": {"started": True},
        }

    monkeypatch.setattr(broker, "resolve_model_request", spy_resolve)
    monkeypatch.setattr(broker, "consult", fake_consult)
    monkeypatch.setattr(broker, "queue_flash_request", fake_queue_flash)
    return calls, resolve_inputs


def test_labour_mix_antigravity_caller_effort_wins_and_slot_applies_when_omitted(monkeypatch):
    _install_catalogs(monkeypatch)
    calls, resolve_inputs = _install_route_spies(monkeypatch)
    monkeypatch.setenv("AGENT_BROKER_CALLER", "claude-code")
    _mock_settings(
        monkeypatch,
        labour_claude=[
            {
                "id": "hydrogen-xhigh",
                "agent": "antigravity",
                "model": "hydrogen",
                "effort": "xhigh",
                "role": "workhorse",
                "percent": 100,
            }
        ],
    )

    # 1. Explicit caller effort='high' wins over slot effort='xhigh' -> gemini-4-hydrogen-high / high.
    res_caller = broker.route_agent_task({
        "prompt": "Check bounded change",
        "target_agent": "antigravity",
        "target_model": "hydrogen",
        "effort": "high",
        "surface": "cli",
        "task_kind": "quick_check",
        "work_package_id": "WP-FRIC-EFF-1",
    })
    assert resolve_inputs[-1]["effort"] == "high"
    assert calls[-1][0] == "consult:antigravity"
    assert calls[-1][1]["target_model"] == "gemini-4-hydrogen-high"
    assert calls[-1][1]["effort"] == "high"
    assert res_caller["model_resolution"]["target_model"] == "gemini-4-hydrogen-high"
    assert res_caller["model_resolution"]["effort"] == "high"
    assert res_caller["labour_mix"]["slot_percent"] == 100
    assert res_caller["labour_mix"]["slot_reason"] == (
        "labour mix slot hydrogen-xhigh (100%) chosen by weighted rotation"
    )
    assert "effort_clamped_from" not in res_caller["labour_mix"]
    assert "effort_overridden_from" not in res_caller["labour_mix"]

    # 2. reasoning_effort='medium' also counts as explicit caller effort.
    res_reas = broker.route_agent_task({
        "prompt": "Check medium",
        "target_agent": "antigravity",
        "target_model": "hydrogen",
        "reasoning_effort": "medium",
        "surface": "cli",
        "task_kind": "quick_check",
        "work_package_id": "WP-FRIC-EFF-2",
    })
    assert calls[-1][1]["target_model"] == "gemini-4-hydrogen-medium"
    assert calls[-1][1]["effort"] == "medium"
    assert "effort_overridden_from" not in res_reas["labour_mix"]

    # 3. Omitted caller effort uses slot's xhigh and records caller/slot/effective effort metadata.
    res_slot = broker.route_agent_task({
        "prompt": "Research without caller effort",
        "target_agent": "antigravity",
        "target_model": "hydrogen",
        "surface": "cli",
        "task_kind": "research",
        "research_questions": ["What does it return?"],
        "work_package_id": "WP-FRIC-EFF-3",
    })
    assert calls[-1][0] == "queue_flash"
    assert calls[-1][1]["target_model"] == "gemini-4-hydrogen-xhigh"
    assert calls[-1][1]["effort"] == "xhigh"
    assert res_slot["labour_mix"]["caller_effort"] is None
    assert res_slot["labour_mix"]["slot_effort"] == "xhigh"
    assert res_slot["labour_mix"]["effective_effort"] == "xhigh"
    assert "effort_overridden_from" not in res_slot["labour_mix"]


def test_effort_clamping_preserved_when_caller_or_slot_exceeds_live_catalog(monkeypatch):
    only_high_catalog = [
        {"id": "gemini-4-hydrogen-high", "display": "Gemini 4 Hydrogen (High)", "source": "antigravity-cli", "aliases": []},
    ]
    _install_catalogs(monkeypatch, antigravity_catalog=only_high_catalog)
    calls, _resolve_inputs = _install_route_spies(monkeypatch)
    monkeypatch.setenv("AGENT_BROKER_CALLER", "claude-code")
    _mock_settings(
        monkeypatch,
        labour_claude=[
            {
                "id": "hydrogen-xhigh",
                "agent": "antigravity",
                "model": "hydrogen",
                "effort": "xhigh",
                "role": "workhorse",
                "percent": 100,
            }
        ],
    )

    # No caller effort -> slot xhigh clamps to live high and keeps effort_clamped_from.
    res_slot_clamp = broker.route_agent_task({
        "prompt": "Check clamp",
        "target_agent": "antigravity",
        "target_model": "hydrogen",
        "surface": "cli",
        "task_kind": "quick_check",
        "work_package_id": "WP-FRIC-CLAMP-1",
    })
    assert calls[-1][1]["target_model"] == "gemini-4-hydrogen-high"
    assert calls[-1][1]["effort"] == "high"
    assert res_slot_clamp["labour_mix"]["effort_clamped_from"] == "xhigh"
    assert res_slot_clamp["labour_mix"]["caller_effort"] is None
    assert res_slot_clamp["labour_mix"]["slot_effort"] == "xhigh"
    assert res_slot_clamp["labour_mix"]["effective_effort"] == "high"
    assert "effort_overridden_from" not in res_slot_clamp["labour_mix"]

    # Caller effort='max' clamps to live high with effort_clamped_from='max'.
    res_caller_clamp = broker.route_agent_task({
        "prompt": "Check caller max clamp",
        "target_agent": "antigravity",
        "target_model": "hydrogen",
        "effort": "max",
        "surface": "cli",
        "task_kind": "quick_check",
        "work_package_id": "WP-FRIC-CLAMP-2",
    })
    assert calls[-1][1]["target_model"] == "gemini-4-hydrogen-high"
    assert calls[-1][1]["effort"] == "high"
    assert res_caller_clamp["labour_mix"]["effort_clamped_from"] == "max"
    assert res_caller_clamp["labour_mix"]["caller_effort"] == "max"
    assert res_caller_clamp["labour_mix"]["slot_effort"] == "xhigh"
    assert res_caller_clamp["labour_mix"]["effective_effort"] == "high"
    assert res_caller_clamp["labour_mix"]["effort_overridden_from"] == "max"


def test_review_mix_keeps_slot_effort_and_records_override_and_panel_member_meta(monkeypatch):
    _install_catalogs(monkeypatch)
    calls, _resolve_inputs = _install_route_spies(monkeypatch)
    monkeypatch.setenv("AGENT_BROKER_CALLER", "claude-code")

    # 1. Split review_mix keeps slot effort='xhigh' even when caller passed effort='high'.
    _mock_settings(
        monkeypatch,
        review_claude=[
            {"id": "rev-neon", "agent": "antigravity", "model": "neon", "effort": "xhigh", "percent": 100}
        ],
        review_mode_claude="split",
    )
    for kind in ("review", "sanity_check"):
        res_rev = broker.route_agent_task({
            "prompt": f"Run {kind}",
            "target_agent": "antigravity",
            "target_model": "neon",
            "effort": "high",
            "surface": "cli",
            "task_kind": kind,
            "work_package_id": f"WP-FRIC-REV-{kind}",
        })
        assert calls[-1][1]["target_model"] == "gemini-3.9-neon-xhigh"
        assert calls[-1][1]["effort"] == "xhigh"
        assert res_rev["labour_mix"]["lane"] == "review"
        assert res_rev["labour_mix"]["slot_percent"] == 100
        assert res_rev["labour_mix"]["slot_reason"] == (
            "review mix slot rev-neon (100%) chosen by weighted rotation"
        )
        assert res_rev["labour_mix"]["caller_effort"] == "high"
        assert res_rev["labour_mix"]["slot_effort"] == "xhigh"
        assert res_rev["labour_mix"]["effective_effort"] == "xhigh"
        assert res_rev["labour_mix"]["effort_overridden_from"] == "high"

    # 2. Ask-all review panel keeps each slot's own effort and attaches slot_percent & slot_reason to members.
    _mock_settings(
        monkeypatch,
        review_claude=[
            {"id": "rev-neon", "agent": "antigravity", "model": "neon", "effort": "xhigh", "percent": 40},
            {"id": "rev-sol", "agent": "codex", "model": "sol", "effort": "medium", "percent": 40},
            {"id": "rev-nat", "agent": "native", "role": "workhorse", "effort": "high", "percent": 20},
        ],
        review_mode_claude="all",
    )
    calls.clear()
    panel_res = broker.route_agent_task({
        "prompt": "Panel review",
        "target_agent": "antigravity",
        "target_model": "hydrogen",
        "effort": "low",
        "surface": "cli",
        "task_kind": "review",
        "work_package_id": "WP-FRIC-PANEL",
    })
    assert panel_res["status"] == "panel_running"
    assert panel_res["review_mix"]["slots"] == ["rev-neon", "rev-sol", "rev-nat"]
    assert all(isinstance(s, str) for s in panel_res["review_mix"]["slots"])

    # Dispatched slots kept their slot effort (xhigh, medium), ignoring caller effort='low'.
    assert calls[0][1]["target_model"] == "gemini-3.9-neon-xhigh"
    assert calls[0][1]["effort"] == "xhigh"
    assert calls[1][1]["target_model"] == "gpt-6.2-sol"
    assert calls[1][1]["effort"] == "medium"

    members = panel_res["members"]
    assert [m["slot_id"] for m in members] == ["rev-neon", "rev-sol", "rev-nat"]
    assert members[0]["slot_percent"] == 40
    assert members[1]["slot_percent"] == 40
    assert members[2]["slot_percent"] == 20
    assert "rev-neon (40%)" in members[0]["slot_reason"]
    assert "rev-sol (40%)" in members[1]["slot_reason"]
    assert "rev-nat (20%)" in members[2]["slot_reason"]
    assert members[2]["effort"] == "high"

    # Polling via request_result preserves slot_percent and slot_reason on members.
    polled = broker.request_result(panel_res["panel_id"], wait_seconds=0)
    assert [m["slot_percent"] for m in polled["members"]] == [40, 40, 20]
    assert all(m.get("slot_reason") for m in polled["members"])


def test_slot_percent_slot_reason_reused_and_assigned_native_note_unchanged(monkeypatch):
    _install_catalogs(monkeypatch)
    calls, _resolve_inputs = _install_route_spies(monkeypatch)
    monkeypatch.setenv("AGENT_BROKER_CALLER", "claude-code")
    _mock_settings(
        monkeypatch,
        labour_claude=[
            {"id": "hydrogen", "agent": "antigravity", "model": "hydrogen", "effort": "high", "role": "workhorse", "percent": 90},
            {"id": "codex-gpt-6-1-terra", "agent": "codex", "model": "gpt-6.1-terra", "effort": "medium", "percent": 10},
        ],
    )

    # Advance weighted rotation until the 10% codex slot is chosen.
    terra_res = None
    for idx in range(10):
        res = broker.route_agent_task({
            "prompt": f"Work item {idx}",
            "target_agent": "antigravity",
            "target_model": "hydrogen",
            "effort": "high",
            "surface": "cli",
            "task_kind": "implementation",
            "work_package_id": f"WP-FRIC-ROT-{idx}",
        })
        if res["labour_mix"]["slot_id"] == "codex-gpt-6-1-terra":
            terra_res = res
            terra_wp = f"WP-FRIC-ROT-{idx}"
            break
    assert terra_res is not None
    assert terra_res["labour_mix"]["slot_percent"] == 10
    assert terra_res["labour_mix"]["slot_reason"] == (
        "labour mix slot codex-gpt-6-1-terra (10%) chosen by weighted rotation"
    )
    assert terra_res["model_resolution"]["effort"] == "high"
    assert calls[-1][1]["effort"] == "high"
    assert "effort_overridden_from" not in terra_res["labour_mix"]
    assert "caller_effort" not in terra_res["labour_mix"]

    # Reusing the same work_package_id updates slot_reason to 'reused assignment'.
    terra_reused = broker.route_agent_task({
        "prompt": "Work item reused",
        "target_agent": "antigravity",
        "target_model": "hydrogen",
        "effort": "high",
        "surface": "cli",
        "task_kind": "implementation",
        "work_package_id": terra_wp,
    })
    assert terra_reused["labour_mix"]["reused"] is True
    assert terra_reused["labour_mix"]["slot_percent"] == 10
    assert terra_reused["labour_mix"]["slot_reason"] == (
        "labour mix slot codex-gpt-6-1-terra (10%) reused assignment"
    )
    assert "effort_overridden_from" not in terra_reused["labour_mix"]

    # Native slot: labour_mix carries slot_percent & slot_reason, and 'note' text stays unchanged.
    _mock_settings(
        monkeypatch,
        labour_claude=[
            {"id": "native-wh", "agent": "native", "role": "workhorse", "percent": 15}
        ],
    )
    calls.clear()
    nat_first = broker.route_agent_task({
        "prompt": "Native task",
        "target_agent": "antigravity",
        "target_model": "hydrogen",
        "surface": "cli",
        "task_kind": "implementation",
        "work_package_id": "WP-FRIC-NAT-1",
    })
    assert nat_first["status"] == "assigned_native"
    assert nat_first["labour_mix"]["slot_percent"] == 15
    assert nat_first["labour_mix"]["slot_reason"] == (
        "labour mix slot native-wh (15%) chosen by weighted rotation"
    )
    expected_note = (
        "Labour mix assigned this package to native subagent 'economy-worker' (role=workhorse). "
        f"Spawn 'economy-worker' directly with '{nat_first['flash_skip_line']}' on its own prompt line, "
        "and do not resend this package to Hydrogen."
    )
    assert nat_first["note"] == expected_note

    nat_reused = broker.route_agent_task({
        "prompt": "Native task reused",
        "target_agent": "antigravity",
        "target_model": "hydrogen",
        "surface": "cli",
        "task_kind": "implementation",
        "work_package_id": "WP-FRIC-NAT-1",
    })
    assert nat_reused["labour_mix"]["slot_percent"] == 15
    assert nat_reused["labour_mix"]["slot_reason"] == (
        "labour mix slot native-wh (15%) reused assignment"
    )
    assert nat_reused["note"] == expected_note


def test_codex_mix_slot_honours_workspace_root_as_cwd_and_project_root(monkeypatch, tmp_path):
    _install_catalogs(monkeypatch)
    monkeypatch.setattr(broker, "discover_codex", lambda *_a, **_kw: "stub-codex")

    # Separate workspace directory (plus a nested worktree inside a registered project) distinct from cwd.
    ws_dir = tmp_path / "caller-ws"
    ws_dir.mkdir()
    reg_root = tmp_path / "reg-project"
    reg_root.mkdir()
    worktree_dir = reg_root / ".worktrees" / "wt-1"
    worktree_dir.mkdir(parents=True)

    run_calls: list[tuple[list[str], str]] = []

    def fake_run_process(command, cwd, _stdin_text, timeout=None):
        run_calls.append((list(command), str(cwd)))
        stdout = "\n".join([
            json.dumps({"type": "thread.started", "thread_id": f"th-ws-{len(run_calls)}"}),
            json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "ok"}}),
        ])
        return 0, stdout, ""

    rollout_file = tmp_path / "rollout.jsonl"
    rollout_file.write_text("{}\n", encoding="utf-8")
    monkeypatch.setattr(broker, "run_process", fake_run_process)
    monkeypatch.setattr(broker, "_codex_rollout_path_by_thread_id", lambda _tid: rollout_file)
    monkeypatch.setattr(broker, "_codex_turn_context_model_effort", lambda _path: ("gpt-6.2-sol", "medium"))
    monkeypatch.setattr(
        broker,
        "start_codex_request_worker",
        lambda rid: broker.run_codex_request_worker(rid),
    )

    monkeypatch.setenv("AGENT_BROKER_CALLER", "claude-code")
    _mock_settings(
        monkeypatch,
        labour_claude=[
            {"id": "cx-sol", "agent": "codex", "model": "sol", "effort": "medium", "percent": 100}
        ],
    )

    # 1. No project passed, existing directory workspace_root -> queued Codex run uses ws_dir as root_path and cwd.
    res_ws = broker.route_agent_task({
        "prompt": "Inspect workspace files",
        "target_agent": "antigravity",
        "target_model": "hydrogen",
        "surface": "cli",
        "task_kind": "implementation",
        "work_package_id": "WP-FRIC-WS-1",
        "workspace_root": str(ws_dir),
    })
    assert res_ws["route"] == "codex_cli"
    assert res_ws["status"] == "ok"
    assert len(run_calls) == 1
    cmd_1, cwd_1 = run_calls[-1]
    assert Path(cwd_1).resolve() == ws_dir.resolve()
    assert Path(cmd_1[cmd_1.index("--cd") + 1]).resolve() == ws_dir.resolve()
    assert Path(res_ws["root_path"]).resolve() == ws_dir.resolve()

    with sqlite3.connect(broker.DB_PATH) as conn:
        row_1 = conn.execute(
            "SELECT root_path FROM codex_requests ORDER BY created_at DESC LIMIT 1"
        ).fetchone()
    assert row_1 is not None
    assert Path(row_1[0]).resolve() == ws_dir.resolve()

    # 2. Even if workspace_root sits inside a registered project root, workspace_root stays exact cwd.
    import project_resolver

    fake_registry = {
        "reg-proj": project_resolver.Entry(
            id="reg-proj",
            root=reg_root.resolve(),
            out_dir=tmp_path / "out",
        )
    }
    monkeypatch.setattr(project_resolver, "load_registry", lambda *_a, **_kw: fake_registry)

    res_wt = broker.route_agent_task({
        "project": "reg-proj",
        "prompt": "Work inside worktree",
        "target_agent": "antigravity",
        "target_model": "hydrogen",
        "surface": "cli",
        "task_kind": "implementation",
        "work_package_id": "WP-FRIC-WS-2",
        "workspace_root": str(worktree_dir),
    })
    assert res_wt["status"] == "ok"
    assert res_wt["project"] == "reg-proj"
    cmd_2, cwd_2 = run_calls[-1]
    assert Path(cwd_2).resolve() == worktree_dir.resolve()
    assert Path(cmd_2[cmd_2.index("--cd") + 1]).resolve() == worktree_dir.resolve()

    # 3. Missing / file / omitted workspace_root leaves original project/cwd behaviour unchanged.
    missing_dir = tmp_path / "does-not-exist"
    file_path = tmp_path / "not-a-dir.txt"
    file_path.write_text("x", encoding="utf-8")
    for idx, bad_ws in enumerate((None, str(missing_dir), str(file_path)), start=3):
        args = {
            "project": "reg-proj",
            "prompt": f"Fallback check {idx}",
            "target_agent": "antigravity",
            "target_model": "hydrogen",
            "surface": "cli",
            "task_kind": "implementation",
            "work_package_id": f"WP-FRIC-WS-{idx}",
        }
        if bad_ws is not None:
            args["workspace_root"] = bad_ws
        res_fb = broker.route_agent_task(args)
        assert res_fb["status"] == "ok"
        cmd_fb, cwd_fb = run_calls[-1]
        assert Path(cwd_fb).resolve() == reg_root.resolve()
        assert Path(cmd_fb[cmd_fb.index("--cd") + 1]).resolve() == reg_root.resolve()


def _install_mix_dispatch_spies(monkeypatch) -> tuple[list[dict], list[dict]]:
    svn_calls: list[dict] = []
    real_decide = same_vendor_native.decide

    def spy_decide(**kwargs):
        svn_calls.append(copy.deepcopy(kwargs))
        return real_decide(**kwargs)

    monkeypatch.setattr(same_vendor_native, "decide", spy_decide)

    dispatch_calls: list[dict] = []
    real_dispatch = broker._route_agent_task_dispatch

    def spy_dispatch(args, **kwargs):
        dispatch_calls.append({
            "args": copy.deepcopy(args),
            "effort_hint": kwargs.get("effort_hint"),
            "mix_slot_effort": kwargs.get("mix_slot_effort"),
        })
        return real_dispatch(args, **kwargs)

    monkeypatch.setattr(broker, "_route_agent_task_dispatch", spy_dispatch)
    return svn_calls, dispatch_calls


def test_labour_mix_codex_and_claude_slots_caller_effort_wins(monkeypatch):
    _install_catalogs(monkeypatch)
    calls, resolve_inputs = _install_route_spies(monkeypatch)
    svn_calls, dispatch_calls = _install_mix_dispatch_spies(monkeypatch)

    # 1. Codex slot configured effort 'max', caller effort 'high' -> caller effort wins.
    monkeypatch.delenv("AGENT_BROKER_SAME_VENDOR_NATIVE", raising=False)
    monkeypatch.setenv("AGENT_BROKER_CALLER", "codex")
    _mock_settings(
        monkeypatch,
        labour_codex=[
            {"id": "cx-astra-max", "agent": "codex", "model": "astra", "effort": "max", "percent": 100}
        ],
    )
    res_cx = broker.route_agent_task({
        "prompt": "Implement bounded change",
        "target_agent": "antigravity",
        "target_model": "hydrogen",
        "effort": "high",
        "surface": "cli",
        "task_kind": "implementation",
        "work_package_id": "WP-FRIC-AC1-CX",
    })
    assert svn_calls[-1]["slot_effort"] == "high"
    assert dispatch_calls[-1]["args"]["effort"] == "high"
    assert dispatch_calls[-1]["args"]["user_requested_effort"] is True
    assert dispatch_calls[-1]["effort_hint"] == "high"
    assert dispatch_calls[-1]["mix_slot_effort"] == "high"
    assert resolve_inputs[-1]["effort"] == "high"
    assert resolve_inputs[-1]["user_requested_effort"] is True
    assert calls[-1][0] == "consult:codex"
    assert calls[-1][1]["target_model"] == "gpt-6.2-astra"
    assert calls[-1][1]["effort"] == "high"
    assert res_cx["model_resolution"]["effort"] == "high"
    assert "effort_overridden_from" not in res_cx["labour_mix"]
    assert "caller_effort" not in res_cx["labour_mix"]

    # 2. Claude slot configured effort 'max', caller effort 'high' -> caller effort wins on CLI path.
    _mock_settings(
        monkeypatch,
        labour_codex=[
            {"id": "cl-opus-max", "agent": "claude", "model": "opus", "effort": "max", "percent": 100}
        ],
    )
    res_cl = broker.route_agent_task({
        "prompt": "Implement handler",
        "target_agent": "antigravity",
        "target_model": "hydrogen",
        "effort": "high",
        "surface": "cli",
        "task_kind": "implementation",
        "work_package_id": "WP-FRIC-AC1-CL",
    })
    assert svn_calls[-1]["slot_effort"] == "high"
    assert dispatch_calls[-1]["args"]["effort"] == "high"
    assert dispatch_calls[-1]["args"]["user_requested_effort"] is True
    assert dispatch_calls[-1]["effort_hint"] == "high"
    assert dispatch_calls[-1]["mix_slot_effort"] == "high"
    assert calls[-1][0] == "consult:claude"
    assert calls[-1][1]["target_model"] == "claude-opus-5-5"
    assert calls[-1][1]["effort"] == "high"
    assert res_cl["model_resolution"]["effort"] == "high"
    assert "effort_overridden_from" not in res_cl["labour_mix"]
    assert "caller_effort" not in res_cl["labour_mix"]

    # 3. Same-vendor native path for a Claude read-only labour slot also receives caller effort.
    monkeypatch.setenv("AGENT_BROKER_SAME_VENDOR_NATIVE", "1")
    monkeypatch.setenv("AGENT_BROKER_CALLER", "claude-code")
    _mock_settings(
        monkeypatch,
        labour_claude=[
            {"id": "cl-son-xh", "agent": "claude", "model": "sonnet", "effort": "xhigh", "percent": 100}
        ],
    )
    res_svn = broker.route_agent_task({
        "prompt": "Find call sites",
        "target_agent": "antigravity",
        "target_model": "hydrogen",
        "effort": "high",
        "surface": "cli",
        "task_kind": "research",
        "mode": "plan",
        "research_questions": ["Where is X called?"],
        "work_package_id": "WP-FRIC-AC1-SVN",
    })
    assert svn_calls[-1]["slot_effort"] == "high"
    assert res_svn["status"] == "assigned_native"
    assert res_svn["native_effort"] == "high"
    assert res_svn["same_vendor_native"]["used"] is True
    assert "effort_overridden_from" not in res_svn["labour_mix"]
    assert "caller_effort" not in res_svn["labour_mix"]


def test_labour_mix_native_slot_caller_effort_wins(monkeypatch):
    _install_catalogs(monkeypatch)
    monkeypatch.setenv("AGENT_BROKER_CALLER", "claude-code")

    # 1. Native slot with configured effort 'xhigh', caller effort 'high'.
    _mock_settings(
        monkeypatch,
        labour_claude=[
            {"id": "nat-opus-xh", "agent": "native", "model": "opus", "effort": "xhigh", "percent": 100}
        ],
    )
    res_cl = broker.route_agent_task({
        "prompt": "Implement native package",
        "target_agent": "antigravity",
        "target_model": "hydrogen",
        "effort": "high",
        "surface": "cli",
        "task_kind": "implementation",
        "work_package_id": "WP-FRIC-AC2-CL",
    })
    assert res_cl["status"] == "assigned_native"
    assert res_cl["native_model"] == "opus"
    assert res_cl["native_effort"] == "high"
    assert "effort='high'" in res_cl["note"]
    assert "effort_overridden_from" not in res_cl["labour_mix"]
    assert "caller_effort" not in res_cl["labour_mix"]

    # 2. Codex native slot with configured effort 'xhigh', caller reasoning_effort 'high'.
    monkeypatch.setenv("AGENT_BROKER_CALLER", "codex")
    _mock_settings(
        monkeypatch,
        labour_codex=[
            {"id": "cx-nat-xh", "agent": "native", "role": "workhorse", "effort": "xhigh", "percent": 100}
        ],
    )
    res_cx = broker.route_agent_task({
        "prompt": "Implement codex native package",
        "target_agent": "antigravity",
        "target_model": "hydrogen",
        "reasoning_effort": "high",
        "surface": "cli",
        "task_kind": "implementation",
        "work_package_id": "WP-FRIC-AC2-CX",
    })
    assert res_cx["status"] == "assigned_native"
    assert res_cx["native_effort"] == "high"
    assert "reasoning effort='high'" in res_cx["note"]
    assert "effort_overridden_from" not in res_cx["labour_mix"]
    assert "caller_effort" not in res_cx["labour_mix"]

    # 3. Native slot with omitted effort, caller effort 'high'.
    _mock_settings(
        monkeypatch,
        labour_codex=[
            {"id": "cx-nat-none", "agent": "native", "role": "workhorse", "percent": 100}
        ],
    )
    res_none = broker.route_agent_task({
        "prompt": "Implement codex native without slot effort",
        "target_agent": "antigravity",
        "target_model": "hydrogen",
        "effort": "high",
        "surface": "cli",
        "task_kind": "implementation",
        "work_package_id": "WP-FRIC-AC2-NONE",
    })
    assert res_none["status"] == "assigned_native"
    assert res_none["native_effort"] == "high"
    assert "effort_overridden_from" not in res_none["labour_mix"]
    assert "caller_effort" not in res_none["labour_mix"]


def test_labour_mix_without_caller_effort_keeps_slot_effort_across_all_agents(monkeypatch):
    _install_catalogs(monkeypatch)
    calls, _resolve_inputs = _install_route_spies(monkeypatch)
    monkeypatch.delenv("AGENT_BROKER_SAME_VENDOR_NATIVE", raising=False)
    monkeypatch.setenv("AGENT_BROKER_CALLER", "codex")

    # 1. Native slot keeps slot effort 'xhigh'.
    _mock_settings(
        monkeypatch,
        labour_codex=[
            {"id": "nat-xh", "agent": "native", "role": "workhorse", "effort": "xhigh", "percent": 100}
        ],
    )
    res_nat = broker.route_agent_task({
        "prompt": "Native without caller effort",
        "target_agent": "antigravity",
        "target_model": "hydrogen",
        "surface": "cli",
        "task_kind": "implementation",
        "work_package_id": "WP-FRIC-AC3-NAT",
    })
    assert res_nat["status"] == "assigned_native"
    assert res_nat["native_effort"] == "xhigh"
    assert res_nat["labour_mix"]["caller_effort"] is None
    assert res_nat["labour_mix"]["slot_effort"] == "xhigh"
    assert res_nat["labour_mix"]["effective_effort"] == "xhigh"
    assert "effort_overridden_from" not in res_nat["labour_mix"]

    # 2. Codex slot keeps slot effort 'max'.
    _mock_settings(
        monkeypatch,
        labour_codex=[
            {"id": "cx-max", "agent": "codex", "model": "astra", "effort": "max", "percent": 100}
        ],
    )
    res_cx = broker.route_agent_task({
        "prompt": "Codex without caller effort",
        "target_agent": "antigravity",
        "target_model": "hydrogen",
        "surface": "cli",
        "task_kind": "implementation",
        "work_package_id": "WP-FRIC-AC3-CX",
    })
    assert calls[-1][0] == "consult:codex"
    assert calls[-1][1]["effort"] == "max"
    assert res_cx["labour_mix"]["caller_effort"] is None
    assert res_cx["labour_mix"]["slot_effort"] == "max"
    assert res_cx["labour_mix"]["effective_effort"] == "max"
    assert "effort_overridden_from" not in res_cx["labour_mix"]

    # 3. Claude slot keeps slot effort 'xhigh'.
    _mock_settings(
        monkeypatch,
        labour_codex=[
            {"id": "cl-xh", "agent": "claude", "model": "opus", "effort": "xhigh", "percent": 100}
        ],
    )
    res_cl = broker.route_agent_task({
        "prompt": "Claude without caller effort",
        "target_agent": "antigravity",
        "target_model": "hydrogen",
        "surface": "cli",
        "task_kind": "implementation",
        "work_package_id": "WP-FRIC-AC3-CL",
    })
    assert calls[-1][0] == "consult:claude"
    assert calls[-1][1]["effort"] == "xhigh"
    assert res_cl["labour_mix"]["caller_effort"] is None
    assert res_cl["labour_mix"]["slot_effort"] == "xhigh"
    assert res_cl["labour_mix"]["effective_effort"] == "xhigh"
    assert "effort_overridden_from" not in res_cl["labour_mix"]

    # 4. Antigravity slot keeps slot effort 'xhigh'.
    _mock_settings(
        monkeypatch,
        labour_codex=[
            {"id": "ag-xh", "agent": "antigravity", "model": "hydrogen", "effort": "xhigh", "role": "workhorse", "percent": 100}
        ],
    )
    res_ag = broker.route_agent_task({
        "prompt": "Antigravity without caller effort",
        "target_agent": "antigravity",
        "target_model": "hydrogen",
        "surface": "cli",
        "task_kind": "quick_check",
        "work_package_id": "WP-FRIC-AC3-AG",
    })
    assert calls[-1][0] == "consult:antigravity"
    assert calls[-1][1]["target_model"] == "gemini-4-hydrogen-xhigh"
    assert calls[-1][1]["effort"] == "xhigh"
    assert res_ag["labour_mix"]["caller_effort"] is None
    assert res_ag["labour_mix"]["slot_effort"] == "xhigh"
    assert res_ag["labour_mix"]["effective_effort"] == "xhigh"
    assert "effort_overridden_from" not in res_ag["labour_mix"]


def test_review_mix_single_slot_and_panel_preserve_slot_effort_over_caller_effort(monkeypatch):
    _install_catalogs(monkeypatch)
    calls, _resolve_inputs = _install_route_spies(monkeypatch)
    svn_calls, dispatch_calls = _install_mix_dispatch_spies(monkeypatch)
    monkeypatch.delenv("AGENT_BROKER_SAME_VENDOR_NATIVE", raising=False)
    monkeypatch.setenv("AGENT_BROKER_CALLER", "claude-code")

    # 1. Single-slot (split) review mix keeps each slot agent's configured effort over caller effort 'low'.
    for idx, (kind, slot, expected_agent, expected_eff) in enumerate([
        ("review", {"id": "rev-nat", "agent": "native", "model": "opus", "effort": "xhigh", "percent": 100}, "native", "xhigh"),
        ("sanity_check", {"id": "rev-cx", "agent": "codex", "model": "astra", "effort": "max", "percent": 100}, "codex", "max"),
        ("review", {"id": "rev-cl", "agent": "claude", "model": "opus", "effort": "high", "percent": 100}, "claude", "high"),
        ("sanity_check", {"id": "rev-ag", "agent": "antigravity", "model": "neon", "effort": "xhigh", "percent": 100}, "antigravity", "xhigh"),
    ]):
        _mock_settings(monkeypatch, review_claude=[slot], review_mode_claude="split")
        res = broker.route_agent_task({
            "prompt": f"Review single {expected_agent}",
            "target_agent": "antigravity",
            "target_model": "neon",
            "effort": "low",
            "surface": "cli",
            "task_kind": kind,
            "work_package_id": f"WP-FRIC-AC4-SPLIT-{idx}",
        })
        assert res["labour_mix"]["lane"] == "review"
        assert res["labour_mix"]["caller_effort"] == "low"
        assert res["labour_mix"]["slot_effort"] == expected_eff
        assert res["labour_mix"]["effective_effort"] == expected_eff
        assert res["labour_mix"]["effort_overridden_from"] == "low"
        if expected_agent == "native":
            assert res["status"] == "assigned_native"
            assert res["native_effort"] == expected_eff
        else:
            if expected_agent in {"codex", "claude"}:
                assert svn_calls[-1]["slot_effort"] == expected_eff
            assert dispatch_calls[-1]["effort_hint"] == expected_eff
            assert dispatch_calls[-1]["mix_slot_effort"] == expected_eff
            assert calls[-1][0] == f"consult:{expected_agent}"
            assert calls[-1][1]["effort"] == expected_eff

    # 2. Ask-all review panel keeps every slot agent's configured effort (antigravity, codex, claude, native).
    calls.clear()
    _mock_settings(
        monkeypatch,
        review_claude=[
            {"id": "p-neon", "agent": "antigravity", "model": "neon", "effort": "xhigh", "percent": 40},
            {"id": "p-cx", "agent": "codex", "model": "astra", "effort": "max", "percent": 30},
            {"id": "p-cl", "agent": "claude", "model": "opus", "effort": "high", "percent": 30},
        ],
        review_mode_claude="all",
    )
    panel_cli = broker.route_agent_task({
        "prompt": "Panel review CLI members",
        "target_agent": "antigravity",
        "target_model": "neon",
        "effort": "low",
        "surface": "cli",
        "task_kind": "review",
        "work_package_id": "WP-FRIC-AC4-PANEL-1",
    })
    assert panel_cli["status"] == "panel_running"
    assert calls[0][0] == "queue_flash"
    assert calls[0][1]["target_model"] == "gemini-3.9-neon-xhigh"
    assert calls[0][1]["effort"] == "xhigh"
    assert calls[1][0] == "consult:codex"
    assert calls[1][1]["effort"] == "max"
    assert calls[2][0] == "consult:claude"
    assert calls[2][1]["effort"] == "high"
    assert [m["effort"] for m in panel_cli["members"]] == ["xhigh", "max", "high"]

    calls.clear()
    _mock_settings(
        monkeypatch,
        review_claude=[
            {"id": "p-nat", "agent": "native", "model": "opus", "effort": "xhigh", "percent": 50},
            {"id": "p-cx2", "agent": "codex", "model": "sol", "effort": "medium", "percent": 50},
        ],
        review_mode_claude="all",
    )
    panel_nat = broker.route_agent_task({
        "prompt": "Panel sanity check with native",
        "target_agent": "antigravity",
        "target_model": "neon",
        "effort": "low",
        "surface": "cli",
        "task_kind": "sanity_check",
        "work_package_id": "WP-FRIC-AC4-PANEL-2",
    })
    assert panel_nat["status"] == "panel_running"
    assert panel_nat["native_reviews_needed"][0]["native_effort"] == "xhigh"
    assert panel_nat["native_reviews_needed"][0]["labour_mix"]["effort_overridden_from"] == "low"
    assert calls[0][0] == "consult:codex"
    assert calls[0][1]["effort"] == "medium"
    assert [m["effort"] for m in panel_nat["members"]] == ["xhigh", "medium"]
