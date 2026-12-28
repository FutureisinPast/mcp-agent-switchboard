"""Tests for multi-model review panel ('Ask all') in route_agent_task & request_result (WP-192-D3)."""

from __future__ import annotations

import copy
import json
import re
import sqlite3
import subprocess
import sys

import pytest

import agent_broker_mcp as broker
import labour_mix
import owner_settings


CODEX_CATALOG = [
    {"id": "gpt-6.2-astra", "display": "gpt-6.2-astra", "aliases": ["astra"], "source": "codex-debug"},
    {"id": "gpt-6.2-sol", "display": "gpt-6.2-sol", "aliases": ["sol"], "source": "codex-debug"},
    {"id": "gpt-6-luna", "display": "gpt-6-luna", "aliases": ["luna"], "source": "codex-debug"},
]

CLAUDE_CATALOG = [
    {"id": "claude-sonnet-5-5", "display": "claude-sonnet-5-5", "aliases": ["sonnet"], "source": "claude-code"},
    {"id": "claude-opus-5-5", "display": "claude-opus-5-5", "aliases": ["opus"], "source": "claude-code"},
    {"id": "claude-fable-5-2", "display": "claude-fable-5-2", "aliases": ["fable"], "source": "claude-code"},
]

ANTIGRAVITY_CATALOG = [
    {"id": "gemini-3.8-flash-high", "display": "Gemini 3.8 Flash (High)", "source": "antigravity-cli", "aliases": []},
    {"id": "gemini-3.9-neon-high", "display": "Gemini 3.9 Neon (High)", "source": "antigravity-cli", "aliases": []},
    {"id": "gemini-3.9-neon-xhigh", "display": "Gemini 3.9 Neon (XHigh)", "source": "antigravity-cli", "aliases": []},
]


@pytest.fixture(autouse=True)
def _clean_review_panel_state():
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


def _save_review_settings(
    *,
    host: str = "claude",
    slots: list[dict],
    mode: str | None = "all",
    expensive_models: dict | None = None,
    expected_revision: int | None = None,
) -> dict:
    cfg = owner_settings.load() or owner_settings.default_settings()
    cfg["review_mix"]["hosts"][host] = copy.deepcopy(slots)
    if mode is not None:
        cfg["review_mix"].setdefault("modes", {})[host] = mode
    else:
        cfg["review_mix"].pop("modes", None)
    if expensive_models is not None:
        cfg["expensive_models"] = copy.deepcopy(expensive_models)
    rev = cfg.get("revision", 0) if expected_revision is None else expected_revision
    return owner_settings.save(None, cfg, expected_revision=rev)


def _seed_flash_row(rid: str, *, model: str = "gemini-3.9-neon-xhigh", status: str = "queued", response: str | None = None) -> None:
    broker.init_db()
    with broker.db_connect() as conn, conn:
        conn.execute(
            """
            INSERT OR REPLACE INTO flash_requests (
                id, project, root_path, topic, prompt, status, created_by, created_at,
                target_model, strict_model, task_kind, mode, work_package_id, receipt, response
            ) VALUES (?, 'p', '.', 't', 'Review patch', ?, 'test', ?, ?, 1, 'review', 'plan', ?, ?, ?)
            """,
            (rid, status, broker.utc_now(), model, f"WP-{rid}", f"broker:{rid}", response),
        )


def _seed_codex_row(rid: str, *, model: str = "gpt-6.2-sol", status: str = "queued", response: str | None = None, responder_model: str | None = None) -> None:
    broker.init_db()
    with broker.db_connect() as conn, conn:
        conn.execute(
            """
            INSERT OR REPLACE INTO codex_requests (
                id, project, root_path, topic, prompt, status, created_by, created_at,
                target_model, responder_model, response
            ) VALUES (?, 'p', '.', 't', 'Review patch', ?, 'test', ?, ?, ?, ?)
            """,
            (rid, status, broker.utc_now(), model, responder_model, response),
        )


