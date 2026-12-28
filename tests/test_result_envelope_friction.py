"""Tests for WP-FRIC-RESULT-FIX (AC1-AC4):
- AC1: response_ref always points to the full untruncated text across second
  envelope passes, consult() responses exceeding max_response_chars, and async
  results over 200,000 chars (or sets response_ref_truncated: true above hard limit).
- AC2: _condense_envelope_body never drops acceptance_criteria entries (keeps
  id/index + status for all entries, shortening text further on long lists).
- AC3: request_result and route_agent_task clamp max_response_chars so final
  serialized MCP content fits under AGENT_BROKER_CONTEXT_INGRESS_MAX_CHARS
  with max_response_chars_applied + requested value + note, avoiding quarantine.
- AC4: accept-edits packages backfill structured_output.files_changed from the
  apply-back report / collect_changes without duplicates and map staged temp
  paths (flash-manifest-*) in summary text back to the real workspace path.
"""
from __future__ import annotations

import json
import os
import shutil
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import agent_broker_mcp as broker  # noqa: E402
import routing_gate  # noqa: E402

MODEL = "gemini-3.7-flash-high"


class _IsolatedBrokerCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.ws = self.root / "ws"
        self.ws.mkdir(parents=True, exist_ok=True)
        self.broker_dir = self.root / "broker"
        self.broker_dir.mkdir(parents=True, exist_ok=True)
        self.db_path = self.broker_dir / "state.sqlite"
        self.agy_home = self.root / "agy-home"

        patches = (
            mock.patch.dict(
                os.environ,
                {
                    "AGENT_BROKER_HOME": str(self.broker_dir),
                    "AGENT_BROKER_CHILD": "",
                    "AGENT_BROKER_AGY_HOME": str(self.agy_home),
                    "AGENT_BROKER_DECISION_EVALUATOR_MODEL": "off",
                },
            ),
            mock.patch.object(broker, "BROKER_DIR", self.broker_dir),
            mock.patch.object(broker, "DB_PATH", self.db_path),
            mock.patch.object(broker, "LOG_PATH", self.broker_dir / "agent-broker.log"),
            mock.patch.object(broker, "CONFIG_PATH", self.broker_dir / "config.json"),
            mock.patch.object(broker, "WORKER_LOG_DIR", self.broker_dir / "flash-logs"),
            mock.patch.object(broker, "QUARANTINE_ROOT", self.broker_dir / "quarantine"),
            mock.patch.object(broker, "QUARANTINE_LOCK_PATH", self.broker_dir / "quarantine.lock"),
            mock.patch.object(broker, "_flash_apply_dir", return_value=self.broker_dir / "flash-apply"),
            mock.patch.object(broker, "FLASH_TRANSCRIPT_WAIT_SECONDS", 0.0),
            mock.patch.object(broker, "_antigravity_cli_home", return_value=self.agy_home),
            mock.patch.dict(broker._FLASH_APPLY_MEMORY, {}, clear=True),
            mock.patch.object(routing_gate, "STATE_DIR", self.broker_dir / "routing-gate"),
            mock.patch.object(routing_gate, "EVIDENCE_DIR", self.broker_dir / "context-evidence"),
            mock.patch.object(routing_gate, "DB_PATH", self.db_path),
            mock.patch.object(routing_gate, "CONTEXT_INGRESS_MAX_CHARS", 8_000),
        )
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        broker.init_db()


