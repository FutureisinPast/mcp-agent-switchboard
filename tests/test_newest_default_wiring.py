"""Hermetic wiring tests for multi-copy CLI discovery and model-release pins (WP-201-P2B-WIRING)."""

from __future__ import annotations

import copy
import json
import os
from pathlib import Path
import threading
import time
from unittest import mock

import pytest

import agent_broker_mcp as broker
import cli_copies
import model_releases
import owner_settings


def _touch_fake_cli(path: Path, content: str = "fake-cli") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return path


def _make_codex_ext(root: Path, folder_name: str, content: str = "codex-ext") -> Path:
    return _touch_fake_cli(
        root / folder_name / "bin" / "windows-x86_64" / "codex.exe",
        content,
    )


def _make_claude_ext(root: Path, folder_name: str, content: str = "claude-ext") -> Path:
    return _touch_fake_cli(
        root / folder_name / "resources" / "native-binary" / "claude.exe",
        content,
    )


def _brief(title: str = "Choose approach") -> dict:
    return {
        "decision": title,
        "constraints": ["Keep existing behavior intact"],
        "options": [{"id": "A", "summary": "Option A"}, {"id": "B", "summary": "Option B"}],
        "proposed_choice": "A",
        "questions": ["Is Option A safe?"],
        "evidence": [{"ref": "agent_broker_mcp.py:1", "claim": "verified"}],
    }


def test_conftest_defaults_discovery_off_and_empty_extension_roots():
    assert os.environ.get("AGENT_BROKER_MODEL_DISCOVERY") == "0"
    assert os.environ.get("AGENT_BROKER_IDE_EXTENSION_ROOTS") == ""


def test_discovery_off_equals_today_and_never_searches_extensions_or_starts_programs(
    tmp_path, monkeypatch
):
    ext_root = tmp_path / "ext-root"
    _make_codex_ext(ext_root, "openai.chatgpt-0.5.0-win32-x64")
    _make_claude_ext(ext_root, "anthropic.claude-code-2.5.0-win32-x64")
    configured_codex = _touch_fake_cli(tmp_path / "bin" / "codex.exe")
    configured_claude = _touch_fake_cli(tmp_path / "bin" / "claude.exe")

    monkeypatch.setenv("AGENT_BROKER_MODEL_DISCOVERY", "0")
    monkeypatch.setenv("AGENT_BROKER_IDE_EXTENSION_ROOTS", str(ext_root))
    monkeypatch.setattr(Path, "home", lambda: tmp_path / "empty-home")
    monkeypatch.setattr(broker.shutil, "which", lambda _name: None)
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "empty-local"))

    cfg = {"codex_path": str(configured_codex), "claude_path": str(configured_claude)}
    monkeypatch.setattr(broker, "load_config", lambda: dict(cfg))

    for mod, attr in (
        (cli_copies, "codex_extension_copies"),
        (cli_copies, "claude_extension_copies"),
        (cli_copies, "codex_copies"),
        (cli_copies, "claude_models"),
        (cli_copies, "cli_version"),
        (cli_copies, "newest_copy"),
        (cli_copies, "read_claude_alias"),
        (cli_copies, "scan_claude_ids"),
    ):
        monkeypatch.setattr(
            mod,
            attr,
            lambda *_a, _attr=attr, **_kw: (_ for _ in ()).throw(
                AssertionError(f"cli_copies.{_attr} must not run when discovery is 0")
            ),
        )

    monkeypatch.setattr(
        broker,
        "run_json_command",
        lambda cmd, **_kw: {"models": [{"slug": "gpt-6.2-astra"}]}
        if cmd[0] == str(configured_codex)
        else None,
    )

    assert broker.discover_codex_candidates(cfg) == [str(configured_codex)]
    assert broker._codex_copies(cfg) == []
    assert broker.discover_codex(cfg, required_model="gpt-6.3-astra") == str(configured_codex)
    codex_models = broker.discover_codex_models()
    assert any(m["id"] == "gpt-6.2-astra" and m["source"] == "codex-debug" for m in codex_models)
    assert not (Path(broker.BROKER_DIR) / "codex-models.json").exists()
    assert not (Path(broker.BROKER_DIR) / model_releases.RELEASES_FILE).exists()

    assert broker.discover_claude_cli(cfg) == str(configured_claude)
    assert broker.discover_claude_models() == [
        dict(item) for item in broker.STATIC_CLAUDE_MODELS if item["id"]
    ]
    assert not (Path(broker.BROKER_DIR) / "claude-models.json").exists()


def test_item1_discover_codex_candidates_appends_extension_copies_and_deduplicates(
    tmp_path, monkeypatch
):
    ext_root_1 = tmp_path / "ext-1"
    ext_root_2 = tmp_path / "ext-2"
    configured = _touch_fake_cli(tmp_path / "configured" / "codex.exe")
    ext_old = _make_codex_ext(ext_root_1, "openai.chatgpt-0.4.0-win32-x64")
    ext_new = _make_codex_ext(ext_root_2, "openai.chatgpt-0.5.0-win32-x64")

    monkeypatch.setenv("AGENT_BROKER_MODEL_DISCOVERY", "1")
    monkeypatch.setenv(
        "AGENT_BROKER_IDE_EXTENSION_ROOTS", f"{ext_root_1}{os.pathsep}{ext_root_2}"
    )
    monkeypatch.setattr(Path, "home", lambda: tmp_path / "home")
    monkeypatch.setattr(broker.shutil, "which", lambda _name: None)
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))

    # Duplicate of configured path inside an extension root is deduplicated while order stays intact.
    monkeypatch.setattr(
        cli_copies,
        "codex_extension_copies",
        lambda: [str(configured), str(ext_old), str(ext_new)],
    )
    candidates = broker.discover_codex_candidates({"codex_path": str(configured)})
    assert candidates == [str(configured), str(ext_old), str(ext_new)]


