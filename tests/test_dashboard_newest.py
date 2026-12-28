"""Tests for newest-version defaults, pin UI, labels, and refresh behavior."""

from __future__ import annotations

import copy
import http.client
import json
import re
import shutil
import socket
import subprocess
import sys
import threading
from pathlib import Path

import pytest

import agent_broker_mcp
import dashboard_server
import model_releases
import model_roles
import owner_settings

FIXED_TOKEN = "test-newest-dashboard-token-123456"


@pytest.fixture(autouse=True)
def _isolate_discovery_and_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    owner_settings.clear_cache()
    dashboard_server._reset_codex_discovery_for_tests()
    monkeypatch.setattr(agent_broker_mcp, "discover_codex_models", lambda: [])
    monkeypatch.setattr(agent_broker_mcp, "discover_claude_models", lambda: [])
    yield
    thread = dashboard_server._CODEX_DISCOVERY_THREAD
    if thread is not None and thread.is_alive():
        thread.join(timeout=2.0)
    dashboard_server._reset_codex_discovery_for_tests()
    owner_settings.clear_cache()


def _request(
    port: int,
    method: str,
    path: str,
    *,
    headers: dict[str, str] | None = None,
    body: bytes | str | None = None,
) -> tuple[int, bytes]:
    payload = body.encode("utf-8") if isinstance(body, str) else body
    req_headers = dict(headers or {})
    if payload is not None and "Content-Length" not in req_headers:
        req_headers["Content-Length"] = str(len(payload))
    req_headers.setdefault("Connection", "close")
    head = "\r\n".join(
        [f"{method} {path} HTTP/1.1", *(f"{k}: {v}" for k, v in req_headers.items())]
    ) + "\r\n\r\n"
    raw = head.encode("ascii") + (payload or b"")
    with socket.create_connection(("127.0.0.1", port), timeout=5) as sock:
        sock.sendall(raw)
        resp = http.client.HTTPResponse(sock)
        try:
            resp.begin()
            return resp.status, resp.read()
        finally:
            resp.close()


def test_family_tier_precedence_and_capability_fallback() -> None:
    # CODEX_FAMILY_ROLES takes precedence even over conflicting description keywords.
    assert model_roles.family_tier("astra", {"description": "affordable fast"}) == "frontier"
    assert model_roles.family_tier("  SOL ") == "workhorse"
    assert model_roles.family_tier("Luna") == "reader"

    # Claude and Gemini family words.
    assert model_roles.family_tier("opus") == "frontier"
    assert model_roles.family_tier("fable") == "frontier"
    assert model_roles.family_tier("sonnet") == "workhorse"
    assert model_roles.family_tier("haiku") == "reader"
    assert model_roles.family_tier("carbon") == "frontier"
    assert model_roles.family_tier("neon") == "frontier"
    assert model_roles.family_tier("hydrogen") == "workhorse"
    assert model_roles.family_tier("flash") == "reader"

    # Capability fallback when family word is unknown.
    assert model_roles.family_tier("terra", {"description": "balanced everyday work"}) == "workhorse"
    assert model_roles.family_tier("nano", {"capabilities": ["affordable", "fast"]}) == "reader"
    assert model_roles.family_tier("titan", {"tier": "frontier"}) == "frontier"

    # Unknown tier stays None.
    assert model_roles.family_tier("nova") is None
    assert model_roles.family_tier("nova", {"id": "gpt-6.1-nova"}) is None

    # Terra describes no tier itself, so a fixed label covers it; its own wording wins.
    assert model_roles.family_tier("terra", {"id": "gpt-6.1-terra"}) == "workhorse"
    assert model_roles.family_tier("terra", {"tier": "frontier"}) == "frontier"
    assert model_roles.family_tier("") is None


