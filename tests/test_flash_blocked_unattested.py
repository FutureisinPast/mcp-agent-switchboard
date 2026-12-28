"""Unattested implementation diagnostics through the Flash request result path."""

from __future__ import annotations

import json
from pathlib import Path
from unittest import mock

import pytest

import agent_broker_mcp as broker
from test_flash_attestation_lookup import HYDROGEN_ID, _patch_env


@pytest.fixture
def unattested_result(monkeypatch, tmp_path):
    _patch_env(monkeypatch, tmp_path)
    monkeypatch.setattr(broker, "FLASH_TRANSCRIPT_WAIT_SECONDS", 0.0)
    monkeypatch.setattr(broker, "run_git", lambda *args, **kwargs: "")
    monkeypatch.setattr(broker, "resolve_cli_model_and_effort", lambda *args, **kwargs: (HYDROGEN_ID, "high"))
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    target = workspace / "sample.py"
    target.write_text("value = 1\n", encoding="utf-8")
    monkeypatch.setattr(broker, "resolve_project", lambda *_: broker.ProjectInfo("test", str(workspace)))
    apply = mock.Mock(side_effect=AssertionError("an unattested worker must never write back"))
    monkeypatch.setattr(broker, "_flash_commit_apply", apply)
    criterion = "The sample remains valid Python."
    package_id = "WP-UNATTESTED"

    def run(*, status="blocked", reported_edit=False, staged_edit=False, invalid=False, budget=16000):
        payload = {
            "package_id": package_id,
            "status": status,
            "summary": "Waiting for a decision about the required behavior. " * 20,
            "acceptance_criteria": [{"criterion": criterion, "status": "passed", "evidence": ["sample.py:1"]}],
            "files_changed": [{"path": "sample.py", "change": "modified"}] if reported_edit else [],
            "checks": [],
            "evidence": [],
            "claims": [],
            "research_coverage": [],
            "ambiguities": [] if status == "completed" else [
                "Which inputs require the revised behavior? " * 20,
                "Should previously saved values remain valid?",
            ],
            "risks": [],
            "next_action": "Ask the package owner to resolve the open decisions. " * 20,
            "brain_verification_required": "required",
        }
        if invalid:
            del payload["next_action"]
        outer = {"status": "SUCCESS", "structured_output": payload}

        def fake_run(_command, cwd, *_args, **_kwargs):
            if staged_edit:
                (Path(cwd) / target.name).write_text("value = 2\n", encoding="utf-8")
            return 0, json.dumps(outer), ""

        monkeypatch.setattr(broker, "run_process", fake_run)
        queued = broker.queue_flash_request({
            "project": str(workspace),
            "prompt": "Update the synthetic sample.",
            "task_kind": "implementation",
            "mode": "accept-edits",
            "target_model": HYDROGEN_ID,
            "effort": "high",
            "work_package_id": package_id,
            "allowed_writes": [str(target)],
            "acceptance_criteria": [criterion],
            "max_response_chars": budget,
        }, autorun=False)
        rid = queued["request_id"]
        broker.run_flash_request_worker(rid)
        result = broker.request_result(rid)
        assert result["answered"] is True
        assert result["accepted"] is False
        assert result["credit_eligible"] is False
        assert not result.get("applied_files")
        assert target.read_text(encoding="utf-8") == "value = 1\n"
        apply.assert_not_called()
        return result, outer

    return run


@pytest.mark.parametrize("status", ["blocked", "failed"])
def test_clean_unattested_result_preserves_worker_diagnostics(unattested_result, status):
    result, outer = unattested_result(status=status, budget=1500)
    assert result["outcome"] == result["disposition"] == result["status"] == "blocked"
    assert result["worker_status"] == status
    assert result["model_attested"] is False
    assert result["structured_output"] == outer["structured_output"]
    assert {"code": "model_unattested", "detail": "conversation_id_missing"} in result["caveats"]
    assert not result.get("quarantine_path")


@pytest.mark.parametrize(("reported_edit", "staged_edit"), [(True, True), (False, True), (True, False)])
def test_unattested_result_with_edits_is_quarantined(unattested_result, reported_edit, staged_edit):
    result, outer = unattested_result(reported_edit=reported_edit, staged_edit=staged_edit)
    assert result["outcome"] == result["disposition"] == "rejected"
    assert result["structured_output"] is None
    assert "conversation_id_missing" in result["response"]
    artifact = Path(result["quarantine_path"]) / "structured_output.json"
    assert json.loads(artifact.read_text(encoding="utf-8")) == outer


@pytest.mark.parametrize("invalid", [False, True], ids=["completed", "invalid-structured-output"])
def test_clean_unattested_result_still_requires_valid_incomplete_output(unattested_result, invalid):
    result, outer = unattested_result(status="blocked" if invalid else "completed", invalid=invalid)
    assert result["outcome"] == result["disposition"] == "rejected"
    assert result["structured_output"] is None
    assert ("next_action" if invalid else "conversation_id_missing") in result["response"]
    artifact = Path(result["quarantine_path"]) / "structured_output.json"
    assert json.loads(artifact.read_text(encoding="utf-8")) == outer