def test_item2_codex_copies_missing_changed_and_stale_while_refresh(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_BROKER_MODEL_DISCOVERY", "1")
    monkeypatch.setattr(Path, "home", lambda: tmp_path / "home")
    monkeypatch.setattr(broker.shutil, "which", lambda _name: None)
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))

    codex_a = _touch_fake_cli(tmp_path / "codex-a.exe", "v1-a")
    codex_b = _touch_fake_cli(tmp_path / "codex-b.exe", "v1-b")
    cfg = {"codex_path": str(codex_a)}
    monkeypatch.setattr(broker, "discover_codex_candidates", lambda _c: [str(codex_a), str(codex_b)])

    catalogs = {
        str(codex_a): [{"slug": "gpt-6.2-sol"}],
        str(codex_b): [{"slug": "gpt-6.3-astra"}],
    }
    versions = {str(codex_a): "codex-cli 0.140.0", str(codex_b): "codex-cli 0.150.0"}
    fetch_calls: list[tuple[list[str], int | None]] = []

    def fake_run_json(cmd, cwd=None, timeout=20):
        fetch_calls.append((list(cmd), timeout))
        return {"models": list(catalogs[cmd[0]])}

    monkeypatch.setattr(broker, "run_json_command", fake_run_json)
    monkeypatch.setattr(cli_copies, "cli_version", lambda p, timeout=10: versions.get(str(p)))

    # 1. Missing list -> fetches synchronously now.
    first = broker._codex_copies(cfg)
    assert len(first) == 2
    assert {c[0][0] for c in fetch_calls} == {str(codex_a), str(codex_b)}
    assert all(c[0][1:] == ["debug", "models"] and c[1] == 25 for c in fetch_calls)

    # 2. Within 600s -> returns stored list at once without probing or spawning a refresh thread.
    fetch_calls.clear()
    second = broker._codex_copies(cfg)
    assert fetch_calls == []
    assert broker._CODEX_REFRESH_THREAD is None
    assert [c.path for c in second] == [str(codex_a), str(codex_b)]

    # 3. Over 600s since last refresh -> returns stored list immediately and starts ONE daemon thread.
    cache_path = Path(broker.BROKER_DIR) / "codex-models.json"
    cache_data = json.loads(cache_path.read_text(encoding="utf-8"))
    for entry in cache_data["copies"].values():
        entry["observed_at"] = time.time() - 700.0
    cache_path.write_text(json.dumps(cache_data), encoding="utf-8")
    with broker._CODEX_REFRESH_LOCK:
        broker._CODEX_LAST_REFRESH_AT = time.monotonic() - 700.0

    catalogs[str(codex_b)] = [{"slug": "gpt-6.4-astra"}]
    bg_entered = threading.Event()
    bg_release = threading.Event()

    def blocking_run_json(cmd, cwd=None, timeout=20):
        fetch_calls.append((list(cmd), timeout))
        if cmd[0] == str(codex_b):
            bg_entered.set()
            bg_release.wait(timeout=5.0)
        return {"models": list(catalogs[cmd[0]])}

    monkeypatch.setattr(broker, "run_json_command", blocking_run_json)

    third = broker._codex_copies(cfg)
    assert third[1].models[0]["slug"] == "gpt-6.3-astra"
    thread_one = broker._CODEX_REFRESH_THREAD
    assert thread_one is not None and thread_one.daemon is True
    assert bg_entered.wait(timeout=3.0)

    # Second call while thread is in flight must not spawn a second refresh thread.
    fourth = broker._codex_copies(cfg)
    assert fourth[1].models[0]["slug"] == "gpt-6.3-astra"
    assert broker._CODEX_REFRESH_THREAD is thread_one

    bg_release.set()
    thread_one.join(timeout=3.0)
    assert not thread_one.is_alive()

    fetch_calls.clear()
    fifth = broker._codex_copies(cfg)
    assert fetch_calls == []
    assert fifth[1].models[0]["slug"] == "gpt-6.4-astra"

    # 4. Changed program file -> fetches synchronously now.
    monkeypatch.setattr(broker, "run_json_command", fake_run_json)
    catalogs[str(codex_b)] = [{"slug": "gpt-6.5-astra"}]
    codex_b.write_text("v2-b-longer-binary", encoding="utf-8")
    sixth = broker._codex_copies(cfg)
    assert [c[0][0] for c in fetch_calls] == [str(codex_b)]
    assert sixth[1].models[0]["slug"] == "gpt-6.5-astra"