def test_split_mode_and_missing_or_unknown_mode_unchanged(monkeypatch):
    _install_catalogs(monkeypatch)
    monkeypatch.setenv("AGENT_BROKER_CALLER", "claude-code")

    for idx, mode_value in enumerate((None, "split", "unknown-raw")):
        cfg = owner_settings.default_settings()
        cfg["review_mix"]["hosts"]["claude"] = [
            {"id": "rev-neon", "agent": "antigravity", "model": "neon", "effort": "xhigh", "percent": 50},
            {"id": "rev-sol", "agent": "codex", "model": "sol", "effort": "medium", "percent": 50},
        ]
        if mode_value is not None:
            cfg["review_mix"]["modes"] = {"claude": mode_value}
        monkeypatch.setattr(owner_settings, "load", lambda *_a, _c=cfg, **_k: copy.deepcopy(_c))

        calls: list[tuple[str, dict]] = []
        monkeypatch.setattr(
            broker,
            "consult",
            lambda agent, payload: calls.append((agent, copy.deepcopy(payload))) or {
                "status": "completed",
                "response": "single-slot ok",
                "target_model": payload.get("target_model"),
                "effort": payload.get("effort"),
            },
        )
        monkeypatch.setattr(
            broker,
            "queue_flash_request",
            lambda payload: calls.append(("queue_flash", copy.deepcopy(payload))) or {
                "status": "queued",
                "request_id": f"flash-single-{idx}",
                "receipt": f"broker:flash-single-{idx}",
                "async_worker": {"started": True},
            },
        )

        res = broker.route_agent_task({
            "prompt": f"Review single {idx}",
            "target_agent": "antigravity",
            "target_model": "hydrogen",
            "surface": "cli",
            "task_kind": "review",
            "work_package_id": f"WP-SPLIT-MODE-{idx}",
        })
        assert res["status"] != "panel_running"
        assert "panel_id" not in res
        assert len(calls) == 1
        assert "labour_mix" in res
        assert res["labour_mix"]["lane"] == "review"


