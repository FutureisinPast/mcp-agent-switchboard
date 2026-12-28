"""WP-1082-RESULT-VALIDATOR: envelope condensation order, Codex raw stream
extraction behind a context ref, read-only research downgrades to
completed_with_gaps, multi-range/command-output locators, and unchanged
write-package validation/attestation/credit rules.
"""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import agent_broker_mcp as broker  # noqa: E402

MODEL = "gemini-3.7-flash-high"


class _IsolatedBrokerMixin:
    def _init_temp_broker(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.ws = self.root / "ws"
        self.ws.mkdir(parents=True, exist_ok=True)
        self.src_a = self.ws / "src" / "alpha.py"
        self.src_a.parent.mkdir(parents=True, exist_ok=True)
        self.src_a.write_text("VALUE = 1\n", encoding="utf-8")
        self.broker_dir = self.root / "broker"
        self.broker_dir.mkdir(parents=True, exist_ok=True)
        self.db_path = self.broker_dir / "state.sqlite"
        for patcher in (
            mock.patch.object(broker, "BROKER_DIR", self.broker_dir),
            mock.patch.object(broker, "DB_PATH", self.db_path),
            mock.patch.object(broker, "LOG_PATH", self.broker_dir / "agent-broker.log"),
            mock.patch.object(broker, "CONFIG_PATH", self.broker_dir / "config.json"),
            mock.patch.object(broker, "WORKER_LOG_DIR", self.broker_dir / "flash-logs"),
            mock.patch.object(broker, "QUARANTINE_ROOT", self.broker_dir / "quarantine"),
            mock.patch.object(broker, "QUARANTINE_LOCK_PATH", self.broker_dir / "quarantine.lock"),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        broker.init_db()


class ResultCondensationBudgetTests(_IsolatedBrokerMixin, unittest.TestCase):
    def setUp(self) -> None:
        self._init_temp_broker()

    def _large_research_result(self, *, answer_len: int = 800, obs_len: int = 1600) -> dict:
        summary = "Summary verdict: parser and validator agree on read-only paths. " + ("S" * 350)
        answer_1 = "Answer Q1: The dispatcher routes read-only packages via plan mode. " + ("A" * answer_len)
        answer_2 = "Answer Q2: Fallback triggers only on infrastructure failure receipts. " + ("B" * answer_len)
        ambiguity_text = "Ambiguity: Secondary flag behavior under timeout was not observed at runtime."
        next_action_text = "Next action: Verify cited lines in src/alpha.py before merging."
        claim_text = "Claim statement: Plan-mode packages never mutate the workspace."
        criterion_text = "Read-only research completes without mutating workspace files."
        big_obs = "Observed verbose trace output: " + ("O" * obs_len)

        structured = {
            "package_id": "WP-RES-LARGE",
            "status": "completed",
            "summary": summary,
            "acceptance_criteria": [
                {
                    "id": "AC1",
                    "criterion": criterion_text,
                    "status": "passed",
                    "evidence": ["Detailed criterion log: " + ("E" * 900)],
                }
            ],
            "files_changed": [
                {"path": f"src/module_{i}.py", "change": "Inspected only; " + ("C" * 300)}
                for i in range(12)
            ],
            "checks": [
                {
                    "command": "python -m pytest tests/ -q",
                    "status": "passed",
                    "exit_code": 0,
                    "output_excerpt": "CHECK_OUT " + ("X" * 2000),
                }
                for _ in range(3)
            ],
            "evidence": [
                {
                    "claim": f"Evidence claim {i}",
                    "path": f"src/file_{i}.py",
                    "line": f"L{i * 10}-L{i * 10 + 5}",
                    "observation": big_obs,
                }
                for i in range(10)
            ],
            "claims": [
                {
                    "statement": claim_text,
                    "basis": "observed",
                    "evidence": ["src/alpha.py:L1-L20 " + ("P" * 500)],
                }
            ],
            "research_coverage": [
                {
                    "question": "How are read-only packages routed?",
                    "status": "answered",
                    "answer": answer_1,
                    "confidence": "high",
                    "evidence": [
                        {
                            "source_kind": "code",
                            "location": "src/alpha.py",
                            "locator": "L1-L20, L40",
                            "observation": big_obs,
                            "primary": True,
                        },
                        {
                            "source_kind": "command",
                            "location": "python -m pytest",
                            "locator": "command output",
                            "observation": big_obs,
                            "primary": False,
                        },
                    ],
                    "competing_explanations_checked": ["Checked alternate config branch: " + ("K" * 400)],
                    "gaps": [],
                },
                {
                    "question": "When does native fallback activate?",
                    "status": "answered",
                    "answer": answer_2,
                    "confidence": "high",
                    "evidence": [
                        {
                            "source_kind": "code",
                            "location": "src/alpha.py",
                            "locator": "L1",
                            "observation": big_obs,
                            "primary": True,
                        },
                        {
                            "source_kind": "document",
                            "location": "docs/spec.md",
                            "locator": "pages 3-4, 7",
                            "observation": big_obs,
                            "primary": False,
                        },
                    ],
                    "competing_explanations_checked": ["Checked synchronous path: " + ("M" * 400)],
                    "gaps": [],
                },
            ],
            "scope_gaps": [],
            "ambiguities": [ambiguity_text],
            "risks": ["Static analysis only; " + ("R" * 400)],
            "next_action": next_action_text,
            "brain_verification_required": "required",
        }
        return {
            "status": "ok",
            "outcome": "completed_verified",
            "accepted": False,
            "credit_eligible": True,
            "worker_status": "completed",
            "disposition": "accepted",
            "receipt": "broker:req-large-1",
            "work_package_id": "WP-RES-LARGE",
            "model": f"antigravity:{MODEL}",
            "attested_model": MODEL,
            "attestation": "backend",
            "model_attested": True,
            "elapsed_seconds": 9.4,
            "response": json.dumps(structured),
            "structured_output": structured,
            "progress": {"state": "completed", "steps": [{"detail": "P" * 600}]},
            "containment": {"integrity": "verified", "blob": "Q" * 600},
            "brain_verification": {
                "required": True,
                "status": "pending",
                "acceptance_rule": "Independently inspect cited lines, diffs, and check output.",
            },
            "model_resolution": {
                "status": "resolved",
                "target_model": MODEL,
                "catalog_status": {"models": [{"id": f"m{i}", "desc": "D" * 200} for i in range(10)]},
            },
        }

    def test_large_completed_research_keeps_readable_answers_and_trims_evidence_first(self):
        raw = self._large_research_result(answer_len=700, obs_len=1500)
        self.assertGreater(len(json.dumps(raw)), 20_000)

        queued = broker.queue_flash_request(
            {
                "project": str(self.ws),
                "prompt": "Investigate routing.",
                "task_kind": "research",
                "mode": "plan",
                "work_package_id": "WP-RES-LARGE",
                "research_questions": [
                    "How are read-only packages routed?",
                    "When does native fallback activate?",
                ],
                "read_context": [str(self.src_a)],
                "max_response_chars": 6000,
            },
            autorun=False,
        )
        rid = queued["request_id"]
        broker._flash_finalize_result(rid, {"project": str(self.ws), "topic": None}, raw)

        res = broker.request_result(rid)
        serialized = json.dumps(res, ensure_ascii=False)
        self.assertLessEqual(len(serialized), 6000)
        self.assertTrue(res["truncated"])
        self.assertTrue(res.get("response_ref"))

        so = res["structured_output"]
        # Answer-bearing fields survive intact without 1-char truncation.
        self.assertEqual(so["summary"], raw["structured_output"]["summary"])
        self.assertEqual(
            so["research_coverage"][0]["answer"],
            raw["structured_output"]["research_coverage"][0]["answer"],
        )
        self.assertEqual(
            so["research_coverage"][1]["answer"],
            raw["structured_output"]["research_coverage"][1]["answer"],
        )
        self.assertEqual(so["ambiguities"], raw["structured_output"]["ambiguities"])
        self.assertEqual(so["next_action"], raw["structured_output"]["next_action"])
        self.assertEqual(
            so["claims"][0]["statement"],
            raw["structured_output"]["claims"][0]["statement"],
        )
        self.assertEqual(so["acceptance_criteria"][0]["status"], "passed")
        self.assertEqual(
            so["acceptance_criteria"][0]["criterion"],
            raw["structured_output"]["acceptance_criteria"][0]["criterion"],
        )

        # Evidence/observations were trimmed first to preserve the answer budget.
        self.assertLess(len(json.dumps(so["evidence"])), 400)
        self.assertNotIn("O" * 500, json.dumps(res))

        # Full untrimmed output (including bulky evidence) is recoverable via response_ref.
        fetched = broker.retrieve_shared_context(res["response_ref"], limit=80000)
        self.assertIn("O" * 1500, fetched["content"])

    def test_oversized_answers_keep_at_least_600_char_prefix_when_budget_allows(self):
        raw = self._large_research_result(answer_len=3500, obs_len=2000)
        trimmed = broker.apply_response_envelope_budget(dict(raw), 4500, "p", "t", "request_result:flash")
        self.assertLessEqual(len(json.dumps(trimmed, ensure_ascii=False)), 4500)
        self.assertTrue(trimmed["truncated"])
        self.assertTrue(trimmed.get("response_ref"))

        so = trimmed["structured_output"]
        self.assertGreaterEqual(len(so["research_coverage"][0]["answer"]), 600)
        self.assertGreaterEqual(len(so["research_coverage"][1]["answer"]), 600)
        self.assertTrue(so["research_coverage"][0]["answer"].startswith("Answer Q1:"))
        self.assertTrue(so["research_coverage"][1]["answer"].startswith("Answer Q2:"))
        self.assertTrue(so["summary"].startswith("Summary verdict:"))
        self.assertNotIn("O" * 200, json.dumps(trimmed))

    def test_tiny_budget_below_600_prefix_still_enforces_hard_cap(self):
        raw = self._large_research_result(answer_len=2000, obs_len=1000)
        trimmed = broker.apply_response_envelope_budget(dict(raw), 800, "p", "t", "request_result:flash")
        self.assertLessEqual(len(json.dumps(trimmed, ensure_ascii=False)), 800)
        self.assertTrue(trimmed["truncated"])
        self.assertTrue(trimmed.get("response_ref"))


class CodexRawStreamRequestResultTests(_IsolatedBrokerMixin, unittest.TestCase):
    def setUp(self) -> None:
        self._init_temp_broker()

    @staticmethod
    def _codex_raw_stream(final_text: str, total_min_chars: int = 150_000) -> str:
        lines = [
            json.dumps({"type": "thread.started", "thread_id": "11111111-2222-3333-4444-555555555555"}),
            json.dumps({"type": "turn.started"}),
        ]
        chunk_idx = 0
        current_len = sum(len(x) for x in lines)
        while current_len < total_min_chars:
            chunk = json.dumps(
                {
                    "type": "item.completed",
                    "item": {
                        "id": f"cmd_{chunk_idx}",
                        "type": "command_execution",
                        "command": "rg -n pattern src/",
                        "aggregated_output": f"chunk-{chunk_idx} " + ("Z" * 8000),
                    },
                }
            )
            lines.append(chunk)
            current_len += len(chunk) + 1
            chunk_idx += 1
        lines.append(
            json.dumps(
                {
                    "type": "item.completed",
                    "item": {"id": "final_msg", "type": "agent_message", "text": final_text},
                }
            )
        )
        lines.append(json.dumps({"type": "turn.completed", "usage": {"input_tokens": 500, "output_tokens": 200}}))
        return "\n".join(lines)

    def test_codex_request_result_replaces_raw_stream_with_final_message_and_ref(self):
        final_msg = "Codex final conclusion: all invariants verified across 3 modules."
        raw_stream = self._codex_raw_stream(final_msg, total_min_chars=160_000)
        self.assertGreater(len(raw_stream), 150_000)

        queued = broker.queue_codex_request(
            str(self.ws),
            "Audit invariants.",
            topic="codex-stream",
            autorun=False,
            max_response_chars=4000,
        )
        rid = queued["id"]
        now = broker.utc_now()
        with broker.db_connect() as conn:
            conn.execute(
                """
                UPDATE codex_requests
                SET status = 'completed', response = ?, responder = 'codex-cli-worker',
                    responder_model = 'codex:gpt-6-astra [high]', completed_at = ?, worker_completed_at = ?
                WHERE id = ?
                """,
                (raw_stream, now, now, rid),
            )

        res = broker.request_result(rid)
        self.assertEqual(res["status"], "ok")
        self.assertEqual(res["response"], final_msg)
        self.assertLessEqual(len(json.dumps(res, ensure_ascii=False)), 4000)
        self.assertTrue(res.get("response_ref"))
        self.assertTrue(res.get("raw_stream_ref"))

        fetched = broker.retrieve_shared_context(res["raw_stream_ref"], limit=80000)
        self.assertIn("thread.started", fetched["content"])
        self.assertIn("command_execution", fetched["content"])

    def test_codex_large_final_message_bounded_by_max_response_chars_keeps_raw_stream_ref(self):
        final_msg = "Final answer section: " + ("M" * 10_000)
        raw_stream = self._codex_raw_stream(final_msg, total_min_chars=140_000)

        queued = broker.queue_codex_request(
            str(self.ws),
            "Summarize large diff.",
            topic="codex-bounded",
            autorun=False,
            max_response_chars=2500,
        )
        rid = queued["id"]
        now = broker.utc_now()
        with broker.db_connect() as conn:
            conn.execute(
                """
                UPDATE codex_requests
                SET status = 'completed', response = ?, responder = 'codex-cli-worker',
                    responder_model = 'codex:gpt-6-astra [high]', completed_at = ?, worker_completed_at = ?
                WHERE id = ?
                """,
                (raw_stream, now, now, rid),
            )

        res = broker.request_result(rid)
        self.assertLessEqual(len(json.dumps(res, ensure_ascii=False)), 2500)
        self.assertTrue(res["truncated"])
        self.assertTrue(res["response"].startswith("Final answer section:"))
        self.assertGreaterEqual(len(res["response"]), 600)
        self.assertNotIn("command_execution", res["response"])
        self.assertTrue(res.get("response_ref"))
        self.assertTrue(res.get("raw_stream_ref"))

        full_msg = broker.retrieve_shared_context(res["response_ref"], limit=80000)
        self.assertIn("M" * 5000, full_msg["content"])
        full_stream = broker.retrieve_shared_context(res["raw_stream_ref"], limit=80000)
        self.assertIn("thread.started", full_stream["content"])

    def test_codex_worker_extracts_final_message_and_stashes_raw_stream_on_row(self):
        final_msg = "Worker extracted final message."
        raw_stream = self._codex_raw_stream(final_msg, total_min_chars=140_000)
        queued = broker.queue_codex_request(
            str(self.ws),
            "Inspect worker flow.",
            topic="codex-worker",
            target_model="gpt-6-astra",
            effort="low",
            autorun=False,
            max_response_chars=3000,
        )
        rid = queued["id"]
        with mock.patch.object(broker, "load_config", return_value={}), \
             mock.patch.object(broker, "discover_codex", return_value="codex"), \
             mock.patch.object(broker, "run_process", return_value=(0, raw_stream, "")), \
             mock.patch.object(broker, "codex_model_attested", return_value=True), \
             mock.patch.object(broker, "store_consultation"), \
             mock.patch.object(broker, "record_agent_event"), \
             mock.patch.object(broker, "render_request_ledger"):
            worker_out = broker.run_codex_request_worker(rid)

        self.assertEqual(worker_out["status"], "completed")
        self.assertTrue(worker_out.get("raw_stream_ref"))
        res = broker.request_result(rid)
        self.assertEqual(res["response"], final_msg)
        self.assertEqual(res["raw_stream_ref"], worker_out["raw_stream_ref"])
        self.assertLessEqual(len(json.dumps(res, ensure_ascii=False)), 3000)


class ReadOnlyResearchValidatorTests(_IsolatedBrokerMixin, unittest.TestCase):
    def setUp(self) -> None:
        self._init_temp_broker()

    def _research_package(self, *questions: str) -> dict:
        args = {
            "work_package_id": "WP-RES-VAL",
            "read_context": [str(self.src_a)],
            "workspace_root": str(self.ws),
            "research_questions": list(questions or ("What does alpha.py define?",)),
        }
        return {**broker.prepare_flash_work_package(args, "research", "Investigate."), "mode": "plan"}

    def _evidence(self, source_kind: str = "code", locator: str = "L1", primary: bool = True) -> dict:
        location = (
            "https://example.org/spec" if source_kind == "web"
            else ("pytest tests/" if source_kind == "command" else "src/alpha.py")
        )
        return {
            "source_kind": source_kind,
            "location": location,
            "locator": locator,
            "observation": "VALUE = 1 confirmed.",
            "primary": primary,
        }

    def _outer(self, package: dict, coverage: list[dict], **overrides) -> dict:
        structured = {
            "package_id": package["package_id"],
            "status": "completed",
            "summary": "Completed bounded research.",
            "acceptance_criteria": [],
            "files_changed": [],
            "checks": [],
            "evidence": [
                {"claim": "VALUE is 1", "path": "src/alpha.py", "line": "1", "observation": "VALUE = 1"}
            ],
            "claims": [],
            "research_coverage": coverage,
            "scope_gaps": [],
            "ambiguities": [],
            "risks": ["Static read only."],
            "next_action": "Brain verifies cited lines.",
            "brain_verification_required": "required",
        }
        structured.update(overrides)
        return {
            "conversation_id": "conv-res-1",
            "status": "SUCCESS",
            "model": MODEL,
            "structured_output": structured,
            "duration_seconds": 1.1,
            "num_turns": 1,
            "usage": {"total_tokens": 42},
        }

    def _run_sync_consult(self, package: dict, outer: dict) -> dict:
        catalog = [broker.model_entry(MODEL, "Gemini 3.7 Flash (High)")]
        args = {
            "prompt": "Investigate.",
            "task_kind": "research",
            "mode": "plan",
            "target_model": MODEL,
            "effort": "high",
            "work_package_id": package["package_id"],
            "read_context": list(package["read_context"]),
            "workspace_root": str(self.ws),
            "research_questions": list(package["research_questions"]),
            "async": False,
        }
        with mock.patch.object(broker, "_MCP_CLIENT_NAME", "codex-vscode"), \
             mock.patch.object(broker, "load_config", return_value={"compact_task_contract": False}), \
             mock.patch.object(broker, "discover_antigravity_cli", return_value="agy"), \
             mock.patch.object(broker, "discover_antigravity_models", return_value=catalog), \
             mock.patch.object(broker, "resolve_project", return_value=broker.ProjectInfo("p", str(self.ws))), \
             mock.patch.object(broker, "run_process", return_value=(0, json.dumps(outer), "")), \
             mock.patch.object(broker, "store_consultation"):
            return broker.consult("antigravity", args)

    def test_completed_plus_ambiguities_on_research_becomes_completed_with_gaps(self):
        pkg = self._research_package("What does alpha.py define?")
        coverage = [
            {
                "question": "What does alpha.py define?",
                "status": "answered",
                "answer": "alpha.py defines VALUE = 1.",
                "confidence": "high",
                "evidence": [self._evidence("code", "L1", True), self._evidence("command", "command output", False)],
                "competing_explanations_checked": ["No override present in alpha.py."],
                "gaps": [],
            }
        ]
        outer = self._outer(pkg, coverage, ambiguities=["Runtime env override behavior was not tested."])
        caveats: list[dict[str, str]] = []
        structured, errors = broker.validate_flash_workhorse_result(outer, pkg, caveats_out=caveats)
        self.assertEqual(errors, [])
        self.assertIsNotNone(structured)
        self.assertTrue(any(c.get("code") == "completed_with_ambiguities" for c in caveats))
        self.assertEqual(broker.classify_flash_outcome("{}", "ok", structured), "completed_with_gaps")

        result = self._run_sync_consult(pkg, outer)
        self.assertEqual(result["outcome"], "completed_with_gaps")
        self.assertTrue(result["credit_eligible"])
        self.assertFalse(result["accepted"])
        self.assertEqual(result["worker_status"], "completed_with_caveats")
        self.assertEqual(result["disposition"], "accepted_with_caveats")
        self.assertTrue(any(c.get("code") == "completed_with_ambiguities" for c in result["caveats"]))
        self.assertNotIn("native_handoff", result)

    def test_scope_gaps_mismatch_with_answered_questions_becomes_completed_with_gaps(self):
        pkg = self._research_package("What does alpha.py define?")
        coverage = [
            {
                "question": "What does alpha.py define?",
                "status": "answered",
                "answer": "alpha.py defines VALUE = 1.",
                "confidence": "medium",
                "evidence": [self._evidence("code", "L1", True), self._evidence("code", "L1:L1", False)],
                "competing_explanations_checked": ["Checked within alpha.py only."],
                "gaps": [],
            }
        ]
        outer = self._outer(
            pkg,
            coverage,
            scope_gaps=[
                {
                    "path": "src/outside_consumer.py",
                    "affects": "question 1",
                    "why_needed": "Confirm no external consumer overrides VALUE.",
                }
            ],
        )
        caveats: list[dict[str, str]] = []
        structured, errors = broker.validate_flash_workhorse_result(outer, pkg, caveats_out=caveats)
        self.assertEqual(errors, [])
        self.assertIsNotNone(structured)
        self.assertTrue(any(c.get("code") == "scope_gaps_coverage_mismatch" for c in caveats))

        result = self._run_sync_consult(pkg, outer)
        self.assertEqual(result["outcome"], "completed_with_gaps")
        self.assertTrue(result["credit_eligible"])
        self.assertFalse(result["accepted"])
        self.assertEqual(result["suggested_read_context"], ["src/outside_consumer.py"])
        self.assertTrue(any(c.get("code") == "scope_gaps_coverage_mismatch" for c in result["caveats"]))

    def test_scope_gaps_mismatch_still_rejects_when_question_not_answered_or_out_of_range(self):
        pkg = self._research_package("Where is helper?")
        not_found_cov = [
            {
                "question": "Where is helper?",
                "status": "not_found",
                "answer": "NOT FOUND in alpha.py.",
                "confidence": "medium",
                "evidence": [self._evidence("code", "L1", True), self._evidence("command", "command output", False)],
                "competing_explanations_checked": [],
                "gaps": [],
            }
        ]
        outer_nf = self._outer(
            pkg,
            not_found_cov,
            scope_gaps=[{"path": "src/helper.py", "affects": "question 1", "why_needed": "Helper lives outside."}],
        )
        _, errs_nf = broker.validate_flash_workhorse_result(outer_nf, pkg)
        self.assertTrue(any("lists no gap for it" in e for e in errs_nf), errs_nf)

        answered_cov = [
            {
                "question": "Where is helper?",
                "status": "answered",
                "answer": "Defined in alpha.py.",
                "confidence": "high",
                "evidence": [self._evidence("code", "L1", True), self._evidence("command", "command output", False)],
                "competing_explanations_checked": ["Checked alternate paths."],
                "gaps": [],
            }
        ]
        outer_oob = self._outer(
            pkg,
            answered_cov,
            scope_gaps=[{"path": "src/helper.py", "affects": "question 2", "why_needed": "Out of range question."}],
        )
        _, errs_oob = broker.validate_flash_workhorse_result(outer_oob, pkg)
        self.assertTrue(any("question 2" in e for e in errs_oob), errs_oob)

    def test_multi_range_and_command_output_locators_are_accepted(self):
        pkg = self._research_package("Q1?")
        valid_pairs = [
            ("code", "L10-L20, L40"),
            ("code", "L10-L20, L40-L50"),
            ("code", "lines 10-20; L40"),
            ("code", "L10-L20 and L40"),
            ("code", "L10-L20 / L40"),
            ("code", "src/alpha.py:L10-L20, L40"),
            ("code", "src/alpha.py#L10-L20"),
            ("code", "command output"),
            ("code", "command-output"),
            ("code", "command output: 1 passed"),
            ("code", "stdout L1-L10"),
            ("document", "pages 3-4, 7-8"),
            ("document", "section 2.1, 2.3"),
            ("document", "command output"),
            ("command", "command output"),
        ]
        for source_kind, locator in valid_pairs:
            with self.subTest(source_kind=source_kind, locator=locator):
                cov = [
                    {
                        "question": "Q1?",
                        "status": "answered",
                        "answer": "Verified.",
                        "confidence": "high",
                        "evidence": [
                            self._evidence(source_kind, locator, True),
                            self._evidence("command", "command output", False),
                        ],
                        "competing_explanations_checked": ["Checked alternative."],
                        "gaps": [],
                    }
                ]
                _, errors = broker.validate_flash_workhorse_result(self._outer(pkg, cov), pkg)
                self.assertEqual(errors, [], f"{source_kind}:{locator} -> {errors}")

        for bad_locator in ("somewhere nearby", "L12, nearby", "path:nearby"):
            with self.subTest(bad_locator=bad_locator):
                cov = [
                    {
                        "question": "Q1?",
                        "status": "answered",
                        "answer": "Verified.",
                        "confidence": "high",
                        "evidence": [
                            self._evidence("code", bad_locator, True),
                            self._evidence("command", "command output", False),
                        ],
                        "competing_explanations_checked": ["Checked alternative."],
                        "gaps": [],
                    }
                ]
                _, errors = broker.validate_flash_workhorse_result(self._outer(pkg, cov), pkg)
                self.assertTrue(any("code locator is invalid" in e for e in errors), errors)


class WritePackageUnchangedTests(_IsolatedBrokerMixin, unittest.TestCase):
    def setUp(self) -> None:
        self._init_temp_broker()

    def _impl_package(self, *, with_research: bool = False) -> dict:
        args = {
            "work_package_id": "WP-IMPL-UNCHANGED",
            "allowed_files": [str(self.src_a)],
            "workspace_root": str(self.ws),
            "acceptance_criteria": ["alpha.py remains valid."],
        }
        pkg = broker.prepare_flash_work_package(args, "implementation", "Update alpha.py.")
        pkg = {**pkg, "mode": "accept-edits"}
        if with_research:
            pkg["research_questions"] = ["What is VALUE?"]
        return pkg

    def _impl_outer(self, package: dict, **overrides) -> dict:
        structured = {
            "package_id": package["package_id"],
            "status": "completed",
            "summary": "Updated alpha.py.",
            "acceptance_criteria": [
                {"id": "AC1", "criterion": "alpha.py remains valid.", "status": "passed", "evidence": ["pytest: passed"]}
            ],
            "files_changed": [{"path": "src/alpha.py", "change": "Kept VALUE."}],
            "checks": [{"command": "pytest", "status": "passed", "exit_code": 0, "output_excerpt": "1 passed"}],
            "evidence": [{"claim": "VALUE valid", "path": "src/alpha.py", "line": "1", "observation": "VALUE = 1"}],
            "claims": [],
            "research_coverage": [],
            "scope_gaps": [],
            "ambiguities": [],
            "risks": [],
            "next_action": "Brain inspects diff.",
            "brain_verification_required": "required",
        }
        structured.update(overrides)
        return {
            "conversation_id": "conv-impl-1",
            "status": "SUCCESS",
            "model": MODEL,
            "structured_output": structured,
            "duration_seconds": 1.0,
            "num_turns": 1,
            "usage": {"total_tokens": 30},
        }

    def test_accept_edits_completed_with_ambiguities_still_rejected(self):
        pkg = self._impl_package(with_research=True)
        cov = [
            {
                "question": "What is VALUE?",
                "status": "answered",
                "answer": "VALUE is 1.",
                "confidence": "high",
                "evidence": [
                    {"source_kind": "code", "location": "src/alpha.py", "locator": "L1", "observation": "VALUE = 1", "primary": True},
                    {"source_kind": "code", "location": "src/alpha.py", "locator": "L1:L1", "observation": "checked", "primary": False},
                ],
                "competing_explanations_checked": ["None."],
                "gaps": [],
            }
        ]
        outer = self._impl_outer(pkg, research_coverage=cov, ambiguities=["Unclear edge case."])
        _, errors = broker.validate_flash_workhorse_result(outer, pkg)
        self.assertTrue(any("status=completed contradicts non-empty ambiguities" in e for e in errors), errors)

    def test_accept_edits_completed_with_scope_gaps_still_rejected(self):
        pkg = self._impl_package()
        outer = self._impl_outer(
            pkg,
            scope_gaps=[{"path": "src/other.py", "affects": "criterion 1", "why_needed": "Outside file."}],
        )
        _, errors = broker.validate_flash_workhorse_result(outer, pkg)
        self.assertTrue(
            any("scope_gaps on an implementation package requires status=blocked" in e for e in errors),
            errors,
        )

    def test_accept_edits_unattested_and_single_probe_rules_unchanged(self):
        pkg = self._impl_package(with_research=True)
        cov = [
            {
                "question": "What is VALUE?",
                "status": "answered",
                "answer": "VALUE is 1.",
                "confidence": "high",
                "evidence": [
                    {"source_kind": "code", "location": "src/alpha.py", "locator": "L1", "observation": "VALUE = 1", "primary": True}
                ],
                "competing_explanations_checked": ["None."],
                "gaps": [],
            }
        ]
        _, errors = broker.validate_flash_workhorse_result(self._impl_outer(pkg, research_coverage=cov), pkg)
        self.assertTrue(any("at least 2 distinct evidence probes" in e for e in errors), errors)

        impl_pkg = self._impl_package()
        unattested_outer = self._impl_outer(impl_pkg)
        unattested_outer["conversation_id"] = ""
        with mock.patch.object(broker, "load_config", return_value={}), \
             mock.patch.object(broker, "discover_antigravity_cli", return_value="agy"), \
             mock.patch.object(broker, "resolve_project", return_value=broker.ProjectInfo("p", str(self.ws))), \
             mock.patch.object(broker, "run_process", return_value=(0, json.dumps(unattested_outer), "")), \
             mock.patch.object(broker, "_FLASH_ATTESTATION_POLL_INTERVAL", 0.0):
            resp = broker.consult_antigravity_cli(
                str(self.ws), "Update alpha.py.", "accept-edits", MODEL, "high", 60, impl_pkg
            )
        self.assertIn("structured-output validation failed", resp)
        self.assertIn("NOTHING was written back", resp)


if __name__ == "__main__":
    unittest.main()