def test_items3_4_extension_codex_becomes_newest_and_runs_only_new_model_on_extension_copy(
    tmp_path, monkeypatch
):
    ext_root = tmp_path / "ext-root"
    configured = _touch_fake_cli(tmp_path / "configured" / "codex.exe", "old-codex")
    ext_copy = _make_codex_ext(ext_root, "openai.chatgpt-0.5.0-win32-x64", "new-codex-ext")

    monkeypatch.setenv("AGENT_BROKER_MODEL_DISCOVERY", "1")
    monkeypatch.setenv("AGENT_BROKER_IDE_EXTENSION_ROOTS", str(ext_root))
    monkeypatch.setattr(Path, "home", lambda: tmp_path / "home")
    monkeypatch.setattr(broker.shutil, "which", lambda _name: None)
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))

    cfg = {"codex_path": str(configured)}
    monkeypatch.setattr(broker, "load_config", lambda: dict(cfg))

    debug_payloads = {
        str(configured): {
            "models": [
                {"slug": "gpt-6-astra", "display_name": "GPT-6 Astra", "visibility": "list", "priority": 5},
                {"slug": "gpt-6.2-sol", "display_name": "GPT-6.2 Sol", "visibility": "list", "priority": 1},
                {"slug": "gpt-6-luna", "display_name": "GPT-6 Luna", "visibility": "list", "priority": 2},
            ]
        },
        str(ext_copy): {
            "models": [
                {"slug": "gpt-6.3-astra", "display_name": "GPT-6.3 Astra", "visibility": "list", "priority": 1},
                {"slug": "gpt-6.2-sol", "display_name": "GPT-6.2 Sol", "visibility": "list", "priority": 2},
                {"slug": "gpt-6-luna", "display_name": "GPT-6 Luna", "visibility": "list", "priority": 3},
                {"slug": "gpt-9-secret", "display_name": "Hidden", "visibility": "hidden", "priority": 0},
            ]
        },
    }
    monkeypatch.setattr(
        broker,
        "run_json_command",
        lambda cmd, **_kw: copy.deepcopy(debug_payloads[cmd[0]]),
    )
    monkeypatch.setattr(
        cli_copies,
        "cli_version",
        lambda p, timeout=10: "0.140.0" if str(p) == str(configured) else "0.150.0",
    )

    models = broker.discover_codex_models()
    live_ids = {m["id"] for m in models if m.get("source") == "codex-debug"}
    assert "gpt-6.3-astra" in live_ids
    assert broker.current_codex_role_model("frontier") == "gpt-6.3-astra"
    assert broker.match_model_request("codex", "astra")["model"] == "gpt-6.3-astra"

    # Hidden model is excluded from model_releases.record_live; stale configured copy never lowers release head.
    releases = model_releases.load_releases()
    assert releases["vendors"]["codex"]["astra"]["newest"] == "gpt-6.3-astra"
    assert releases["vendors"]["codex"]["astra"]["source"] == "codex 0.150.0"
    assert "secret" not in releases["vendors"]["codex"]

    # discover_codex without required_model stays on configured; stored lists route per model without probing.
    monkeypatch.setattr(
        broker,
        "_codex_cli_advertises_model",
        lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("stored list should match without probing")),
    )
    assert broker.discover_codex(cfg) == str(configured)
    assert broker.discover_codex(cfg, required_model="gpt-6.3-astra") == str(ext_copy)
    assert broker.discover_codex(cfg, required_model="gpt-6.2-sol") == str(configured)

    # Fallback probing when no stored list contains the requested model.
    probe_calls: list[str] = []
    monkeypatch.setattr(
        broker,
        "_codex_cli_advertises_model",
        lambda c, _m: probe_calls.append(c) or False,
    )
    assert broker.discover_codex(cfg, required_model="gpt-6.9-unlisted") == str(configured)
    assert probe_calls == [str(configured), str(ext_copy)]

    # End-to-end consult_codex uses extension copy for gpt-6.3-astra and configured copy for gpt-6.2-sol.
    monkeypatch.setattr(broker, "resolve_project", lambda _p: broker.ProjectInfo("p", str(tmp_path)))
    monkeypatch.setattr(broker, "_codex_rollout_path_by_thread_id", lambda _tid: None)
    ran_commands: list[list[str]] = []

    def fake_run_process(cmd, _cwd, _prompt, timeout=None):
        ran_commands.append(list(cmd))
        out = "\n".join([
            json.dumps({"type": "thread.started", "thread_id": "t-1"}),
            json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "ok"}}),
        ])
        return 0, out, ""

    monkeypatch.setattr(broker, "run_process", fake_run_process)
    broker.consult_codex(str(tmp_path), "check astra", model_name="gpt-6.3-astra")
    broker.consult_codex(str(tmp_path), "check sol", model_name="gpt-6.2-sol")
    assert ran_commands[0][0] == str(ext_copy)
    assert ran_commands[1][0] == str(configured)


