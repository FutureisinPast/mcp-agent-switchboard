"""Wiring tests for run_ledger into route_agent_task, request_result, and consult_decision."""

from __future__ import annotations

import copy
import json
import os
import sys
from pathlib import Path
from unittest import mock

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import agent_broker_mcp as broker  # noqa: E402
from atomic_io import FileLock  # noqa: E402
import owner_settings  # noqa: E402
import project_map  # noqa: E402
import project_map_events as pme  # noqa: E402
import project_map_index as pmi  # noqa: E402
import run_ledger  # noqa: E402

PROJECT = "ledger-project"


@pytest.fixture
def ledger_home(monkeypatch: pytest.MonkeyPatch) -> Path:
    home = Path(os.environ["AGENT_BROKER_HOME"])
    pme.get_writer(PROJECT, home=home).append("area.declared", {"name": "core"})
    monkeypatch.setenv("AGENT_BROKER_RUN_LEDGER", "1")
    return home


@pytest.fixture
def dropped(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    seen: list[list[str]] = []
    real = project_map.record

    def spy(*args, **kwargs):
        res = real(*args, **kwargs)
        seen.append(res["dropped_keys"])
        return res

    monkeypatch.setattr(project_map, "record", spy)
    return seen


def _events(home: Path, kind: str) -> list[dict]:
    evs = pmi.timeline(PROJECT, limit=100, home=home, catch_up=True)
    return [e for e in evs if e["type"] == kind]


def _load_json(path: Path, default):
    if not path.exists():
        return default
    return json.loads(path.read_text(encoding="utf-8"))


def _passthrough_resolve(args: dict) -> dict:
    agent = str(args.get("target_agent") or "antigravity")
    family = broker.model_family_for(agent, args.get("target_model"))
    target_agent = {
        "antigravity": "antigravity_cli",
        "codex": "codex_cli",
        "claude": "claude_code",
    }.get(family, agent)
    return {
        "status": "resolved",
        "project": args.get("project") or PROJECT,
        "topic": args.get("topic"),
        "model_family": family,
        "target_agent": target_agent,
        "target_model": str(args.get("target_model") or "gemini-3.5-hydrogen-high"),
        "effort": args.get("effort") or "high",
        "source": "explicit_request",
    }


def _brief(include_second_option: bool = True) -> dict:
    options = [{"id": "A", "summary": "Add one orchestrator with clean rollbacks."}]
    if include_second_option:
        options.append({"id": "B", "summary": "Rewrite the entire routing table from scratch."})
    return {
        "decision": "Choose a bounded routing design for the run ledger.",
        "constraints": ["Preserve backward compatibility."],
        "options": options,
        "proposed_choice": "A",
        "questions": ["Is A the safest option?"],
        "evidence": [{"ref": "router.py:10", "claim": "Existing entrypoints are centralized."}],
    }


def test_conftest_default_disables_run_ledger(monkeypatch: pytest.MonkeyPatch) -> None:
    assert os.environ.get("AGENT_BROKER_RUN_LEDGER") == "0"
    home = Path(os.environ["AGENT_BROKER_HOME"])
    pme.get_writer(PROJECT, home=home).append("area.declared", {"name": "core"})

    monkeypatch.setattr(broker, "resolve_model_request", _passthrough_resolve)
    monkeypatch.setattr(broker, "prompt_budget_notice", lambda *a, **k: None)
    monkeypatch.setattr(
        broker,
        "consult",
        lambda *_a, **_k: {
            "status": "ok",
            "outcome": "completed_verified",
            "request_id": "req-off-1",
            "receipt": "broker:req-off-1",
        },
    )
    monkeypatch.setattr(
        broker,
        "_poll_request",
        lambda rid, _w: (
            "codex_requests",
            {
                "id": rid,
                "project": PROJECT,
                "status": "completed",
                "response": "done",
                "created_at": "2026-01-01T00:00:00Z",
                "completed_at": "2026-01-01T00:00:01Z",
            },
        ),
    )

    route_res = broker.route_agent_task(
        {
            "project": PROJECT,
            "prompt": "Quick check",
            "target_agent": "antigravity",
            "target_model": "hydrogen",
            "surface": "cli",
            "task_kind": "quick_check",
            "work_package_id": "WP-OFF-1",
        }
    )
    assert route_res["status"] == "ok"

    req_res = broker.request_result("req-off-1")
    assert req_res["status"] == "ok"

    dec_res = broker.consult_decision(
        {
            "project": PROJECT,
            "session_id": "off-sess-1",
            "work_package_id": "WP-OFF-DEC",
            "host": {"vendor": "claude", "model": "claude-opus-4-6"},
            "complexity": "bounded",
            "brief": _brief(),
        }
    )
    assert dec_res["status"] == "complete"
    assert not (home / "run-ledger").exists()
    assert _events(home, "attempt.started") == []
    assert _events(home, "attempt.finished") == []
    assert _events(home, "decision.recorded") == []


def test_child_process_never_writes_ledger(ledger_home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGENT_BROKER_CHILD", "1")
    assert broker._run_ledger_enabled() is False
    broker._ledger_route(
        {"project": PROJECT, "prompt": "x", "work_package_id": "WP-CHILD-1"},
        {"status": "ok", "outcome": "completed_verified", "project": PROJECT, "request_id": "child-1"},
    )
    broker._ledger_request_result("child-1", {"status": "ok", "state": "completed", "request_id": "child-1"})
    assert not (ledger_home / "run-ledger").exists()
    assert _events(ledger_home, "attempt.started") == []


def test_ledger_status_mapping_covers_all_cases() -> None:
    for st in ("assigned_native", "queued", "running", "pending", "async_queued", "panel_running"):
        assert broker._ledger_status({"status": st}) == (None, None, None)
        assert broker._ledger_status({"status": "ok", "outcome": st}) == (None, None, None)

    assert broker._ledger_status({"status": "completed"}) == ("completed", None, None)
    assert broker._ledger_status({"status": "ok", "outcome": "completed_verified", "accepted": False}) == (
        "completed",
        None,
        None,
    )
    assert broker._ledger_status({"status": "ok", "accepted": True}) == ("completed", None, None)
    assert broker._ledger_status({"status": "ok", "accepted": False}) == (None, None, None)

    assert broker._ledger_status(
        {
            "status": "ok",
            "outcome": "completed_with_gaps",
            "caveats": [{"code": "completed_with_ambiguities"}, {"code": "scope_gaps_coverage_mismatch"}],
        }
    ) == ("completed", "completed with gaps: completed_with_ambiguities, scope_gaps_coverage_mismatch", None)

    assert broker._ledger_status(
        {
            "status": "error",
            "outcome": "unavailable_pre_mutation",
            "route": "antigravity_cli",
            "requested_model": "gemini-3.5-hydrogen-high",
            "native_handoff": {
                "flash_skip_reason": "flash-unavailable:broker:r1",
                "native": {"role": "worker", "model": "gpt-6.2-sol"},
            },
        }
    ) == (
        "unavailable",
        "flash-unavailable:broker:r1",
        {
            "from": "antigravity_cli:gemini-3.5-hydrogen-high",
            "to": "worker:gpt-6.2-sol",
            "reason": "flash-unavailable:broker:r1",
        },
    )

    assert broker._ledger_status(
        {
            "status": "error",
            "outcome": "rejected",
            "route": "antigravity_cli",
            "requested_model": "hydrogen",
            "native_handoff": {
                "validation_failures": ["missing AC1", "bad diff"],
                "target": {"agent": "antigravity", "model": "hydrogen"},
            },
        }
    ) == (
        "rejected",
        "missing AC1; bad diff",
        {
            "from": "antigravity_cli:hydrogen",
            "to": "antigravity:hydrogen",
            "reason": "missing AC1; bad diff",
        },
    )

    assert broker._ledger_status(
        {
            "status": "error",
            "outcome": "failed_pre_mutation",
            "route": "antigravity_cli",
            "requested_model": "hydrogen",
            "native_handoff": {
                "validation_failures": ["bad schema"],
                "flash_skip_reason": "flash-failed:broker:r2",
                "native": {"role": "worker", "model": "gpt-6.2-sol"},
            },
        }
    ) == (
        "failed",
        "bad schema; flash-failed:broker:r2",
        {
            "from": "antigravity_cli:hydrogen",
            "to": "worker:gpt-6.2-sol",
            "reason": "bad schema; flash-failed:broker:r2",
        },
    )

    assert broker._ledger_status(
        {
            "status": "error",
            "outcome": "blocked",
            "route": "antigravity_cli",
            "requested_model": "hydrogen",
            "reason": "missing read_context",
            "native_handoff": {
                "target": {"agent": "antigravity", "model": "hydrogen"},
            },
        }
    ) == (
        "blocked",
        "missing read_context",
        {
            "from": "antigravity_cli:hydrogen",
            "to": "antigravity:hydrogen",
            "reason": "missing read_context",
        },
    )

    assert broker._ledger_status(
        {
            "native_handoff": {
                "flash_skip_reason": "manual handoff",
                "native": {"role": "worker", "model": "gpt-6.2-sol"},
            },
        }
    ) == (
        "handed_off",
        "manual handoff",
        {
            "from": None,
            "to": "worker:gpt-6.2-sol",
            "reason": "manual handoff",
        },
    )

    assert broker._ledger_status(
        {"status": "error", "outcome": "failed_pre_mutation", "error": "worker crashed", "apply_skipped_reason": "x"}
    ) == ("failed", "worker crashed", None)
    assert broker._ledger_status(
        {"status": "error", "disposition": "rejected", "validation_failures": ["bad schema", "extra file"]}
    ) == ("rejected", "bad schema; extra file", None)
    assert broker._ledger_status({"status": "error", "apply_skipped_reason": "write outside allowed"}) == (
        "failed",
        "write outside allowed",
        None,
    )

    assert broker._ledger_status({"status": "skipped_quota", "handoff_notices": ["Quota exceeded"]}) == (
        "unavailable",
        "Quota exceeded",
        None,
    )
    assert broker._ledger_status({"status": "skipped_unavailable", "error": "Provider down"}) == (
        "unavailable",
        "Provider down",
        None,
    )
    assert broker._ledger_status({"status": "error", "outcome": "unavailable_pre_mutation", "error": "agy missing"}) == (
        "unavailable",
        "agy missing",
        None,
    )

    for blk in ("needs_model_selection", "refused", "blocked", "invalid arguments"):
        st, why, fb = broker._ledger_status({"status": blk, "reason": f"why-{blk}"})
        assert st == "blocked"
        assert why == f"why-{blk}"
        assert fb is None


def test_sync_completed_route_records_start_and_finish(
    ledger_home: Path, dropped: list[list[str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AGENT_BROKER_CALLER", "claude-code")
    monkeypatch.setattr(broker, "resolve_model_request", _passthrough_resolve)
    monkeypatch.setattr(broker, "prompt_budget_notice", lambda *a, **k: None)

    long_prompt = "P" * 220
    long_summary = "S" * 500
    monkeypatch.setattr(
        broker,
        "consult",
        lambda *_a, **_k: {
            "status": "ok",
            "outcome": "completed_verified",
            "project": PROJECT,
            "request_id": "sync-1",
            "receipt": "broker:sync-1",
            "resolved_model": "gemini-3.5-hydrogen-high",
            "attested_model": "gemini-3.5-hydrogen-high",
            "model_attested": True,
            "attestation": "backend",
            "structured_output": {
                "summary": long_summary,
                "checks": [
                    {"command": "pytest -q", "status": "passed"},
                    {"command": "ruff", "status": "not_run"},
                ],
                "files_changed": [{"path": "mod.py", "change": "updated"}],
            },
        },
    )

    res = broker.route_agent_task(
        {
            "project": PROJECT,
            "prompt": long_prompt,
            "target_agent": "antigravity",
            "target_model": "hydrogen",
            "surface": "cli",
            "task_kind": "quick_check",
            "work_package_id": "WP-SYNC-1",
            "allowed_files": ["mod.py"],
            "session_id": "sess-sync-1",
        }
    )
    assert res["status"] == "ok"
    assert dropped == [[], []]
    assert _load_json(ledger_home / "run-ledger" / "open.json", {}) == {}
    assert "run-sync-1" in _load_json(ledger_home / "run-ledger" / "closed.json", {})["tickets"]

    started = _events(ledger_home, "attempt.started")
    finished = _events(ledger_home, "attempt.finished")
    assert len(started) == 1 and len(finished) == 1
    sp, fp = started[0]["payload"], finished[0]["payload"]
    assert sp["lane"] == "antigravity_cli"
    assert sp["goal"] == "P" * 160
    assert sp["allowed_files"] == ["mod.py"]
    assert sp["host"] == "claude"
    assert sp["why"] == "explicit_request"
    assert fp["status"] == "completed"
    assert fp["observed_model"] == "gemini-3.5-hydrogen-high"
    assert fp["attestation"] == "backend"
    assert fp["checks"] == [{"command": "pytest -q", "status": "passed"}]
    assert fp["summary"] == "S" * 400
    assert fp["changed_files"] == ["mod.py"]


def test_async_route_closed_by_request_result(
    ledger_home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    target_file = ws / "target.py"
    target_file.write_text("x = 1\n", encoding="utf-8")

    monkeypatch.setenv("AGENT_BROKER_CALLER", "codex")
    monkeypatch.setattr(broker, "resolve_model_request", _passthrough_resolve)
    monkeypatch.setattr(broker, "prompt_budget_notice", lambda *a, **k: None)

    queued = broker.route_agent_task(
        {
            "project": PROJECT,
            "workspace_root": str(ws),
            "prompt": "Implement bounded edit",
            "target_agent": "antigravity",
            "target_model": "gemini-3.5-hydrogen-high",
            "surface": "cli",
            "task_kind": "implementation",
            "mode": "accept-edits",
            "work_package_id": "WP-ASYNC-1",
            "allowed_writes": ["target.py"],
            "acceptance_criteria": ["target.py compiles"],
        }
    )
    rid = queued["request_id"]
    assert queued["outcome"] == "async_queued"
    assert run_ledger.find(request_id=rid, home=ledger_home) == f"run-{rid}"
    assert len(_events(ledger_home, "attempt.started")) == 1
    assert _events(ledger_home, "attempt.finished") == []

    # Polling while still queued/running keeps the ticket open.
    pending = broker.request_result(rid)
    assert pending["status"] == "pending"
    assert run_ledger.find(request_id=rid, home=ledger_home) == f"run-{rid}"
    assert _events(ledger_home, "attempt.finished") == []

    # Finalize the flash request row and poll request_result -> closes ticket.
    envelope = {
        "status": "ok",
        "outcome": "completed_with_gaps",
        "project": PROJECT,
        "work_package_id": "WP-ASYNC-1",
        "request_id": rid,
        "receipt": f"broker:{rid}",
        "resolved_model": "gemini-3.5-hydrogen-high",
        "attested_model": "gemini-3.5-hydrogen-high",
        "model_attested": True,
        "attestation": "backend",
        "caveats": [{"code": "completed_with_ambiguities", "detail": "minor note"}],
        "structured_output": {
            "summary": "Async package finished with caveat.",
            "checks": [{"command": "python -m py_compile target.py", "status": "passed"}],
            "files_changed": [{"path": "target.py", "change": "edited"}],
        },
    }
    with broker.db_connect() as conn:
        conn.execute(
            "UPDATE flash_requests SET status = 'completed', response = ?, completed_at = ? WHERE id = ?",
            (json.dumps(envelope), broker.utc_now(), rid),
        )

    done = broker.request_result(rid)
    assert done["state"] == "completed"
    assert run_ledger.find(request_id=rid, home=ledger_home) is None

    # Repeat poll is a safe no-op.
    broker.request_result(rid)
    finished = _events(ledger_home, "attempt.finished")
    assert len(finished) == 1
    fp = finished[0]["payload"]
    assert fp["status"] == "completed"
    assert fp["why"] == "completed with gaps: completed_with_ambiguities"
    assert fp["observed_model"] == "gemini-3.5-hydrogen-high"
    assert fp["checks"] == [{"command": "python -m py_compile target.py", "status": "passed"}]
    assert fp["changed_files"] == ["target.py"]


def test_native_handoff_and_skipped_unavailable_routes(
    ledger_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AGENT_BROKER_CALLER", "codex")
    monkeypatch.setattr(broker, "resolve_model_request", _passthrough_resolve)
    monkeypatch.setattr(broker, "prompt_budget_notice", lambda *a, **k: None)

    monkeypatch.setattr(
        broker,
        "consult",
        lambda *_a, **_k: {
            "status": "error",
            "outcome": "unavailable_pre_mutation",
            "project": PROJECT,
            "request_id": "ho-1",
            "receipt": "broker:ho-1",
            "requested_model": "gemini-3.5-hydrogen-high",
            "native_handoff": {
                "semantic_lane": "workhorse",
                "flash_skip_reason": "flash-unavailable:broker:ho-1",
                "native": {"family": "codex", "role": "worker", "model": "gpt-6.2-sol"},
            },
        },
    )
    broker.route_agent_task(
        {
            "project": PROJECT,
            "prompt": "Run bounded check",
            "target_agent": "antigravity",
            "target_model": "hydrogen",
            "surface": "cli",
            "task_kind": "quick_check",
            "work_package_id": "WP-HO-1",
        }
    )

    monkeypatch.setenv("AGENT_BROKER_CALLER", "claude-code")
    monkeypatch.setattr(broker, "current_codex_role_model", lambda _role="frontier": "gpt-6-astra")
    monkeypatch.setattr(
        broker,
        "resolve_model_request",
        lambda args: {
            "status": "resolved",
            "project": PROJECT,
            "topic": args.get("topic"),
            "model_family": "codex",
            "target_agent": "codex_cli",
            "target_model": "gpt-6-astra",
            "effort": "high",
            "source": "family_flagship",
        },
    )
    monkeypatch.setattr(
        broker,
        "_route_task_flagship_fallback",
        lambda *_a, **_k: (
            "gpt-6-astra",
            None,
            None,
            {
                "status": "skipped_unavailable",
                "outcome": "skipped_unavailable",
                "accepted": False,
                "target_agent": "codex",
                "target_model": "gpt-6-astra",
                "latch_reason": "No usage credits remaining",
            },
            None,
        ),
    )
    skip_res = broker.route_agent_task(
        {
            "project": PROJECT,
            "prompt": "Audit architecture",
            "target_agent": "codex",
            "target_model": "astra",
            "surface": "cli",
            "task_kind": "co_audit",
            "work_package_id": "WP-SKIP-1",
            "flash_skip": "host-tools:mock",
        }
    )
    assert skip_res["status"] == "skipped_unavailable"

    finished = _events(ledger_home, "attempt.finished")
    assert len(finished) == 2
    by_pkg = {e["package"]: e["payload"] for e in finished}
    ho_payload, skip_payload = by_pkg["WP-HO-1"], by_pkg["WP-SKIP-1"]
    assert ho_payload["status"] == "unavailable"
    assert ho_payload["why"] == "flash-unavailable:broker:ho-1"
    assert ho_payload["fallback"] == {
        "from": "antigravity_cli:gemini-3.5-hydrogen-high",
        "to": "worker:gpt-6.2-sol",
        "reason": "flash-unavailable:broker:ho-1",
    }
    assert skip_payload["status"] == "unavailable"
    assert skip_payload["why"] == "No usage credits remaining"


def test_blocked_and_rejected_routes_and_codex_request_result(
    ledger_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AGENT_BROKER_CALLER", "gemini")
    monkeypatch.setattr(broker, "prompt_budget_notice", lambda *a, **k: None)
    monkeypatch.setattr(
        broker,
        "resolve_model_request",
        lambda _args: {
            "status": "needs_model_selection",
            "reason": "No model configured",
            "model_family": "antigravity",
            "target_agent": "antigravity",
        },
    )
    blk = broker.route_agent_task(
        {
            "project": PROJECT,
            "prompt": "Pick model",
            "target_agent": "antigravity",
            "work_package_id": "WP-BLK-1",
        }
    )
    assert blk["status"] == "needs_model_selection"

    with monkeypatch.context() as mc:
        mc.setattr(broker, "resolve_model_request", _passthrough_resolve)
        mc.setattr(
            broker,
            "consult",
            lambda *_a, **_k: {
                "status": "error",
                "outcome": "rejected",
                "disposition": "rejected",
                "project": PROJECT,
                "request_id": "rej-1",
                "validation_failures": ["missing AC1", "scope violation"],
            },
        )
        rej = broker.route_agent_task(
            {
                "project": PROJECT,
                "prompt": "Bad output",
                "target_agent": "antigravity",
                "target_model": "hydrogen",
                "surface": "cli",
                "task_kind": "quick_check",
                "work_package_id": "WP-REJ-1",
            }
        )
        assert rej["outcome"] == "rejected"

    finished = _events(ledger_home, "attempt.finished")
    assert len(finished) == 2
    by_pkg = {e["package"]: e["payload"] for e in finished}
    assert by_pkg["WP-BLK-1"]["status"] == "blocked"
    assert by_pkg["WP-BLK-1"]["why"] == "No model configured"
    assert by_pkg["WP-REJ-1"]["status"] == "rejected"
    assert by_pkg["WP-REJ-1"]["why"] == "missing AC1; scope violation"

    monkeypatch.setenv("AGENT_BROKER_CALLER", "claude-code")
    monkeypatch.setattr(broker, "current_codex_role_model", lambda _role="frontier": "gpt-6-astra")
    monkeypatch.setattr(broker, "start_codex_request_worker", lambda _rid: {"started": False})
    monkeypatch.setattr(broker, "_await_codex_row", lambda _rid, _t=None: None)
    monkeypatch.setattr(
        broker,
        "resolve_model_request",
        lambda args: {
            "status": "resolved",
            "project": PROJECT,
            "topic": args.get("topic"),
            "model_family": "codex",
            "target_agent": "codex_cli",
            "target_model": "gpt-6-astra",
            "effort": "high",
            "source": "family_flagship",
        },
    )
    codex_q = broker.route_agent_task(
        {
            "project": PROJECT,
            "prompt": "Audit module",
            "target_agent": "codex",
            "target_model": "astra",
            "surface": "cli",
            "task_kind": "co_audit",
            "work_package_id": "WP-CODEX-1",
            "async": True,
        }
    )
    codex_rid = codex_q["request_id"]
    assert run_ledger.find(request_id=codex_rid, home=ledger_home) == f"run-{codex_rid}"
    with broker.db_connect() as conn:
        conn.execute(
            "UPDATE codex_requests SET status = 'completed', response = 'looks good', "
            "responder = 'codex-cli-worker', responder_model = 'codex:gpt-6-astra [high]', "
            "completed_at = ? WHERE id = ?",
            (broker.utc_now(), codex_rid),
        )
    codex_done = broker.request_result(codex_rid)
    assert codex_done["status"] == "ok"
    assert run_ledger.find(request_id=codex_rid, home=ledger_home) is None
    codex_fin = [e["payload"] for e in _events(ledger_home, "attempt.finished") if e["package"] == "WP-CODEX-1"]
    assert len(codex_fin) == 1
    assert codex_fin[0]["status"] == "completed"
    assert codex_fin[0]["observed_model"] == "gpt-6-astra"
    assert codex_fin[0]["attestation"] == "verified"


def test_assigned_native_opens_ticket_with_mix_receipt_alias(
    ledger_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AGENT_BROKER_CALLER", "claude-code")
    monkeypatch.setattr(broker, "prompt_budget_notice", lambda *a, **k: None)
    cfg = owner_settings.default_settings()
    cfg["labour_mix"]["enabled"] = True
    cfg["labour_mix"]["hosts"]["claude"] = [
        {"id": "nat-wh", "agent": "native", "role": "workhorse", "percent": 100}
    ]
    owner_settings.save(None, cfg, expected_revision=0)

    res = broker.route_agent_task(
        {
            "project": PROJECT,
            "prompt": "Implement WP-NAT-1 native task",
            "target_agent": "antigravity",
            "target_model": "hydrogen",
            "surface": "cli",
            "task_kind": "implementation",
            "work_package_id": "WP-NAT-1",
        }
    )
    assert res["status"] == "assigned_native"
    tid = run_ledger.find(receipt=res["receipt"], home=ledger_home)
    assert tid is not None
    opened = _load_json(ledger_home / "run-ledger" / "open.json", {})
    assert opened[tid]["aliases"]["receipt"] == res["receipt"]
    assert opened[tid]["lane"] == "native"

    started = _events(ledger_home, "attempt.started")
    assert len(started) == 1
    assert started[0]["refs"]["receipt"] == res["receipt"]
    assert "labour_mix slot=nat-wh rev=1" in started[0]["payload"]["why"]
    assert _events(ledger_home, "attempt.finished") == []


def test_consult_decision_records_tickets_and_decision(
    ledger_home: Path, dropped: list[list[str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("AGENT_BROKER_DECISION_EVALUATOR_MODEL", raising=False)
    monkeypatch.setattr(broker, "current_codex_role_model", lambda _role="frontier": "gpt-6-astra")
    monkeypatch.setattr(broker, "record_agent_event", lambda *a, **k: {"id": 1})

    def start_eval(rid: str) -> dict:
        with mock.patch.object(
            broker,
            "_run_decision_evaluator",
            return_value={
                "status": "completed",
                "review": {
                    "verdict": "modify",
                    "issues": ["Add rollback check."],
                    "missing_evidence": [],
                    "suggested_change": "Document rollback.",
                },
            },
        ):
            broker.run_decision_evaluator_worker(rid)
        return {"started": True, "pid": 1}

    monkeypatch.setattr(broker, "start_flash_request_worker", start_eval)
    monkeypatch.setattr(
        broker,
        "consult",
        lambda _fam, _args: {
            "status": "ok",
            "request_id": "dec-final-1",
            "actual_model": "gpt-6-astra",
            "model_attested": True,
            "effort": "high",
            "actual_effort": "high",
            "response": json.dumps(
                {
                    "recommendation": "Option A",
                    "reasons": ["Simpler path", "Lower risk"],
                    "risks": ["Verify migration path"],
                    "missing_evidence": [],
                    "evidence_refs": ["router.py:10"],
                }
            ),
        },
    )

    call_args = {
        "project": PROJECT,
        "topic": "decision-wiring",
        "session_id": "dec-sess-1",
        "work_package_id": "WP-DEC-1",
        "host": {"vendor": "claude", "model": "claude-opus-4-6"},
        "complexity": "bounded",
        "brief": _brief(),
    }
    first = broker.consult_decision(call_args)
    assert first["status"] == "pending"
    assert _events(ledger_home, "decision.recorded") == []

    second = broker.consult_decision(call_args)
    assert second["status"] == "complete"
    assert all(d == [] for d in dropped)

    started = _events(ledger_home, "attempt.started")
    finished = _events(ledger_home, "attempt.finished")
    decisions = _events(ledger_home, "decision.recorded")
    assert len(started) == 2 and len(finished) == 2 and len(decisions) == 1
    assert {e["payload"]["lane"] for e in finished} == {"switchboard_evaluator", "switchboard_cross_vendor"}
    assert all(e["payload"]["status"] == "completed" for e in finished)

    dp = decisions[0]["payload"]
    assert dp["work_package_id"] == "WP-DEC-1"
    assert dp["complexity"] == "bounded"
    assert dp["title"] == "Choose a bounded routing design for the run ledger."
    assert dp["proposed_choice"] == "A"
    assert [o["id"] for o in dp["options"]] == ["A", "B"]
    assert dp["questions"] == ["Is A the safest option?"]
    assert dp["evaluator_model"] == "gemini-4-neon-xhigh"
    assert dp["evaluator_verdict"] == "modify: Add rollback check."
    assert dp["final_model"] == "gpt-6-astra"
    assert dp["verdict"] == "Option A"
    assert dp["rationale"] == "Simpler path; Lower risk"
    assert dp["risks"] == ["Verify migration path"]
    assert dp["why_not"] == "B: Simpler path"
    assert dp["effort"] == "high"

    # Skipped cross-vendor consultation with a request_id closes as unavailable with notice as why.
    monkeypatch.setenv("AGENT_BROKER_DECISION_EVALUATOR_MODEL", "off")
    monkeypatch.setattr(
        broker,
        "consult",
        lambda *_a, **_k: {
            "status": "error",
            "request_id": "dec-skip-1",
            "response": "requires usage credits (HTTP 429)",
        },
    )
    skipped_res = broker.consult_decision(
        {
            "project": PROJECT,
            "session_id": "dec-sess-2",
            "work_package_id": "WP-DEC-SKIP",
            "host": {"vendor": "claude", "model": "claude-opus-4-6"},
            "complexity": "bounded",
            "brief": _brief(),
        }
    )
    assert skipped_res["status"] == "unavailable"
    fin_skip = [e["payload"] for e in _events(ledger_home, "attempt.finished") if e["refs"].get("request") == "dec-skip-1"]
    assert len(fin_skip) == 1
    assert fin_skip[0]["status"] == "unavailable"
    assert "skipped_unavailable" in fin_skip[0]["why"]


def test_sweep_orphans_runs_once_per_hour_per_process(
    ledger_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(broker, "resolve_model_request", _passthrough_resolve)
    monkeypatch.setattr(broker, "prompt_budget_notice", lambda *a, **k: None)
    monkeypatch.setattr(broker, "consult", lambda *_a, **_k: {"status": "ok", "request_id": "sw-1"})

    sweep_calls: list[dict] = []
    monkeypatch.setattr(run_ledger, "sweep_orphans", lambda **kw: sweep_calls.append(kw) or [])
    now = [1_000_000.0]
    monkeypatch.setattr(broker.time, "time", lambda: now[0])

    args = {
        "project": PROJECT,
        "prompt": "Sweep check",
        "target_agent": "antigravity",
        "target_model": "hydrogen",
        "surface": "cli",
        "task_kind": "quick_check",
    }
    broker.route_agent_task(args)
    broker.route_agent_task(args)
    assert len(sweep_calls) == 1

    now[0] += 3601.0
    broker.route_agent_task(args)
    assert len(sweep_calls) == 2


def test_ledger_exceptions_never_change_returned_values(
    ledger_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(broker.time, "time", lambda: 1_770_000_000.0)
    monkeypatch.setattr(broker, "resolve_model_request", _passthrough_resolve)
    monkeypatch.setattr(broker, "prompt_budget_notice", lambda *a, **k: None)
    monkeypatch.setattr(broker, "record_agent_event", lambda *a, **k: {"id": 1})
    monkeypatch.setattr(
        broker,
        "consult",
        lambda *_a, **_k: {
            "status": "ok",
            "outcome": "completed_verified",
            "request_id": "exc-1",
            "receipt": "broker:exc-1",
            "response": '{"recommendation":"A"}',
            "actual_model": "gpt-6-astra",
            "model_attested": True,
        },
    )
    monkeypatch.setattr(
        broker,
        "_poll_request",
        lambda rid, _w: (
            "codex_requests",
            {
                "id": rid,
                "project": PROJECT,
                "status": "completed",
                "response": "ok",
                "created_at": "2026-01-01T00:00:00Z",
                "completed_at": "2026-01-01T00:00:01Z",
            },
        ),
    )

    route_args = {
        "project": PROJECT,
        "prompt": "Quick check",
        "target_agent": "antigravity",
        "target_model": "hydrogen",
        "surface": "cli",
        "task_kind": "quick_check",
        "work_package_id": "WP-EXC-1",
    }
    dec_args = {
        "project": PROJECT,
        "session_id": "exc-sess",
        "work_package_id": "WP-EXC-DEC",
        "host": {"vendor": "claude", "model": "claude-opus-4-6"},
        "complexity": "bounded",
        "brief": _brief(),
    }

    with monkeypatch.context() as off:
        off.setenv("AGENT_BROKER_RUN_LEDGER", "0")
        expected_route = copy.deepcopy(broker.route_agent_task(route_args))
        expected_result = copy.deepcopy(broker.request_result("exc-1"))
        expected_dec = copy.deepcopy(broker.consult_decision(dec_args))

    def boom(*_a, **_kw):
        raise RuntimeError("ledger exploded")

    monkeypatch.setattr(run_ledger, "open_run", boom)
    monkeypatch.setattr(run_ledger, "find", boom)
    monkeypatch.setattr(run_ledger, "close_run", boom)
    monkeypatch.setattr(run_ledger, "record_decision", boom)
    monkeypatch.setattr(run_ledger, "sweep_orphans", boom)

    assert broker.route_agent_task(route_args) == expected_route
    assert broker.request_result("exc-1") == expected_result
    assert broker.consult_decision(dec_args) == expected_dec

    monkeypatch.setattr(broker, "_ledger_route", boom)
    monkeypatch.setattr(broker, "_ledger_request_result", boom)
    monkeypatch.setattr(broker, "_ledger_consult_decision", boom)

    assert broker.route_agent_task(route_args) == expected_route
    assert broker.request_result("exc-1") == expected_result
    assert broker.consult_decision(dec_args) == expected_dec


def test_rejected_flash_with_handoff_closes_as_rejected_with_fallback(
    ledger_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AGENT_BROKER_CALLER", "codex")
    monkeypatch.setattr(broker, "resolve_model_request", _passthrough_resolve)
    monkeypatch.setattr(broker, "prompt_budget_notice", lambda *a, **k: None)
    monkeypatch.setattr(
        broker,
        "consult",
        lambda *_a, **_k: {
            "status": "error",
            "outcome": "rejected",
            "disposition": "rejected",
            "project": PROJECT,
            "request_id": "rej-ho-1",
            "receipt": "broker:rej-ho-1",
            "requested_model": "gemini-3.5-hydrogen-high",
            "validation_failures": ["missing AC1", "scope violation"],
            "native_handoff": {
                "semantic_lane": "workhorse",
                "flash_skip_reason": "flash-failed:broker:rej-ho-1",
                "validation_failures": ["missing AC1", "scope violation"],
                "native": {"family": "codex", "role": "worker", "model": "gpt-6.2-sol"},
            },
        },
    )

    res = broker.route_agent_task(
        {
            "project": PROJECT,
            "prompt": "Rejected task with handoff",
            "target_agent": "antigravity",
            "target_model": "hydrogen",
            "surface": "cli",
            "task_kind": "quick_check",
            "work_package_id": "WP-REJ-HO-1",
        }
    )
    assert res["outcome"] == "rejected"

    finished = _events(ledger_home, "attempt.finished")
    assert len(finished) == 1
    fp = finished[0]["payload"]
    assert fp["status"] == "rejected"
    assert fp["why"] == "missing AC1; scope violation; flash-failed:broker:rej-ho-1"
    assert fp["fallback"] == {
        "from": "antigravity_cli:gemini-3.5-hydrogen-high",
        "to": "worker:gpt-6.2-sol",
        "reason": "missing AC1; scope violation; flash-failed:broker:rej-ho-1",
    }


def test_handoff_only_result_closes_as_handed_off(
    ledger_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AGENT_BROKER_CALLER", "claude-code")
    monkeypatch.setattr(broker, "resolve_model_request", _passthrough_resolve)
    monkeypatch.setattr(broker, "prompt_budget_notice", lambda *a, **k: None)
    monkeypatch.setattr(
        broker,
        "consult",
        lambda *_a, **_k: {
            "status": "ok",
            "project": PROJECT,
            "request_id": "plain-ho-1",
            "receipt": "broker:plain-ho-1",
            "requested_model": "gemini-3.5-hydrogen-high",
            "native_handoff": {
                "semantic_lane": "workhorse",
                "flash_skip_reason": "plain handoff",
                "native": {"family": "claude", "role": "economy-worker", "model": "sonnet"},
            },
        },
    )

    broker.route_agent_task(
        {
            "project": PROJECT,
            "prompt": "Plain handoff route",
            "target_agent": "antigravity",
            "target_model": "hydrogen",
            "surface": "cli",
            "task_kind": "quick_check",
            "work_package_id": "WP-PLAIN-HO-1",
        }
    )

    finished = _events(ledger_home, "attempt.finished")
    assert len(finished) == 1
    fp = finished[0]["payload"]
    assert fp["status"] == "handed_off"
    assert fp["why"] == "plain handoff"
    assert fp["fallback"] == {
        "from": "antigravity_cli:gemini-3.5-hydrogen-high",
        "to": "economy-worker:sonnet",
        "reason": "plain handoff",
    }


def test_codex_actual_effort_recorded_and_unattested_effort_ignored(
    ledger_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AGENT_BROKER_CALLER", "claude-code")
    monkeypatch.setattr(broker, "current_codex_role_model", lambda _role="frontier": "gpt-6-astra")
    monkeypatch.setattr(broker, "prompt_budget_notice", lambda *a, **k: None)
    monkeypatch.setattr(
        broker,
        "resolve_model_request",
        lambda args: {
            "status": "resolved",
            "project": PROJECT,
            "topic": args.get("topic"),
            "model_family": "codex",
            "target_agent": "codex_cli",
            "target_model": "gpt-6-astra",
            "effort": "xhigh",
            "source": "family_flagship",
        },
    )

    responses = iter(
        [
            {
                "status": "ok",
                "project": PROJECT,
                "request_id": "codex-eff-attested",
                "model": "codex:gpt-6-astra [xhigh]",
                "requested_model": "gpt-6-astra",
                "actual_model": "gpt-6-astra",
                "requested_effort": "xhigh",
                "effort": "xhigh",
                "actual_effort": "high",
                "model_attested": True,
            },
            {
                "status": "ok",
                "project": PROJECT,
                "request_id": "codex-eff-absent",
                "model": "codex:gpt-6-astra [xhigh]",
                "requested_model": "gpt-6-astra",
                "actual_model": "gpt-6-astra",
                "requested_effort": "xhigh",
                "effort": "xhigh",
                "model_attested": True,
            },
            {
                "status": "ok",
                "project": PROJECT,
                "request_id": "cli-eff-attested",
                "cli": {"effort": "medium", "model": "gpt-6-astra", "model_attested": True},
            },
            {
                "status": "ok",
                "project": PROJECT,
                "request_id": "cli-actual-eff-attested",
                "cli": {"actual_effort": "low", "effort": "xhigh", "model": "gpt-6-astra", "model_attested": True},
            },
        ]
    )
    monkeypatch.setattr(broker, "consult", lambda *_a, **_k: next(responses))

    for wp in ("WP-EFF-1", "WP-EFF-2", "WP-EFF-3", "WP-EFF-4"):
        broker.route_agent_task(
            {
                "project": PROJECT,
                "prompt": f"Check effort for {wp}",
                "target_agent": "codex",
                "target_model": "astra",
                "surface": "cli",
                "task_kind": "co_audit",
                "work_package_id": wp,
                "effort": "xhigh",
            }
        )

    by_pkg = {e["package"]: e["payload"] for e in _events(ledger_home, "attempt.finished")}
    assert by_pkg["WP-EFF-1"]["observed_effort"] == "high"
    assert "observed_effort" not in by_pkg["WP-EFF-2"]
    assert by_pkg["WP-EFF-3"].get("observed_effort") is None
    assert by_pkg["WP-EFF-4"]["observed_effort"] == "low"


def test_resolved_model_fallback_slug_closes_as_completed_not_rejected(
    ledger_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AGENT_BROKER_CALLER", "claude-code")
    monkeypatch.setattr(
        broker,
        "resolve_model_request",
        lambda args: {
            "status": "resolved",
            "project": PROJECT,
            "topic": args.get("topic"),
            "model_family": "antigravity",
            "target_agent": "antigravity_cli",
            "target_model": "hydrogen",
            "effort": "high",
            "source": "explicit_request",
        },
    )
    monkeypatch.setattr(broker, "prompt_budget_notice", lambda *a, **k: None)
    monkeypatch.setattr(
        broker,
        "consult",
        lambda *_a, **_k: {
            "status": "ok",
            "outcome": "completed_verified",
            "project": PROJECT,
            "request_id": "fb-slug-1",
            "receipt": "broker:fb-slug-1",
            "requested_model": "gemini-3.5-flash-high",
            "resolved_model": "gemini-3.5-flash-high",
            "attested_model": "gemini-3.5-flash-high",
            "model_attested": True,
            "attestation": "backend",
        },
    )

    res = broker.route_agent_task(
        {
            "project": PROJECT,
            "prompt": "Fallback slug run",
            "target_agent": "antigravity",
            "target_model": "hydrogen",
            "surface": "cli",
            "task_kind": "quick_check",
            "work_package_id": "WP-FB-SLUG-1",
        }
    )
    assert res["status"] == "ok"

    started = _events(ledger_home, "attempt.started")
    finished = _events(ledger_home, "attempt.finished")
    assert len(started) == 1 and len(finished) == 1
    assert started[0]["payload"]["model"] == "gemini-3.5-flash-high"
    assert finished[0]["payload"]["status"] == "completed"
    assert finished[0]["payload"]["observed_model"] == "gemini-3.5-flash-high"


def test_run_ledger_lock_timeout_is_two_seconds_and_fails_open(
    ledger_home: Path, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    ledger_dir = ledger_home / "run-ledger"
    assert run_ledger._lock(ledger_dir).timeout == 2.0

    monkeypatch.setattr(run_ledger, "_LOCK_TIMEOUT_SECONDS", 0.05)
    with FileLock(ledger_dir / "ledger.lock", timeout=5.0):
        with caplog.at_level("WARNING", logger="run_ledger"):
            opened = run_ledger.open_run(
                project=PROJECT,
                lane="workhorse",
                request_id="lock-timeout-1",
                home=ledger_home,
            )
            closed = run_ledger.close_run(
                "run-lock-timeout-1",
                status="completed",
                home=ledger_home,
            )

    assert opened is None
    assert closed is None
    assert any("TimeoutError" in rec.message for rec in caplog.records)


def test_claude_cli_usage_recorded_and_absent_usage_recorded_as_none(
    ledger_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AGENT_BROKER_CALLER", "claude-code")
    monkeypatch.setattr(broker, "prompt_budget_notice", lambda *a, **k: None)
    monkeypatch.setattr(
        broker,
        "resolve_model_request",
        lambda args: {
            "status": "resolved",
            "project": PROJECT,
            "topic": args.get("topic"),
            "model_family": "claude",
            "target_agent": "claude_code",
            "target_model": "sonnet",
            "effort": "medium",
            "source": "explicit_request",
        },
    )
    responses = iter(
        [
            {
                "status": "ok",
                "project": PROJECT,
                "request_id": "use-1",
                "cli": {
                    "usage": {
                        "input_tokens": 100,
                        "output_tokens": 20,
                        "cache_read_input_tokens": 7,
                        "service_tier": "standard",
                    }
                },
            },
            {
                "status": "ok",
                "project": PROJECT,
                "request_id": "use-2",
                "usage": {"input_tokens": 4, "cached_input_tokens": 2, "output_tokens": 1, "reasoning": 9},
            },
            {"status": "ok", "project": PROJECT, "request_id": "use-3"},
        ]
    )
    monkeypatch.setattr(broker, "consult", lambda *_a, **_k: next(responses))
    for wp in ("WP-USE-1", "WP-USE-2", "WP-USE-3"):
        broker.route_agent_task(
            {
                "project": PROJECT,
                "prompt": f"Usage check {wp}",
                "target_agent": "claude",
                "target_model": "sonnet",
                "surface": "cli",
                "task_kind": "co_audit",
                "work_package_id": wp,
                "native_unavailable_reason": "native subagent failed to start in this session",
            }
        )
    by_pkg = {e["package"]: e["payload"] for e in _events(ledger_home, "attempt.finished")}
    assert by_pkg["WP-USE-1"]["usage"] == {
        "input_tokens": 100,
        "output_tokens": 20,
        "cache_read_input_tokens": 7,
    }
    assert by_pkg["WP-USE-2"]["usage"] == {
        "input_tokens": 4,
        "output_tokens": 1,
        "cache_read_input_tokens": 2,
    }
    assert "usage" not in by_pkg["WP-USE-3"]


def test_claude_stream_parser_reads_result_usage() -> None:
    stdout = "\n".join(
        [
            json.dumps({"type": "assistant", "message": {"model": "claude-sonnet-5-5", "content": []}}),
            json.dumps(
                {
                    "type": "result",
                    "result": "ok",
                    "usage": {"input_tokens": 9, "output_tokens": 3, "service_tier": "standard", "server_tool_use": {}},
                }
            ),
        ]
    )
    parsed = broker.parse_claude_stream_output(stdout)
    assert parsed.usage == {"input_tokens": 9, "output_tokens": 3}
    assert broker.parse_claude_stream_output('{"type": "result", "result": "ok"}').usage is None