class ResponseRefPreservationTests(_IsolatedBrokerCase):
    """AC1: response_ref always points to the FULL untruncated text."""

    def test_second_budget_pass_in_route_agent_task_keeps_full_ref(self):
        full_tail = "TAIL_SENTINEL_FULL_RESPONSE_999"
        long_text = "HEAD " + ("A" * 8_000) + " " + full_tail
        resolved = {
            "status": "resolved",
            "target_agent": "codex_cli",
            "target_model": "gpt-6-astra",
            "effort": "high",
            "source": "explicit_request",
            "catalog_status": {"models": [{"id": f"m{i}", "desc": "D" * 300} for i in range(10)]},
        }
        codex_result = broker.CodexConsultResult(
            response=long_text,
            requested_model="gpt-6-astra",
            actual_model="gpt-6-astra",
            requested_effort="high",
            actual_effort="high",
            model_attested=True,
        )
        big_notice = {"tokens": 700, "context_ref": "ctx_prompt", "detail": "N" * 2_000}

        with mock.patch.object(broker, "_MCP_CLIENT_NAME", "claude-code"), \
             mock.patch.object(broker, "resolve_model_request", return_value=resolved), \
             mock.patch.object(broker, "prompt_budget_notice", return_value=big_notice), \
             mock.patch.object(broker, "consult_codex", return_value=codex_result), \
             mock.patch.object(broker, "_await_codex_row", return_value={"status": "completed", "response": long_text, "responder_model": "codex:gpt-6-astra [high]"}), \
             mock.patch.object(broker, "start_codex_request_worker", return_value={"started": True}), \
             mock.patch.object(broker, "queue_codex_request", return_value={"id": "req-codex-1", "status": "queued", "async_worker": {"started": True}}):
            res = broker.route_agent_task(
                {
                    "project": str(self.ws),
                    "prompt": "Audit module.",
                    "target_agent": "codex",
                    "target_model": "gpt-6-astra",
                    "surface": "cli",
                    "task_kind": "quick_check",
                    "max_response_chars": 2_000,
                }
            )

        self.assertTrue(res["truncated"])
        self.assertLessEqual(len(json.dumps(res, ensure_ascii=False)), 2_000)
        self.assertTrue(res.get("response_ref"))
        fetched = broker.retrieve_shared_context(res["response_ref"], limit=80_000)
        self.assertIn(full_tail, fetched["content"])
        self.assertIn("A" * 5_000, fetched["content"])

    def test_consult_longer_than_max_response_chars_keeps_full_text_in_ref(self):
        tail_marker = "CONSULT_FULL_TAIL_MARKER_123"
        long_text = "START " + ("B" * 6_500) + " " + tail_marker
        claude_res = broker.ClaudeConsultResult(
            response=long_text,
            requested_model="sonnet",
            actual_model="claude-sonnet-5-5",
            model_attested=True,
            initial_model="sonnet",
            attempted_models=("sonnet",),
        )
        with mock.patch.object(broker, "consult_claude", return_value=claude_res), \
             mock.patch.object(broker, "resolve_cli_model_and_effort", return_value=("sonnet", "medium")), \
             mock.patch.object(broker, "enforce_native_first_broker_fallback"), \
             mock.patch.object(broker, "apply_claude_model_policy", return_value=("sonnet", "medium", None)), \
             mock.patch.object(broker, "store_consultation"):
            res = broker.consult(
                "claude",
                {
                    "project": str(self.ws),
                    "prompt": "Review.",
                    "task_kind": "quick_check",
                    "max_response_chars": 1_500,
                },
            )

        self.assertTrue(res["truncated"])
        self.assertLessEqual(len(json.dumps(res, ensure_ascii=False)), 1_500)
        self.assertTrue(res.get("response_ref"))
        fetched = broker.retrieve_shared_context(res["response_ref"], limit=80_000)
        self.assertIn(tail_marker, fetched["content"])
        self.assertIn("B" * 5_000, fetched["content"])

    def test_async_flash_result_over_200k_stores_full_text_without_truncating_ref(self):
        target = self.ws / "a.py"
        target.write_text("x = 1\n", encoding="utf-8")
        queued = broker.queue_flash_request(
            {
                "project": str(self.ws),
                "prompt": "Investigate.",
                "task_kind": "research",
                "mode": "plan",
                "target_model": MODEL,
                "work_package_id": "WP-200K",
                "research_questions": ["What does a.py do?"],
                "read_context": [str(target)],
                "max_response_chars": 2_500,
            },
            autorun=False,
        )
        rid = queued["request_id"]
        summary_tail = "SUMMARY_TAIL_220K"
        tail_marker = "ASYNC_220K_NEXT_ACTION_SENTINEL"
        huge_summary = "SUMMARY_START\n" + ("C" * 220_000) + f"\n{summary_tail}"
        agy_envelope = json.dumps(
            {
                "package_id": "WP-200K",
                "worker_status": "completed",
                "structured_output": {
                    "package_id": "WP-200K",
                    "status": "completed",
                    "summary": huge_summary,
                    "next_action": tail_marker,
                },
                "caveats": [],
                "disposition": "accepted",
                "cli": {
                    "conversation_id": "conv-200k",
                    "duration_seconds": 5,
                    "model": MODEL,
                    "requested_model": MODEL,
                    "attestation": "backend",
                    "model_attested": True,
                },
            }
        )
        with mock.patch.object(broker, "consult_antigravity_cli", return_value=agy_envelope), \
             mock.patch.object(broker, "resolve_cli_model_and_effort", return_value=(MODEL, "high")), \
             mock.patch.object(broker, "antigravity_model_for_effort", side_effect=lambda m, e: m), \
             mock.patch.object(broker, "load_config", return_value={"compact_task_contract": False}):
            worker_out = broker.run_flash_request_worker(rid)

        self.assertEqual(worker_out["status"], "completed")
        self.assertGreater(worker_out["response_chars"], 220_000)
        res = broker.request_result(rid)
        self.assertLessEqual(len(json.dumps(res, ensure_ascii=False)), 2_500)
        self.assertNotIn("response_ref_truncated", res)
        self.assertTrue(res.get("response_ref"))

        with broker.db_connect() as conn:
            row = conn.execute(
                "SELECT original_text, original_chars FROM shared_context_blobs WHERE ref = ?",
                (res["response_ref"],),
            ).fetchone()
        self.assertIsNotNone(row)
        self.assertGreater(row[1], 220_000)
        stored_envelope = json.loads(row[0])
        self.assertEqual(stored_envelope["structured_output"]["summary"], huge_summary)
        self.assertEqual(stored_envelope["structured_output"]["next_action"], tail_marker)
        queried = broker.retrieve_shared_context(res["response_ref"], query="WP-200K")
        self.assertIn("WP-200K", queried["content"])

    def test_above_hard_storage_limit_marks_response_ref_truncated_explicitly(self):
        target = self.ws / "a.py"
        target.write_text("x = 1\n", encoding="utf-8")
        queued = broker.queue_flash_request(
            {
                "project": str(self.ws),
                "prompt": "Investigate.",
                "task_kind": "research",
                "mode": "plan",
                "target_model": MODEL,
                "work_package_id": "WP-HARD-CAP",
                "research_questions": ["Q1?"],
                "read_context": [str(target)],
                "max_response_chars": 2_500,
            },
            autorun=False,
        )
        rid = queued["request_id"]
        agy_envelope = json.dumps(
            {
                "package_id": "WP-HARD-CAP",
                "worker_status": "completed",
                "structured_output": {
                    "package_id": "WP-HARD-CAP",
                    "status": "completed",
                    "summary": "D" * 230_000,
                },
                "caveats": [],
                "disposition": "accepted",
                "cli": {"model": MODEL, "requested_model": MODEL, "attestation": "backend", "model_attested": True},
            }
        )
        with mock.patch.object(broker, "SHARED_CONTEXT_HARD_MAX_CHARS", 210_000), \
             mock.patch.object(broker, "consult_antigravity_cli", return_value=agy_envelope), \
             mock.patch.object(broker, "resolve_cli_model_and_effort", return_value=(MODEL, "high")), \
             mock.patch.object(broker, "antigravity_model_for_effort", side_effect=lambda m, e: m), \
             mock.patch.object(broker, "load_config", return_value={"compact_task_contract": False}):
            worker_out = broker.run_flash_request_worker(rid)
        self.assertTrue(worker_out.get("response_ref_truncated"))
        res = broker.request_result(rid)
        self.assertTrue(res.get("response_ref_truncated"))


