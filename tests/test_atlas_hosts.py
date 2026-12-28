"""Tests for WP-ATLAS-P3-H host rules, Neon resolution, Atlas pointer, and work_memory origin_id."""

from __future__ import annotations

import concurrent.futures
import json
import os
import re
from pathlib import Path
from unittest import mock

import pytest

import agent_broker_mcp as broker
import atomic_io
import hierarchy_install
import project_notes
import project_resolver
import routing_gate


SYNTHETIC_CODEX_ROLES = {
    "frontier": {"id": "gpt-synth-astra"},
    "workhorse": {"id": "gpt-synth-sol"},
    "reader": {"id": "gpt-synth-luna"},
}

SYNTHETIC_CLAUDE_ROLES = {
    "frontier": ["fable-synth"],
    "workhorse": "sonnet-synth",
    "reader": "haiku-synth",
}


def _mock_agy_catalog(monkeypatch: pytest.MonkeyPatch, *slugs: str) -> None:
    models = [broker.antigravity_model_entry_from_slug(s, "antigravity-cli") for s in slugs]
    monkeypatch.setattr(broker, "discover_antigravity_models", lambda force_live=False: list(models))


def _make_paths(tmp_path: Path) -> hierarchy_install.HierarchyPaths:
    home = tmp_path / "home"
    return hierarchy_install.HierarchyPaths(
        home=home,
        broker_home=tmp_path / "broker-home",
    )


def test_rendered_block_encodes_new_hierarchy_and_renders_placeholders(tmp_path: Path) -> None:
    body = hierarchy_install.routing_rules_body(SYNTHETIC_CODEX_ROLES, SYNTHETIC_CLAUDE_ROLES)
    lower = body.lower()

    assert "gpt-synth-astra" in body
    assert "gpt-synth-sol" in body
    assert "gpt-synth-luna" in body
    assert "fable-synth" in body
    assert "sonnet-synth" in body
    assert "haiku-synth" in body
    assert hierarchy_install.CODE_GRAPH_RULE in body

    assert "default workhorse = the newest live antigravity gemini hydrogen" in lower
    assert 'target_model="hydrogen"' in lower
    assert 'effort="xhigh"' in lower
    assert "stage_repo=true" in lower
    assert "newest live gemini neon at `xhigh`" in lower
    assert 'target_model="neon"' in lower
    assert 'task_kind="review"' in lower
    assert "codex and claude brains oversee and verify" in lower
    assert "`review` and `sanity_check` of workhorse output default to the newest live gemini neon at `xhigh`" in lower
    assert "with the native workhorse (`worker`/`gpt-synth-sol` or `economy-worker`) as fallback" in lower
    assert (
        "sol/native workhorse is allowed only for host-only tools or unshared state "
        "(`flash_skip` reasons), after two hydrogen failures on the same package, or for hard design"
    ) in lower
    assert "with flash-failed requiring two hydrogen failures on the same package" in lower
    assert "carbon and astra are used only for decisions" in lower
    assert "newest live gemini neon xhigh as evaluator for bounded decisions" in lower
    assert "newest live gemini carbon high as evaluator for architecture/critical decisions" in lower
    assert "carbon is expensive and is used only for decisions" in lower
    assert "astra gives the final verdict" in lower
    assert "fable (claude chain `fable-synth`) joins only when the owner asks (`include_fable=true`" in lower

    # No contradictory legacy policy sentences remain anywhere in rendered rules.
    for contradictory in (
        "sol or opus-class",
        "sol/opus",
        "opus-class work",
        "choose workhorse for implementation, drafting/planning, tests, review, bug_hunt, sanity_check",
        "| codex/claude brain oversight |",
    ):
        assert contradictory not in lower

    assert "project atlas" in lower
    assert "project_map op=brief" in lower
    assert "relate" in lower
    assert "why" in lower
    assert "project_map op=intake" in lower

    assert "argon" not in lower
    for stale in (
        "flash is the default",
        "gemini flash high",
        'target_model="gemini flash"',
        "workhorse = flash high",
        "flash plan-mode",
        "newer gemini flash remains",
    ):
        assert stale not in lower

    paths = _make_paths(tmp_path)
    hook_cmd = '"C:\\Synthetic\\agent-switchboard.exe" routing-hook'
    results = hierarchy_install.refresh(
        paths=paths,
        codex_roles=SYNTHETIC_CODEX_ROLES,
        claude_roles=SYNTHETIC_CLAUDE_ROLES,
        hook_command_prefix=hook_cmd,
        backup=lambda _path: None,
        dry=False,
    )
    for host_key in ("Codex global hierarchy", "Claude global hierarchy", "Gemini global hierarchy"):
        assert results[host_key] == "updated"

    for md_path in (paths.codex_agents_md, paths.claude_md, paths.gemini_md):
        rendered = md_path.read_text(encoding="utf-8")
        assert hierarchy_install._block_checksum_valid(rendered)
        assert "argon" not in rendered.lower()
        assert "project_map op=brief" in rendered