def test_ask_all_neon_and_codex_async_running_then_completed_and_cross_process(monkeypatch):
    _install_catalogs(monkeypatch)
    monkeypatch.setenv("AGENT_BROKER_CALLER", "claude-code")
    _save_review_settings(
        host="claude",
        slots=[
            {"id": "rev-neon", "agent": "antigravity", "model": "neon", "effort": "xhigh", "percent": 50},
            {"id": "rev-sol", "agent": "codex", "model": "sol", "effort": "medium", "percent": 50},
        ],
        mode="all",
    )

    flash_calls: list[dict] = []
    consult_calls: list[tuple[str, dict]] = []
    flash_rid = "11111111-1111-4111-8111-111111111111"
    codex_rid = "22222222-2222-4222-8222-222222222222"

    def fake_queue_flash(payload: dict) -> dict:
        flash_calls.append(copy.deepcopy(payload))
        _seed_flash_row(flash_rid, model=str(payload.get("target_model") or "gemini-3.9-neon-xhigh"), status="queued")
        return {
            "status": "queued",
            "async": True,
            "request_id": flash_rid,
            "id": flash_rid,
            "receipt": f"broker:{flash_rid}",
            "work_package_id": payload.get("work_package_id"),
            "async_worker": {"started": True, "pid": 1001},
        }

    def fake_consult(agent: str, payload: dict) -> dict:
        consult_calls.append((agent, dict(payload)))
        _seed_codex_row(codex_rid, model=str(payload.get("target_model") or "gpt-6.2-sol"), status="running")
        return {
            "status": "pending",
            "async": True,
            "request_id": codex_rid,
            "id": codex_rid,
            "state": "running",
            "requested_model": payload.get("target_model"),
            "requested_effort": payload.get("effort"),
        }

    monkeypatch.setattr(broker, "queue_flash_request", fake_queue_flash)
    monkeypatch.setattr(broker, "consult", fake_consult)

    started = broker.route_agent_task({
        "prompt": "Review patch for WP-192-D3",
        "target_agent": "antigravity",
        "target_model": "hydrogen",
        "surface": "cli",
        "task_kind": "review",
        "work_package_id": "WP-REV-PANEL-1",
    })

    assert started["status"] == "panel_running"
    assert re.fullmatch(r"panel:[0-9a-f-]{36}", started["panel_id"])
    assert started["native_reviews_needed"] == []
    assert started["handoff_notices"] == []
    assert "request_result" in started["instructions"]

    assert len(flash_calls) == 1
    assert flash_calls[0]["target_model"] == "gemini-3.9-neon-xhigh"
    assert flash_calls[0]["effort"] == "xhigh"
    assert len(consult_calls) == 1
    assert consult_calls[0][0] == "codex"
    assert consult_calls[0][1]["target_model"] == "gpt-6.2-sol"
    assert consult_calls[0][1]["effort"] == "medium"
    assert consult_calls[0][1]["async"] is True
    assert consult_calls[0][1]["_mix_internal_token"] is broker._MIX_INTERNAL_TOKEN
    assert labour_mix.weekly_usage(None, "neon") == 1

    assert [m["slot_id"] for m in started["members"]] == ["rev-neon", "rev-sol"]
    assert started["members"][0]["request_id"] == flash_rid
    assert started["members"][1]["request_id"] == codex_rid

    # Poll 1: both running -> status 'running'
    r1 = broker.request_result(started["panel_id"])
    assert r1["status"] == "running"
    assert [m["status"] for m in r1["members"]] == ["queued", "running"]

    # Complete Neon only -> still running; check Neon persisted & not re-queried later.
    _seed_flash_row(
        flash_rid,
        model="gemini-3.9-neon-xhigh",
        status="completed",
        response=json.dumps({
            "status": "ok",
            "outcome": "completed_verified",
            "attested_model": "gemini-3.9-neon-xhigh",
            "structured_output": {"summary": "Neon review: edge case in parser."},
        }),
    )
    r2 = broker.request_result(started["panel_id"])
    assert r2["status"] == "running"
    assert [m["status"] for m in r2["members"]] == ["completed", "running"]

    # Complete Codex too -> verify cross-process request_result works from a fresh Python process!
    _seed_codex_row(
        codex_rid,
        model="gpt-6.2-sol",
        status="completed",
        responder_model="codex:gpt-6.2-sol [medium]",
        response="Codex review: lock ordering looks good.",
    )
    # If SQLite DB is at a custom path (conftest patches DB_PATH), test cross-process via subprocess overriding DB_PATH.
    script = (
        "import json, pathlib, sys; "
        f"sys.path.insert(0, {str(broker.Path(broker.__file__).resolve().parent)!r}); "
        "import agent_broker_mcp as b; "
        f"b.BROKER_DIR = pathlib.Path({str(broker.BROKER_DIR)!r}); "
        f"b.DB_PATH = pathlib.Path({str(broker.DB_PATH)!r}); "
        f"print(json.dumps(b.request_result({started['panel_id']!r})))"
    )
    proc = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        check=True,
    )
    r3 = json.loads(proc.stdout)
    assert r3["status"] == "completed"
    assert r3["truncated"] is False
    assert "[gemini-3.9-neon-xhigh]" in r3["response"]
    assert "Neon review: edge case in parser." in r3["response"]
    assert "[gpt-6.2-sol]" in r3["response"]
    assert "Codex review: lock ordering looks good." in r3["response"]
    assert "completed: gemini-3.9-neon-xhigh, gpt-6.2-sol" in r3["digest"]
    assert "failed: none" in r3["digest"]
    assert "skipped: none" in r3["digest"]
    assert len(flash_calls) == 1
    assert len(consult_calls) == 1


def test_ask_all_dedupe_cap_three_and_claude_no_inline_wait(monkeypatch):
    _install_catalogs(monkeypatch)
    monkeypatch.setenv("AGENT_BROKER_CALLER", "gemini")
    cfg = owner_settings.default_settings()
    cfg["review_mix"]["hosts"]["gemini"] = [
        {"id": "neon-1", "agent": "antigravity", "model": "neon", "effort": "xhigh", "percent": 25},
        {"id": "neon-dup", "agent": "antigravity", "model": "Neon", "effort": "high", "percent": 25},
        {"id": "sol-1", "agent": "codex", "model": "sol", "effort": "medium", "percent": 25},
        {"id": "opus-1", "agent": "claude", "model": "opus", "effort": "high", "percent": 25},
        {"id": "hydro-4", "agent": "antigravity", "model": "hydrogen", "effort": "high", "percent": 0},
    ]
    cfg["review_mix"]["modes"] = {"gemini": "all"}
    monkeypatch.setattr(owner_settings, "load", lambda *_a, **_k: copy.deepcopy(cfg))

    flash_calls: list[dict] = []
    monkeypatch.setattr(
        broker,
        "queue_flash_request",
        lambda p: flash_calls.append(copy.deepcopy(p)) or {
            "status": "queued",
            "request_id": f"fl-{len(flash_calls)}",
            "async_worker": {"started": True},
        },
    )
    codex_calls: list[dict] = []
    monkeypatch.setattr(
        broker,
        "_run_codex_consult",
        lambda *a, **kw: codex_calls.append({"args": a, "kw": kw}) or {
            "pending": True,
            "request_id": "cx-1",
            "payload": {
                "status": "pending",
                "async": True,
                "request_id": "cx-1",
                "id": "cx-1",
                "state": "queued",
            },
        },
    )
    claude_queued: list[dict] = []
    monkeypatch.setattr(
        broker,
        "queue_claude_request",
        lambda *a, **kw: claude_queued.append({"a": a, "kw": kw}) or {
            "id": "cl-1",
            "status": "running",
            "async_worker": {"started": True},
        },
    )
    monkeypatch.setattr(
        broker,
        "await_inline_request",
        lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("inline wait must not run in Ask all")),
    )

    res = broker.route_agent_task({
        "prompt": "Review architecture change",
        "target_agent": "antigravity",
        "target_model": "",
        "surface": "cli",
        "task_kind": "sanity_check",
        "work_package_id": "WP-DEDUPE-CAP3",
    })
    assert res["status"] == "panel_running"
    # Kept neon-1, sol-1, opus-1; deduped neon-dup; capped before hydro-4.
    assert [m["slot_id"] for m in res["members"]] == ["neon-1", "sol-1", "opus-1"]
    assert len(flash_calls) == 1
    assert len(codex_calls) == 1
    assert codex_calls[0]["kw"]["async_requested"] is True
    assert len(claude_queued) == 1
    assert res["members"][2]["request_id"] == "cl-1"