class AcceptanceCriteriaCondensationTests(_IsolatedBrokerCase):
    """AC2: _condense_envelope_body never drops acceptance_criteria entries."""

    def test_six_acceptance_criteria_keep_id_and_status_after_condensing(self):
        statuses = ["passed", "passed", "failed", "not_checked", "passed", "failed"]
        criteria = [
            {
                "id": f"AC{i}",
                "criterion": f"Criterion {i} requires detailed verification across component {i}: " + ("X" * 180),
                "status": statuses[i - 1],
                "evidence": [f"file_{i}.py:L1-L50 " + ("E" * 250)],
            }
            for i in range(1, 7)
        ]
        result = {
            "status": "ok",
            "outcome": "completed_verified",
            "accepted": False,
            "credit_eligible": True,
            "receipt": "broker:req-ac6",
            "work_package_id": "WP-AC6",
            "structured_output": {
                "package_id": "WP-AC6",
                "status": "completed",
                "summary": "Summary prefix: " + ("S" * 3_500),
                "acceptance_criteria": criteria,
                "files_changed": [{"path": "mod.py", "change": "edited"}],
                "checks": [{"command": "pytest", "status": "passed", "exit_code": 0, "output_excerpt": "O" * 1_500}],
                "evidence": [{"claim": "C1", "path": "mod.py", "line": "L1", "observation": "V" * 1_200}],
                "claims": [{"statement": "Claim " + ("M" * 400), "basis": "observed", "evidence": ["mod.py:L1"]}],
                "research_coverage": [],
                "scope_gaps": [],
                "ambiguities": ["Ambiguity " + ("A" * 300)],
                "risks": ["Risk " + ("R" * 300)],
                "next_action": "Next " + ("N" * 300),
                "brain_verification_required": "required",
            },
        }
        trimmed = broker.apply_response_envelope_budget(dict(result), 2_200, "p", "t", "request_result:flash")
        self.assertLessEqual(len(json.dumps(trimmed, ensure_ascii=False)), 2_200)
        ac_out = trimmed["structured_output"]["acceptance_criteria"]
        self.assertEqual(len(ac_out), 6)
        self.assertEqual([item["id"] for item in ac_out], [f"AC{i}" for i in range(1, 7)])
        self.assertEqual([item["status"] for item in ac_out], statuses)

    def test_long_criteria_without_id_keeps_index_and_status(self):
        criteria = [
            {
                "criterion": f"Unnamed criterion {i}: " + ("Y" * 200),
                "status": "passed" if i % 2 else "not_checked",
                "evidence": ["ev " + ("Z" * 200)],
            }
            for i in range(1, 9)
        ]
        header = {"status": "ok", "response_ref": "ctx_1234", "truncated": True}
        body = {
            "structured_output": {
                "package_id": "WP-AC8",
                "status": "completed",
                "summary": "Answer start " + ("S" * 2_000),
                "acceptance_criteria": criteria,
                "claims": [{"statement": "Claim " + ("C" * 300), "basis": "observed", "evidence": ["x"]}],
                "ambiguities": ["Amb " + ("A" * 300)],
                "next_action": "Next " + ("N" * 300),
            }
        }
        condensed = broker._condense_envelope_body(header, body, 1_800)
        ac_out = condensed["structured_output"]["acceptance_criteria"]
        self.assertEqual(len(ac_out), 8)
        self.assertEqual([item["index"] for item in ac_out], list(range(1, 9)))
        self.assertEqual(
            [item["status"] for item in ac_out],
            ["passed" if i % 2 else "not_checked" for i in range(1, 9)],
        )