def test_item4_discover_codex_models_falls_back_when_best_copy_empty(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_BROKER_MODEL_DISCOVERY", "1")
    configured = _touch_fake_cli(tmp_path / "codex.exe")
    monkeypatch.setattr(broker, "load_config", lambda: {"codex_path": str(configured)})
    monkeypatch.setattr(broker, "_codex_copies", lambda _cfg: [])
    monkeypatch.setattr(broker, "discover_codex", lambda _cfg: str(configured))
    monkeypatch.setattr(
        broker,
        "run_json_command",
        lambda *_a, **_kw: {"models": [{"slug": "gpt-6.1-sol", "display_name": "GPT-6.1 Sol"}]},
    )

    models = broker.discover_codex_models()
    assert any(m["id"] == "gpt-6.1-sol" and m["source"] == "codex-debug" for m in models)


def test_item5_codex_family_request_live_only_visibility_and_dynamic_families():
    choices = [
        {"id": "gpt-9-astra", "source": "static"},
        {"id": "gpt-8-sol", "source": "config"},
        {"id": "gpt-9-terra", "source": "codex-debug", "visibility": "hidden"},
        {"id": "gpt-6.2-astra", "source": "codex-debug", "visibility": "list"},
        {"id": "gpt-6.2-sol", "source": "codex-debug"},
        {"id": "gpt-6.1-terra", "source": "codex-debug", "visibility": "list"},
        {"id": "gpt-5.4-mini", "source": "codex-debug", "visibility": "list"},
        {"id": "gpt-6-mini", "source": "codex-debug", "visibility": "list"},
        {"id": "gpt-6.2-nova", "source": "codex-debug"},
        {"id": "gpt-7-nova", "source": "codex-debug", "visibility": "hidden"},
    ]
    assert broker._codex_family_request("astra", choices)["id"] == "gpt-6.2-astra"
    assert broker._codex_family_request("sol", choices)["id"] == "gpt-6.2-sol"
    assert broker._codex_family_request("terra", choices)["id"] == "gpt-6.1-terra"
    assert broker._codex_family_request("mini", choices)["id"] == "gpt-6-mini"
    assert broker._codex_family_request("nova", choices)["id"] == "gpt-6.2-nova"
    assert broker._codex_family_request("gpt 6 nova", choices)["id"] == "gpt-6.2-nova"
    assert broker._codex_family_request("6 mini", choices)["id"] == "gpt-6-mini"
    assert broker._codex_family_request("unknownfam", choices) is None
    # Exact ids are never rewritten.
    assert broker._codex_family_request("gpt 6.1 terra", choices) is None
    assert broker._codex_family_request("gpt 5.4 mini", choices) is None


def test_item6_effective_owner_settings_expiry_pins_identity_and_exception_fallback(monkeypatch):
    cfg = owner_settings.default_settings()
    cfg["labour_mix"]["hosts"]["claude"] = [
        {"id": "cx-astra", "agent": "codex", "model": "gpt-6.2-astra", "effort": "high", "percent": 50},
        {"id": "cx-sol", "agent": "codex", "model": "gpt-6.2-sol", "effort": "medium", "percent": 25},
        {"id": "cx-terra", "agent": "codex", "model": "gpt-6.1-terra", "effort": "medium", "percent": 25},
    ]
    cfg["decision"]["bounded"]["verdicts"] = [
        {"id": "cx-ver", "agent": "codex", "model": "gpt-6.2-astra", "effort": "high", "percent": 100}
    ]
    saved = owner_settings.save(None, cfg, expected_revision=0)

    # Nothing expired -> returns exact same object identity as owner_settings.load().
    loaded = owner_settings.load()
    assert loaded is not None
    assert broker._effective_owner_settings() is loaded

    # Recording gpt-6.3-astra expires gpt-6.2-astra while gpt-6.2-sol and gpt-6.1-terra stay.
    model_releases.record_live(
        None, "codex", ["gpt-6.3-astra", "gpt-6.2-sol", "gpt-6.1-terra"], source="codex test"
    )
    eff = broker._effective_owner_settings()
    assert eff is not None
    claude_slots = {s["id"]: s for s in eff["labour_mix"]["hosts"]["claude"]}
    assert claude_slots["cx-astra"]["model"] == "astra"
    assert claude_slots["cx-sol"]["model"] == "gpt-6.2-sol"
    assert claude_slots["cx-terra"]["model"] == "gpt-6.1-terra"
    assert eff["decision"]["bounded"]["verdicts"][0]["model"] == "astra"

    # A pin with pinned_over='gpt-6.3-astra' stays on 6.2.
    cfg_pinned = copy.deepcopy(saved)
    cfg_pinned["labour_mix"]["hosts"]["claude"][0]["pinned_over"] = "gpt-6.3-astra"
    cfg_pinned["decision"]["bounded"]["verdicts"][0]["pinned_over"] = "gpt-6.3-astra"
    owner_settings.save(None, cfg_pinned, expected_revision=saved["revision"])
    eff_pinned = broker._effective_owner_settings()
    assert eff_pinned["labour_mix"]["hosts"]["claude"][0]["model"] == "gpt-6.2-astra"
    assert eff_pinned["decision"]["bounded"]["verdicts"][0]["model"] == "gpt-6.2-astra"

    # Exception in model_releases falls back to owner_settings.load().
    loaded_now = owner_settings.load()
    with mock.patch.object(
        model_releases,
        "load_releases",
        side_effect=RuntimeError("corrupt"),
    ):
        assert broker._effective_owner_settings() is loaded_now

    # Monkeypatching owner_settings.load is honored lazily at all 4 dispatch call sites.
    custom = owner_settings.default_settings()
    custom["decision"]["fable"] = "never"
    custom["decision"]["bounded"]["evaluators"] = [
        {"id": "off", "agent": "off", "percent": 100}
    ]
    custom["decision"]["bounded"]["verdicts"] = [
        {"id": "cx-astra", "agent": "codex", "model": "gpt-6.2-astra", "effort": "high", "percent": 100}
    ]
    custom["labour_mix"]["hosts"]["claude"] = [
        {"id": "cx-astra", "agent": "codex", "model": "gpt-6.2-astra", "effort": "high", "percent": 100}
    ]
    monkeypatch.setattr(owner_settings, "load", lambda *_a, **_kw: custom)
    assert broker._decision_fable_mode() == "never"
    assert broker._resolve_decision_evaluator_plan("bounded") == (None, None, None)

    codex_catalog = [
        {"id": "gpt-6.2-astra", "display": "gpt-6.2-astra", "aliases": [], "source": "codex-debug"},
        {"id": "gpt-6.3-astra", "display": "gpt-6.3-astra", "aliases": [], "source": "codex-debug"},
    ]
    monkeypatch.setattr(broker, "discover_codex_models", lambda *a, **k: list(codex_catalog))
    monkeypatch.setattr(
        broker,
        "list_agent_models",
        lambda *a, **k: {"catalogs": {"codex": {"models": list(codex_catalog)}}},
    )
    dispatched: list[dict] = []
    monkeypatch.setattr(
        broker,
        "consult",
        lambda agent, payload: dispatched.append({"agent": agent, **payload})
        or {
            "status": "completed",
            "response": "ok",
            "effort": payload.get("effort"),
            "actual_effort": payload.get("effort"),
            "actual_model": payload.get("target_model"),
            "model_attested": True,
        },
    )
    monkeypatch.setenv("AGENT_BROKER_CALLER", "claude-code")
    monkeypatch.setattr(broker, "_MCP_CLIENT_NAME", "claude-code")

    broker.route_agent_task({
        "prompt": "Implement WP-EFF-ROUTE",
        "target_agent": "antigravity",
        "target_model": "hydrogen",
        "surface": "cli",
        "task_kind": "implementation",
        "work_package_id": "WP-EFF-ROUTE",
    })
    assert dispatched[-1]["target_model"] == "gpt-6.3-astra"

    broker.consult_decision({
        "project": "p",
        "topic": "t",
        "session_id": "s-eff-dec",
        "work_package_id": "WP-EFF-DEC",
        "host": {"vendor": "claude", "model": "claude-opus-5-5"},
        "complexity": "bounded",
        "brief": _brief("Effective settings decision"),
    })
    assert dispatched[-1]["target_model"] == "gpt-6.3-astra"


def test_item7_discover_claude_cli_newest_and_wired_at_four_call_sites(tmp_path, monkeypatch):
    ext_root = tmp_path / "ext-root"
    configured = _touch_fake_cli(tmp_path / "bin" / "claude.exe", "old-claude")
    ext_old = _make_claude_ext(ext_root, "anthropic.claude-code-2.1.10-win32-x64", "ext-old")
    ext_new = _make_claude_ext(ext_root, "anthropic.claude-code-2.3.0-win32-x64", "ext-new")

    monkeypatch.setenv("AGENT_BROKER_MODEL_DISCOVERY", "1")
    monkeypatch.setenv("AGENT_BROKER_IDE_EXTENSION_ROOTS", str(ext_root))
    monkeypatch.setattr(broker.shutil, "which", lambda _name: None)

    versions = {
        str(configured): "2.1.5 (Claude Code)",
        str(ext_old): "2.1.10 (Claude Code)",
        str(ext_new): "2.3.0 (Claude Code)",
    }
    monkeypatch.setattr(cli_copies, "cli_version", lambda p, timeout=10: versions.get(str(p)))

    cfg = {"claude_path": str(configured)}
    assert broker.discover_claude_cli(cfg) == str(ext_new)
    assert broker.discover_claude_cli({}) == str(ext_new)

    # Configured path that is not an existing file returns unchanged without searching extensions.
    with mock.patch.object(broker, "find_executable", return_value="stub-claude"):
        assert broker.discover_claude_cli(cfg) == "stub-claude"

    # Verify all 4 call sites invoke discover_claude_cli and exact Claude id reaches CLI unchanged.
    discovered_calls: list[dict] = []
    real_discover_claude_cli = broker.discover_claude_cli

    def spy_discover_claude_cli(c):
        discovered_calls.append(dict(c))
        return real_discover_claude_cli(c)

    monkeypatch.setattr(broker, "discover_claude_cli", spy_discover_claude_cli)
    monkeypatch.setattr(broker, "load_config", lambda: dict(cfg))
    monkeypatch.setattr(broker, "resolve_project", lambda _p: broker.ProjectInfo("p", str(tmp_path)))
    monkeypatch.setattr(
        broker, "claude_empty_mcp_config_path", lambda: tmp_path / "empty-mcp.json"
    )

    seen_argv: list[list[str]] = []

    def fake_run_process(cmd, _cwd, _stdin_text, timeout=None):
        seen_argv.append(list(cmd))
        out = "\n".join([
            json.dumps({
                "type": "assistant",
                "message": {"model": "claude-opus-5-5", "content": [{"type": "text", "text": "ok"}]},
            }),
            json.dumps({"type": "result", "result": "ok"}),
        ])
        return 0, out, ""

    monkeypatch.setattr(broker, "run_process", fake_run_process)

    # 1) consult_claude
    res_cc = broker.consult_claude(str(tmp_path), "check", model_name="claude-opus-5-5", effort="high")
    assert res_cc.model_attested is True
    assert seen_argv[-1][0] == str(ext_new)
    assert seen_argv[-1][seen_argv[-1].index("--model") + 1] == "claude-opus-5-5"

    # 2) _debate_resolve
    side, path = broker._debate_resolve("claude", cfg)
    assert (side, path) == ("claude", str(ext_new))

    # 3) _cli_probe
    probe = broker._cli_probe(cfg, "claude")
    assert probe["path"] == str(ext_new)
    assert probe["found"] is True

    # 4) _route_agent_task_dispatch (surface='auto')
    monkeypatch.setenv("AGENT_BROKER_CALLER", "codex")
    monkeypatch.setattr(broker, "_MCP_CLIENT_NAME", "codex")
    monkeypatch.setattr(
        broker,
        "queue_claude_request",
        lambda *_a, **kw: {"id": "cl-req-1", "status": "queued", "cli_model": kw.get("cli_model")},
    )
    monkeypatch.setattr(
        broker,
        "await_inline_request",
        lambda _rid, _t: {"status": "completed", "response": "ok"},
    )
    routed = broker.route_agent_task({
        "prompt": "Check exact claude",
        "target_agent": "claude",
        "target_model": "claude-opus-5-5",
        "surface": "auto",
        "task_kind": "consult",
        "native_unavailable_reason": "test",
    })
    assert routed["route"] == "claude_code"
    assert len(discovered_calls) >= 4


def test_item8_discover_claude_models_nonblocking_stale_refresh_and_releases(tmp_path, monkeypatch):
    ext_root = tmp_path / "ext-root"
    claude_exe = _make_claude_ext(ext_root, "anthropic.claude-code-2.3.0-win32-x64")

    monkeypatch.setenv("AGENT_BROKER_MODEL_DISCOVERY", "1")
    monkeypatch.setenv("AGENT_BROKER_IDE_EXTENSION_ROOTS", str(ext_root))
    monkeypatch.setattr(broker, "load_config", lambda: {"claude_path": str(claude_exe)})
    monkeypatch.setattr(cli_copies, "cli_version", lambda _p, timeout=10: "2.3.0")
    monkeypatch.setattr(
        cli_copies,
        "scan_claude_ids",
        lambda _p: ["claude-opus-5-5", "claude-opus-5-6", "claude-sonnet-5-9"],
    )

    alias_started = threading.Event()
    alias_release = threading.Event()
    alias_calls: list[str] = []

    def blocking_read_alias(_exe, alias):
        alias_calls.append(alias)
        alias_started.set()
        alias_release.wait(timeout=5.0)
        return {
            "opus": "claude-opus-5-6",
            "sonnet": "claude-sonnet-5-5",
            "haiku": "claude-haiku-4-5-20251001",
            "fable": "claude-fable-5-2",
        }.get(alias)

    monkeypatch.setattr(cli_copies, "read_claude_alias", blocking_read_alias)

    # 1. Nothing stored yet -> returns today's list immediately without blocking on alias probe!
    t0 = time.monotonic()
    first = broker.discover_claude_models()
    elapsed = time.monotonic() - t0
    assert elapsed < 1.0
    assert [m["id"] for m in first] == [m["id"] for m in broker.STATIC_CLAUDE_MODELS]
    assert alias_started.wait(timeout=3.0)

    # Single-flight: second call while refresh is running must not spawn another thread.
    threads_snapshot = dict(broker._CLAUDE_REFRESH_THREADS)
    assert len(threads_snapshot) == 1
    second = broker.discover_claude_models()
    assert len(second) == len(first)
    assert broker._CLAUDE_REFRESH_THREADS == threads_snapshot

    alias_release.set()
    for thread in threads_snapshot.values():
        thread.join(timeout=3.0)
        assert not thread.is_alive()

    # Only alias targets count as released; scanned-only claude-sonnet-5-9 is NOT recorded.
    releases = model_releases.load_releases()["vendors"]["claude"]
    assert releases["opus"]["newest"] == "claude-opus-5-6"
    assert releases["opus"]["source"] == "claude 2.3.0"
    assert releases["sonnet"]["newest"] == "claude-sonnet-5-5"
    assert releases["fable"]["newest"] == "claude-fable-5-2"

    # 2. Stored entry within 21600s -> returns merged entries immediately with no new probe.
    alias_calls.clear()
    third = broker.discover_claude_models()
    assert alias_calls == []
    by_id = {m["id"]: m for m in third}
    # Bare alias entries stay.
    for bare in ("best", "fable", "opus", "sonnet", "haiku"):
        assert bare in by_id
    # Static claude-opus-5-5 replaced with claude-cli source while keeping aliases, no duplicates.
    assert [m["id"] for m in third].count("claude-opus-5-5") == 1
    assert by_id["claude-opus-5-5"]["source"] == "claude-cli"
    assert "opus5.5" in by_id["claude-opus-5-5"]["aliases"]
    # New alias target & scanned id added with expected display & aliases.
    assert by_id["claude-opus-5-6"]["source"] == "claude-cli"
    assert by_id["claude-opus-5-6"]["display"] == "Claude Opus 5.6"
    # The static claude-opus-5-6 entry merges with the CLI one: CLI aliases added, static kept.
    assert [m["id"] for m in third].count("claude-opus-5-6") == 1
    assert "opus 5.6" in by_id["claude-opus-5-6"]["aliases"]
    assert "opus5.6" in by_id["claude-opus-5-6"]["aliases"]
    assert by_id["claude-sonnet-5-9"]["source"] == "claude-cli"

    # 3. Stale cache (> 21600s) returns stored entries immediately and triggers one background refresh.
    cache_path = Path(broker.BROKER_DIR) / "claude-models.json"
    cache_data = json.loads(cache_path.read_text(encoding="utf-8"))
    for entry in cache_data["copies"].values():
        entry["observed_at"] = time.time() - 22000.0
    cache_path.write_text(json.dumps(cache_data), encoding="utf-8")
    with broker._CLAUDE_REFRESH_LOCK:
        for k in list(broker._CLAUDE_LAST_REFRESH_AT):
            broker._CLAUDE_LAST_REFRESH_AT[k] = time.monotonic() - 22000.0

    alias_started.clear()
    alias_release.clear()
    fourth = broker.discover_claude_models()
    assert "claude-opus-5-6" in {m["id"] for m in fourth}
    assert alias_started.wait(timeout=3.0)
    alias_release.set()
    for thread in list(broker._CLAUDE_REFRESH_THREADS.values()):
        thread.join(timeout=3.0)


def test_item9_discover_antigravity_models_records_only_on_live_success(monkeypatch):
    monkeypatch.setenv("AGENT_BROKER_MODEL_DISCOVERY", "1")
    monkeypatch.setattr(broker, "load_config", lambda: {})
    monkeypatch.setattr(broker, "discover_antigravity_cli", lambda _c: "agy")
    monkeypatch.setattr(broker.shutil, "which", lambda _n: None)

    record_calls: list[tuple] = []
    real_record_live = model_releases.record_live

    def spy_record_live(*args, **kwargs):
        record_calls.append((args, kwargs))
        return real_record_live(*args, **kwargs)

    monkeypatch.setattr(model_releases, "record_live", spy_record_live)

    # 1. Failed probe -> never calls record_live.
    monkeypatch.setattr(
        broker.subprocess,
        "run",
        lambda *_a, **_kw: type("Proc", (), {"returncode": 1, "stdout": "", "stderr": "err"})(),
    )
    broker.discover_antigravity_models(force_live=True)
    assert record_calls == []

    # 2. Empty probe -> never calls record_live.
    monkeypatch.setattr(
        broker.subprocess,
        "run",
        lambda *_a, **_kw: type("Proc", (), {"returncode": 0, "stdout": "", "stderr": ""})(),
    )
    broker.discover_antigravity_models(force_live=True)
    assert record_calls == []

    # 3. Cached / fallback answer (allow_live=False) -> never calls record_live.
    broker._save_antigravity_catalog(["gemini-3.8-flash-high"])
    broker._ANTIGRAVITY_MODEL_CACHE = None
    broker.discover_antigravity_models(force_live=False, allow_live=False)
    assert record_calls == []

    # 4. Successful live probe -> calls record_live with source='agy' and updates releases.
    monkeypatch.setattr(
        broker.subprocess,
        "run",
        lambda *_a, **_kw: type(
            "Proc",
            (),
            {
                "returncode": 0,
                "stdout": "gemini-4-hydrogen-high\n\ngemini-4.1-neon-xhigh\ngemini-4.1-carbon-high\n",
                "stderr": "",
            },
        )(),
    )
    broker._ANTIGRAVITY_MODEL_CACHE = None
    broker.discover_antigravity_models(force_live=True)
    assert len(record_calls) == 1
    assert record_calls[0][0][1] == "antigravity"
    assert record_calls[0][1]["source"] == "agy"
    ag_releases = model_releases.load_releases()["vendors"]["antigravity"]
    assert ag_releases["neon"]["newest"] == "gemini-4.1-neon"
    assert ag_releases["carbon"]["newest"] == "gemini-4.1-carbon"

    # 5. In-memory cached hit -> never calls record_live again.
    broker.discover_antigravity_models(force_live=False)
    assert len(record_calls) == 1


def test_item10_slots_and_evaluator_base_slugs_claude_ids_and_codex_families(monkeypatch):
    codex_catalog = [
        {"id": "gpt-6.2-astra", "display": "gpt-6.2-astra", "aliases": [], "source": "codex-debug"},
        {"id": "gpt-6.1-terra", "display": "gpt-6.1-terra", "aliases": [], "source": "codex-debug"},
        {"id": "gpt-6-mini", "display": "gpt-6-mini", "aliases": [], "source": "codex-debug"},
    ]
    claude_catalog = [
        {"id": "opus", "display": "Claude alias: opus", "aliases": ["opus"]},
        {"id": "claude-opus-5-5", "display": "Claude Opus 5.5", "aliases": ["opus 5.5"]},
        {"id": "claude-opus-5-6", "display": "Claude Opus 5.6", "aliases": ["opus 5.6"]},
    ]
    ag_catalog = [
        {"id": "gemini-4-neon-xhigh", "display": "Gemini 4 Neon (XHigh)", "source": "antigravity-cli", "aliases": []},
        {"id": "gemini-4-neon-high", "display": "Gemini 4 Neon (High)", "source": "antigravity-cli", "aliases": []},
        {"id": "gemini-4-carbon-high", "display": "Gemini 4 Carbon (High)", "source": "antigravity-cli", "aliases": []},
        {"id": "gemini-4.1-carbon-high", "display": "Gemini 4.1 Carbon (High)", "source": "antigravity-cli", "aliases": []},
        {"id": "gemini-4-hydrogen-high", "display": "Gemini 4 Hydrogen (High)", "source": "antigravity-cli", "aliases": []},
    ]
    monkeypatch.setattr(broker, "discover_antigravity_models", lambda *a, **k: list(ag_catalog))
    monkeypatch.setattr(
        broker,
        "list_agent_models",
        lambda *a, **k: {
            "catalogs": {
                "codex": {"models": list(codex_catalog)},
                "claude": {"models": list(claude_catalog)},
                "antigravity": {"models": list(ag_catalog)},
            }
        },
    )

    # Antigravity base slug clamping & family words.
    assert broker._clamp_antigravity_slot_model("gemini-4-neon", "xhigh") == (
        "gemini-4-neon-xhigh",
        "xhigh",
        None,
    )
    assert broker._clamp_antigravity_slot_model("gemini-4-neon", "low") == (
        "gemini-4-neon-high",
        "high",
        "low",
    )
    assert broker._clamp_antigravity_slot_model("neon", "xhigh") == ("neon", "xhigh", None)

    # _resolve_decision_family_model accepts exact Claude ids and any Codex family word.
    assert broker._resolve_decision_family_model("claude", "claude-opus-5-5") == "claude-opus-5-5"
    assert broker._resolve_decision_family_model("codex", "terra") == "gpt-6.1-terra"
    assert broker._resolve_decision_family_model("codex", "mini") == "gpt-6-mini"

    # _resolve_decision_evaluator_plan keeps family='carbon' for weekly caps and exact version+effort.
    monkeypatch.delenv("AGENT_BROKER_DECISION_EVALUATOR_MODEL", raising=False)
    cfg = owner_settings.default_settings()
    cfg["decision"]["architecture"]["evaluators"] = [
        {"id": "carb-pin", "agent": "antigravity", "model": "gemini-4-carbon", "effort": "high", "percent": 100}
    ]
    cfg["expensive_models"]["carbon"] = {"allowed": True, "weekly_cap": 1}
    assert broker._resolve_decision_evaluator_plan("architecture", settings=cfg) == (
        "gemini-4-carbon-high",
        "carbon",
        None,
    )
    # Also works when live catalog lacks gemini-4-carbon-*.
    monkeypatch.setattr(broker, "discover_antigravity_models", lambda *a, **k: [])
    assert broker._resolve_decision_evaluator_plan("architecture", settings=cfg) == (
        "gemini-4-carbon-high",
        "carbon",
        None,
    )
    # Weekly cap check still recognizes family='carbon'.
    cfg["expensive_models"]["carbon"] = {"allowed": False, "weekly_cap": 1}
    model, fam, notice = broker._resolve_decision_evaluator_plan("architecture", settings=cfg)
    assert model is None and fam == "carbon" and notice is not None


def test_item11_detect_model_in_prompt_versioned_and_dot_required():
    # Versioned Claude mentions.
    assert broker.detect_model_in_prompt("ask opus 5.6 to review this") == "opus 5.6"
    assert broker.detect_model_in_prompt("get sonnet 5.7's opinion") == "sonnet 5.7"
    assert broker.detect_model_in_prompt("use haiku 4.9 for this") == "haiku 4.9"
    assert broker.detect_model_in_prompt("consult fable 5.2 here") == "fable 5.2"

    # Versioned Codex mentions.
    assert broker.detect_model_in_prompt("ask gpt-6.3-astra to review") == "gpt-6.3-astra"
    assert broker.detect_model_in_prompt("use gpt 6.3 sol for this") == "gpt-6.3-sol"
    assert broker.detect_model_in_prompt("consult terra 6.2") == "gpt-6.2-terra"
    assert broker.detect_model_in_prompt("luna 6.1's review please") == "gpt-6.1-luna"
    assert broker.detect_model_in_prompt("ask astra 6.3") == "gpt-6.3-astra"

    # Dot is required so integer counts stay bare family.
    assert broker.detect_model_in_prompt("ask opus 5 questions") == "opus"
    assert broker.detect_model_in_prompt("ask astra 6 questions") == "astra"

    # Existing detections keep their results.
    assert broker.detect_model_in_prompt("please ask Opus 5.5 for a second opinion") == "opus 5.5"
    assert broker.detect_model_in_prompt("ask sonnet 5 for a second opinion") == "sonnet 5"
    assert broker.detect_model_in_prompt("please ask opus for a second opinion") == "opus"
    assert broker.detect_model_in_prompt("ask sol to review this") == "sol"
    assert broker.detect_model_in_prompt("get the gpt 5.6 sol opinion") == "gpt-5.6-sol"
    assert broker.detect_model_in_prompt("use gpt 5.4 mini here") == "gpt-5.4-mini"
    assert broker.detect_model_in_prompt("use gemini 3.6 flash high") == "gemini 3.6 flash high"


def test_codex_copy_that_never_answers_is_probed_once_per_interval(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_BROKER_MODEL_DISCOVERY", "1")
    monkeypatch.setattr(Path, "home", lambda: tmp_path / "home")
    monkeypatch.setattr(broker.shutil, "which", lambda _name: None)
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))
    codex_a = _touch_fake_cli(tmp_path / "codex-a.exe", "a")
    codex_b = _touch_fake_cli(tmp_path / "codex-b.exe", "b")
    monkeypatch.setattr(broker, "discover_codex_candidates", lambda _c: [str(codex_a), str(codex_b)])
    monkeypatch.setattr(cli_copies, "cli_version", lambda p, timeout=10: "codex-cli 0.140.0")
    probes: list[str] = []

    def fake_run_json(cmd, cwd=None, timeout=20):
        probes.append(cmd[0])
        return {"models": [{"slug": "gpt-6.2-sol"}]} if cmd[0] == str(codex_a) else None

    monkeypatch.setattr(broker, "run_json_command", fake_run_json)

    first = broker._codex_copies({})
    assert [c.path for c in first] == [str(codex_a)]
    assert sorted(probes) == [str(codex_a), str(codex_b)]

    probes.clear()
    second = broker._codex_copies({})
    assert probes == []
    assert [c.path for c in second] == [str(codex_a)]
    assert second[0].models[0]["slug"] == "gpt-6.2-sol"

    # After the interval the failed copy is probed again.
    with broker._CODEX_REFRESH_LOCK:
        for key in broker._CODEX_PROBE_FAILED_AT:
            broker._CODEX_PROBE_FAILED_AT[key] = time.monotonic() - 700.0
    broker._codex_copies({})
    assert probes == [str(codex_b)]