def test_ask_all_neon_capped_or_disallowed_skipped_no_hydrogen_codex_still_runs(monkeypatch):
    _install_catalogs(monkeypatch)
    monkeypatch.setenv("AGENT_BROKER_CALLER", "claude-code")
    labour_mix.record_expensive_call(None, "neon")

    rev = _save_review_settings(
        host="claude",
        slots=[
            {"id": "rev-neon", "agent": "antigravity", "model": "neon", "effort": "xhigh", "percent": 50},
            {"id": "rev-sol", "agent": "codex", "model": "sol", "effort": "medium", "percent": 50},
        ],
        mode="all",
        expensive_models={
            "neon": {"allowed": True, "weekly_cap": 1},
            "carbon": {"allowed": True, "weekly_cap": None},
        },
    )

    monkeypatch.setattr(
        broker,
        "queue_flash_request",
        lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("no Hydrogen fallback when Neon capped")),
    )
    codex_rid = "33333333-3333-4333-8333-333333333333"
    monkeypatch.setattr(
        broker,
        "consult",
        lambda agent, payload: _seed_codex_row(
            codex_rid,
            model=str(payload.get("target_model") or "gpt-6.2-sol"),
            status="completed",
            responder_model="codex:gpt-6.2-sol [medium]",
            response="Codex says LGTM",
        ) or {
            "status": "pending",
            "async": True,
            "request_id": codex_rid,
            "id": codex_rid,
            "state": "running",
        },
    )

    res = broker.route_agent_task({
        "prompt": "Review with capped neon",
        "target_agent": "antigravity",
        "target_model": "neon",
        "surface": "cli",
        "task_kind": "review",
        "work_package_id": "WP-CAP-SKIP",
    })
    assert res["status"] == "panel_running"
    assert labour_mix.weekly_usage(None, "neon") == 1
    assert any("neon skipped" in n.lower() for n in res["handoff_notices"])
    assert res["members"][0]["status"] == "skipped"
    assert res["members"][1]["agent"] == "codex"
    assert res["members"][1]["request_id"] == codex_rid

    done = broker.request_result(res["panel_id"])
    assert done["status"] == "completed"
    assert "[gpt-6.2-sol] Codex says LGTM" in done["response"]
    assert "completed: gpt-6.2-sol" in done["digest"]
    assert "skipped: neon" in done["digest"]

    # Also test Neon disallowed (allowed=False).
    _save_review_settings(
        host="claude",
        slots=[
            {"id": "rev-neon", "agent": "antigravity", "model": "neon", "effort": "xhigh", "percent": 50},
            {"id": "rev-sol", "agent": "codex", "model": "sol", "effort": "medium", "percent": 50},
        ],
        mode="all",
        expensive_models={
            "neon": {"allowed": False, "weekly_cap": None},
            "carbon": {"allowed": True, "weekly_cap": None},
        },
        expected_revision=rev["revision"],
    )
    res2 = broker.route_agent_task({
        "prompt": "Review with disallowed neon",
        "target_agent": "antigravity",
        "target_model": "hydrogen",
        "surface": "cli",
        "task_kind": "review",
        "work_package_id": "WP-DISALLOW-SKIP",
    })
    assert res2["members"][0]["status"] == "skipped"
    assert any("neon skipped" in n.lower() for n in res2["handoff_notices"])