class IngressCapClampingTests(_IsolatedBrokerCase):
    """AC3: request_result and route_agent_task stay under AGENT_BROKER_CONTEXT_INGRESS_MAX_CHARS."""

    def test_9000_char_route_agent_task_request_is_clamped_below_ingress_cap_without_quarantine(self):
        # Quote-heavy response so raw JSON <= 8000 would expand past 8000 when MCP-serialized.
        items = [{"k": f"val_{i}", "detail": "Q" * 40} for i in range(250)]
        long_response = json.dumps(items)
        resolved = {
            "status": "resolved",
            "target_agent": "codex_cli",
            "target_model": "gpt-6-astra",
            "effort": "high",
            "source": "explicit_request",
        }
        codex_result = broker.CodexConsultResult(
            response=long_response,
            requested_model="gpt-6-astra",
            actual_model="gpt-6-astra",
            requested_effort="high",
            actual_effort="high",
            model_attested=True,
        )
        with mock.patch.object(broker, "_MCP_CLIENT_NAME", "claude-code"), \
             mock.patch.object(broker, "resolve_model_request", return_value=resolved), \
             mock.patch.object(broker, "prompt_budget_notice", return_value=None), \
             mock.patch.object(broker, "consult_codex", return_value=codex_result), \
             mock.patch.object(broker, "_await_codex_row", return_value={"status": "completed", "response": long_response, "responder_model": "codex:gpt-6-astra [high]"}), \
             mock.patch.object(broker, "start_codex_request_worker", return_value={"started": True}), \
             mock.patch.object(broker, "queue_codex_request", return_value={"id": "req-9k-1", "status": "queued", "async_worker": {"started": True}}):
            res = broker.route_agent_task(
                {
                    "project": str(self.ws),
                    "prompt": "Inspect items.",
                    "target_agent": "codex",
                    "target_model": "gpt-6-astra",
                    "surface": "cli",
                    "task_kind": "quick_check",
                    "max_response_chars": 9_000,
                }
            )

        self.assertLessEqual(res["max_response_chars_applied"], 8_000)
        self.assertEqual(res["max_response_chars_requested"], 9_000)
        self.assertIn("Clamped", res.get("note", ""))

        mcp_envelope = broker.text_content(res)
        mcp_len = len(json.dumps(mcp_envelope["content"]))
        self.assertLessEqual(mcp_len, 8_000)

        gate_out = routing_gate.post_tool_use(
            {
                "session_id": "sess-9k",
                "turn_id": "turn-1",
                "tool_use_id": "call-9k",
                "tool_name": "mcp__agent_switchboard__route_agent_task",
                "tool_input": {"max_response_chars": 9_000},
                "tool_response": mcp_envelope["content"],
                "_switchboard_host": "claude",
            }
        )
        self.assertNotIn("quarantined", json.dumps(gate_out).lower())
        self.assertNotIn("updatedToolOutput", gate_out.get("hookSpecificOutput", {}))

    def test_9000_char_request_result_clamped_and_env_var_respected(self):
        queued = broker.queue_codex_request(
            str(self.ws),
            "Inspect large stream.",
            topic="clamp",
            autorun=False,
            max_response_chars=9_000,
        )
        rid = queued["id"]
        quote_heavy = "\n".join(json.dumps({"line": i, "txt": "Z" * 60}) for i in range(250))
        with broker.db_connect() as conn:
            conn.execute(
                """
                UPDATE codex_requests
                SET status = 'completed', response = ?, responder = 'codex-cli-worker',
                    responder_model = 'codex:gpt-6-astra [high]', completed_at = ?, worker_completed_at = ?
                WHERE id = ?
                """,
                (quote_heavy, broker.utc_now(), broker.utc_now(), rid),
            )

        res = broker.request_result(rid, max_response_chars=9_000)
        self.assertLessEqual(res["max_response_chars_applied"], 8_000)
        self.assertEqual(res["max_response_chars_requested"], 9_000)
        mcp_content = broker.text_content(res)["content"]
        self.assertLessEqual(len(json.dumps(mcp_content)), 8_000)

        # Custom env cap is also honored and re-budgeting uses at most 3 passes.
        calls = {"n": 0}
        real_budget = broker.apply_response_envelope_budget

        def counting_budget(*args, **kwargs):
            calls["n"] += 1
            return real_budget(*args, **kwargs)

        with mock.patch.dict(os.environ, {"AGENT_BROKER_CONTEXT_INGRESS_MAX_CHARS": "4500"}), \
             mock.patch.object(broker, "apply_response_envelope_budget", side_effect=counting_budget):
            res_custom = broker.request_result(rid, max_response_chars=9_000)
        self.assertLessEqual(calls["n"], 3)
        self.assertLessEqual(res_custom["max_response_chars_applied"], 4_500)
        self.assertEqual(res_custom["max_response_chars_requested"], 9_000)
        self.assertLessEqual(len(json.dumps(broker.text_content(res_custom)["content"])), 4_500)