def test_build_state_effective_settings_collapses_head_tracks_moved_and_never_writes(
    tmp_path: Path,
) -> None:
    # Unconfigured home: build_state creates no settings file.
    state_empty = dashboard_server.build_state(tmp_path)
    assert state_empty["moved"] == []
    assert not (tmp_path / owner_settings.SETTINGS_FILE).exists()

    model_releases.record_live(tmp_path, "codex", ["gpt-6.3-astra", "gpt-6.2-sol"])
    model_releases.record_live(tmp_path, "claude", ["claude-opus-5-5"])
    model_releases.record_live(tmp_path, "antigravity", ["gemini-4-hydrogen"])

    saved = copy.deepcopy(owner_settings.default_settings())
    saved["labour_mix"]["hosts"]["claude"] = [
        {
            "id": "expired-h",
            "agent": "antigravity",
            "model": "gemini-3.8-hydrogen",
            "pinned_over": "gemini-3.8-hydrogen",
            "effort": "high",
            "role": "workhorse",
            "percent": 50,
        },
        {
            "id": "head-opus",
            "agent": "claude",
            "model": "claude-opus-5-5",
            "pinned_over": "claude-opus-5-5",
            "effort": "high",
            "percent": 50,
        },
    ]
    saved["review_mix"]["hosts"]["claude"] = [
        {
            "id": "dup-expired-h",
            "agent": "antigravity",
            "model": "gemini-3.8-hydrogen",
            "pinned_over": "gemini-3.8-hydrogen",
            "effort": "xhigh",
            "percent": 100,
        }
    ]
    saved["decision"]["bounded"]["verdicts"] = [
        {
            "id": "expired-astra",
            "agent": "codex",
            "model": "gpt-6.2-astra",
            "pinned_over": "gpt-6.2-astra",
            "effort": "high",
            "percent": 100,
        }
    ]
    saved["decision"]["architecture"]["verdicts"] = [
        {
            "id": "active-sol",
            "agent": "codex",
            "model": "gpt-6.1-sol",
            "pinned_over": "gpt-6.2-sol",
            "effort": "xhigh",
            "percent": 100,
        }
    ]
    saved["decision"]["critical"]["verdicts"] = [
        {
            "id": "head-astra",
            "agent": "codex",
            "model": "gpt-6.3-astra",
            "pinned_over": "gpt-6.3-astra",
            "effort": "max",
            "percent": 100,
        }
    ]
    owner_settings.save(tmp_path, saved, expected_revision=0)

    settings_file = tmp_path / owner_settings.SETTINGS_FILE
    raw_before = settings_file.read_bytes()

    state = dashboard_server.build_state(tmp_path)
    assert settings_file.read_bytes() == raw_before

    eff = state["settings"]
    assert eff["labour_mix"]["hosts"]["claude"][0]["model"] == "hydrogen"
    assert "pinned_over" not in eff["labour_mix"]["hosts"]["claude"][0]
    # Exact version equal to head collapses to family word without entering moved.
    assert eff["labour_mix"]["hosts"]["claude"][1]["model"] == "opus"
    assert "pinned_over" not in eff["labour_mix"]["hosts"]["claude"][1]
    assert eff["decision"]["bounded"]["verdicts"][0]["model"] == "astra"
    assert eff["decision"]["architecture"]["verdicts"][0]["model"] == "gpt-6.1-sol"
    assert eff["decision"]["architecture"]["verdicts"][0]["pinned_over"] == "gpt-6.2-sol"
    assert eff["decision"]["critical"]["verdicts"][0]["model"] == "astra"
    assert "pinned_over" not in eff["decision"]["critical"]["verdicts"][0]

    assert state["moved"] == [
        {
            "from": "gemini-3.8-hydrogen",
            "to": "gemini-4-hydrogen",
            "text": "Hydrogen 3.8 -> 4",
        },
        {"from": "gpt-6.2-astra", "to": "gpt-6.3-astra", "text": "Astra 6.2 -> 6.3"},
    ]