def test_ask_all_native_members_own_receipts_and_brain_digest(monkeypatch):
    _install_catalogs(monkeypatch)
    monkeypatch.setenv("AGENT_BROKER_CALLER", "claude-code")
    _save_review_settings(
        host="claude",
        slots=[
            {"id": "nat-opus", "agent": "native", "model": "opus", "effort": "high", "percent": 40},
            {"id": "nat-read", "agent": "native", "role": "reader", "percent": 30},
            {"id": "rev-sol", "agent": "codex", "model": "sol", "effort": "medium", "percent": 30},
        ],
        mode="all",
    )

    codex_rid = "44444444-4444-4444-8444-444444444444"
    monkeypatch.setattr(
        broker,
        "consult",
        lambda agent, payload: _seed_codex_row(
            codex_rid,
            model="gpt-6.2-sol",
            status="error",
            response="Codex timed out after 1800 seconds.",
        ) or {
            "status": "pending",
            "async": True,
            "request_id": codex_rid,
            "id": codex_rid,
            "state": "running",
        },
    )

    res = broker.route_agent_task({
        "prompt": "Review with two native reviewers + codex",
        "target_agent": "antigravity",
        "target_model": "hydrogen",
        "surface": "cli",
        "task_kind": "review",
        "work_package_id": "WP-NATIVE-PANEL",
    })
    assert res["status"] == "panel_running"
    assert "spawn each native reviewer with its flash_skip line on its own prompt line" in res["instructions"].lower()
    assert "request_result" in res["instructions"]

    nat = res["native_reviews_needed"]
    assert len(nat) == 2
    assert nat[0]["native_role"] == "economy-worker"
    assert nat[0]["native_model"] == "opus"
    assert nat[0]["native_effort"] == "high"
    assert nat[0]["work_package_id"] == "WP-NATIVE-PANEL__nat-opus"
    assert re.fullmatch(r"mix:[0-9a-f]{32}", nat[0]["receipt"])
    assert nat[0]["flash_skip_line"] == f"flash_skip: mix-assigned:{nat[0]['receipt']}"

    assert nat[1]["native_role"] == "Explore"
    assert "native_model" not in nat[1]
    assert "native_effort" not in nat[1]
    assert nat[1]["work_package_id"] == "WP-NATIVE-PANEL__nat-read"
    assert re.fullmatch(r"mix:[0-9a-f]{32}", nat[1]["receipt"])
    assert nat[1]["receipt"] != nat[0]["receipt"]
    assert nat[1]["flash_skip_line"] == f"flash_skip: mix-assigned:{nat[1]['receipt']}"

    # Even though codex failed, native members exist -> panel status is 'completed' (not 'failed') and digest lists native as run by the brain.
    done = broker.request_result(res["panel_id"])
    assert done["status"] == "completed"
    assert "failed: gpt-6.2-sol" in done["digest"]
    assert "run by the brain" in done["digest"]