def test_claude_all_alias_checks_failing_retries_only_after_interval(tmp_path, monkeypatch):
    ext_root = tmp_path / "ext-root"
    claude_exe = _make_claude_ext(ext_root, "anthropic.claude-code-2.3.0-win32-x64")
    monkeypatch.setenv("AGENT_BROKER_MODEL_DISCOVERY", "1")
    monkeypatch.setenv("AGENT_BROKER_IDE_EXTENSION_ROOTS", str(ext_root))
    monkeypatch.setattr(broker, "load_config", lambda: {"claude_path": str(claude_exe)})
    monkeypatch.setattr(cli_copies, "cli_version", lambda _p, timeout=10: "2.3.0")
    monkeypatch.setattr(cli_copies, "scan_claude_ids", lambda _p: [])
    alias_calls: list[str] = []

    def failing_read_alias(_exe, alias):
        alias_calls.append(alias)
        return None

    monkeypatch.setattr(cli_copies, "read_claude_alias", failing_read_alias)

    broker.discover_claude_models()
    first_threads = dict(broker._CLAUDE_REFRESH_THREADS)
    assert len(first_threads) == 1
    for thread in first_threads.values():
        thread.join(timeout=3.0)
    assert len(alias_calls) == len(cli_copies.CLAUDE_ALIASES)

    broker.discover_claude_models()
    assert broker._CLAUDE_REFRESH_THREADS == first_threads
    assert len(alias_calls) == len(cli_copies.CLAUDE_ALIASES)

    with broker._CLAUDE_REFRESH_LOCK:
        for key in list(broker._CLAUDE_LAST_REFRESH_AT):
            broker._CLAUDE_LAST_REFRESH_AT[key] = time.monotonic() - 700.0
    broker.discover_claude_models()
    assert broker._CLAUDE_REFRESH_THREADS != first_threads
    for thread in list(broker._CLAUDE_REFRESH_THREADS.values()):
        thread.join(timeout=3.0)