def test_cost_aware_routing_rules_encode_policy_without_argon_or_default_fable() -> None:
    joined = "\n".join(broker.COST_AWARE_ROUTING_RULES)
    lower = joined.lower()

    assert "default workhorse = the newest live antigravity gemini hydrogen high" in lower
    assert "hydrogen is the default workhorse" in lower
    assert "effort=high for normal packages and effort=xhigh for heavy ones" in lower
    assert "newest live gemini neon at xhigh" in lower
    assert "target_model=neon, effort=xhigh, task_kind=review, mode=plan" in lower
    assert "codex and claude brains oversee and verify" in lower
    assert "sol or opus-class work is only for hard design or after two workhorse failures" in lower
    assert "newest live gemini neon xhigh for bounded decisions" in lower
    assert "newest live gemini carbon high for architecture/critical decisions" in lower
    assert "carbon is expensive and is used only for decisions" in lower
    assert "astra gives the final verdict" in lower
    assert "fable joins only when the owner asks (include_fable=true" in lower
    assert "project atlas" in lower
    assert "project_map op=brief" in lower
    assert "project_map op=intake" in lower

    assert "argon" not in lower
    assert "fable joins astra by default" not in lower


def test_bare_neon_resolves_to_newest_with_effort_tiers_and_versioned_slugs_pin(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _mock_agy_catalog(
        monkeypatch,
        "gemini-4-hydrogen-high",
        "gemini-4-neon-low",
        "gemini-4-neon-medium",
        "gemini-4-neon-high",
        "gemini-4-neon-xhigh",
        "gemini-4.5-neon-low",
        "gemini-4.5-neon-medium",
        "gemini-4.5-neon-high",
        "gemini-4.5-neon-xhigh",
    )
    monkeypatch.setattr(broker, "find_model_default", lambda *_a, **_kw: None)
    monkeypatch.setattr(broker, "resolve_project", lambda *_a, **_kw: broker.ProjectInfo("synth-proj", "."))

    high_res = broker.resolve_model_request({"target_agent": "antigravity", "target_model": "neon"})
    assert high_res["status"] == "resolved"
    assert high_res["target_model"] == "gemini-4.5-neon-high"
    assert high_res["effort"] == "high"

    xhigh_res = broker.resolve_model_request(
        {"target_agent": "antigravity", "target_model": "neon", "effort": "xhigh"}
    )
    assert xhigh_res["target_model"] == "gemini-4.5-neon-xhigh"
    assert xhigh_res["effort"] == "xhigh"

    phrase_res = broker.resolve_model_request({"target_model": "neon xhigh"})
    assert phrase_res["target_agent"] == "antigravity_cli"
    assert phrase_res["target_model"] == "gemini-4.5-neon-xhigh"
    assert phrase_res["effort"] == "xhigh"

    low_res = broker.resolve_model_request({"target_model": "neon", "effort": "low"})
    assert low_res["target_model"] == "gemini-4.5-neon-low"
    assert low_res["effort"] == "low"

    pinned_high = broker.resolve_model_request(
        {"target_agent": "antigravity", "target_model": "gemini-4-neon-high"}
    )
    assert pinned_high["target_model"] == "gemini-4-neon-high"
    assert pinned_high["effort"] == "high"
    assert pinned_high["source"] == "explicit_request"

    pinned_xhigh = broker.resolve_model_request(
        {"target_agent": "antigravity", "target_model": "gemini-4-neon-xhigh"}
    )
    assert pinned_xhigh["target_model"] == "gemini-4-neon-xhigh"
    assert pinned_xhigh["effort"] == "xhigh"

    cli_model, cli_effort = broker.resolve_cli_model_and_effort("antigravity", "neon", "xhigh", None)
    assert cli_model == "gemini-4.5-neon-high"
    assert cli_effort == "xhigh"


def test_first_touch_atlas_pointer_emitted_once_per_session_bounded_and_fail_open(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("AGENT_BROKER_HOME", str(tmp_path))
    monkeypatch.setenv("AGENT_BROKER_CHILD", "0")
    monkeypatch.setenv("AGENT_BROKER_PROJECT_CONTEXT", "1")
    monkeypatch.setattr(routing_gate, "BROKER_HOME", tmp_path)
    monkeypatch.setattr(routing_gate, "STATE_DIR", tmp_path / "routing-gate")
    monkeypatch.setattr(routing_gate, "DB_PATH", tmp_path / "state.sqlite")
    monkeypatch.setattr(routing_gate, "EVIDENCE_DIR", tmp_path / "context-evidence")

    alpha = project_resolver.Entry(
        id="synth-alpha",
        root=str(tmp_path / "repo-alpha"),
        out_dir=str(tmp_path / "out-alpha"),
        aliases=("synth-alpha", "alpha service"),
        label="Synthetic Alpha",
        atlas={"display_name": "Alpha Service Very Long Display Name " + ("X" * 90)},
    )
    beta = project_resolver.Entry(
        id="synth-beta",
        root=str(tmp_path / "repo-beta"),
        out_dir=str(tmp_path / "out-beta"),
        aliases=("synth-beta", "beta service"),
        label="Synthetic Beta",
    )
    registry = {"synth-alpha": alpha, "synth-beta": beta}

    monkeypatch.setattr(project_resolver, "load_registry", lambda: registry)
    monkeypatch.setattr(project_notes, "read_cached_first_touch", lambda _pid: None)
    monkeypatch.setattr(project_notes, "record_activity", lambda *_a, **_kw: None)

    def _fake_resolve(prompt_text: str, _cwd, _reg, active_ids=None):
        low = prompt_text.lower()
        if "alpha" in low:
            return project_resolver.Resolution(ids=("synth-alpha",), reasons={"synth-alpha": "alias"})
        if "beta" in low:
            return project_resolver.Resolution(ids=("synth-beta",), reasons={"synth-beta": "alias"})
        return project_resolver.Resolution(ids=(), reasons={})

    monkeypatch.setattr(project_resolver, "resolve", _fake_resolve)

    turn1 = routing_gate.user_prompt_submit({"session_id": "atlas-sess-1", "prompt": "check synth-alpha"})
    ctx1 = turn1["hookSpecificOutput"]["additionalContext"]
    atlas_lines1 = [ln for ln in ctx1.splitlines() if ln.startswith("Atlas: ")]
    assert len(atlas_lines1) == 1
    assert atlas_lines1[0].endswith(" - call project_map op=brief once")
    assert "Alpha Service Very Long Display Name" in atlas_lines1[0]
    assert len(atlas_lines1[0]) <= 120

    direct_pointer = routing_gate._project_context_pointer("atlas-sess-direct", "check synth-alpha")
    assert len(direct_pointer) <= 700
    assert any(ln.startswith("Atlas: ") and len(ln) <= 120 for ln in direct_pointer.splitlines())

    turn2 = routing_gate.user_prompt_submit({"session_id": "atlas-sess-1", "prompt": "recheck synth-alpha"})
    ctx2 = (turn2.get("hookSpecificOutput") or {}).get("additionalContext", "")
    assert "Atlas: " not in ctx2

    turn3 = routing_gate.user_prompt_submit({"session_id": "atlas-sess-1", "prompt": "switch to synth-beta"})
    ctx3 = (turn3.get("hookSpecificOutput") or {}).get("additionalContext", "")
    assert "synth-beta" in ctx3
    atlas_lines3 = [ln for ln in ctx3.splitlines() if ln.startswith("Atlas: ")]
    assert len(atlas_lines3) == 1
    assert "Synthetic Beta" in atlas_lines3[0]
    assert atlas_lines3[0].endswith(" - call project_map op=brief once")

    # Returning to an already-emitted project does not emit a duplicate Atlas line.
    turn4 = routing_gate.user_prompt_submit({"session_id": "atlas-sess-1", "prompt": "back to synth-alpha"})
    ctx4 = (turn4.get("hookSpecificOutput") or {}).get("additionalContext", "")
    assert "synth-alpha" in ctx4
    assert "Atlas: " not in ctx4

    # Fail open when registry or pointer internals raise.
    monkeypatch.setattr(project_resolver, "load_registry", mock.MagicMock(side_effect=RuntimeError("db corrupt")))
    turn_err = routing_gate.user_prompt_submit({"session_id": "atlas-sess-err", "prompt": "check synth-alpha"})
    assert isinstance(turn_err, dict)
    assert "Atlas: " not in (turn_err.get("hookSpecificOutput") or {}).get("additionalContext", "")


def test_record_work_memory_forwards_origin_id_to_project_notes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    repo = tmp_path / "repo"
    out_dir = tmp_path / "out"
    repo.mkdir()
    out_dir.mkdir()
    monkeypatch.setattr(broker, "BROKER_DIR", tmp_path)
    monkeypatch.setattr(broker, "DB_PATH", tmp_path / "state.sqlite")

    entry = project_resolver.Entry(
        id="synth-proj",
        root=str(repo),
        out_dir=str(out_dir),
        aliases=("synth-proj",),
        label="Synthetic Project",
    )
    monkeypatch.setattr(project_resolver, "load_registry", lambda: {"synth-proj": entry})
    monkeypatch.setattr(
        broker,
        "resolve_project",
        lambda _p=None: broker.ProjectInfo("synth-proj", str(repo)),
    )

    monkeypatch.setenv("AGENT_BROKER_HOME", str(tmp_path))
    monkeypatch.setattr(project_notes, "BROKER_HOME", tmp_path) if hasattr(project_notes, "BROKER_HOME") else None

    captured_calls: list[dict[str, object]] = []
    real_add_note = project_notes.add_note

    def _spy_add_note(*args, **kwargs):
        captured_calls.append({"args": args, "kwargs": dict(kwargs)})
        return real_add_note(*args, **kwargs)

    monkeypatch.setattr(project_notes, "add_note", _spy_add_note)
    monkeypatch.setattr(project_notes, "record_activity", lambda *_a, **_kw: None)
    monkeypatch.setattr(project_notes, "write_cache", lambda *_a, **_kw: None)

    res = broker.record_work_memory(
        project="synth-proj",
        topic="atlas",
        agent="claude",
        summary="Forwarded note carries origin_id for deduplication.",
        outcome="decision",
        evidence="module.py:10",
    )

    assert len(captured_calls) == 1
    assert captured_calls[0]["kwargs"].get("origin_id") == str(res["id"])
    stored = project_notes.list_notes("synth-proj")
    assert len(stored) == 1
    assert stored[0]["origin_id"] == str(res["id"])


def _isolate_gate_paths(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    broker_home = tmp_path / "broker-home"
    state_dir = broker_home / "routing-gate"
    state_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("AGENT_BROKER_HOME", str(broker_home))
    monkeypatch.setenv("AGENT_BROKER_CHILD", "0")
    monkeypatch.setenv("AGENT_BROKER_PROJECT_CONTEXT", "1")
    monkeypatch.setattr(routing_gate, "BROKER_HOME", broker_home)
    monkeypatch.setattr(routing_gate, "STATE_DIR", state_dir)
    monkeypatch.setattr(routing_gate, "DB_PATH", broker_home / "state.sqlite")
    monkeypatch.setattr(routing_gate, "EVIDENCE_DIR", broker_home / "context-evidence")


def test_project_map_exempt_ops_not_counted_and_import_export_counted(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _isolate_gate_paths(monkeypatch, tmp_path)
    monkeypatch.setattr(routing_gate, "DIRECT_LABOUR_LIMIT", 1)

    name_forms = (
        "mcp__agent_switchboard__project_map",
        "mcp__agent-switchboard__project_map",
        "mcp__agent_switchboard__project-map",
        "mcp__agent-switchboard__project-map",
        "project_map",
        "project-map",
    )
    exempt_ops = (
        "brief",
        "search",
        "why",
        "relate",
        "timeline",
        "health",
        "intake",
        "open_issue",
        "record",
        "verify_anchor",
        "declare_area",
    )

    for idx, tool_name in enumerate(name_forms):
        for op in exempt_ops:
            assert routing_gate._direct_labour_category(tool_name, {"op": op}) is None
            res = routing_gate.pre_tool_use({
                "session_id": "pm-exempt-sess",
                "tool_use_id": f"pm-exempt-{idx}-{op}",
                "tool_name": tool_name,
                "tool_input": {"op": op, "project": "synth-alpha"},
                "_switchboard_host": "claude",
            })
            assert res == {}
        assert routing_gate._direct_labour_category(tool_name, {}) is None

    state = routing_gate._read_state("pm-exempt-sess")
    assert int(state.get("direct_labour_count") or 0) == 0
    assert int(state.get("direct_labour_since_relief") or 0) == 0

    # import_history and export still count as "evidence" and deny past the cap across all name forms.
    for idx, tool_name in enumerate(name_forms):
        for counted_op in ("import_history", "export"):
            assert routing_gate._direct_labour_category(tool_name, {"op": counted_op}) == "evidence"
            sid = f"pm-counted-{idx}-{counted_op}"
            first = routing_gate.pre_tool_use({
                "session_id": sid,
                "tool_use_id": f"{sid}-1",
                "tool_name": tool_name,
                "tool_input": {"op": counted_op, "project": "synth-alpha"},
                "_switchboard_host": "codex",
            })
            assert first == {}
            second = routing_gate.pre_tool_use({
                "session_id": sid,
                "tool_use_id": f"{sid}-2",
                "tool_name": tool_name,
                "tool_input": {"op": counted_op, "project": "synth-alpha"},
                "_switchboard_host": "codex",
            })
            assert second.get("hookSpecificOutput", {}).get("permissionDecision") == "deny"


def test_child_guard_blocks_project_map_all_name_forms(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _isolate_gate_paths(monkeypatch, tmp_path)
    monkeypatch.setenv("AGENT_BROKER_CHILD", "1")

    for idx, tool_name in enumerate((
        "project_map",
        "project-map",
        "mcp__agent_switchboard__project_map",
        "mcp__agent-switchboard__project_map",
        "mcp__agent_switchboard__project-map",
        "mcp__agent-switchboard__project-map",
    )):
        assert routing_gate._is_child_guarded_tool(tool_name)
        res = routing_gate.pre_tool_use({
            "session_id": "pm-child-sess",
            "tool_use_id": f"pm-child-{idx}",
            "tool_name": tool_name,
            "tool_input": {"op": "brief", "project": "synth-alpha"},
            "_switchboard_host": "claude",
        })
        assert res.get("hookSpecificOutput", {}).get("permissionDecision") == "deny"


def test_atlas_pointer_lock_or_write_failure_and_concurrency_no_duplicate(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _isolate_gate_paths(monkeypatch, tmp_path)

    alpha = project_resolver.Entry(
        id="synth-alpha",
        root=str(tmp_path / "repo-alpha"),
        out_dir=str(tmp_path / "out-alpha"),
        aliases=("synth-alpha",),
        label="Synthetic Alpha",
    )
    registry = {"synth-alpha": alpha}
    monkeypatch.setattr(project_resolver, "load_registry", lambda: registry)
    monkeypatch.setattr(project_notes, "read_cached_first_touch", lambda _pid: None)
    monkeypatch.setattr(project_notes, "record_activity", lambda *_a, **_kw: None)
    monkeypatch.setattr(
        project_resolver,
        "resolve",
        lambda prompt_text, _cwd, _reg, active_ids=None: project_resolver.Resolution(
            ids=("synth-alpha",) if "alpha" in prompt_text.lower() else (),
            reasons={"synth-alpha": "alias"} if "alpha" in prompt_text.lower() else {},
        ),
    )

    # 1. FileLock timeout fails open and emits no Atlas pointer; retry succeeds once.
    class FailingLock:
        def __init__(self, *_a, **_kw):
            pass

        def __enter__(self):
            raise TimeoutError("simulated lock timeout")

        def __exit__(self, *_a):
            return None

    with mock.patch.object(atomic_io, "FileLock", FailingLock):
        locked_out = routing_gate.user_prompt_submit(
            {"session_id": "atlas-lock-fail", "prompt": "check synth-alpha"}
        )
        assert isinstance(locked_out, dict)
        assert "Atlas: " not in (locked_out.get("hookSpecificOutput") or {}).get("additionalContext", "")
        assert routing_gate._project_context_pointer("atlas-lock-fail", "check synth-alpha") == ""

    after_lock = routing_gate.user_prompt_submit(
        {"session_id": "atlas-lock-fail", "prompt": "check synth-alpha"}
    )
    ctx_after = (after_lock.get("hookSpecificOutput") or {}).get("additionalContext", "")
    assert sum(ln.startswith("Atlas: ") for ln in ctx_after.splitlines()) == 1
    repeat_after = routing_gate.user_prompt_submit(
        {"session_id": "atlas-lock-fail", "prompt": "check synth-alpha"}
    )
    assert "Atlas: " not in (repeat_after.get("hookSpecificOutput") or {}).get("additionalContext", "")

    # 2. _write_state failure fails open and does not emit or record emission; subsequent call emits once.
    with mock.patch.object(routing_gate, "_write_state", side_effect=OSError("disk full")):
        write_err = routing_gate.user_prompt_submit(
            {"session_id": "atlas-write-fail", "prompt": "check synth-alpha"}
        )
        assert isinstance(write_err, dict)
        assert "Atlas: " not in (write_err.get("hookSpecificOutput") or {}).get("additionalContext", "")
        assert routing_gate._project_context_pointer("atlas-write-fail", "check synth-alpha") == ""

    after_write = routing_gate.user_prompt_submit(
        {"session_id": "atlas-write-fail", "prompt": "check synth-alpha"}
    )
    ctx_write = (after_write.get("hookSpecificOutput") or {}).get("additionalContext", "")
    assert sum(ln.startswith("Atlas: ") for ln in ctx_write.splitlines()) == 1

    # 3. Concurrent calls for the same session serialize under the lock and emit Atlas exactly once.
    def _call(_idx: int) -> str:
        return routing_gate._project_context_pointer("atlas-concurrent", "check synth-alpha")

    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(_call, range(6)))

    atlas_hits = [
        ln
        for out in results
        for ln in out.splitlines()
        if ln.startswith("Atlas: ")
    ]
    assert len(atlas_hits) == 1
    state_conc = routing_gate._read_state("atlas-concurrent")
    assert state_conc.get("atlas_pointer_emitted") == {"synth-alpha": True}


def test_long_matched_text_preserves_atlas_line_or_retries_and_reset_preserves_map(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _isolate_gate_paths(monkeypatch, tmp_path)

    alpha = project_resolver.Entry(
        id="synth-alpha",
        root=str(tmp_path / "repo-alpha"),
        out_dir=str(tmp_path / "out-alpha"),
        aliases=("synth-alpha",),
        label="Synthetic Alpha",
    )
    beta = project_resolver.Entry(
        id="synth-beta",
        root=str(tmp_path / "repo-beta"),
        out_dir=str(tmp_path / "out-beta"),
        aliases=("synth-beta",),
        label="Synthetic Beta",
    )
    registry = {"synth-alpha": alpha, "synth-beta": beta}
    monkeypatch.setattr(project_resolver, "load_registry", lambda: registry)
    monkeypatch.setattr(project_notes, "record_activity", lambda *_a, **_kw: None)

    # Case A: cached_touch (~605 chars) + " Also matched: synth-beta ..." would exceed 655 chars,
    # pushing out the Atlas line unless room is reserved first.
    long_touch = "Switchboard project: synth-alpha. " + ("N" * 570)
    monkeypatch.setattr(project_notes, "read_cached_first_touch", lambda _pid: long_touch)
    monkeypatch.setattr(
        project_resolver,
        "resolve",
        lambda *_a, **_kw: project_resolver.Resolution(
            ids=("synth-alpha", "synth-beta"),
            reasons={"synth-alpha": "alias", "synth-beta": "alias"},
        ),
    )

    out_a = routing_gate._project_context_pointer("atlas-long-reserve", "check synth-alpha and synth-beta")
    assert len(out_a) <= 700
    atlas_a = [ln for ln in out_a.splitlines() if ln.startswith("Atlas: ")]
    assert len(atlas_a) == 1
    assert "Synthetic Alpha" in atlas_a[0]
    assert routing_gate._read_state("atlas-long-reserve").get("atlas_pointer_emitted") == {
        "synth-alpha": True
    }

    # Case B: single-project cached_touch that alone is 680 chars leaves < 45 chars for Atlas on turn 1;
    # Atlas is not falsely marked emitted and succeeds on the next turn retry.
    huge_touch = "Switchboard project: synth-alpha. " + ("H" * 646)
    assert len(huge_touch) == 680
    monkeypatch.setattr(project_notes, "read_cached_first_touch", lambda _pid: huge_touch)
    monkeypatch.setattr(
        project_resolver,
        "resolve",
        lambda *_a, **_kw: project_resolver.Resolution(
            ids=("synth-alpha",), reasons={"synth-alpha": "alias"}
        ),
    )

    turn1 = routing_gate._project_context_pointer("atlas-long-retry", "check synth-alpha")
    assert len(turn1) <= 700
    assert "Atlas: " not in turn1
    assert not routing_gate._read_state("atlas-long-retry").get("atlas_pointer_emitted")

    turn2 = routing_gate._project_context_pointer("atlas-long-retry", "recheck synth-alpha")
    atlas_retry = [ln for ln in turn2.splitlines() if ln.startswith("Atlas: ")]
    assert len(atlas_retry) == 1
    assert "Synthetic Alpha" in atlas_retry[0]
    assert routing_gate._read_state("atlas-long-retry").get("atlas_pointer_emitted") == {
        "synth-alpha": True
    }

    turn3 = routing_gate._project_context_pointer("atlas-long-retry", "third synth-alpha")
    assert turn3 == ""

    # reset_turn_state keeps valid per-project map and drops legacy bool / malformed shapes.
    routing_gate._write_state(
        "atlas-reset-valid",
        {"atlas_pointer_emitted": {"synth-alpha": True, "synth-beta": True}, "mutated": True},
    )
    routing_gate.reset_turn_state("atlas-reset-valid")
    st_valid = routing_gate._read_state("atlas-reset-valid")
    assert st_valid.get("atlas_pointer_emitted") == {"synth-alpha": True, "synth-beta": True}
    assert "mutated" not in st_valid

    for idx, bad_val in enumerate((True, ["synth-alpha"], {"synth-alpha": False})):
        sid = f"atlas-reset-bad-{idx}"
        routing_gate._write_state(sid, {"atlas_pointer_emitted": bad_val})
        routing_gate.reset_turn_state(sid)
        assert "atlas_pointer_emitted" not in routing_gate._read_state(sid)