def test_ask_all_even_truncation_within_6000_chars_and_all_dispatched_failed(monkeypatch):
    _install_catalogs(monkeypatch)
    monkeypatch.setenv("AGENT_BROKER_CALLER", "claude-code")
    rev = _save_review_settings(
        host="claude",
        slots=[
            {"id": "rev-neon", "agent": "antigravity", "model": "neon", "effort": "xhigh", "percent": 50},
            {"id": "rev-sol", "agent": "codex", "model": "sol", "effort": "medium", "percent": 50},
        ],
        mode="all",
    )

    neon_rid = "55555555-5555-4555-8555-555555555555"
    codex_rid = "66666666-6666-4666-8666-666666666666"
    monkeypatch.setattr(
        broker,
        "queue_flash_request",
        lambda payload: _seed_flash_row(
            neon_rid,
            model="gemini-3.9-neon-xhigh",
            status="completed",
            response="N" * 4500,
        ) or {
            "status": "queued",
            "async": True,
            "request_id": neon_rid,
            "id": neon_rid,
            "async_worker": {"started": True},
        },
    )
    monkeypatch.setattr(
        broker,
        "consult",
        lambda agent, payload: _seed_codex_row(
            codex_rid,
            model="gpt-6.2-sol",
            status="completed",
            responder_model="codex:gpt-6.2-sol [medium]",
            response="C" * 4500,
        ) or {
            "status": "pending",
            "async": True,
            "request_id": codex_rid,
            "id": codex_rid,
            "state": "running",
        },
    )

    res = broker.route_agent_task({
        "prompt": "Review large outputs",
        "target_agent": "antigravity",
        "target_model": "hydrogen",
        "surface": "cli",
        "task_kind": "review",
        "work_package_id": "WP-TRUNC-6K",
    })
    done = broker.request_result(res["panel_id"])
    assert done["status"] == "completed"
    assert done["truncated"] is True
    assert len(done["response"]) <= 6000
    sections = done["response"].split("\n\n")
    assert len(sections) == 2
    assert sections[0].startswith("[gemini-3.9-neon-xhigh] ")
    assert sections[1].startswith("[gpt-6.2-sol] ")
    assert len(sections[0]) <= 2999
    assert len(sections[1]) <= 2999
    assert "[truncated" in sections[0]
    assert "[truncated" in sections[1]
    assert done["members"][0]["truncated"] is True
    assert done["members"][1]["truncated"] is True
    # Full text still accessible by member request_id.
    assert broker.request_result(neon_rid)["response"] == "N" * 4500
    assert broker.request_result(codex_rid)["response"] == "C" * 4500

    # All dispatched failed (no native members) -> status 'failed'.
    _save_review_settings(
        host="claude",
        slots=[
            {"id": "rev-neon", "agent": "antigravity", "model": "neon", "effort": "xhigh", "percent": 50},
            {"id": "rev-sol", "agent": "codex", "model": "sol", "effort": "medium", "percent": 50},
        ],
        mode="all",
        expected_revision=rev["revision"],
    )
    neon_fail_rid = "77777777-7777-4777-8777-777777777777"
    codex_fail_rid = "88888888-8888-4888-8888-888888888888"
    monkeypatch.setattr(
        broker,
        "queue_flash_request",
        lambda payload: _seed_flash_row(
            neon_fail_rid,
            model="gemini-3.9-neon-xhigh",
            status="error",
            response=json.dumps({"status": "error", "response": "Antigravity CLI exited with code 1"}),
        ) or {
            "status": "queued",
            "async": True,
            "request_id": neon_fail_rid,
            "id": neon_fail_rid,
            "async_worker": {"started": True},
        },
    )
    monkeypatch.setattr(
        broker,
        "consult",
        lambda agent, payload: _seed_codex_row(
            codex_fail_rid,
            model="gpt-6.2-sol",
            status="error",
            response="Codex exited with code 1",
        ) or {
            "status": "pending",
            "async": True,
            "request_id": codex_fail_rid,
            "id": codex_fail_rid,
            "state": "running",
        },
    )

    res_fail = broker.route_agent_task({
        "prompt": "Review all fail",
        "target_agent": "antigravity",
        "target_model": "hydrogen",
        "surface": "cli",
        "task_kind": "review",
        "work_package_id": "WP-ALL-FAIL",
    })
    done_fail = broker.request_result(res_fail["panel_id"])
    assert done_fail["status"] == "failed"
    assert "failed: gemini-3.9-neon-xhigh" in done_fail["digest"]
    assert "gpt-6.2-sol" in done_fail["digest"]
    assert len(done_fail["handoff_notices"]) >= 2


# ---- WP-192-D3-FIX ----

def _panel_dict(members: list[dict], **extra) -> dict:
    base = {
        "panel_id": "panel:00000000-0000-4000-8000-000000000001",
        "project": "p",
        "root_path": ".",
        "topic": "t",
        "host": "claude",
        "work_package_id": "WP-X",
        "status": "panel_running",
        "members": members,
        "native_reviews_needed": [],
        "handoff_notices": [],
        "created_at": broker.utc_now(),
        "completed_at": None,
    }
    base.update(extra)
    return base


def _running_member(rid: str = "rid-1") -> dict:
    return {"slot_id": "s1", "agent": "codex", "model": "gpt-6.2-sol", "request_id": rid, "status": "queued"}