def test_codex_options_tier_order_older_hidden_selected_and_reserved_family(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Nothing discovered yet: fallback to astra, sol, luna.
    empty_opts = dashboard_server.build_state(tmp_path)["options"]
    for lane in ("labour", "review", "evaluator", "verdict"):
        assert empty_opts["models"][lane]["codex"] == ["astra", "sol", "luna"]

    model_releases.record_live(
        tmp_path,
        "codex",
        [
            "gpt-6.3-astra",
            "gpt-6.2-sol",
            "gpt-6.1-terra",
            "gpt-6-luna",
            "gpt-5.6",
        ],
    )
    saved = copy.deepcopy(owner_settings.default_settings())
    saved["labour_mix"]["hosts"]["claude"] = [
        {
            "id": "hidden-astra",
            "agent": "codex",
            "model": "gpt-6.1-astra",
            "pinned_over": "gpt-6.3-astra",
            "effort": "high",
            "percent": 100,
        }
    ]
    saved["decision"]["bounded"]["verdicts"] = [
        {
            "id": "selected-hidden-sol",
            "agent": "codex",
            "model": "gpt-5.9-sol",
            "pinned_over": "gpt-6.2-sol",
            "effort": "high",
            "percent": 100,
        }
    ]
    owner_settings.save(tmp_path, saved, expected_revision=0)

    monkeypatch.setattr(
        agent_broker_mcp,
        "discover_codex_models",
        lambda: [
            {"id": "gpt-6.3-astra", "display": "GPT-6.3 Astra", "source": "codex-debug"},
            {"id": "gpt-6.2-astra", "display": "GPT-6.2 Astra", "source": "codex-debug"},
            {
                "id": "gpt-6.1-astra",
                "display": "Hidden Astra",
                "source": "codex-debug",
                "visibility": "hidden",
            },
            {"id": "gpt-6.0-astra", "display": "GPT-6.0 Astra", "source": "codex-debug"},
            {"id": "gpt-6.2-sol", "display": "GPT-6.2 Sol", "source": "codex-debug"},
            {"id": "gpt-6.0-sol", "display": "GPT-6.0 Sol", "source": "codex-debug"},
            {
                "id": "gpt-6.1-terra",
                "display": "GPT-6.1 Terra",
                "description": "balanced everyday work",
                "source": "codex-debug",
                "visibility": "list",
            },
            {
                "id": "gpt-6-terra",
                "display": "GPT-6 Terra",
                "description": "balanced everyday work",
                "source": "codex-debug",
            },
            {"id": "gpt-6-luna", "display": "GPT-6 Luna", "source": "codex-debug"},
            {"id": "gpt-5.5", "display": "GPT-5.5", "source": "codex-debug"},
            {"id": "gpt-6.2-alpha", "display": "GPT-6.2 Alpha", "source": "codex-debug"},
            {
                "id": "gpt-5.9-sol",
                "display": "Hidden Selected Sol",
                "source": "codex-debug",
                "visibility": "hidden",
            },
            {
                "id": "gpt-6-reserve",
                "display": "Static Unaccepted",
                "source": "static",
            },
        ],
    )
    dashboard_server._discover_codex_models_worker()
    opts = dashboard_server.build_state(tmp_path)["options"]

    expected_base = [
        "astra",
        "sol",
        "terra",
        "luna",
        "alpha",
        "gpt-6.2-astra",
        "gpt-6.0-astra",
        "gpt-6.0-sol",
        "gpt-6-terra",
        "gpt-5.5",
    ]
    assert "gpt" not in expected_base
    assert opts["models"]["review"]["codex"] == expected_base
    assert opts["models"]["evaluator"]["codex"] == expected_base
    assert opts["models"]["labour"]["codex"] == [*expected_base, "gpt-6.1-astra"]
    assert opts["models"]["verdict"]["codex"] == [*expected_base, "gpt-5.9-sol"]
    for lane in ("labour", "review", "evaluator", "verdict"):
        for model_id in opts["models"][lane]["codex"]:
            assert f"codex:{model_id}" in opts["efforts_by_model"]


def test_claude_options_cli_older_max_four_and_unknown_head(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cli_entries = [
        {"id": "opus", "display": "Claude Opus"},
        {"id": "claude-opus-5-6", "source": "claude-cli"},
        {"id": "claude-opus-5-5", "source": "claude-cli"},
        {"id": "claude-opus-5-4", "source": "claude-cli"},
        {"id": "claude-opus-5-3", "source": "claude-cli"},
        {"id": "claude-opus-5-2", "source": "claude-cli"},
        {"id": "claude-opus-5-1", "source": "claude-cli"},
        {"id": "claude-opus-5-0", "source": "claude-cli"},
        {"id": "claude-opus-4-8", "source": "static"},
        {"id": "claude-sonnet-4-6", "source": "claude-cli"},
        {"id": "claude-fable-5-0", "source": "claude-cli"},
        {"id": "claude-haiku-4-5-20251001", "source": "claude-cli"},
    ]
    monkeypatch.setattr(agent_broker_mcp, "discover_claude_models", lambda: cli_entries)

    # No head known -> offer no exact versions.
    no_head_opts = dashboard_server.build_state(tmp_path)["options"]
    assert no_head_opts["models"]["labour"]["claude"] == ["haiku", "sonnet", "opus", "fable"]
    assert no_head_opts["models"]["evaluator"]["claude"] == ["sonnet", "opus"]
    assert no_head_opts["models"]["verdict"]["claude"] == ["opus", "fable"]

    # Record heads for opus, sonnet, fable (leave haiku unknown).
    model_releases.record_live(
        tmp_path,
        "claude",
        ["claude-opus-5-5", "claude-sonnet-5", "claude-fable-5-1"],
    )
    opts = dashboard_server.build_state(tmp_path)["options"]

    expected_opus_older = [
        "claude-opus-5-4",
        "claude-opus-5-3",
        "claude-opus-5-2",
        "claude-opus-5-1",
    ]
    assert opts["models"]["labour"]["claude"] == [
        "haiku",
        "sonnet",
        "opus",
        "fable",
        "claude-sonnet-4-6",
        *expected_opus_older,
        "claude-fable-5-0",
    ]
    assert opts["models"]["review"]["claude"] == opts["models"]["labour"]["claude"]
    assert opts["models"]["evaluator"]["claude"] == [
        "sonnet",
        "opus",
        "claude-sonnet-4-6",
        *expected_opus_older,
    ]
    assert opts["models"]["verdict"]["claude"] == [
        "opus",
        "fable",
        *expected_opus_older,
        "claude-fable-5-0",
    ]
    for lane in ("labour", "review", "evaluator", "verdict"):
        for model_id in opts["models"][lane]["claude"]:
            assert opts["efforts_by_model"][f"claude:{model_id}"] == [
                "low",
                "medium",
                "high",
                "xhigh",
                "max",
            ]


def test_antigravity_options_older_base_slugs_and_lane_rules(tmp_path: Path) -> None:
    (tmp_path / "antigravity-models.json").write_text(
        json.dumps(
            {
                "slugs": [
                    "gemini-4-hydrogen-high",
                    "gemini-3.8-hydrogen-high",
                    "gemini-3.8-hydrogen-xhigh",
                    "gemini-3.5-hydrogen-low",
                    "gemini-4-flash-low",
                    "gemini-3.6-flash-high",
                    "gemini-4-neon-xhigh",
                    "gemini-3.5-neon-high",
                    "gemini-3.5-neon-xhigh",
                    "gemini-4-carbon-high",
                    "gemini-3.5-carbon-high",
                    "gemini-3.5-astra-high",
                ]
            }
        ),
        encoding="utf-8",
    )
    model_releases.record_live(
        tmp_path,
        "antigravity",
        [
            "gemini-4-hydrogen",
            "gemini-4-flash",
            "gemini-4-neon",
            "gemini-4-carbon",
            "gemini-4-astra",
        ],
    )

    opts = dashboard_server.build_state(tmp_path)["options"]
    assert opts["models"]["labour"]["antigravity"] == [
        "hydrogen",
        "flash",
        "gemini-3.8-hydrogen",
        "gemini-3.6-flash",
        "gemini-3.5-hydrogen",
    ]
    assert opts["models"]["review"]["antigravity"] == [
        "hydrogen",
        "flash",
        "neon",
        "gemini-3.8-hydrogen",
        "gemini-3.6-flash",
        "gemini-3.5-neon",
        "gemini-3.5-hydrogen",
    ]
    assert opts["models"]["evaluator"]["antigravity"] == [
        "neon",
        "carbon",
        "gemini-3.5-carbon",
        "gemini-3.5-neon",
    ]
    assert opts["efforts_by_model"]["antigravity:gemini-3.8-hydrogen"] == ["high", "xhigh"]
    assert opts["efforts_by_model"]["antigravity:gemini-3.5-neon"] == ["high", "xhigh"]
    assert opts["efforts_by_model"]["antigravity:gemini-3.5-carbon"] == ["high"]
    assert opts["default_effort_by_model"]["antigravity:gemini-3.5-neon"] == "xhigh"

    # Every offered Antigravity option is accepted by owner_settings.validate in its lane.
    for m in opts["models"]["labour"]["antigravity"]:
        s = copy.deepcopy(owner_settings.default_settings())
        s["labour_mix"]["hosts"]["claude"] = [
            {"id": "ag", "agent": "antigravity", "model": m, "effort": "high", "role": "workhorse", "percent": 100}
        ]
        assert owner_settings.validate(s) == []
    for m in opts["models"]["review"]["antigravity"]:
        s = copy.deepcopy(owner_settings.default_settings())
        s["review_mix"]["hosts"]["claude"] = [
            {"id": "ag", "agent": "antigravity", "model": m, "effort": "high", "percent": 100}
        ]
        assert owner_settings.validate(s) == []
    for m in opts["models"]["evaluator"]["antigravity"]:
        s = copy.deepcopy(owner_settings.default_settings())
        s["decision"]["bounded"]["evaluators"] = [
            {"id": "ag", "agent": "antigravity", "model": m, "effort": "high", "percent": 100}
        ]
        assert owner_settings.validate(s) == []


def test_labels_for_known_unknown_older_and_native_models(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    (tmp_path / "antigravity-models.json").write_text(
        json.dumps(
            {
                "slugs": [
                    "gemini-4-hydrogen-high",
                    "gemini-3.8-hydrogen-high",
                    "gemini-3.8-flash-high",
                    "gemini-3.1-pro-low",
                ]
            }
        ),
        encoding="utf-8",
    )
    model_releases.record_live(
        tmp_path,
        "codex",
        ["gpt-6.3-astra", "gpt-6.2-sol", "gpt-6-luna", "gpt-6.1-terra"],
    )
    model_releases.record_live(tmp_path, "claude", ["claude-opus-5-5", "claude-fable-5-1"])
    model_releases.record_live(
        tmp_path,
        "antigravity",
        ["gemini-4-hydrogen", "gemini-3.1-pro"],
    )
    monkeypatch.setattr(
        agent_broker_mcp,
        "discover_codex_models",
        lambda: [
            {"id": "gpt-6.3-astra", "source": "codex-debug"},
            {"id": "gpt-6.2-astra", "source": "codex-debug"},
            {"id": "gpt-6.2-sol", "source": "codex-debug"},
            {"id": "gpt-6-luna", "source": "codex-debug"},
            {"id": "gpt-6.1-terra", "source": "codex-debug"},
        ],
    )
    monkeypatch.setattr(
        agent_broker_mcp,
        "discover_claude_models",
        lambda: [{"id": "claude-opus-5-4", "source": "claude-cli"}],
    )
    dashboard_server._discover_codex_models_worker()
    opts = dashboard_server.build_state(tmp_path)["options"]
    labels = opts["labels"]

    assert labels["codex:astra"] == "Astra (newest: 6.3) - top tier"
    assert labels["codex:sol"] == "Sol (newest: 6.2) - workhorse"
    assert labels["codex:luna"] == "Luna (newest: 6) - light"
    assert labels["codex:terra"] == "Terra (newest: 6.1) - workhorse"
    assert labels["codex:gpt-6.2-astra"] == "Astra 6.2 - until a newer Astra"

    assert labels["claude:opus"] == "Opus (newest: 5.5) - top tier"
    assert labels["claude:haiku"] == "Claude Haiku"
    assert labels["claude:claude-opus-5-4"] == "Opus 5.4 - until a newer Opus"

    assert labels["antigravity:hydrogen"] == "Hydrogen (newest: 4) - workhorse"
    assert labels["antigravity:pro"] == "Pro (newest: 3.1)"
    assert labels["antigravity:flash"] == "Gemini Flash (newest)"
    assert labels["antigravity:carbon"] == "Gemini Carbon (newest)"
    assert labels["antigravity:gemini-3.8-hydrogen"] == "Hydrogen 3.8 - until a newer Hydrogen"

    native_claude = opts["native_labels"]["claude"]
    assert native_claude["native:opus"] == "Claude Opus (newest: 5.5) (this host, native)"
    assert native_claude["native:fable"] == "Claude Fable (newest: 5.1) (this host, native)"
    assert native_claude["native:reader"] == "Claude Haiku (this host, native)"
    assert native_claude["native:workhorse"] == "Claude Sonnet (this host, native)"


def test_post_settings_stamps_pins_from_releases_and_ignores_page_pinned_over(
    tmp_path: Path,
) -> None:
    if getattr(sys, "_gfy_guard", False):
        pytest.skip("gfy_adapter network guard active in this process")

    model_releases.record_live(tmp_path, "codex", ["gpt-6.3-astra"])
    model_releases.record_live(tmp_path, "claude", ["claude-opus-5-5"])

    server = dashboard_server.make_server(tmp_path, FIXED_TOKEN, 0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        port = server.server_address[1]
        post_headers = {
            "Host": f"127.0.0.1:{port}",
            "X-Switchboard-Token": FIXED_TOKEN,
            "Origin": f"http://127.0.0.1:{port}",
            "Content-Type": "application/json",
        }

        posted = copy.deepcopy(owner_settings.default_settings())
        posted["labour_mix"]["hosts"]["codex"] = [
            {
                "id": "pinned-opus",
                "agent": "claude",
                "model": "claude-opus-5-4",
                "pinned_over": "claude-opus-9-9",
                "effort": "high",
                "percent": 100,
            }
        ]
        posted["decision"]["bounded"]["verdicts"] = [
            {
                "id": "pinned-astra",
                "agent": "codex",
                "model": "gpt-6.2-astra",
                "pinned_over": "gpt-9.9-astra",
                "effort": "high",
                "percent": 100,
            }
        ]
        posted["decision"]["architecture"]["verdicts"] = [
            {
                "id": "floating-astra",
                "agent": "codex",
                "model": "astra",
                "pinned_over": "gpt-6.3-astra",
                "effort": "xhigh",
                "percent": 100,
            }
        ]

        status, body = _request(
            port,
            "POST",
            "/api/settings",
            headers=post_headers,
            body=json.dumps({"expected_revision": 0, "settings": posted}),
        )
        assert status == 200
        res = json.loads(body.decode("utf-8"))
        assert res["ok"] is True

        stored = owner_settings.load(tmp_path)
        assert stored is not None
        assert stored["labour_mix"]["hosts"]["codex"][0]["pinned_over"] == "claude-opus-5-5"
        assert stored["decision"]["bounded"]["verdicts"][0]["pinned_over"] == "gpt-6.3-astra"
        assert "pinned_over" not in stored["decision"]["architecture"]["verdicts"][0]

        # Stale revision still returns 409; invalid settings still return 400.
        status_conflict, _ = _request(
            port,
            "POST",
            "/api/settings",
            headers=post_headers,
            body=json.dumps({"expected_revision": 0, "settings": posted}),
        )
        assert status_conflict == 409

        bad = copy.deepcopy(stored)
        bad["labour_mix"]["hosts"]["codex"][0]["percent"] = 10
        status_bad, _ = _request(
            port,
            "POST",
            "/api/settings",
            headers=post_headers,
            body=json.dumps({"expected_revision": 1, "settings": bad}),
        )
        assert status_bad == 400
    finally:
        server.shutdown()
        thread.join(timeout=5)
        server.server_close()


def test_codex_discovery_stale_refresh_single_flight_and_pending_flag(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    started = threading.Event()
    release = threading.Event()
    mode = {"action": "first"}
    calls = 0

    def fake_discover():
        nonlocal calls
        calls += 1
        started.set()
        release.wait(timeout=5.0)
        if mode["action"] == "first":
            return [{"id": "gpt-6.2-astra", "display": "GPT-6.2 Astra", "source": "codex-debug"}]
        if mode["action"] == "empty":
            return []
        if mode["action"] == "raise":
            raise RuntimeError("cli down")
        return [
            {"id": "gpt-6.3-astra", "display": "GPT-6.3 Astra", "source": "codex-debug"},
            {"id": "gpt-6.2-astra", "display": "GPT-6.2 Astra", "source": "codex-debug"},
        ]

    monkeypatch.setattr(agent_broker_mcp, "discover_codex_models", fake_discover)
    model_releases.record_live(tmp_path, "codex", ["gpt-6.3-astra"])

    # Before first run, discovery_pending is False and build_state does not trigger discovery.
    pre_state = dashboard_server.build_state(tmp_path)
    assert pre_state["discovery_pending"] is False
    assert calls == 0

    # First run active & empty list -> discovery_pending is True, single flight.
    dashboard_server._start_codex_discovery()
    assert started.wait(timeout=2.0)
    pending_state = dashboard_server.build_state(tmp_path)
    assert pending_state["discovery_pending"] is True
    assert calls == 1

    release.set()
    dashboard_server._CODEX_DISCOVERY_THREAD.join(timeout=2.0)
    done_state = dashboard_server.build_state(tmp_path)
    assert done_state["discovery_pending"] is False
    assert calls == 1
    assert "gpt-6.2-astra" in done_state["options"]["models"]["labour"]["codex"]

    # Stale > 600 s triggers single-flight background refresh; discovery_pending stays False
    # because a previous list already exists, and an empty run keeps the previous list.
    started.clear()
    release.clear()
    mode["action"] = "empty"
    dashboard_server._CODEX_DISCOVERY_FINISHED_AT -= 601.0
    s1 = dashboard_server.build_state(tmp_path)
    assert started.wait(timeout=2.0)
    s2 = dashboard_server.build_state(tmp_path)
    assert calls == 2
    assert s1["discovery_pending"] is False
    assert s2["discovery_pending"] is False
    assert "gpt-6.2-astra" in s2["options"]["models"]["labour"]["codex"]

    release.set()
    dashboard_server._CODEX_DISCOVERY_THREAD.join(timeout=2.0)
    after_empty = dashboard_server.build_state(tmp_path)
    assert "gpt-6.2-astra" in after_empty["options"]["models"]["labour"]["codex"]

    # Stale > 600 s with failing run also keeps previous list.
    mode["action"] = "raise"
    dashboard_server._CODEX_DISCOVERY_FINISHED_AT -= 601.0
    dashboard_server.build_state(tmp_path)
    dashboard_server._CODEX_DISCOVERY_THREAD.join(timeout=2.0)
    assert calls == 3
    after_err = dashboard_server.build_state(tmp_path)
    assert "gpt-6.2-astra" in after_err["options"]["models"]["labour"]["codex"]


def test_page_script_polling_non_destructive_refresh_and_moved_notice(
    tmp_path: Path,
) -> None:
    html = dashboard_server._render_page("test-nonce-value")
    for snippet in (
        "DISCOVERY_POLL_MS = 3000",
        "DISCOVERY_POLL_MAX = 15",
        "OPTIONS_REFRESH_MS = 600000",
        "applyRefreshedOptions",
        "renderMovedNotice",
        '"New version picked: "',
        'id="moved-notice"',
    ):
        assert snippet in html, snippet
    assert "innerHTML" not in html

    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")

    scripts = re.findall(r"<script[^>]*>(.*?)</script>", html, re.S)
    assert scripts

    initial_state = dashboard_server.build_state(tmp_path)
    initial_state["configured"] = True
    initial_state["revision"] = 5
    initial_state["discovery_pending"] = True
    initial_state["moved"] = [
        {"from": "gpt-6.2-astra", "to": "gpt-6.3-astra", "text": "Astra 6.2 -> 6.3"},
        {"from": "claude-opus-5-4", "to": "claude-opus-5-5", "text": "Opus 5.4 -> 5.5"},
    ]
    initial_state["options"]["models"]["verdict"]["codex"] = ["astra", "gpt-6.2-astra"]
    initial_state["options"]["labels"]["codex:astra"] = "Astra (newest: 6.3) - top tier"
    initial_state["options"]["labels"]["codex:gpt-6.2-astra"] = "Astra 6.2 - until a newer Astra"

    refreshed_state = copy.deepcopy(initial_state)
    refreshed_state["revision"] = 99
    refreshed_state["moved"] = []
    refreshed_state["options"]["labels"]["codex:astra"] = "Astra (newest: 6.4) - top tier"
    refreshed_state["options"]["models"]["verdict"]["codex"] = [
        "astra",
        "gpt-6.3-astra",
        "gpt-6.2-astra",
    ]
    refreshed_state["options"]["labels"]["codex:gpt-6.3-astra"] = "Astra 6.3 - until a newer Astra"

    harness = """
const assert = require('assert');
const fs = require('fs');
const initialState = JSON.parse(fs.readFileSync(process.argv[2], 'utf8'));
const refreshedState = JSON.parse(fs.readFileSync(process.argv[3], 'utf8'));
const pageScript = fs.readFileSync(process.argv[4], 'utf8');

class El {
  constructor(tag) {
    this.tagName = tag.toUpperCase();
    this.id = '';
    this.className = '';
    this._text = '';
    this.children = [];
    this.attrs = {};
    this.listeners = {};
    this.disabled = false;
    this.checked = false;
    this.value = '';
    this.type = '';
    this.selected = false;
    this.label = '';
    this.min = '';
    this.max = '';
    this.step = '';
    this.placeholder = '';
  }
  set textContent(v) {
    this._text = String(v);
    if (this._text === '') this.children = [];
  }
  get textContent() { return this._text; }
  appendChild(ch) { this.children.push(ch); return ch; }
  setAttribute(k, v) { this.attrs[k] = String(v); }
  addEventListener(ev, fn) { (this.listeners[ev] = this.listeners[ev] || []).push(fn); }
  click() { for (const fn of (this.listeners.click || [])) fn({ target: this }); }
  dispatch(ev) { for (const fn of (this.listeners[ev] || [])) fn({ target: this }); }
  findAll(pred) {
    let out = pred(this) ? [this] : [];
    for (const c of this.children) out = out.concat(c.findAll(pred));
    return out;
  }
}

const ids = {};
for (const id of [
  'header-meta', 'token-banner', 'hosts-container', 'review-container',
  'decision-container', 'expensive-container', 'save-settings-btn',
  'reload-state-btn', 'moved-notice', 'settings-status', 'labour-enabled',
  'dec-fable'
]) {
  const tag = (id === 'save-settings-btn' || id === 'reload-state-btn')
    ? 'button'
    : (id === 'labour-enabled' ? 'input' : (id === 'dec-fable' ? 'select' : 'div'));
  const el = new El(tag);
  el.id = id;
  ids[id] = el;
}

const timeouts = [];
const stateQueue = [initialState];
for (let i = 0; i < 14; i++) {
  stateQueue.push(Object.assign({}, refreshedState, { discovery_pending: true }));
}
stateQueue.push(Object.assign({}, refreshedState, { discovery_pending: false }));
const savedPayloads = [];

global.document = {
  createElement: (tag) => new El(tag),
  getElementById: (id) => ids[id] || null,
};
global.window = {
  location: { hash: '#t=test-token' },
  setInterval: () => 1,
  setTimeout: (fn, ms) => {
    const id = timeouts.length + 1;
    timeouts.push({ id, fn, ms, cleared: false });
    return id;
  },
  clearTimeout: (id) => {
    const t = timeouts.find(item => item.id === id);
    if (t) t.cleared = true;
  },
};
global.fetch = async (url, opts) => {
  if (url === '/api/heartbeat') return { status: 200, ok: true, async json() { return { ok: true }; } };
  if (url === '/api/state') {
    const next = stateQueue.length > 0 ? stateQueue.shift() : refreshedState;
    return { status: 200, ok: true, async json() { return next; } };
  }
  if (url === '/api/settings') {
    const body = JSON.parse(opts.body);
    savedPayloads.push(body);
    return { status: 200, ok: true, async json() { return { ok: true, state: Object.assign({}, refreshedState, { revision: 6, settings: body.settings }) }; } };
  }
  throw new Error('unexpected fetch ' + url);
};

eval(pageScript);

const activeTimeouts = () => timeouts.filter(t => !t.cleared);

setImmediate(async () => {
  try {
    // Initial moved notice and Revision 5.
    assert.strictEqual(ids['moved-notice'].textContent, 'New version picked: Astra 6.2 -> 6.3, Opus 5.4 -> 5.5');
    assert.strictEqual(ids['moved-notice'].className, 'fixed-note');
    assert.ok(ids['header-meta'].textContent.includes('Revision 5'));
    assert.strictEqual(activeTimeouts().length, 1);
    assert.strictEqual(activeTimeouts()[0].ms, 3000);

    // Make unsaved edits: uncheck labour, change fable, change bounded verdict model to codex:gpt-6.2-astra, add a slot.
    ids['labour-enabled'].checked = false;
    ids['labour-enabled'].dispatch('change');
    ids['dec-fable'].value = 'never';
    ids['dec-fable'].dispatch('change');

    const boundedCard = () => ids['decision-container'].children[0];
    const verdictWrap = () => boundedCard().children[2];
    const verdictSelect = verdictWrap().findAll(e => e.className === 'slot-model')[0];
    verdictSelect.value = 'codex:gpt-6.2-astra';
    verdictSelect.dispatch('change');
    verdictWrap().findAll(e => e.tagName === 'BUTTON' && e.textContent === 'Add slot')[0].click();
    const numInput = verdictWrap().findAll(e => e.className === 'slot-num')[0];
    numInput.value = '60';
    numInput.dispatch('input');
    const numInput2 = verdictWrap().findAll(e => e.className === 'slot-num')[1];
    numInput2.value = '40';
    numInput2.dispatch('input');

    // Only the first of the 15 identical refreshes may redraw the editors.
    const redraws = new Set();
    // Run 15 discovery polls (all at 3000 ms), then verify 16th switches to 600000 ms (10 min).
    for (let i = 0; i < 15; i++) {
      const pending = activeTimeouts();
      assert.strictEqual(pending.length, 1);
      assert.strictEqual(pending[0].ms, 3000);
      pending[0].cleared = true;
      await pending[0].fn();
      redraws.add(verdictWrap().findAll(e => e.className === 'slot-model')[0]);
    }
    assert.strictEqual(redraws.size, 1);
    const postCap = activeTimeouts();
    assert.strictEqual(postCap.length, 1);
    assert.strictEqual(postCap[0].ms, 600000);

    // Unsaved edits, on-screen dropdown choice, and revision must all be intact.
    assert.ok(ids['header-meta'].textContent.includes('Revision 5'));
    assert.strictEqual(ids['moved-notice'].textContent, '');
    assert.strictEqual(ids['moved-notice'].className, 'fixed-note hidden');
    assert.strictEqual(ids['labour-enabled'].checked, false);
    assert.strictEqual(ids['dec-fable'].value, 'never');
    assert.strictEqual(verdictWrap().findAll(e => e.className === 'slot-row').length, 2);
    const refreshedSelect = verdictWrap().findAll(e => e.className === 'slot-model')[0];
    assert.strictEqual(refreshedSelect.value, 'codex:gpt-6.2-astra');
    const astraOpt = refreshedSelect.findAll(e => e.tagName === 'OPTION' && e.value === 'codex:astra')[0];
    assert.strictEqual(astraOpt.textContent, 'Astra (newest: 6.4) - top tier');

    // Save uses original revision 5 and includes all unsaved edits.
    ids['save-settings-btn'].click();
    await new Promise(r => setImmediate(r));
    assert.strictEqual(savedPayloads.length, 1);
    assert.strictEqual(savedPayloads[0].expected_revision, 5);
    assert.strictEqual(savedPayloads[0].settings.labour_mix.enabled, false);
    assert.strictEqual(savedPayloads[0].settings.decision.fable, 'never');
    assert.strictEqual(savedPayloads[0].settings.decision.bounded.verdicts[0].model, 'gpt-6.2-astra');
    assert.strictEqual(savedPayloads[0].settings.decision.bounded.verdicts[0].percent, 60);
    assert.strictEqual(savedPayloads[0].settings.decision.bounded.verdicts[1].percent, 40);
  } catch (err) {
    console.error(err);
    process.exit(1);
  }
});
"""

    init_file = tmp_path / "initial.json"
    ref_file = tmp_path / "refreshed.json"
    js_file = tmp_path / "page.js"
    harness_file = tmp_path / "harness.js"
    init_file.write_text(json.dumps(initial_state), encoding="utf-8")
    ref_file.write_text(json.dumps(refreshed_state), encoding="utf-8")
    js_file.write_text("\n;\n".join(scripts), encoding="utf-8")
    harness_file.write_text(harness, encoding="utf-8")

    proc = subprocess.run(
        [node, str(harness_file), str(init_file), str(ref_file), str(js_file)],
        capture_output=True,
        text=True,
        stdin=subprocess.DEVNULL,
        timeout=60,
    )
    assert proc.returncode == 0, (proc.stdout or "") + (proc.stderr or "")