class FilesChangedBackfillAndRemapTests(_IsolatedBrokerCase):
    """AC4: files_changed backfill from apply-back report + summary temp-path mapping."""

    def test_accept_edits_backfills_files_changed_and_maps_summary_temp_paths(self):
        file_a = self.ws / "src" / "a.py"
        file_b = self.ws / "src" / "b.py"
        file_new = self.ws / "src" / "new_mod.py"
        file_a.parent.mkdir(parents=True, exist_ok=True)
        file_a.write_text("a = 1\n", encoding="utf-8")
        file_b.write_text("b = 1\n", encoding="utf-8")

        package = broker.prepare_flash_work_package(
            {
                "work_package_id": "WP-BACKFILL",
                "allowed_writes": [str(file_a), str(file_b)],
                "allowed_creates": [str(file_new)],
                "workspace_root": str(self.ws),
                "acceptance_criteria": ["Changes applied cleanly."],
            },
            "implementation",
            "Update a.py and b.py and create new_mod.py.",
        )

        captured: dict[str, str] = {}

        def fake_run(command, cwd, *args, **kwargs):
            staged_root = Path(cwd)
            captured["staged_root"] = str(staged_root)
            (staged_root / "src" / "a.py").write_text("a = 2\n", encoding="utf-8")
            (staged_root / "src" / "b.py").write_text("b = 2\n", encoding="utf-8")
            (staged_root / "src" / "new_mod.py").write_text("new_val = 3\n", encoding="utf-8")

            transcript = (
                self.agy_home / "brain" / "conv-bf" / ".system_generated" / "logs" / "transcript.jsonl"
            )
            transcript.parent.mkdir(parents=True, exist_ok=True)
            transcript.write_text(
                json.dumps(
                    {
                        "source": "USER_EXPLICIT",
                        "type": "USER_INPUT",
                        "content": (
                            f"Package ID: {package['package_id']}\n"
                            "<USER_SETTINGS_CHANGE>\n"
                            "The user changed setting `Model Selection` from None to Gemini 3.7 Flash (High).\n"
                            "</USER_SETTINGS_CHANGE>"
                        ),
                    }
                )
                + "\n",
                encoding="utf-8",
            )

            outer = {
                "conversation_id": "conv-bf",
                "status": "SUCCESS",
                "model": MODEL,
                "structured_output": {
                    "package_id": package["package_id"],
                    "status": "completed",
                    "summary": (
                        f"Edited {staged_root / 'src' / 'a.py'} and "
                        "created C:/Temp/flash-manifest-fake999/src/new_mod.py."
                    ),
                    "acceptance_criteria": [
                        {"id": "AC1", "criterion": "Changes applied cleanly.", "status": "passed", "evidence": ["ok"]}
                    ],
                    # Worker reported only a.py (via staged temp path), omitting b.py and new_mod.py.
                    "files_changed": [
                        {"path": str(staged_root / "src" / "a.py"), "change": "Updated value in a.py."}
                    ],
                    "checks": [],
                    "evidence": [],
                    "claims": [],
                    "research_coverage": [],
                    "ambiguities": [],
                    "risks": [],
                    "next_action": "Verify diff.",
                    "brain_verification_required": "required",
                },
            }
            return (0, json.dumps(outer), "")

        fake_apply_report = {
            "applied": sorted([str(file_a), str(file_b), str(file_new)]),
            "refused": False,
            "reasons": [],
            "integrity": "verified",
        }

        with mock.patch.object(broker, "load_config", return_value={}), \
             mock.patch.object(broker, "discover_antigravity_cli", return_value="agy"), \
             mock.patch.object(broker, "resolve_project", return_value=broker.ProjectInfo("p", str(self.ws))), \
             mock.patch.object(broker, "run_process", side_effect=fake_run), \
             mock.patch.object(broker, "_flash_commit_apply", return_value=fake_apply_report):
            raw = broker.consult_antigravity_cli(
                "p", "Implement.", "accept-edits", MODEL, "high", 60, package
            )

        envelope = json.loads(raw)
        self.assertEqual(envelope["disposition"], "accepted")
        structured = envelope["structured_output"]

        files_changed = structured["files_changed"]
        by_path = {entry["path"]: entry["change"] for entry in files_changed}
        self.assertEqual(len(files_changed), 3)
        self.assertEqual(set(by_path), {"src/a.py", "src/b.py", "src/new_mod.py"})
        self.assertEqual(by_path["src/a.py"], "Updated value in a.py.")
        self.assertEqual(by_path["src/b.py"], "modified")
        self.assertEqual(by_path["src/new_mod.py"], "created")

        summary = structured["summary"]
        self.assertNotIn("flash-manifest-", summary)
        self.assertIn(str(file_a), summary)
        self.assertIn(f"{self.ws.as_posix()}/src/new_mod.py", summary)


if __name__ == "__main__":
    unittest.main()