def test_g1_member_status_mapping(monkeypatch):
    def run(result):
        panel = _panel_dict([_running_member()])

        def fake(rid, wait_seconds=0, **_k):
            if isinstance(result, Exception):
                raise result
            return result

        monkeypatch.setattr(broker, "request_result", fake)
        still, _changed = broker._refresh_review_panel_once(panel)
        return panel["members"][0], still

    m, still = run(RuntimeError("boom"))
    assert m["status"] == "failed" and "boom" in m["error"] and not still
    m, still = run({"found": False})
    assert m["status"] == "failed" and m["error"] == "request not found" and not still
    m, still = run("not a dict")
    assert m["status"] == "failed" and not still
    m, still = run({"state": "completed", "status": "ok", "answered": True, "response": "fine"})
    assert m["status"] == "completed" and m["output"] == "fine" and not still
    for word in ("failed", "error", "timeout", "timed_out", "cancelled", "rejected", "blocked", "unavailable"):
        m, still = run({"state": word, "status": word, "answered": True, "response": "x"})
        assert m["status"] == "failed", word
        assert not still
    for word in ("pending", "queued", "running"):
        m, still = run({"state": word, "status": "pending", "answered": False})
        assert m["status"] in {"queued", "running"} and still
    m, still = run({"state": "running", "status": "ok", "answered": True})
    assert m["status"] == "running" and still


def test_g2_repeat_call_returns_existing_panel_without_redispatch(monkeypatch):
    _install_catalogs(monkeypatch)
    monkeypatch.setenv("AGENT_BROKER_CALLER", "claude-code")
    _save_review_settings(
        host="claude",
        slots=[{"id": "rev-neon", "agent": "antigravity", "model": "neon", "effort": "xhigh", "percent": 100}],
        mode="all",
    )
    rid = "99999999-9999-4999-8999-999999999999"
    calls: list[dict] = []

    def fake_queue_flash(payload):
        calls.append(payload)
        _seed_flash_row(rid, status="queued")
        return {"status": "queued", "async": True, "request_id": rid, "id": rid, "async_worker": {"started": True}}

    monkeypatch.setattr(broker, "queue_flash_request", fake_queue_flash)
    args = {
        "prompt": "Review", "target_agent": "antigravity", "target_model": "hydrogen",
        "surface": "cli", "task_kind": "review", "work_package_id": "WP-G2", "session_id": "sess-g2",
    }
    first = broker.route_agent_task(dict(args))
    second = broker.route_agent_task(dict(args))
    assert second["panel_id"] == first["panel_id"]
    assert [m["status"] for m in second["members"]] == ["queued"]
    assert len(calls) == 1
    assert labour_mix.weekly_usage(None, "neon") == 1


def test_g3_neon_latch_skips_before_reserve_and_failed_dispatch_releases(monkeypatch):
    _install_catalogs(monkeypatch)
    monkeypatch.setenv("AGENT_BROKER_CALLER", "claude-code")
    _save_review_settings(
        host="claude",
        slots=[
            {"id": "rev-neon", "agent": "antigravity", "model": "neon", "effort": "xhigh", "percent": 50},
            {"id": "rev-sol", "agent": "codex", "model": "sol", "effort": "medium", "percent": 50},
        ],
        mode="all",
    )
    rid = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
    monkeypatch.setattr(
        broker, "consult",
        lambda agent, payload: _seed_codex_row(rid, status="running") or {
            "status": "pending", "async": True, "request_id": rid, "id": rid, "state": "running",
        },
    )
    queued: list[dict] = []
    monkeypatch.setattr(broker, "queue_flash_request", lambda p: queued.append(p) or {"status": "queued"})
    broker._set_flagship_latch(("sess-g3", "antigravity", "neon"), "quota", "skipped_quota", "quota hit")
    args = {
        "prompt": "Review", "target_agent": "antigravity", "target_model": "hydrogen", "surface": "cli",
        "task_kind": "review", "work_package_id": "WP-G3A", "session_id": "sess-g3",
    }
    res = broker.route_agent_task(dict(args))
    assert res["members"][0]["status"] == "skipped"
    assert queued == []
    assert labour_mix.weekly_usage(None, "neon") == 0

    broker._FLAGSHIP_AVAILABILITY_LATCHES.clear()

    def boom(_payload):
        raise RuntimeError("queue down")

    monkeypatch.setattr(broker, "queue_flash_request", boom)
    args["work_package_id"] = "WP-G3B"
    res2 = broker.route_agent_task(dict(args))
    assert res2["members"][0]["status"] == "failed"
    assert labour_mix.weekly_usage(None, "neon") == 0


def test_g4_save_never_overwrites_terminal_member_with_running_snapshot():
    done = _panel_dict([{**_running_member(), "status": "completed", "output": "ok"}])
    broker._save_review_panel(done)
    stale = _panel_dict([_running_member()])
    broker._save_review_panel(stale)
    stored = broker._load_review_panel(done["panel_id"])
    assert stored["members"][0]["status"] == "completed"
    assert stored["members"][0]["output"] == "ok"


def test_g5_all_members_skipped_returns_failed_and_stores_no_panel(monkeypatch):
    _install_catalogs(monkeypatch)
    monkeypatch.setenv("AGENT_BROKER_CALLER", "claude-code")
    _save_review_settings(
        host="claude",
        slots=[{"id": "rev-neon", "agent": "antigravity", "model": "neon", "effort": "xhigh", "percent": 100}],
        mode="all",
        expensive_models={"neon": {"allowed": False, "weekly_cap": None}, "carbon": {"allowed": True, "weekly_cap": None}},
    )
    res = broker.route_agent_task({
        "prompt": "Review", "target_agent": "antigravity", "target_model": "hydrogen",
        "surface": "cli", "task_kind": "review", "work_package_id": "WP-G5",
    })
    assert res["status"] == "failed"
    assert res["message"] == "Ask all: no reviewer could be started"
    assert res["handoff_notices"]
    broker.init_db()
    with broker.db_connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM review_panels").fetchone()[0] == 0


def test_g6_skipped_native_not_run_by_brain_antigravity_args_and_unknown_status(monkeypatch):
    members = [
        {"slot_id": "n1", "agent": "native", "model": "opus", "status": "skipped", "reason": "no host"},
        {"slot_id": "n2", "agent": "native", "model": "reader", "status": "assigned_native"},
    ]
    digest = broker._format_review_panel_digest(members)
    assert "opus (run by the brain)" not in digest
    assert "reader (run by the brain)" in digest

    _install_catalogs(monkeypatch)
    monkeypatch.setenv("AGENT_BROKER_CALLER", "claude-code")
    _save_review_settings(
        host="claude",
        slots=[{"id": "rev-neon", "agent": "antigravity", "model": "neon", "effort": "xhigh", "percent": 100}],
        mode="all",
    )
    seen: list[dict] = []
    monkeypatch.setattr(
        broker, "_route_agent_task_dispatch",
        lambda member_args, **_k: seen.append(dict(member_args)) or {"status": "weird", "request_id": "r-w"},
    )
    res = broker.route_agent_task({
        "prompt": "Review", "target_agent": "antigravity", "target_model": "hydrogen", "surface": "cli",
        "task_kind": "review", "work_package_id": "WP-G6", "model_policy": "x", "semantic_lane": "y",
        "native_lane": "z", "user_requested_effort": True,
    })
    assert seen
    for key in ("model_policy", "semantic_lane", "native_lane", "user_requested_effort"):
        assert key not in seen[0]
    assert res["members"][0]["status"] == "failed"
    assert labour_mix.weekly_usage(None, "neon") == 0


def test_g7_native_role_fallback_and_unique_long_work_package_ids():
    slots = broker._select_review_panel_slots([
        {"id": "a", "agent": "native", "model": "", "role": "reader"},
        {"id": "b", "agent": "native", "model": "", "role": "workhorse"},
    ])
    assert [sid for sid, _ in slots] == ["a", "b"]
    base = "W" * 95
    id1 = broker._panel_member_work_package_id(base, "slot-" + "x" * 60 + "-one")
    id2 = broker._panel_member_work_package_id(base, "slot-" + "x" * 60 + "-two")
    assert id1 != id2
    assert len(id1) <= 100 and len(id2) <= 100


def test_release_expensive_call_decrements_and_floors_at_zero():
    assert labour_mix.reserve_expensive_call(None, "neon", None)
    assert labour_mix.reserve_expensive_call(None, "neon", None)
    assert labour_mix.weekly_usage(None, "neon") == 2
    labour_mix.release_expensive_call(None, "neon")
    assert labour_mix.weekly_usage(None, "neon") == 1
    labour_mix.release_expensive_call(None, "neon")
    labour_mix.release_expensive_call(None, "neon")
    assert labour_mix.weekly_usage(None, "neon") == 0