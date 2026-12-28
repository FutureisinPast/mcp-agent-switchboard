"""Focused stdlib-only tests for routing_gate.py."""
from __future__ import annotations

import contextlib
import json
import os
import sqlite3
import sys
import tempfile
import types
import unittest
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import project_resolver  # noqa: E402
import routing_gate  # noqa: E402

DIRECT_BRAIN_LABOUR = (
    "direct-brain-labour: reads=0 | searches=0 | evidence=0 | "
    "tests=0 | docs=0 | other=0\n"
)


class RoutingGateTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.broker_home = root / "broker-home"
        self.user_home = root / "user-home"
        self.broker_home.mkdir(parents=True, exist_ok=True)
        self.user_home.mkdir(parents=True, exist_ok=True)
        self.state_dir = root / "routing-gate"
        self.evidence_dir = root / "context-evidence"
        self.db_path = root / "state.sqlite"
        project_resolver.clear_cache()
        self.addCleanup(project_resolver.clear_cache)
        self.stack = contextlib.ExitStack()
        self.addCleanup(self.stack.close)
        for attr, value in (
            ("STATE_DIR", self.state_dir),
            ("EVIDENCE_DIR", self.evidence_dir),
            ("DB_PATH", self.db_path),
            ("BROKER_HOME", self.broker_home),
            ("DIRECT_LABOUR_LIMIT", routing_gate.DIRECT_LABOUR_LIMIT_DEFAULT),
            ("STATE_LOCK_TIMEOUT_SECONDS", max(float(routing_gate.STATE_LOCK_TIMEOUT_SECONDS), 20.0)),
        ):
            self.stack.enter_context(mock.patch.object(routing_gate, attr, value))
        self.stack.enter_context(mock.patch.object(Path, "home", return_value=self.user_home))
        self.stack.enter_context(
            mock.patch.dict(
                os.environ,
                {
                    "HOME": str(self.user_home),
                    "USERPROFILE": str(self.user_home),
                    "AGENT_BROKER_HOME": str(self.broker_home),
                    "AGENT_BROKER_CHILD": "",
                    routing_gate.GATE_MODE_ENV: "enforce",
                    routing_gate.AUDIT_MODE_ENV: "on-demand",
                    routing_gate.NATIVE_FLASH_SKIP_ENV: "off",
                    routing_gate.OVERRIDE_CAP_ENV: "off",
                    "AGENT_BROKER_OVERRIDE_MAX_BUDGET": "12",
                    "AGENT_BROKER_OVERRIDE_HOURLY_BUDGET": "12",
                    "AGENT_BROKER_PROJECT_CONTEXT": "0",
                    "AGENT_BROKER_PROJECT_NOTE_REMINDER": "0",
                    "AGENT_BROKER_CODE_GRAPH_HOME": str(root / "code-graph-home"),
                    "AGENT_BROKER_CODE_GRAPH_PROJECTS": str(root / "code-graph-projects.json"),
                    "AGENT_BROKER_STATE_LOCK_TIMEOUT": "20",
                },
                clear=False,
            )
        )
        for leaked_key in (
            "CODEX_SESSION_ID",
            "CODEX_THREAD_ID",
            "AGENT_BROKER_DIRECT_LABOUR_LIMIT",
        ):
            os.environ.pop(leaked_key, None)

    @staticmethod
    def payload(message=""):
        return {"session_id": "session-1", "last_assistant_message": message}

    @staticmethod
    def pre_payload(tool_use_id: str, tool_name: str = "Read", host: str = "codex", **extra):
        payload = {
            "session_id": "session-1",
            "tool_use_id": tool_use_id,
            "tool_name": tool_name,
            "tool_input": {"path": "source.py"},
            "_switchboard_host": host,
        }
        payload.update(extra)
        return payload

    @staticmethod
    def claude_post_payload(
        response,
        session_id: str = "session-1",
        tool_name: str = "mcp__agent_switchboard__consult_claude",
        tool_input: dict | None = None,
    ):
        return {
            "session_id": session_id,
            "tool_use_id": f"claude-{session_id}",
            "tool_name": tool_name,
            "tool_input": tool_input or {"target_model": "fable"},
            "tool_response": response,
            "_switchboard_host": "claude",
        }

    def test_no_mutation_allows(self):
        self.assertEqual(routing_gate.stop(self.payload()), {})

    def test_read_only_architecture_requires_a_terminal_decision_receipt(self):
        routing_gate.user_prompt_submit({
            "session_id": "session-1",
            "prompt": "Review this architecture and diagnose the root cause.",
        })
        result = routing_gate.stop(self.payload("Architecture recommendation."))
        self.assertEqual(result.get("decision"), "block")
        self.assertIn("read-only aware", result.get("reason", ""))
        self.assertFalse(routing_gate.has_mutation("session-1"))
        # Loop bounded independently from the mutating audit gate.
        self.assertEqual(routing_gate.stop(self.payload("Second stop.")), {})

    def test_ordinary_read_only_turn_does_not_require_a_decision_receipt(self):
        routing_gate.user_prompt_submit({"session_id": "session-1", "prompt": "What is this filename?"})
        self.assertEqual(routing_gate.stop(self.payload("It is source.py.")), {})

    def test_completed_native_astra_satisfies_read_only_decision_gate(self):
        routing_gate.user_prompt_submit({"session_id": "session-1", "task_kind": "architecture"})
        lifecycle = {
            "session_id": "session-1", "turn_id": "turn-1", "agent_id": "astra-1",
            "agent_type": "default", "model": "gpt-6-astra",
        }
        routing_gate.subagent_start(lifecycle)
        routing_gate.subagent_stop({**lifecycle, "last_assistant_message": "Bounded decision advice."})
        self.assertEqual(routing_gate.stop(self.payload("Final architecture answer.")), {})

    def test_terminal_consult_decision_receipt_satisfies_read_only_gate(self):
        conn = sqlite3.connect(self.db_path)
        try:
            conn.execute("CREATE TABLE agent_events (id INTEGER PRIMARY KEY, event_type TEXT, details TEXT)")
            conn.execute(
                "INSERT INTO agent_events VALUES (?, ?, ?)",
                (1083, "flagship_consultation", json.dumps({"session_id": "session-1"})),
            )
            conn.commit()
        finally:
            conn.close()
        routing_gate.user_prompt_submit({"session_id": "session-1", "task_kind": "architecture"})
        routing_gate.post_tool_use({
            "session_id": "session-1",
            "tool_name": "mcp__agent-switchboard__consult_decision",
            "tool_input": {},
            "tool_response": {"status": "complete", "ledger_ref": "event:1083"},
            "_switchboard_host": "codex",
        })
        self.assertEqual(routing_gate.stop(self.payload("Final architecture answer.")), {})
        self.assertEqual(routing_gate._read_state("session-1")["decision_receipts"], ["event:1083"])

    def test_user_prompt_resets_prior_turn(self):
        routing_gate.mark_mutated("session-1")
        routing_gate.mark_blocked("session-1")
        routing_gate.user_prompt_submit({"session_id": "session-1"})
        self.assertFalse(routing_gate.has_mutation("session-1"))
        self.assertFalse(routing_gate.already_blocked("session-1"))

    def test_bare_global_override_does_not_bypass_audit(self):
        routing_gate.mark_mutated("session-1")
        with mock.patch.object(
            routing_gate, "_ledger_reachable", return_value=True
        ), mock.patch.dict(os.environ, {routing_gate.AUDIT_MODE_ENV: "require"}):
            result = routing_gate.stop(
                self.payload("override: brain - coordination costs more than this tiny edit")
            )
        self.assertEqual(result.get("decision"), "block")

    def test_structured_per_work_package_override_inside_audit_allows(self):
        routing_gate.mark_mutated("session-1")
        message = (
            "## Routing audit\n"
            "packages: 1\n"
            f"{DIRECT_BRAIN_LABOUR}"
            "- WP1 | receipt: override: brain - WP1: coordination costs more than this tiny edit\n"
        )
        with mock.patch.object(routing_gate, "_ledger_reachable", return_value=True):
            self.assertEqual(routing_gate.stop(self.payload(message)), {})

    def test_missing_exact_direct_brain_labour_census_blocks(self):
        routing_gate.mark_mutated("session-1")
        message = (
            "## Routing audit\n"
            "packages: 1\n"
            "- WP1 | receipt: override: brain - WP1: retained for architecture risk\n"
        )
        with mock.patch.object(
            routing_gate, "_ledger_reachable", return_value=True
        ), mock.patch.dict(os.environ, {routing_gate.AUDIT_MODE_ENV: "require"}):
            result = routing_gate.stop(self.payload(message))
        self.assertEqual(result.get("decision"), "block")
        self.assertIn("direct-brain-labour", result.get("reason", ""))

    def test_nonzero_direct_labour_without_matching_package_tag_blocks(self):
        routing_gate.mark_mutated("session-1")
        message = (
            "## Routing audit\n"
            "packages: 1\n"
            "direct-brain-labour: reads=1 | searches=0 | evidence=0 | "
            "tests=0 | docs=0 | other=0\n"
            "- WP1 | receipt: override: brain - WP1: retained for architecture risk\n"
        )
        with mock.patch.object(
            routing_gate, "_ledger_reachable", return_value=True
        ), mock.patch.dict(os.environ, {routing_gate.AUDIT_MODE_ENV: "require"}):
            result = routing_gate.stop(self.payload(message))
        self.assertEqual(result.get("decision"), "block")

    def test_nonzero_direct_labour_with_matching_package_tag_allows(self):
        routing_gate.mark_mutated("session-1")
        message = (
            "## Routing audit\n"
            "packages: 1\n"
            "direct-brain-labour: reads=1 | searches=0 | evidence=0 | "
            "tests=0 | docs=0 | other=0\n"
            "- WP1 | direct=reads | receipt: override: brain - WP1: "
            "retained for architecture risk\n"
        )
        with mock.patch.object(routing_gate, "_ledger_reachable", return_value=True):
            self.assertEqual(routing_gate.stop(self.payload(message)), {})

    def test_broker_unavailable_fails_open(self):
        routing_gate.mark_mutated("session-1")
        with mock.patch.object(routing_gate, "_ledger_reachable", return_value=False):
            self.assertEqual(routing_gate.stop(self.payload()), {})

    def test_blocks_only_once_for_missing_audit(self):
        routing_gate.mark_mutated("session-1")
        with mock.patch.object(
            routing_gate, "_ledger_reachable", return_value=True
        ), mock.patch.dict(os.environ, {routing_gate.AUDIT_MODE_ENV: "require"}):
            first = routing_gate.stop(self.payload("implementation complete"))
            second = routing_gate.stop(self.payload("implementation complete"))
        self.assertEqual(first.get("decision"), "block")
        self.assertEqual(second, {})

    def test_stop_hook_active_fails_open(self):
        routing_gate.mark_mutated("session-1")
        payload = self.payload()
        payload["stop_hook_active"] = True
        self.assertEqual(routing_gate.stop(payload), {})

    def test_valid_receipt_allows(self):
        routing_gate.mark_mutated("session-1")
        rid = "e53e5d2b-dcb7-4e2d-8c03-20009a336399"
        message = (
            f"## Routing audit\npackages: 1\n{DIRECT_BRAIN_LABOUR}"
            f"- WP1 | receipt: broker:{rid} | verified\n"
        )
        fake = types.SimpleNamespace(
            request_status=lambda _rid: {
                "found": True,
                "answered": True,
                "state": "completed",
                "model_attested": True,
                "responder_model": "claude:claude-sonnet-5 [medium]",
            }
        )
        with mock.patch.object(routing_gate, "_ledger_reachable", return_value=True), mock.patch.dict(
            sys.modules, {"agent_broker_mcp": fake}
        ):
            self.assertEqual(routing_gate.stop(self.payload(message)), {})

    def test_subagent_lifecycle_records_host_attested_identity_and_completion(self):
        start_payload = {
            "session_id": "session-1",
            "turn_id": "turn-1",
            "agent_id": "agent-reader-1",
            "agent_type": "explorer",
            "model": "gpt-5.6-luna",
        }
        self.assertEqual(routing_gate.subagent_start(start_payload), {})
        started = routing_gate._read_state("session-1")["native_agents"]["agent-reader-1"]
        self.assertEqual(started["agent_id"], "agent-reader-1")
        self.assertEqual(started["agent_type"], "explorer")
        self.assertFalse(started["completed"])

        stop_payload = dict(start_payload, last_assistant_message="evidence returned")
        self.assertEqual(routing_gate.subagent_stop(stop_payload), {})
        completed = routing_gate._read_state("session-1")["native_agents"]["agent-reader-1"]
        self.assertEqual(completed["agent_id"], "agent-reader-1")
        self.assertEqual(completed["agent_type"], "explorer")
        self.assertTrue(completed["completed"])

    def test_subagent_stop_without_matching_start_is_not_a_receipt(self):
        routing_gate.subagent_stop(
            {
                "session_id": "session-1",
                "turn_id": "turn-1",
                "agent_id": "agent-never-started",
                "agent_type": "worker",
            }
        )
        self.assertFalse(
            routing_gate._native_receipt_valid("session-1", "agent-never-started")
        )

    def test_subagent_stop_from_another_turn_is_not_a_receipt(self):
        start_payload = {
            "session_id": "session-1",
            "turn_id": "turn-1",
            "agent_id": "agent-cross-turn",
            "agent_type": "worker",
        }
        routing_gate.subagent_start(start_payload)
        routing_gate.subagent_stop(dict(start_payload, turn_id="turn-2"))
        self.assertFalse(routing_gate._native_receipt_valid("session-1", "agent-cross-turn"))

    def test_subagent_stop_with_different_role_is_not_a_receipt(self):
        start_payload = {
            "session_id": "session-1",
            "turn_id": "turn-1",
            "agent_id": "agent-role-swap",
            "agent_type": "brain",
        }
        routing_gate.subagent_start(start_payload)
        routing_gate.subagent_stop(dict(start_payload, agent_type="worker"))
        self.assertFalse(routing_gate._native_receipt_valid("session-1", "agent-role-swap"))

    def test_mixed_broker_and_completed_native_receipts_allow(self):
        routing_gate.mark_mutated("session-1")
        native_payload = {
            "session_id": "session-1",
            "turn_id": "turn-1",
            "agent_id": "agent-worker-1",
            "agent_type": "worker",
            "model": "gpt-5.6-terra",
        }
        routing_gate.subagent_start(native_payload)
        routing_gate.subagent_stop(native_payload)
        rid = "e53e5d2b-dcb7-4e2d-8c03-20009a336399"
        message = (
            "## Routing audit\n"
            "packages: 2\n"
            f"{DIRECT_BRAIN_LABOUR}"
            f"- WP1 | receipt: broker:{rid} | consult verified\n"
            "- WP2 | receipt: native:agent-worker-1 | tests passed\n"
        )
        fake = types.SimpleNamespace(
            request_status=lambda _rid: {
                "found": True,
                "answered": True,
                "state": "completed",
                "model_attested": True,
                "responder_model": "claude:claude-fable-5 [max]",
            }
        )
        with mock.patch.object(routing_gate, "_ledger_reachable", return_value=True), mock.patch.dict(
            sys.modules, {"agent_broker_mcp": fake}
        ):
            self.assertEqual(routing_gate.stop(self.payload(message)), {})

    def test_unknown_native_receipt_blocks(self):
        routing_gate.mark_mutated("session-1")
        message = (
            f"## Routing audit\npackages: 1\n{DIRECT_BRAIN_LABOUR}"
            "- WP1 | receipt: native:agent-missing | verified\n"
        )
        with mock.patch.object(
            routing_gate, "_ledger_reachable", return_value=True
        ), mock.patch.dict(os.environ, {routing_gate.AUDIT_MODE_ENV: "require"}):
            self.assertEqual(routing_gate.stop(self.payload(message)).get("decision"), "block")

    def test_unfinished_native_receipt_blocks(self):
        routing_gate.mark_mutated("session-1")
        routing_gate.subagent_start(
            {
                "session_id": "session-1",
                "turn_id": "turn-1",
                "agent_id": "agent-worker-pending",
                "agent_type": "worker",
                "model": "gpt-5.6-terra",
            }
        )
        message = (
            f"## Routing audit\npackages: 1\n{DIRECT_BRAIN_LABOUR}"
            "- WP1 | receipt: native:agent-worker-pending | pending\n"
        )
        with mock.patch.object(
            routing_gate, "_ledger_reachable", return_value=True
        ), mock.patch.dict(os.environ, {routing_gate.AUDIT_MODE_ENV: "require"}):
            self.assertEqual(routing_gate.stop(self.payload(message)).get("decision"), "block")

    def test_every_declared_package_requires_its_own_receipt_row(self):
        routing_gate.mark_mutated("session-1")
        message = (
            "## Routing audit\n"
            "packages: 2\n"
            f"{DIRECT_BRAIN_LABOUR}"
            "- WP1 | receipt: override: brain - WP1: retained for architecture risk\n"
        )
        with mock.patch.object(
            routing_gate, "_ledger_reachable", return_value=True
        ), mock.patch.dict(os.environ, {routing_gate.AUDIT_MODE_ENV: "require"}):
            self.assertEqual(routing_gate.stop(self.payload(message)).get("decision"), "block")

    def test_multiple_receipts_in_one_package_row_block(self):
        routing_gate.mark_mutated("session-1")
        message = (
            "## Routing audit\n"
            "packages: 1\n"
            f"{DIRECT_BRAIN_LABOUR}"
            "- WP1 | receipt: native:agent-worker-1 | "
            "override: brain - WP1: brain also claims the same package\n"
        )
        with mock.patch.object(
            routing_gate, "_ledger_reachable", return_value=True
        ), mock.patch.dict(os.environ, {routing_gate.AUDIT_MODE_ENV: "require"}):
            self.assertEqual(routing_gate.stop(self.payload(message)).get("decision"), "block")

    def test_same_vendor_broker_receipt_requires_native_unavailable_reason(self):
        rid = "e53e5d2b-dcb7-4e2d-8c03-20009a336399"
        fake = types.SimpleNamespace(
            request_status=lambda _rid: {
                "found": True,
                "answered": True,
                "state": "completed",
                "model_attested": True,
                "responder_model": "codex:gpt-5.6-terra [medium]",
            }
        )
        without_reason = (
            "## Routing audit\npackages: 1\n"
            f"{DIRECT_BRAIN_LABOUR}"
            f"- WP1 | receipt: broker:{rid} | tests passed\n"
        )
        with_reason = (
            "## Routing audit\npackages: 1\n"
            f"{DIRECT_BRAIN_LABOUR}"
            f"- WP1 | receipt: broker:{rid} | "
            "native-unavailable: native worker failed to start twice\n"
        )
        with mock.patch.dict(sys.modules, {"agent_broker_mcp": fake}):
            self.assertFalse(
                routing_gate._lookup_routing_audit_valid(
                    without_reason, "session-1", "codex"
                )
            )
            self.assertTrue(
                routing_gate._lookup_routing_audit_valid(with_reason, "session-1", "codex")
            )

    def test_pretool_allows_exact_limit_then_denies_next_call(self):
        with mock.patch.object(routing_gate, "DIRECT_LABOUR_LIMIT", 3):
            for index in range(3):
                self.assertEqual(
                    routing_gate.pre_tool_use(self.pre_payload(f"call-{index}")), {}
                )
            denied = routing_gate.pre_tool_use(self.pre_payload("call-3"))

        output = denied["hookSpecificOutput"]
        self.assertEqual(output["permissionDecision"], "deny")
        reason = output["permissionDecisionReason"]
        # WP-SB8A item 5: the message now reports the CURRENT BLOCK count (labelled
        # as such) plus a labelled session total, and still names the override
        # command -- same guarantee, new wording.
        self.assertIn(
            "Routing gate: 3 direct labour calls in this block",
            reason,
        )
        self.assertIn("Session total since start:", reason)
        self.assertIn("the allowance is 3", reason)
        self.assertIn("routing-override", reason)
        state = routing_gate._read_state("session-1")
        self.assertEqual(state["direct_labour_counts"]["reads"], 3)
        self.assertEqual(state["direct_labour_block_counts"]["reads"], 3)

    def _read_log_entries(self, session_id: str = "session-1") -> list[dict]:
        path = routing_gate._session_log_path(session_id)
        if not path.exists():
            return []
        entries = []
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line:
                entries.append(json.loads(line))
        return entries

    def test_parallel_pretool_reservations_cannot_exceed_limit(self):
        # _update_state's per-session FileLock deliberately fails OPEN on
        # timeout (routing_gate.py:331-360): wedging the host session is a
        # worse failure than occasionally under-counting a reservation under
        # heavy concurrency. A call that loses the lock race is allowed AND
        # left uncounted, and every such fail-open is logged with
        # fail_open=True. Under 12-way parallelism against a limit of 3, a
        # small number of timed-out reservations can legitimately push
        # `allowed` above 3 -- that is not a bug, so this test must not pin
        # `allowed` to a fixed number (that pin is exactly what made this
        # test flaky). What must still hold, and what this test enforces, is
        # the actual security property: nothing is silently dropped
        # (allowed + denied == total), the *counted* reservations never
        # exceed the limit, and every allow beyond the limit is a real,
        # logged fail-open -- an unexplained extra allow still fails this
        # test.
        with mock.patch.object(routing_gate, "DIRECT_LABOUR_LIMIT", 3):
            with ThreadPoolExecutor(max_workers=12) as pool:
                results = list(
                    pool.map(
                        routing_gate.pre_tool_use,
                        [self.pre_payload(f"parallel-{index}") for index in range(12)],
                    )
                )

        allowed = sum(result == {} for result in results)
        denied = sum(
            result.get("hookSpecificOutput", {}).get("permissionDecision") == "deny"
            for result in results
        )
        total_attempts = len(results)
        self.assertEqual(allowed + denied, total_attempts, "no attempt may be silently dropped")

        log_entries = self._read_log_entries()
        fail_open_count = sum(
            1
            for entry in log_entries
            if entry.get("event") == "PreToolUse" and entry.get("fail_open") is True
        )

        state = routing_gate._read_state("session-1")
        counted = int(state.get("direct_labour_count") or 0)
        reservations = len(state.get("direct_labour_reservations") or {})

        # The invariant that actually protects the gate: what got COUNTED
        # never exceeds the limit, ...
        self.assertLessEqual(counted, 3)
        self.assertLessEqual(reservations, 3)
        self.assertEqual(counted, reservations)
        # ...and every allow beyond the limit must be accounted for by a
        # logged fail-open -- not an unexplained extra allow.
        self.assertLessEqual(allowed, 3 + fail_open_count)
        self.assertEqual(allowed, counted + fail_open_count)

    def test_pretool_fail_open_is_allowed_and_logged(self):
        # Force the lock-timeout fail-open path directly (routing_gate.py
        # reserve_direct_labour -> _update_state) instead of relying on
        # timing, so this behaviour is deterministically tested rather than
        # only incidentally observed under the parallel-race test above.
        with mock.patch.object(routing_gate, "_update_state", return_value=None):
            result = routing_gate.pre_tool_use(self.pre_payload("fail-open-call"))

        self.assertEqual(result, {})
        entries = self._read_log_entries()
        fail_open_entries = [
            entry
            for entry in entries
            if entry.get("event") == "PreToolUse"
            and entry.get("decision") == "allow"
            and entry.get("fail_open") is True
        ]
        self.assertEqual(len(fail_open_entries), 1)

    def test_same_tool_use_id_is_idempotent(self):
        with mock.patch.object(routing_gate, "DIRECT_LABOUR_LIMIT", 1):
            payload = self.pre_payload("same-call")
            self.assertEqual(routing_gate.pre_tool_use(payload), {})
            self.assertEqual(routing_gate.pre_tool_use(payload), {})
            denied = routing_gate.pre_tool_use(self.pre_payload("different-call"))

        self.assertEqual(
            denied["hookSpecificOutput"]["permissionDecision"], "deny"
        )
        state = routing_gate._read_state("session-1")
        self.assertEqual(state["direct_labour_count"], 1)
        self.assertEqual(state["direct_labour_counts"]["reads"], 1)

    def test_active_codex_cheap_role_exempts_parent_session_calls(self):
        native = {
            "session_id": "session-1",
            "turn_id": "turn-1",
            "agent_id": "codex-worker-active",
            "agent_type": "worker",
        }
        routing_gate.subagent_start(native)
        with mock.patch.object(routing_gate, "DIRECT_LABOUR_LIMIT", 1):
            for index in range(3):
                self.assertEqual(
                    routing_gate.pre_tool_use(self.pre_payload(f"worker-{index}")), {}
                )

        self.assertNotIn("direct_labour_count", routing_gate._read_state("session-1"))

    def test_claude_requires_cheap_agent_identity_for_exemption(self):
        with mock.patch.object(routing_gate, "DIRECT_LABOUR_LIMIT", 1):
            cheap = self.pre_payload(
                "cheap-call", host="claude", agent_id="claude-reader", agent_type="Explore"
            )
            self.assertEqual(routing_gate.pre_tool_use(cheap), {})
            brain = self.pre_payload(
                "brain-call", host="claude", agent_id="claude-brain", agent_type="general-purpose"
            )
            self.assertEqual(routing_gate.pre_tool_use(brain), {})
            denied = routing_gate.pre_tool_use(
                self.pre_payload(
                    "brain-call-2",
                    host="claude",
                    agent_id="claude-brain",
                    agent_type="general-purpose",
                )
            )

        self.assertEqual(denied["hookSpecificOutput"]["permissionDecision"], "deny")
        self.assertEqual(
            routing_gate._read_state("session-1")["direct_labour_count"], 1
        )

    def test_native_start_opens_only_one_new_bounded_block(self):
        native = {
            "session_id": "session-1",
            "turn_id": "turn-1",
            "agent_id": "reader-once",
            "agent_type": "explorer",
        }
        with mock.patch.object(routing_gate, "DIRECT_LABOUR_LIMIT", 2):
            for index in range(2):
                self.assertEqual(routing_gate.pre_tool_use(self.pre_payload(f"before-{index}")), {})
            self.assertNotEqual(routing_gate.pre_tool_use(self.pre_payload("before-denied")), {})
            routing_gate.subagent_start(native)
            routing_gate.subagent_stop(native)
            for index in range(2):
                self.assertEqual(routing_gate.pre_tool_use(self.pre_payload(f"after-{index}")), {})
            denied = routing_gate.pre_tool_use(self.pre_payload("after-denied"))

        self.assertEqual(denied["hookSpecificOutput"]["permissionDecision"], "deny")
        state = routing_gate._read_state("session-1")
        self.assertEqual(state["direct_labour_count"], 4)
        self.assertEqual(state["direct_labour_since_relief"], 2)
        self.assertEqual(state["native_agents"]["reader-once"]["status"], "completed")

    def test_switchboard_controls_are_exempt_but_research_mcp_counts(self):
        controls = (
            "consult_decision",
            "consult_codex",
            "consult_claude",
            "queue_codex_request",
            "queue_claude_request",
            "request_status",
            "request_result",
        )
        with mock.patch.object(routing_gate, "DIRECT_LABOUR_LIMIT", 1):
            for index, suffix in enumerate(controls):
                payload = self.pre_payload(
                    f"control-{index}", tool_name=f"mcp__agent_switchboard__{suffix}"
                )
                self.assertEqual(routing_gate.pre_tool_use(payload), {})
            research = self.pre_payload("research", tool_name="mcp__market__research")
            self.assertEqual(routing_gate.pre_tool_use(research), {})
            denied = routing_gate.pre_tool_use(
                self.pre_payload("research-2", tool_name="mcp__market__research")
            )

        self.assertEqual(denied["hookSpecificOutput"]["permissionDecision"], "deny")
        state = routing_gate._read_state("session-1")
        self.assertEqual(state["direct_labour_counts"], {"evidence": 1})

    def test_direct_agy_shell_invocations_are_hard_denied_for_codex_and_claude(self):
        commands = (
            ("Bash", "agy --print 'inspect this'"),
            ("PowerShell", "agy.exe --version"),
            ("PowerShell", r"& 'C:\\Program Files\\Antigravity\\agy.exe' --print task"),
            ("Bash", "git status && /usr/local/bin/agy --print task"),
            ("Bash", "echo input | sudo agy --output-format json"),
            ("PowerShell", 'Start-Process -FilePath "C:\\tools\\agy.exe" -ArgumentList "--print"'),
        )
        for host in ("codex", "claude"):
            for index, (tool_name, command) in enumerate(commands):
                with self.subTest(host=host, tool=tool_name, command=command):
                    payload = self.pre_payload(
                        f"direct-agy-{host}-{index}", tool_name=tool_name, host=host
                    )
                    payload["tool_input"] = {"command": command}
                    result = routing_gate.pre_tool_use(payload)
                    output = result["hookSpecificOutput"]
                    self.assertEqual(output["permissionDecision"], "deny")
                    self.assertIn("MCP route_agent_task", output["permissionDecisionReason"])
                    self.assertIn('surface="cli"', output["permissionDecisionReason"])

    def test_agy_prose_paths_and_switchboard_mcp_are_not_blocked(self):
        non_invocations = (
            "Write-Output 'Use agy --print for this example'",
            r"Test-Path C:\\tools\\agy.exe",
            r"Get-Item C:\\tools\\agy.exe",
            "$tool = 'agy'; Write-Output $tool",
            "python explain.py --example 'agy --print task'",
            "Write-Output C:\\docs\\agy-notes.md",
        )
        with mock.patch.object(routing_gate, "DIRECT_LABOUR_LIMIT", 20):
            for index, command in enumerate(non_invocations):
                with self.subTest(command=command):
                    payload = self.pre_payload(
                        f"agy-prose-{index}", tool_name="PowerShell", host="claude"
                    )
                    payload["tool_input"] = {"command": command}
                    self.assertEqual(routing_gate.pre_tool_use(payload), {})

        switchboard = self.pre_payload(
            "switchboard-agy",
            tool_name="mcp__agent_switchboard__route_agent_task",
            host="claude",
        )
        switchboard["tool_input"] = {
            "target_agent": "antigravity",
            "surface": "cli",
            "prompt": "bounded package",
        }
        self.assertEqual(routing_gate.pre_tool_use(switchboard), {})

    def test_direct_agy_denied_even_without_host_field(self):
        # The direct-agy deny used to require `_switchboard_host` in {codex, claude};
        # it is now host-independent, so an unrecognized/absent host still gets denied.
        payload = self.pre_payload("backend-agy", tool_name="PowerShell", host="backend")
        payload["tool_input"] = {"command": "agy --print internal-package"}
        result = routing_gate.pre_tool_use(payload)
        output = result["hookSpecificOutput"]
        self.assertEqual(output["permissionDecision"], "deny")
        self.assertIn("MCP route_agent_task", output["permissionDecisionReason"])
        self.assertIn('surface="cli"', output["permissionDecisionReason"])

    def test_direct_agy_denied_without_host_field(self):
        # Same host-independence guarantee, but with `_switchboard_host` absent
        # entirely rather than set to an unrecognized value.
        payload = self.pre_payload("no-host-agy", tool_name="PowerShell")
        del payload["_switchboard_host"]
        payload["tool_input"] = {"command": "agy --print x"}
        result = routing_gate.pre_tool_use(payload)
        output = result["hookSpecificOutput"]
        self.assertEqual(output["permissionDecision"], "deny")
        self.assertIn("MCP route_agent_task", output["permissionDecisionReason"])
        self.assertIn('surface="cli"', output["permissionDecisionReason"])

    def test_claude_unavailable_recognizes_common_response_wrappers(self):
        failure = {
            "status": "error",
            "response": "You've hit your usage limit; it resets later.",
        }
        wrappers = (
            failure,
            {"result": failure},
            {"content": [{"type": "text", "text": json.dumps(failure)}]},
            [{"type": "text", "text": json.dumps(failure)}],
            json.dumps(failure),
        )
        for index, wrapper in enumerate(wrappers):
            session_id = f"wrapper-{index}"
            with self.subTest(wrapper=index):
                result = routing_gate.post_tool_use(
                    self.claude_post_payload(wrapper, session_id=session_id)
                )
                self.assertEqual(
                    routing_gate._read_state(session_id).get("claude_unavailable")["kind"],
                    "quota",
                )
                self.assertIn("automatic routing skips it until", json.dumps(result))

    def test_claude_unavailable_recognizes_only_terminal_availability_classes(self):
        cases = {
            "quota": "Claude quota was exhausted for this billing period.",
            "subscription_disabled": "The Claude subscription is disabled for this account.",
            "organization_disabled": "This organization has been suspended for Claude access.",
            "cli_missing": "Claude Code CLI was not found. Install Claude Code.",
            "family_access_unavailable": "No Claude models are available for this account.",
            "provider_unavailable": "The Claude provider is unavailable.",
        }
        for index, (expected, message) in enumerate(cases.items()):
            session_id = f"reason-{index}"
            with self.subTest(reason=expected):
                routing_gate.post_tool_use(
                    self.claude_post_payload(
                        {"status": "error", "error": message},
                        session_id=session_id,
                    )
                )
                self.assertEqual(
                    routing_gate._read_state(session_id).get("claude_unavailable")["kind"],
                    expected,
                )

    def test_claude_unavailable_rejects_false_positives(self):
        responses = (
            {"status": "ok", "response": "Quota exceeded was the old issue; answer follows."},
            {"status": "success", "response": "The usage limit warning is only documentation."},
            {
                "isError": True,
                "content": [{
                    "type": "text",
                    "text": json.dumps({
                        "status": "ok",
                        "response": "Quota exceeded was the old issue; answer follows.",
                    }),
                }],
            },
            {"status": "error", "error": "Claude timed out after 30 seconds."},
            {"status": "error", "error": "Network connection failed while reaching Claude."},
            {"status": "error", "error": "HTTP 429"},
            {"status": "error", "error": "HTTP 503"},
            {"status": "error", "error": "Requested model fable is unavailable; try opus."},
            {"status": "blocked", "error": "Permission denied for this repository."},
        )
        for index, response in enumerate(responses):
            session_id = f"false-positive-{index}"
            with self.subTest(response=response):
                routing_gate.post_tool_use(
                    self.claude_post_payload(response, session_id=session_id)
                )
                self.assertNotIn(
                    "claude_unavailable", routing_gate._read_state(session_id)
                )

    def test_claude_unavailable_requires_structured_claude_route_not_prompt_text(self):
        failure = {"status": "error", "error": "Claude quota exceeded."}
        alternatives = (
            ("mcp__agent_switchboard__route_agent_task", {"target_agent": "antigravity", "target_model": "gemini flash", "prompt": "ask Claude"}),
            ("mcp__agent_switchboard__route_agent_task", {"target_agent": "codex", "target_model": "gpt-5.6-sol", "prompt": "ask Claude"}),
            ("mcp__other__consult", {"target_agent": "claude", "prompt": "ask Claude"}),
        )
        for index, (tool_name, tool_input) in enumerate(alternatives):
            session_id = f"alternative-{index}"
            with self.subTest(tool_name=tool_name, tool_input=tool_input):
                routing_gate.post_tool_use(
                    self.claude_post_payload(
                        failure,
                        session_id=session_id,
                        tool_name=tool_name,
                        tool_input=tool_input,
                    )
                )
                self.assertNotIn(
                    "claude_unavailable", routing_gate._read_state(session_id)
                )

    def test_claude_unavailable_persists_across_turn_reset_but_not_sessions(self):
        secret = "private provider quota diagnostic"
        marked = routing_gate.post_tool_use(
            self.claude_post_payload(
                {"status": "error", "error": f"Claude quota exceeded: {secret}"}
            )
        )
        self.assertNotIn(secret, json.dumps(marked))
        state_before_reset = routing_gate._read_state("session-1")
        self.assertEqual(state_before_reset.get("claude_unavailable")["kind"], "quota")
        self.assertEqual(set(state_before_reset), {"claude_unavailable", "updated_at"})

        prompt_result = routing_gate.user_prompt_submit({"session_id": "session-1"})
        state = routing_gate._read_state("session-1")
        self.assertEqual(state.get("claude_unavailable")["kind"], "quota")
        self.assertNotIn("mutated", state)
        self.assertIn(
            "degraded, non-authoritative fallback",
            prompt_result["hookSpecificOutput"]["additionalContext"],
        )
        self.assertIn("task_kind='research'", prompt_result["hookSpecificOutput"]["additionalContext"])
        self.assertIn("beyond the first match", prompt_result["hookSpecificOutput"]["additionalContext"])

        same_session = self.pre_payload(
            "retry-claude", tool_name="mcp__agent_switchboard__consult_claude"
        )
        same_session["tool_input"] = {"target_model": "fable"}
        denied = routing_gate.pre_tool_use(same_session)
        self.assertEqual(
            denied["hookSpecificOutput"]["permissionDecision"], "deny"
        )
        other_session = dict(same_session, session_id="session-2", tool_use_id="new-session")
        self.assertEqual(routing_gate.pre_tool_use(other_session), {})

    def test_claude_circuit_matches_hyphenated_names_and_structured_model(self):
        failure = {"status": "failed", "message": "Claude quota exceeded."}
        routes = (
            (
                "mcp__agent-switchboard__consult_claude",
                {"target_model": "fable"},
            ),
            (
                "mcp__agent_switchboard__route-agent-task",
                {"target_model": "Claude Opus", "surface": "cli"},
            ),
            (
                "mcp__agent-switchboard__queue_claude_request",
                {"target_model": "fable"},
            ),
        )
        for index, (tool_name, tool_input) in enumerate(routes):
            session_id = f"hyphen-{index}"
            with self.subTest(tool_name=tool_name):
                routing_gate.post_tool_use(
                    self.claude_post_payload(
                        failure,
                        session_id=session_id,
                        tool_name=tool_name,
                        tool_input=tool_input,
                    )
                )
                retry = self.pre_payload(
                    f"retry-{index}", tool_name=tool_name
                )
                retry["session_id"] = session_id
                retry["tool_input"] = tool_input
                self.assertEqual(
                    routing_gate.pre_tool_use(retry)["hookSpecificOutput"]["permissionDecision"],
                    "deny",
                )

    def test_claude_circuit_hard_denies_in_warn_mode_but_allows_alternatives(self):
        routing_gate.post_tool_use(
            self.claude_post_payload(
                {"status": "error", "error": "Claude quota exceeded."}
            )
        )
        claude_retry = self.pre_payload(
            "warn-retry", tool_name="mcp__agent_switchboard__route_agent_task"
        )
        claude_retry["tool_input"] = {"target_agent": "claude", "target_model": "fable"}
        with mock.patch.dict(os.environ, {routing_gate.GATE_MODE_ENV: "warn"}):
            denied = routing_gate.pre_tool_use(claude_retry)
        self.assertEqual(denied["hookSpecificOutput"]["permissionDecision"], "deny")

        for index, (tool_name, tool_input) in enumerate(
            (
                ("mcp__agent_switchboard__route_agent_task", {"target_agent": "antigravity", "target_model": "gemini flash"}),
                ("mcp__agent_switchboard__route_agent_task", {"target_agent": "codex", "target_model": "gpt-5.6-sol"}),
                ("spawn_agent", {"agent_type": "explorer"}),
            )
        ):
            payload = self.pre_payload(f"allowed-{index}", tool_name=tool_name)
            payload["tool_input"] = tool_input
            self.assertEqual(routing_gate.pre_tool_use(payload), {})

    def test_claude_circuit_feedback_merges_with_context_ingress_without_raw_injection(self):
        secret = "SECRET-RAW-PROVIDER-DIAGNOSTIC-" * 20
        response = {"status": "error", "error": f"Claude quota exceeded. {secret}"}
        payload = self.claude_post_payload(response)
        with mock.patch.object(routing_gate, "CONTEXT_INGRESS_MAX_CHARS", 100):
            result = routing_gate.post_tool_use(payload)

        output = result["hookSpecificOutput"]
        self.assertIn("updatedToolOutput", output)
        self.assertIn("quarantined", output["updatedToolOutput"])
        self.assertIn("automatic routing skips it until", output["additionalContext"])
        self.assertNotIn(secret, json.dumps(result))
        self.assertEqual(
            routing_gate._read_state("session-1").get("claude_unavailable")["kind"], "quota"
        )
        self.assertNotIn(secret, json.dumps(routing_gate._read_state("session-1")))
        log_text = routing_gate._session_log_path("session-1").read_text(encoding="utf-8")
        self.assertNotIn(secret, log_text)

        codex_payload = self.claude_post_payload(response, session_id="codex-session")
        codex_payload["_switchboard_host"] = "codex"
        with mock.patch.object(routing_gate, "CONTEXT_INGRESS_MAX_CHARS", 100):
            codex_result = routing_gate.post_tool_use(codex_payload)
        self.assertEqual(codex_result.get("decision"), "block")
        self.assertIn("quarantined", codex_result.get("reason", ""))
        self.assertIn("automatic routing skips it until", codex_result.get("reason", ""))
        self.assertNotIn(secret, json.dumps(codex_result))

    def test_oversized_mcp_is_counted_once_by_pretool_before_posttool(self):
        payload = self.pre_payload("large-mcp", tool_name="mcp__market__research")
        payload["tool_response"] = "raw-evidence-" * 30
        with mock.patch.object(routing_gate, "DIRECT_LABOUR_LIMIT", 3), mock.patch.object(
            routing_gate, "CONTEXT_INGRESS_MAX_CHARS", 100
        ):
            self.assertEqual(routing_gate.pre_tool_use(payload), {})
            replaced = routing_gate.post_tool_use(payload)

        self.assertEqual(replaced.get("decision"), "block")
        state = routing_gate._read_state("session-1")
        self.assertEqual(state["direct_labour_counts"], {"evidence": 1})
        self.assertEqual(state["direct_labour_count"], 1)

    def test_pretool_state_or_lock_failure_fails_open(self):
        with mock.patch.object(routing_gate, "_update_state", return_value=None):
            self.assertEqual(
                routing_gate.pre_tool_use(self.pre_payload("lock-failure")), {}
            )

    def test_registered_override_resets_one_block_and_requires_matching_audit_reason(self):
        reason = "architecture boundary requires direct brain inspection"
        with mock.patch.object(routing_gate, "DIRECT_LABOUR_LIMIT", 1):
            self.assertEqual(routing_gate.pre_tool_use(self.pre_payload("before")), {})
            self.assertNotEqual(routing_gate.pre_tool_use(self.pre_payload("blocked")), {})
            self.assertTrue(routing_gate.register_brain_override("session-1", "WP2", reason))
            self.assertEqual(routing_gate.pre_tool_use(self.pre_payload("after")), {})
            self.assertNotEqual(routing_gate.pre_tool_use(self.pre_payload("blocked-again")), {})

        exact = (
            "## Routing audit\npackages: 1\n"
            "direct-brain-labour: reads=2 | searches=0 | evidence=0 | "
            "tests=0 | docs=0 | other=0\n"
            f"- WP2 | direct=reads | override: brain - WP2: {reason}\n"
        )
        wrong = exact.replace(reason, "different architecture reason is claimed here")
        self.assertFalse(routing_gate._lookup_routing_audit_valid(wrong, "session-1"))
        self.assertTrue(routing_gate._lookup_routing_audit_valid(exact, "session-1"))

    def test_routing_override_validation_and_shell_classification(self):
        self.assertFalse(routing_gate.register_brain_override("", "WP1", "valid long reason"))
        self.assertFalse(
            routing_gate.register_brain_override("session-1", "bad package", "valid long reason")
        )
        self.assertFalse(routing_gate.register_brain_override("session-1", "WP1", "short"))

        generated = routing_gate._routing_override_command("session-1")
        self.assertIsNone(
            routing_gate._direct_labour_category("Bash", {"command": generated})
        )
        unrelated = "Write-Output '# routing-override is documented here'"
        self.assertEqual(
            routing_gate._direct_labour_category("Bash", {"command": unrelated}), "other"
        )

    def test_audit_cannot_understate_observed_direct_labour_floor(self):
        with mock.patch.object(routing_gate, "DIRECT_LABOUR_LIMIT", 3):
            self.assertEqual(routing_gate.pre_tool_use(self.pre_payload("read-1")), {})
            self.assertEqual(routing_gate.pre_tool_use(self.pre_payload("read-2")), {})
        understated = (
            "## Routing audit\npackages: 1\n"
            "direct-brain-labour: reads=1 | searches=0 | evidence=0 | "
            "tests=0 | docs=0 | other=0\n"
            "- WP1 | direct=reads | override: brain - WP1: architecture risk retained here\n"
        )
        accurate = understated.replace("reads=1", "reads=2")
        self.assertFalse(routing_gate._lookup_routing_audit_valid(understated, "session-1"))
        self.assertTrue(routing_gate._lookup_routing_audit_valid(accurate, "session-1"))

    def test_unverified_receipt_blocks(self):
        routing_gate.mark_mutated("session-1")
        rid = "e53e5d2b-dcb7-4e2d-8c03-20009a336399"
        message = (
            f"## Routing audit\npackages: 1\n{DIRECT_BRAIN_LABOUR}"
            f"- WP1 | receipt: broker:{rid} | verified\n"
        )
        fake = types.SimpleNamespace(
            request_status=lambda _rid: {
                "found": True,
                "answered": True,
                "state": "completed",
                "model_attested": False,
                "responder_model": "codex:unverified",
            }
        )
        with mock.patch.object(routing_gate, "_ledger_reachable", return_value=True), mock.patch.dict(
            sys.modules, {"agent_broker_mcp": fake}
        ), mock.patch.dict(os.environ, {routing_gate.AUDIT_MODE_ENV: "require"}):
            self.assertEqual(routing_gate.stop(self.payload(message)).get("decision"), "block")

    def test_receipt_validation_error_fails_open(self):
        routing_gate.mark_mutated("session-1")
        rid = "e53e5d2b-dcb7-4e2d-8c03-20009a336399"
        message = (
            f"## Routing audit\npackages: 1\n{DIRECT_BRAIN_LABOUR}"
            f"- WP1 | receipt: broker:{rid} | verified\n"
        )
        fake = types.SimpleNamespace(request_status=mock.Mock(side_effect=RuntimeError("down")))
        with mock.patch.object(routing_gate, "_ledger_reachable", return_value=True), mock.patch.dict(
            sys.modules, {"agent_broker_mcp": fake}
        ):
            self.assertEqual(routing_gate.stop(self.payload(message)), {})

    def test_oversized_mcp_codex_response_is_quarantined_and_replaced(self):
        secret = "raw-provider-evidence-" * 20
        payload = {
            "session_id": "session-1",
            "turn_id": "turn-1",
            "tool_use_id": "call-1",
            "tool_name": "mcp__market__report",
            "tool_input": {"fields": ["price", "timestamp"], "limit": 5},
            "tool_response": {"rows": secret},
            "_switchboard_host": "codex",
        }
        with mock.patch.object(routing_gate, "CONTEXT_INGRESS_MAX_CHARS", 100):
            result = routing_gate.post_tool_use(payload)

        self.assertEqual(result.get("decision"), "block")
        self.assertIn("quarantined", result.get("reason", ""))
        evidence_files = list(self.evidence_dir.glob("*.json"))
        self.assertEqual(len(evidence_files), 1)
        record = json.loads(evidence_files[0].read_text(encoding="utf-8"))
        self.assertEqual(record["tool_input"], payload["tool_input"])
        self.assertEqual(record["tool_name"], "mcp__market__report")
        self.assertGreater(record["response_chars"], 100)
        self.assertIn(secret, record["tool_response_serialized"])

    def test_oversized_mcp_claude_response_uses_updated_output_without_raw_leak(self):
        secret = "never-return-this-raw-payload-" * 20
        payload = {
            "session_id": "session-1",
            "turn_id": "turn-1",
            "tool_use_id": "call-2",
            "tool_name": "mcp__ledger__query",
            "tool_input": {"projection": ["state"]},
            "tool_response": secret,
            "_switchboard_host": "claude",
        }
        with mock.patch.object(routing_gate, "CONTEXT_INGRESS_MAX_CHARS", 100):
            result = routing_gate.post_tool_use(payload)

        output = result["hookSpecificOutput"]
        self.assertEqual(output["hookEventName"], "PostToolUse")
        self.assertIn("updatedToolOutput", output)
        self.assertNotIn(secret, json.dumps(result))
        self.assertEqual(len(list(self.evidence_dir.glob("*.json"))), 1)

    def test_mcp_response_at_or_below_ingress_cap_is_unchanged(self):
        payload = {
            "session_id": "session-1",
            "tool_name": "mcp__ledger__query",
            "tool_input": {"projection": ["state"]},
            "tool_response": "short result",
            "_switchboard_host": "codex",
        }
        with mock.patch.object(routing_gate, "CONTEXT_INGRESS_MAX_CHARS", 100):
            self.assertEqual(routing_gate.post_tool_use(payload), {})
        self.assertFalse(self.evidence_dir.exists())

    def test_evidence_storage_failure_preserves_original_tool_result(self):
        payload = {
            "session_id": "session-1",
            "tool_name": "mcp__ledger__query",
            "tool_input": {"projection": ["state"]},
            "tool_response": "x" * 200,
            "_switchboard_host": "codex",
        }
        with mock.patch.object(
            routing_gate, "CONTEXT_INGRESS_MAX_CHARS", 100
        ), mock.patch.object(routing_gate, "_store_context_evidence", return_value=None):
            self.assertEqual(routing_gate.post_tool_use(payload), {})

    def test_mutation_classification(self):
        positives = [
            ("Edit", {}),
            ("Bash", {"command": "npm install"}),
            ("Bash", {"command": "ssh box systemctl restart nginx"}),
            ("PowerShell", {"command": "Set-Content file.txt value"}),
        ]
        for tool, tool_input in positives:
            with self.subTest(tool=tool, tool_input=tool_input):
                self.assertTrue(routing_gate._is_mutating(tool, tool_input))
        negatives = [
            ("Read", {"path": "x"}),
            ("Bash", {"command": "git status"}),
            ("Bash", {"command": "ssh box cat /etc/nginx/nginx.conf"}),
        ]
        for tool, tool_input in negatives:
            with self.subTest(tool=tool, tool_input=tool_input):
                self.assertFalse(routing_gate._is_mutating(tool, tool_input))

    def test_hook_merge_preserves_unrelated_entry(self):
        existing = [{"type": "command", "command": "shutdown-if-armed.ps1"}]
        merged = routing_gate.merge_hook_entry(existing, "agent-switchboard routing-hook Stop")
        self.assertEqual(merged[0], existing[0])
        self.assertEqual(len(merged), 2)
        merged_again = routing_gate.merge_hook_entry(merged, "agent-switchboard routing-hook Stop")
        self.assertEqual(merged_again, merged)
        self.assertEqual(routing_gate.remove_owned_hook_entries(merged), existing)

        exec_form = {
            "type": "command",
            "command": r"C:\Agent Switchboard\agent-switchboard.exe",
            "args": ["routing-hook", "Stop", "agent-switchboard", "claude"],
        }
        self.assertTrue(routing_gate.is_owned_hook_entry(exec_form))
        self.assertEqual(
            routing_gate.remove_owned_hook_entries([existing[0], exec_form]), existing
        )

    def test_cli_always_emits_json_on_bad_input(self):
        with mock.patch("sys.stdin.read", return_value="not-json"), mock.patch(
            "sys.stdout.write"
        ) as write:
            self.assertEqual(routing_gate.main(["UnknownEvent"]), 0)
        json.loads(write.call_args.args[0])

    def test_normalize_tool_name_canonicalizes_server_segment_only(self):
        self.assertEqual(
            routing_gate.normalize_tool_name(
                "mcp__agent-switchboard__route_agent_task"
            ),
            "mcp__agent_switchboard__route_agent_task",
        )
        # A hyphen in the TOOL segment survives -- only the server segment is
        # canonicalized, never a global hyphen/underscore replacement.
        self.assertEqual(
            routing_gate.normalize_tool_name("mcp__market-data__get-quote"),
            "mcp__market_data__get-quote",
        )
        self.assertEqual(routing_gate.normalize_tool_name("Read"), "read")
        self.assertEqual(routing_gate.normalize_tool_name("PowerShell"), "powershell")
        # Total: never raises on missing/extra `__` separators.
        self.assertEqual(routing_gate.normalize_tool_name("mcp__onlyserver"), "mcp__onlyserver")
        self.assertEqual(routing_gate.normalize_tool_name("mcp__"), "mcp__")
        self.assertEqual(routing_gate.normalize_tool_name(""), "")
        self.assertEqual(routing_gate.normalize_tool_name(None), "")
        self.assertEqual(
            routing_gate.normalize_tool_name("mcp__srv__tool__with__dunders"),
            "mcp__srv__tool__with__dunders",
        )

    def test_hyphenated_switchboard_control_is_exempt(self):
        with mock.patch.object(routing_gate, "DIRECT_LABOUR_LIMIT", 1):
            hyphenated = self.pre_payload(
                "hyphen-control", tool_name="mcp__agent-switchboard__consult_codex"
            )
            underscore = self.pre_payload(
                "underscore-control", tool_name="mcp__agent_switchboard__consult_codex"
            )
            self.assertEqual(routing_gate.pre_tool_use(hyphenated), {})
            self.assertEqual(routing_gate.pre_tool_use(underscore), {})
        self.assertIsNone(
            routing_gate._direct_labour_category(
                "mcp__agent-switchboard__consult_codex", {}
            )
        )
        self.assertIsNone(
            routing_gate._direct_labour_category(
                "mcp__agent_switchboard__consult_codex", {}
            )
        )
        # Neither spelling consumed any direct-labour allowance.
        self.assertNotIn("direct_labour_count", routing_gate._read_state("session-1"))

    def test_powershell_classified_as_shell_labour(self):
        category = routing_gate._direct_labour_category(
            "PowerShell", {"command": "Get-ChildItem"}
        )
        self.assertIsNotNone(category)
        self.assertFalse(
            routing_gate._is_mutating("PowerShell", {"command": "Get-ChildItem"})
        )
        self.assertTrue(
            routing_gate._is_mutating(
                "PowerShell", {"command": "Set-Content file.txt value"}
            )
        )

    def test_gate_decision_log_records_no_arguments(self):
        secret = "".join(("FAKE_TEST_SECRET_", "0" * 32))
        payload = self.pre_payload(
            "secret-call", tool_name="Read", host="claude"
        )
        payload["tool_input"] = {"path": "source.py", "command": secret}
        routing_gate.pre_tool_use(payload)

        log_path = routing_gate.STATE_DIR / "session-1.log.jsonl"
        self.assertTrue(log_path.exists())
        content = log_path.read_text(encoding="utf-8")
        lines = [line for line in content.splitlines() if line.strip()]
        self.assertGreaterEqual(len(lines), 1)
        self.assertNotIn(secret, content)
        record = json.loads(lines[0])
        self.assertIn("decision", record)
        self.assertIn("tool", record)
        self.assertIn("category", record)

    def test_routing_report_cli_runs_on_empty_session(self):
        with mock.patch("sys.stdout.write") as write:
            result = routing_gate.routing_report_cli(["--session", "no-such-session"])
        self.assertEqual(result, 0)
        self.assertTrue(write.called)

    def test_routing_report_cli_last_n_runs_without_raising(self):
        with mock.patch("sys.stdout.write"):
            self.assertEqual(routing_gate.routing_report_cli(["--last", "3"]), 0)
            self.assertEqual(routing_gate.routing_report_cli([]), 0)

    def test_routing_report_uses_current_env_not_newer_unrelated_state(self):
        routing_gate._write_state("current-session", {"direct_labour_count": 7})
        routing_gate._write_state("unrelated-smoke", {"direct_labour_count": 99})
        unrelated = routing_gate._session_path("unrelated-smoke")
        os.utime(unrelated, None)
        with mock.patch.dict(os.environ, {"CODEX_SESSION_ID": "current-session", "CODEX_THREAD_ID": ""}, clear=False), \
             mock.patch("sys.stdout.write") as write:
            self.assertEqual(routing_gate.routing_report_cli([]), 0)
        report = "".join(str(call.args[0]) for call in write.call_args_list)
        self.assertIn("Routing report: current-session", report)
        self.assertNotIn("unrelated-smoke", report)

    def test_routing_report_explicit_session_wins_over_current_env(self):
        routing_gate._write_state("requested", {"direct_labour_count": 1})
        with mock.patch.dict(os.environ, {"CODEX_SESSION_ID": "different-current"}, clear=False), \
             mock.patch("sys.stdout.write") as write:
            self.assertEqual(routing_gate.routing_report_cli(["--session", "requested"]), 0)
        self.assertIn("Routing report: requested", "".join(str(c.args[0]) for c in write.call_args_list))

    def test_routing_report_accepts_matching_current_ids_and_empty_session(self):
        with mock.patch.dict(
            os.environ,
            {"CODEX_SESSION_ID": "new-session", "CODEX_THREAD_ID": "new-session"},
            clear=False,
        ), mock.patch("sys.stdout.write") as write:
            self.assertEqual(routing_gate.routing_report_cli([]), 0)
        report = "".join(str(c.args[0]) for c in write.call_args_list)
        self.assertIn("Routing report: new-session", report)
        self.assertIn("Direct labour: 0", report)

    def test_routing_report_last_explicitly_selects_historical_state(self):
        routing_gate._write_state("historical", {"direct_labour_count": 2})
        with mock.patch.dict(os.environ, {}, clear=True), mock.patch("sys.stdout.write") as write:
            self.assertEqual(routing_gate.routing_report_cli(["--last", "1"]), 0)
        self.assertIn("Routing report: historical", "".join(str(c.args[0]) for c in write.call_args_list))

    def test_routing_report_reports_missing_or_conflicting_current_identity(self):
        with mock.patch.dict(os.environ, {}, clear=True), mock.patch("sys.stdout.write") as write:
            self.assertEqual(routing_gate.routing_report_cli([]), 0)
        self.assertIn("no current session identity", "".join(str(c.args[0]) for c in write.call_args_list))
        with mock.patch.dict(os.environ, {"CODEX_SESSION_ID": "a", "CODEX_THREAD_ID": "b"}, clear=True), \
             mock.patch("sys.stdout.write") as write:
            self.assertEqual(routing_gate.routing_report_cli([]), 0)
        self.assertIn("conflicting current session identities", "".join(str(c.args[0]) for c in write.call_args_list))

    def test_direct_labour_limit_default_is_four(self):
        self.assertEqual(routing_gate.DIRECT_LABOUR_LIMIT_DEFAULT, 4)

    def test_policy_is_relaxed_flags_weaker_config(self):
        # policy_is_relaxed() is the "no silent disable" property: it flags a
        # weaker-than-shipped configuration (env override above the default, or
        # warn mode) rather than effective_direct_labour_limit() silently
        # clamping it -- the owner-set value is honoured, but loudly.
        with mock.patch.object(routing_gate, "DIRECT_LABOUR_LIMIT", routing_gate.DIRECT_LABOUR_LIMIT_DEFAULT):
            with mock.patch.dict("os.environ", {routing_gate.GATE_MODE_ENV: "enforce"}):
                self.assertFalse(routing_gate.policy_is_relaxed())
        with mock.patch.object(routing_gate, "DIRECT_LABOUR_LIMIT", routing_gate.DIRECT_LABOUR_LIMIT_DEFAULT + 1):
            with mock.patch.dict("os.environ", {routing_gate.GATE_MODE_ENV: "enforce"}):
                self.assertTrue(routing_gate.policy_is_relaxed())
        with mock.patch.object(routing_gate, "DIRECT_LABOUR_LIMIT", routing_gate.DIRECT_LABOUR_LIMIT_DEFAULT):
            with mock.patch.dict("os.environ", {routing_gate.GATE_MODE_ENV: "warn"}):
                self.assertTrue(routing_gate.policy_is_relaxed())

    def test_warn_mode_allows_but_logs(self):
        with mock.patch.object(routing_gate, "DIRECT_LABOUR_LIMIT", 2), mock.patch.dict(
            "os.environ", {routing_gate.GATE_MODE_ENV: "warn"}
        ):
            self.assertEqual(routing_gate.pre_tool_use(self.pre_payload("warn-1")), {})
            self.assertEqual(routing_gate.pre_tool_use(self.pre_payload("warn-2")), {})
            # Past the allowance: warn mode still allows the call...
            self.assertEqual(routing_gate.pre_tool_use(self.pre_payload("warn-3")), {})
        log_path = routing_gate.STATE_DIR / "session-1.log.jsonl"
        entries = [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines()]
        warn_entries = [e for e in entries if e.get("decision") == "warn"]
        self.assertTrue(warn_entries, "expected a 'warn' decision to be logged")
        self.assertTrue(any(e.get("would_deny") for e in warn_entries))

    def _seed_ledger(self, request_id: str) -> None:
        conn = sqlite3.connect(self.db_path)
        try:
            conn.execute("CREATE TABLE consultations (request_id TEXT)")
            conn.execute("INSERT INTO consultations (request_id) VALUES (?)", (request_id,))
            conn.commit()
        finally:
            conn.close()

    def _dispatch_response_payload(self, tool_use_id: str, receipt: str, outcome: str, work_package: str):
        return {
            "session_id": "session-1",
            "tool_use_id": tool_use_id,
            "tool_name": routing_gate.CREDITABLE_DISPATCH_TOOL,
            "tool_input": {"target_agent": "antigravity", "surface": "cli"},
            "tool_response": {
                "content": [
                    {
                        "type": "text",
                        "text": json.dumps(
                            {
                                "receipt": receipt,
                                "outcome": outcome,
                                "work_package_id": work_package,
                            }
                        ),
                    }
                ]
            },
            "_switchboard_host": "claude",
        }

    def test_credit_granted_for_completed_verified_receipt(self):
        request_id = str(uuid.uuid4())
        self._seed_ledger(request_id)
        receipt = f"broker:{request_id}"

        with mock.patch.object(routing_gate, "DIRECT_LABOUR_LIMIT", 2):
            self.assertEqual(routing_gate.pre_tool_use(self.pre_payload("credit-1")), {})
            self.assertEqual(routing_gate.pre_tool_use(self.pre_payload("credit-2")), {})
            denied = routing_gate.pre_tool_use(self.pre_payload("credit-3"))
            self.assertEqual(denied["hookSpecificOutput"]["permissionDecision"], "deny")

            credit_result = routing_gate.post_tool_use(
                self._dispatch_response_payload("dispatch-1", receipt, "completed_verified", "WP-X")
            )
            self.assertIn(
                receipt,
                credit_result["hookSpecificOutput"]["additionalContext"],
            )

            allowed = routing_gate.pre_tool_use(self.pre_payload("credit-4"))
            self.assertEqual(allowed, {})

    def test_credit_granted_for_completed_with_gaps_receipt(self):
        request_id = str(uuid.uuid4())
        self._seed_ledger(request_id)
        receipt = f"broker:{request_id}"

        with mock.patch.object(routing_gate, "DIRECT_LABOUR_LIMIT", 1):
            self.assertEqual(routing_gate.pre_tool_use(self.pre_payload("gap-1")), {})
            denied = routing_gate.pre_tool_use(self.pre_payload("gap-2"))
            self.assertEqual(denied["hookSpecificOutput"]["permissionDecision"], "deny")
            credit_result = routing_gate.post_tool_use(
                self._dispatch_response_payload("dispatch-gap", receipt, "completed_with_gaps", "WP-X")
            )
            self.assertIn(receipt, credit_result["hookSpecificOutput"]["additionalContext"])
            self.assertEqual(routing_gate.pre_tool_use(self.pre_payload("gap-3")), {})

    def test_credit_is_single_use(self):
        request_id = str(uuid.uuid4())
        self._seed_ledger(request_id)
        receipt = f"broker:{request_id}"

        with mock.patch.object(routing_gate, "DIRECT_LABOUR_LIMIT", 1):
            self.assertEqual(routing_gate.pre_tool_use(self.pre_payload("su-1")), {})
            routing_gate.post_tool_use(
                self._dispatch_response_payload("dispatch-2", receipt, "completed_verified", "WP-X")
            )
            self.assertEqual(routing_gate.pre_tool_use(self.pre_payload("su-2")), {})

            # Replaying the same receipt a second time buys nothing: no fresh
            # "Routing credit" grant (a checkpoint nudge may still appear).
            replay = routing_gate.post_tool_use(
                self._dispatch_response_payload("dispatch-3", receipt, "completed_verified", "WP-X")
            )
            self.assertNotIn("Routing credit", json.dumps(replay))

            denied = routing_gate.pre_tool_use(self.pre_payload("su-3"))
            self.assertEqual(denied["hookSpecificOutput"]["permissionDecision"], "deny")

    def test_neutralize_quoted_separators(self):
        pipe = chr(124)
        # Separator INSIDE quotes becomes a space; quotes and surrounding
        # characters survive.
        self.assertEqual(
            routing_gate._neutralize_quoted_separators(f'"foo{pipe}agy models"'),
            '"foo agy models"',
        )
        # Separators OUTSIDE quotes are left untouched -- real pipe detection
        # depends on this.
        self.assertEqual(
            routing_gate._neutralize_quoted_separators(f"ls {pipe} agy --print x"),
            f"ls {pipe} agy --print x",
        )
        # Both double and single quoting are handled.
        self.assertEqual(
            routing_gate._neutralize_quoted_separators(f"'a{pipe}b&c;d'"),
            "'a b c d'",
        )
        self.assertEqual(
            routing_gate._neutralize_quoted_separators(f'"a{pipe}b&c;d"'),
            '"a b c d"',
        )
        # An unterminated quote does not raise, and still neutralizes the
        # separator inside the open quote.
        self.assertEqual(
            routing_gate._neutralize_quoted_separators(f'"unterminated{pipe}tail'),
            '"unterminated tail',
        )

    def test_quoted_separators_are_not_false_positive_agy_invocations(self):
        pipe = chr(124)
        allowed = (
            ("PowerShell", f'Select-String -Pattern "a{pipe}agy models" f.log'),
            ("Bash", f'grep -n "x{pipe}agy" file'),
            ("Bash", "python explain.py --example 'agy --print task'"),
            ("PowerShell", r"Write-Output C:\docs\agy-notes.md"),
            ("PowerShell", r"Test-Path C:\tools\agy.exe"),
        )
        for tool_name, command in allowed:
            with self.subTest(tool=tool_name, command=command):
                self.assertFalse(
                    routing_gate._is_direct_agy_shell_invocation(
                        tool_name, {"command": command}
                    )
                )

    def test_quoted_separators_still_deny_real_direct_invocations(self):
        pipe = chr(124)
        denied = (
            ("Bash", "agy --print hello"),
            ("Bash", f"ls {pipe} agy --print x"),
            ("Bash", "cat f && agy models"),
            ("Bash", '"C:\\tools\\agy.exe" --print x'),
            ("PowerShell", "Start-Process agy -ArgumentList '--print'"),
            ("PowerShell", r"C:\Users\x\agy.exe --print y"),
        )
        for tool_name, command in denied:
            with self.subTest(tool=tool_name, command=command):
                self.assertTrue(
                    routing_gate._is_direct_agy_shell_invocation(
                        tool_name, {"command": command}
                    )
                )

    def test_extract_dispatch_result_matrix(self):
        # Locks in the shape matrix that used to silently return None for the
        # real host shapes (bare list of content blocks, list of raw strings,
        # bare JSON string, content-as-string) -- see routing_gate.py
        # _extract_dispatch_result. Each parseable shape must yield a dict
        # whose receipt matches; each non-dispatch payload must yield None
        # without raising.
        result = {
            "receipt": f"broker:{uuid.uuid4()}",
            "outcome": "completed_verified",
            "work_package_id": "WP-SHAPE",
        }
        text = json.dumps(result)

        must_parse = {
            "bare result object": result,
            "content list of text blocks": {"content": [{"type": "text", "text": text}]},
            "bare list of content blocks": [{"type": "text", "text": text}],
            "list of raw strings": [text],
            "bare JSON string": text,
            "content as a string": {"content": text},
        }
        for label, shape in must_parse.items():
            with self.subTest(shape=label):
                parsed = routing_gate._extract_dispatch_result({"tool_response": shape})
                self.assertIsInstance(parsed, dict, f"{label} did not parse to a dict")
                self.assertEqual(parsed.get("receipt"), result["receipt"], label)

        must_be_none = {
            "missing tool_response": None,
            "plain int": 5,
            "plain non-JSON text": "hello",
            "empty list": [],
        }
        for label, shape in must_be_none.items():
            with self.subTest(shape=label):
                parsed = routing_gate._extract_dispatch_result({"tool_response": shape})
                self.assertIsNone(parsed, f"{label} should not have parsed")

    def test_credit_granted_from_bare_list_of_content_blocks(self):
        # This is the shape that was previously unparseable in production:
        # tool_response as a bare list of content blocks (no wrapping dict).
        request_id = str(uuid.uuid4())
        self._seed_ledger(request_id)
        receipt = f"broker:{request_id}"
        text = json.dumps(
            {"receipt": receipt, "outcome": "completed_verified", "work_package_id": "WP-BARE-LIST"}
        )
        payload = {
            "session_id": "session-1",
            "tool_use_id": "dispatch-bare-list",
            "tool_name": routing_gate.CREDITABLE_DISPATCH_TOOL,
            "tool_input": {"target_agent": "antigravity", "surface": "cli"},
            "tool_response": [{"type": "text", "text": text}],
            "_switchboard_host": "claude",
        }

        with mock.patch.object(routing_gate, "DIRECT_LABOUR_LIMIT", 1):
            self.assertEqual(routing_gate.pre_tool_use(self.pre_payload("bl-1")), {})
            denied = routing_gate.pre_tool_use(self.pre_payload("bl-2"))
            self.assertEqual(denied["hookSpecificOutput"]["permissionDecision"], "deny")

            credit_result = routing_gate.post_tool_use(payload)
            self.assertIn(
                receipt, credit_result["hookSpecificOutput"]["additionalContext"]
            )

            allowed = routing_gate.pre_tool_use(self.pre_payload("bl-3"))
            self.assertEqual(allowed, {})

    def test_no_credit_is_logged_for_unparseable_dispatch_response(self):
        payload = {
            "session_id": "session-1",
            "tool_use_id": "dispatch-unparseable",
            "tool_name": routing_gate.CREDITABLE_DISPATCH_TOOL,
            "tool_input": {"target_agent": "antigravity", "surface": "cli"},
            "tool_response": "hello",
            "_switchboard_host": "claude",
        }
        result = routing_gate.post_tool_use(payload)
        self.assertNotIn("Routing credit", json.dumps(result))

        entries = self._read_log_entries()
        no_credit_entries = [e for e in entries if e.get("decision") == "no-credit"]
        self.assertEqual(len(no_credit_entries), 1)
        entry = no_credit_entries[0]
        self.assertIn("parseable", entry.get("reason", ""))
        self.assertEqual(entry.get("response_type"), "str")

    def test_credit_requires_ledger_row(self):
        # Well-formed receipt (valid UUID shape) but never written to the ledger:
        # _receipt_resolves() must fail closed and grant no credit.
        forged_receipt = f"broker:{uuid.uuid4()}"
        conn = sqlite3.connect(self.db_path)
        try:
            conn.execute("CREATE TABLE consultations (request_id TEXT)")
            conn.commit()
        finally:
            conn.close()

        with mock.patch.object(routing_gate, "DIRECT_LABOUR_LIMIT", 1):
            self.assertEqual(routing_gate.pre_tool_use(self.pre_payload("nl-1")), {})
            result = routing_gate.post_tool_use(
                self._dispatch_response_payload("dispatch-4", forged_receipt, "completed_verified", "WP-X")
            )
            self.assertNotIn("Routing credit", json.dumps(result))

            denied = routing_gate.pre_tool_use(self.pre_payload("nl-2"))
            self.assertEqual(denied["hookSpecificOutput"]["permissionDecision"], "deny")

    # -- WP-AUDIT-MODE-TESTS: on-demand default vs. require, and the ledger --

    def test_stop_is_silent_in_on_demand_mode(self):
        routing_gate.mark_mutated("session-1")
        with mock.patch.dict(os.environ, clear=False):
            os.environ.pop(routing_gate.AUDIT_MODE_ENV, None)
            self.assertEqual(routing_gate.audit_mode(), "on-demand")
            result = routing_gate.stop(self.payload("implementation complete, no audit here"))
        self.assertEqual(result, {})

    def test_stop_records_turn_in_on_demand_mode(self):
        routing_gate.mark_mutated("session-1")
        with mock.patch.dict(os.environ, clear=False):
            os.environ.pop(routing_gate.AUDIT_MODE_ENV, None)
            routing_gate.stop(self.payload("implementation complete, no audit here"))

        log_path = routing_gate.STATE_DIR / "session-1.log.jsonl"
        self.assertTrue(log_path.exists())
        records = [
            json.loads(line)
            for line in log_path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        stop_records = [r for r in records if r.get("event") == "Stop"]
        self.assertTrue(stop_records, "expected a Stop entry in the decision log")
        self.assertEqual(stop_records[-1].get("decision"), "recorded")

    def test_require_mode_still_blocks_missing_audit(self):
        routing_gate.mark_mutated("session-1")
        with mock.patch.object(
            routing_gate, "_ledger_reachable", return_value=True
        ), mock.patch.dict(os.environ, {routing_gate.AUDIT_MODE_ENV: "require"}):
            self.assertEqual(routing_gate.audit_mode(), "require")
            result = routing_gate.stop(self.payload("implementation complete, no audit here"))
        self.assertEqual(result.get("decision"), "block")
        self.assertIn("Routing audit", result.get("reason", ""))

    def test_override_and_native_start_are_logged(self):
        ok = routing_gate.register_brain_override(
            "session-1", "WP-LOGTEST", "coordination costs more than this tiny edit"
        )
        self.assertTrue(ok)
        routing_gate.subagent_start(
            {
                "session_id": "session-1",
                "turn_id": "turn-1",
                "agent_id": "agent-logtest-1",
                "agent_type": "worker",
                "model": "gpt-5.6-terra",
            }
        )

        log_path = routing_gate.STATE_DIR / "session-1.log.jsonl"
        records = [
            json.loads(line)
            for line in log_path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]

        override_records = [r for r in records if r.get("decision") == "override"]
        self.assertTrue(override_records)
        self.assertEqual(override_records[-1].get("work_package_id"), "WP-LOGTEST")

        native_start_records = [r for r in records if r.get("decision") == "native-start"]
        self.assertTrue(native_start_records)
        self.assertEqual(native_start_records[-1].get("agent_id"), "agent-logtest-1")

    def test_native_completion_is_logged_once_and_projected_once(self):
        payload = {
            "session_id": "session-1", "turn_id": "turn-1", "agent_id": "agent-1083",
            "agent_type": "worker", "model": "gpt-5.6-terra",
        }
        routing_gate.subagent_start(payload)
        routing_gate.subagent_stop(payload)
        routing_gate.subagent_stop(payload)
        records = routing_gate._read_session_log(routing_gate._session_log_path("session-1"))
        self.assertEqual(sum(r.get("decision") == "native-start" for r in records), 1)
        self.assertEqual(sum(r.get("decision") == "native-complete" for r in records), 1)
        table = routing_gate._format_routing_audit_table("session-1", records)
        self.assertEqual(table.count("native:agent-1083"), 1)
        self.assertEqual(table.count("native-complete:agent-1083"), 1)

    def test_audit_table_renders_from_log(self):
        log_records = [
            {
                "event": "Override",
                "decision": "override",
                "work_package_id": "WP1",
                "reason": "retained for architecture risk",
            },
            {
                "event": "SubagentStart",
                "decision": "native-start",
                "agent_id": "agent-worker-1",
                "agent_type": "worker",
                "model": "gpt-5.6-terra",
            },
            {
                "event": "PostToolUse",
                "decision": "credit",
                "work_package_id": "WP2",
                "receipt": "broker:e53e5d2b-dcb7-4e2d-8c03-20009a336399",
            },
            {"event": "PreToolUse", "decision": "allow", "category": "reads"},
            {"event": "PreToolUse", "decision": "reserve", "category": "searches"},
            {"event": "PreToolUse", "decision": "warn", "category": "evidence"},
            # A denied call is not performed labour and must not be counted.
            {"event": "PreToolUse", "decision": "deny", "category": "reads"},
        ]

        table = routing_gate._format_routing_audit_table("label-x", log_records)

        self.assertIn("packages: 3", table)
        self.assertIn("override: brain - WP1: retained for architecture risk", table)
        self.assertIn("native:agent-worker-1", table)
        self.assertIn("broker:e53e5d2b-dcb7-4e2d-8c03-20009a336399", table)
        self.assertIn(
            "direct-brain-labour: reads=1 | searches=1 | evidence=1 | "
            "tests=0 | docs=0 | other=0",
            table,
        )

    def test_audit_table_keeps_flash_rejection_and_native_handoff_together(self):
        table = routing_gate._format_routing_audit_table(
            "session-1",
            [{
                "event": "PostToolUse",
                "tool": "mcp__agent_switchboard__route_agent_task",
                "decision": "no-credit",
                "work_package_id": "WP-REJECTED",
                "receipt": "broker:39128fa6-4d11-4edc-acc3-996021d474bd",
                "outcome": "rejected",
                "quarantine_path": "C:/broker/quarantine/WP-REJECTED",
                "native_handoff": {
                    "native": {"role": "explorer", "model": "gpt-5.6-luna"}
                },
            }],
        )
        self.assertEqual(table.count("| WP-REJECTED |"), 1)
        self.assertIn("switchboard -> native handoff", table)
        self.assertIn("outcome=rejected", table)
        self.assertIn("fallback=explorer:gpt-5.6-luna", table)

    def test_session_broker_events_merge_parent_and_terminal_exactly_once(self):
        conn = sqlite3.connect(self.db_path)
        try:
            conn.execute(
                """
                CREATE TABLE agent_events (
                    id INTEGER PRIMARY KEY, event_type TEXT, summary TEXT,
                    details TEXT, created_at TEXT
                )
                """
            )
            initial = {
                "session_id": "session-1",
                "work_package_id": "WP-ARCH",
                "status": "pending",
                "targets": [{"target": "claude", "resolved_model": "fable", "status": "pending"}],
                "handoff_notices": [],
            }
            terminal = {
                "session_id": "session-1",
                "parent_ledger_ref": "event:1083",
                "work_package_id": "WP-ARCH",
                "terminal_overall_status": "unavailable",
                "handoff_notices": ["Claude Fable was unavailable (HTTP 403)."],
            }
            unrelated = {**initial, "session_id": "session-10", "work_package_id": "WRONG"}
            conn.executemany(
                "INSERT INTO agent_events VALUES (?, ?, ?, ?, ?)",
                [
                    (1083, "flagship_consultation", "WP-ARCH: pending", json.dumps(initial), "now"),
                    (1085, "flagship_consultation_terminal", "WP-ARCH: unavailable", json.dumps(terminal), "later"),
                    (1086, "flagship_consultation", "WRONG: pending", json.dumps(unrelated), "later"),
                ],
            )
            conn.commit()
        finally:
            conn.close()
        events = routing_gate._read_session_broker_events("session-1")
        self.assertEqual([event["id"] for event in events], [1083, 1085])
        table = routing_gate._format_routing_audit_table("session-1", [], events)
        self.assertEqual(table.count("| WP-ARCH |"), 1)
        self.assertNotIn("WRONG", table)
        self.assertIn("event:1083", table)
        self.assertIn("terminal=event:1085", table)
        self.assertIn("HTTP 403", table)

    # -- WP-AVL-I1: Claude availability reset and session circuit breaker semantics --

    def test_marker_dict_stored_with_until_from_clock_reset(self):
        fixed_now = datetime(2026, 10, 7, 12, 0, 0, tzinfo=timezone.utc).timestamp()
        with mock.patch("time.time", return_value=fixed_now):
            payload = self.claude_post_payload(
                {"status": "error", "error": "Quota limit reached; resets at 15:30 UTC"},
                session_id="session-until",
                tool_input={"target_model": "fable"},
            )
            routing_gate.post_tool_use(payload)
        marker = routing_gate._read_state("session-until").get("claude_unavailable")
        self.assertIsInstance(marker, dict)
        self.assertEqual(marker.get("kind"), "quota")
        self.assertEqual(marker.get("model"), "fable")
        self.assertEqual(marker.get("since"), fixed_now)
        expected_until = datetime(2026, 10, 7, 15, 30, 0, tzinfo=timezone.utc).timestamp()
        self.assertEqual(marker.get("until"), expected_until)

    def test_deny_while_active_for_matching_model(self):
        fixed_now = 1000.0
        with mock.patch("time.time", return_value=fixed_now):
            routing_gate._write_state("session-match", {
                "claude_unavailable": {
                    "kind": "quota",
                    "model": "opus",
                    "since": fixed_now,
                    "until": fixed_now + 1800.0,
                }
            })
            # Exact match
            req1 = self.pre_payload("call-exact", tool_name="mcp__agent_switchboard__consult_claude")
            req1["session_id"] = "session-match"
            req1["tool_input"] = {"target_model": "opus"}
            denied1 = routing_gate.pre_tool_use(req1)
            self.assertEqual(denied1.get("hookSpecificOutput", {}).get("permissionDecision"), "deny")
            # Substring/normalized match (e.g. 'claude-opus-5-5')
            req2 = self.pre_payload("call-sub", tool_name="mcp__agent_switchboard__route_agent_task")
            req2["session_id"] = "session-match"
            req2["tool_input"] = {"target_agent": "claude", "target_model": "claude-opus-5-5"}
            denied2 = routing_gate.pre_tool_use(req2)
            self.assertEqual(denied2.get("hookSpecificOutput", {}).get("permissionDecision"), "deny")
            self.assertIn("automatic routing skips it until", denied2["hookSpecificOutput"]["permissionDecisionReason"])

    def test_allow_for_non_matching_model(self):
        fixed_now = 1000.0
        with mock.patch("time.time", return_value=fixed_now):
            routing_gate._write_state("session-nonmatch", {
                "claude_unavailable": {
                    "kind": "quota",
                    "model": "opus",
                    "since": fixed_now,
                    "until": fixed_now + 1800.0,
                }
            })
            # Call for fable should be allowed
            req = self.pre_payload("call-diff", tool_name="mcp__agent_switchboard__consult_claude")
            req["session_id"] = "session-nonmatch"
            req["tool_input"] = {"target_model": "fable"}
            self.assertEqual(routing_gate.pre_tool_use(req), {})

    def test_allow_after_until_monkeypatch_time(self):
        start_now = 1000.0
        routing_gate._write_state("session-expiry", {
            "claude_unavailable": {
                "kind": "quota",
                "model": "fable",
                "since": start_now,
                "until": start_now + 500.0,
            }
        })
        req = self.pre_payload("call-exp", tool_name="mcp__agent_switchboard__consult_claude")
        req["session_id"] = "session-expiry"
        req["tool_input"] = {"target_model": "fable"}

        # While active (< until): denied
        with mock.patch("time.time", return_value=start_now + 100.0):
            self.assertEqual(
                routing_gate.pre_tool_use(req).get("hookSpecificOutput", {}).get("permissionDecision"),
                "deny",
            )

        # After until: allowed
        with mock.patch("time.time", return_value=start_now + 600.0):
            self.assertEqual(routing_gate.pre_tool_use(req), {})

    def test_expired_marker_removed_on_user_prompt_submit_with_one_time_notice(self):
        start_now = 1000.0
        until_time = start_now + 500.0
        routing_gate._write_state("session-notice", {
            "claude_unavailable": {
                "kind": "quota",
                "model": "fable",
                "since": start_now,
                "until": until_time,
            }
        })
        # Past until: marker is removed and one-time notice injected
        with mock.patch("time.time", return_value=until_time + 100.0):
            res1 = routing_gate.user_prompt_submit({"session_id": "session-notice", "prompt": "Hello"})
            ctx1 = res1.get("hookSpecificOutput", {}).get("additionalContext", "")
            self.assertIn("Claude availability window has passed", ctx1)
            self.assertIn("the normal hierarchy applies again", ctx1)
            self.assertNotIn("claude_unavailable", routing_gate._read_state("session-notice"))

            # Next UserPromptSubmit does not repeat the notice
            res2 = routing_gate.user_prompt_submit({"session_id": "session-notice", "prompt": "Next turn"})
            ctx2 = res2.get("hookSpecificOutput", {}).get("additionalContext", "")
            self.assertNotIn("Claude availability window has passed", ctx2)

    def test_explicit_user_request_clears_active_marker_and_injects_try_now(self):
        fixed_now = 1000.0
        with mock.patch("time.time", return_value=fixed_now):
            routing_gate._write_state("session-override", {
                "claude_unavailable": {
                    "kind": "quota",
                    "model": "opus",
                    "since": fixed_now,
                    "until": fixed_now + 3600.0,
                }
            })
            # "update CLAUDE.md" does not clear the active marker
            res_md = routing_gate.user_prompt_submit({
                "session_id": "session-override",
                "prompt": "update CLAUDE.md",
            })
            ctx_md = res_md.get("hookSpecificOutput", {}).get("additionalContext", "")
            self.assertNotIn("The user explicitly asked for Claude", ctx_md)
            self.assertIn("claude_unavailable", routing_gate._read_state("session-override"))

            # "please use opus 5.5 for this" DOES clear the active marker and injects try-now text
            res_clear = routing_gate.user_prompt_submit({
                "session_id": "session-override",
                "prompt": "please use opus 5.5 for this",
            })
            ctx_clear = res_clear.get("hookSpecificOutput", {}).get("additionalContext", "")
            self.assertIn("The user explicitly asked for Claude: attempt it now", ctx_clear)
            self.assertIn("is not proof it is unavailable now", ctx_clear)
            self.assertNotIn("claude_unavailable", routing_gate._read_state("session-override"))

    def test_legacy_string_marker_is_inactive_and_cleared_with_notice(self):
        routing_gate._write_state("session-legacy", {
            "claude_unavailable": "quota",
        })
        self.assertIsNone(routing_gate.active_claude_unavailable_marker("session-legacy"))
        self.assertIsNone(routing_gate._claude_unavailable_reason("session-legacy"))

        # PreToolUse is NOT denied by legacy string marker
        req = self.pre_payload("call-legacy", tool_name="mcp__agent_switchboard__consult_claude")
        req["session_id"] = "session-legacy"
        req["tool_input"] = {"target_model": "fable"}
        self.assertEqual(routing_gate.pre_tool_use(req), {})

        # UserPromptSubmit clears legacy marker and injects notice
        res = routing_gate.user_prompt_submit({"session_id": "session-legacy", "prompt": "Check status"})
        ctx = res.get("hookSpecificOutput", {}).get("additionalContext", "")
        self.assertIn("Claude availability window has passed (earlier)", ctx)
        self.assertNotIn("claude_unavailable", routing_gate._read_state("session-legacy"))

    def test_five_hour_and_rate_limit_texts_classify_as_quota(self):
        quota_phrases = (
            "five-hour limit reached",
            "five_hour usage limit exceeded",
            "5-hour limit was reached",
            "5 hour limit reached",
            "weekly limit reached",
            "seven_day usage limit exceeded",
            "7-day limit hit",
            "rate limit exceeded",
            "rate_limit reached",
            "rate limit was hit",
            "rate limit rejected",
            "your limit was rejected",
        )
        for index, phrase in enumerate(quota_phrases):
            with self.subTest(phrase=phrase):
                payload = self.claude_post_payload(
                    {"status": "error", "error": f"Error: {phrase}"},
                    session_id=f"session-q-{index}",
                )
                self.assertEqual(routing_gate._claude_failure_reason(payload), "quota")

    def test_no_provider_text_appears_in_state_logs_or_context(self):
        secret = "SUPER_SECRET_INTERNAL_PROVIDER_DATA_12345"
        failure_msg = f"five-hour limit reached: {secret}"
        payload = self.claude_post_payload(
            {"status": "error", "error": failure_msg},
            session_id="session-secret",
            tool_input={"target_model": "fable"},
        )
        post_result = routing_gate.post_tool_use(payload)
        self.assertNotIn(secret, json.dumps(post_result))

        # Check state
        state = routing_gate._read_state("session-secret")
        self.assertNotIn(secret, json.dumps(state))

        # Check log
        log_text = routing_gate._session_log_path("session-secret").read_text(encoding="utf-8")
        self.assertNotIn(secret, log_text)

        # Check PreToolUse deny text
        retry = self.pre_payload("retry-secret", tool_name="mcp__agent_switchboard__consult_claude")
        retry["session_id"] = "session-secret"
        retry["tool_input"] = {"target_model": "fable"}
        pre_result = routing_gate.pre_tool_use(retry)
        self.assertNotIn(secret, json.dumps(pre_result))

        # Check UserPromptSubmit text
        prompt_result = routing_gate.user_prompt_submit({"session_id": "session-secret", "prompt": "what now?"})
        self.assertNotIn(secret, json.dumps(prompt_result))

    def test_mix_assigned_native_effort_claude_and_codex(self) -> None:
        session_id = "sess-gate-native-effort"
        with mock.patch.dict(os.environ, {routing_gate.NATIVE_FLASH_SKIP_ENV: "enforce"}):
            # 1. Mix assignment with native_effort='xhigh' recorded and survives reset_turn_state.
            receipt_eff = "mix:" + "a" * 32
            skip_eff = f"flash_skip: mix-assigned:{receipt_eff}"
            assigned_eff = {
                "status": "assigned_native",
                "outcome": "assigned_native",
                "work_package_id": "WP-EFF-1",
                "receipt": receipt_eff,
                "role": "workhorse",
                "native_role": "economy-worker",
                "native_effort": "xhigh",
                "flash_skip_line": skip_eff,
            }
            routing_gate.post_tool_use({
                "session_id": session_id,
                "tool_name": "mcp__agent_switchboard__route_agent_task",
                "tool_input": {"target_agent": "antigravity", "work_package_id": "WP-EFF-1"},
                "tool_response": json.dumps(assigned_eff),
            })
            st = routing_gate._read_state(session_id)
            self.assertEqual(st["mix_assignments"][receipt_eff]["native_effort"], "xhigh")
            routing_gate.reset_turn_state(session_id)
            self.assertEqual(
                routing_gate._read_state(session_id)["mix_assignments"][receipt_eff]["native_effort"],
                "xhigh",
            )

            # Missing effort on Claude Agent -> denied naming expected effort; receipt stays unconsumed.
            missing = routing_gate.pre_tool_use({
                "session_id": session_id,
                "tool_name": "Agent",
                "tool_use_id": "tu-eff-missing",
                "_switchboard_host": "claude",
                "tool_input": {
                    "subagent_type": "economy-worker",
                    "prompt": f"Implement\n{skip_eff}",
                },
            })
            self.assertEqual(missing["hookSpecificOutput"]["permissionDecision"], "deny")
            self.assertIn("xhigh", missing["hookSpecificOutput"]["permissionDecisionReason"])
            self.assertFalse(routing_gate._read_state(session_id)["mix_assignments"][receipt_eff]["consumed"])

            # Different effort on Claude Task -> denied naming expected effort.
            wrong = routing_gate.pre_tool_use({
                "session_id": session_id,
                "tool_name": "Task",
                "tool_use_id": "tu-eff-wrong",
                "_switchboard_host": "claude",
                "tool_input": {
                    "subagent_type": "economy-worker",
                    "effort": "medium",
                    "prompt": f"Implement\n{skip_eff}",
                },
            })
            self.assertEqual(wrong["hookSpecificOutput"]["permissionDecision"], "deny")
            self.assertIn("xhigh", wrong["hookSpecificOutput"]["permissionDecisionReason"])
            self.assertFalse(routing_gate._read_state(session_id)["mix_assignments"][receipt_eff]["consumed"])

            # Matching effort (case-insensitive) on Claude Agent -> allowed and consumes receipt.
            ok = routing_gate.pre_tool_use({
                "session_id": session_id,
                "tool_name": "Agent",
                "tool_use_id": "tu-eff-ok",
                "_switchboard_host": "claude",
                "tool_input": {
                    "subagent_type": "economy-worker",
                    "effort": "XHigh",
                    "prompt": f"Implement\n{skip_eff}",
                },
            })
            self.assertEqual(ok, {})
            self.assertTrue(routing_gate._read_state(session_id)["mix_assignments"][receipt_eff]["consumed"])

            # 2. Assignment WITHOUT native_effort is not effort-checked even if effort is passed or omitted.
            receipt_no_eff = "mix:" + "b" * 32
            skip_no_eff = f"flash_skip: mix-assigned:{receipt_no_eff}"
            assigned_no_eff = {
                "status": "assigned_native",
                "outcome": "assigned_native",
                "work_package_id": "WP-EFF-2",
                "receipt": receipt_no_eff,
                "role": "reader",
                "native_role": "Explore",
                "flash_skip_line": skip_no_eff,
            }
            routing_gate.post_tool_use({
                "session_id": session_id,
                "tool_name": "mcp__agent_switchboard__route_agent_task",
                "tool_input": {"target_agent": "antigravity", "work_package_id": "WP-EFF-2"},
                "tool_response": json.dumps(assigned_no_eff),
            })
            self.assertNotIn(
                "native_effort",
                routing_gate._read_state(session_id)["mix_assignments"][receipt_no_eff],
            )
            ok_no_eff = routing_gate.pre_tool_use({
                "session_id": session_id,
                "tool_name": "Agent",
                "tool_use_id": "tu-no-eff",
                "_switchboard_host": "claude",
                "tool_input": {
                    "subagent_type": "Explore",
                    "effort": "low",
                    "prompt": f"Read files\n{skip_no_eff}",
                },
            })
            self.assertEqual(ok_no_eff, {})
            self.assertTrue(routing_gate._read_state(session_id)["mix_assignments"][receipt_no_eff]["consumed"])

            # 3. Codex spawn_agent with native_effort recorded is NOT effort-checked.
            receipt_cx = "mix:" + "c" * 32
            skip_cx = f"flash_skip: mix-assigned:{receipt_cx}"
            assigned_cx = {
                "status": "assigned_native",
                "outcome": "assigned_native",
                "work_package_id": "WP-EFF-3",
                "receipt": receipt_cx,
                "role": "workhorse",
                "native_role": "worker",
                "native_effort": "xhigh",
                "flash_skip_line": skip_cx,
            }
            routing_gate.post_tool_use({
                "session_id": session_id,
                "tool_name": "mcp__agent_switchboard__route_agent_task",
                "tool_input": {"target_agent": "antigravity", "work_package_id": "WP-EFF-3"},
                "tool_response": json.dumps(assigned_cx),
            })
            self.assertEqual(
                routing_gate._read_state(session_id)["mix_assignments"][receipt_cx]["native_effort"],
                "xhigh",
            )
            ok_cx = routing_gate.pre_tool_use({
                "session_id": session_id,
                "tool_name": "collaborationspawn_agent",
                "tool_use_id": "tu-cx-no-eff",
                "_switchboard_host": "codex",
                "tool_input": {
                    "agent_type": "worker",
                    "effort": "low",
                    "message": f"Implement\n{skip_cx}",
                },
            })
            self.assertEqual(ok_cx, {})
            self.assertTrue(routing_gate._read_state(session_id)["mix_assignments"][receipt_cx]["consumed"])

    def test_review_panel_native_reviews_needed_two_entries_single_use(self) -> None:
        session_id = "sess-gate-review-panel"
        with mock.patch.dict(os.environ, {routing_gate.NATIVE_FLASH_SKIP_ENV: "enforce"}):
            receipt_1 = "mix:" + "1" * 32
            receipt_2 = "mix:" + "2" * 32
            skip_1 = f"flash_skip: mix-assigned:{receipt_1}"
            skip_2 = f"flash_skip: mix-assigned:{receipt_2}"
            panel_result = {
                "status": "panel_running",
                "panel_id": "panel:11111111-1111-4111-8111-111111111111",
                "work_package_id": "WP-REV-PANEL",
                "members": [
                    {
                        "slot_id": "nat-opus",
                        "agent": "native",
                        "model": "opus",
                        "effort": "high",
                        "receipt": receipt_1,
                        "status": "assigned_native",
                    },
                    {
                        "slot_id": "nat-read",
                        "agent": "native",
                        "model": "reader",
                        "effort": None,
                        "receipt": receipt_2,
                        "status": "assigned_native",
                    },
                ],
                "native_reviews_needed": [
                    {
                        "status": "assigned_native",
                        "outcome": "assigned_native",
                        "work_package_id": "WP-REV-PANEL__nat-opus",
                        "receipt": receipt_1,
                        "role": "workhorse",
                        "native_role": "economy-worker",
                        "native_model": "opus",
                        "native_effort": "high",
                        "flash_skip_line": skip_1,
                    },
                    {
                        "status": "assigned_native",
                        "outcome": "assigned_native",
                        "work_package_id": "WP-REV-PANEL__nat-read",
                        "receipt": receipt_2,
                        "native_role": "Explore",
                        "flash_skip_line": skip_2,
                    },
                ],
                "handoff_notices": [],
                "instructions": "Spawn each native reviewer with its flash_skip line on its own prompt line.",
            }
            routing_gate.post_tool_use({
                "session_id": session_id,
                "tool_name": "mcp__agent_switchboard__route_agent_task",
                "tool_input": {"target_agent": "antigravity", "task_kind": "review", "work_package_id": "WP-REV-PANEL"},
                "tool_response": json.dumps(panel_result),
            })

            st = routing_gate._read_state(session_id)
            self.assertIn(receipt_1, st["mix_assignments"])
            self.assertIn(receipt_2, st["mix_assignments"])
            self.assertEqual(st["mix_assignments"][receipt_1]["native_role"], "economy-worker")
            self.assertEqual(st["mix_assignments"][receipt_1]["native_model"], "opus")
            self.assertEqual(st["mix_assignments"][receipt_1]["native_effort"], "high")
            self.assertEqual(st["mix_assignments"][receipt_1]["work_package_id"], "WP-REV-PANEL__nat-opus")
            self.assertFalse(st["mix_assignments"][receipt_1]["consumed"])
            self.assertEqual(st["mix_assignments"][receipt_2]["native_role"], "Explore")
            self.assertEqual(st["mix_assignments"][receipt_2]["role"], "reader")
            self.assertEqual(st["mix_assignments"][receipt_2]["work_package_id"], "WP-REV-PANEL__nat-read")
            self.assertFalse(st["mix_assignments"][receipt_2]["consumed"])

            # First native spawn permitted once.
            allow_1 = routing_gate.pre_tool_use({
                "session_id": session_id,
                "tool_name": "Agent",
                "tool_use_id": "tu-panel-nat-1",
                "_switchboard_host": "claude",
                "tool_input": {
                    "subagent_type": "economy-worker",
                    "model": "opus",
                    "effort": "high",
                    "prompt": f"Review patch\n{skip_1}",
                },
            })
            self.assertEqual(allow_1, {})
            self.assertTrue(routing_gate._read_state(session_id)["mix_assignments"][receipt_1]["consumed"])
            self.assertFalse(routing_gate._read_state(session_id)["mix_assignments"][receipt_2]["consumed"])

            # Second native spawn with its own line permitted once.
            allow_2 = routing_gate.pre_tool_use({
                "session_id": session_id,
                "tool_name": "Agent",
                "tool_use_id": "tu-panel-nat-2",
                "_switchboard_host": "claude",
                "tool_input": {
                    "subagent_type": "Explore",
                    "prompt": f"Review patch\n{skip_2}",
                },
            })
            self.assertEqual(allow_2, {})
            self.assertTrue(routing_gate._read_state(session_id)["mix_assignments"][receipt_2]["consumed"])

            # Reusing either receipt is denied.
            for idx, (tu, role_name, model_arg, eff_arg, line, expect_consumed_msg) in enumerate((
                ("tu-reuse-1", "economy-worker", "opus", "high", skip_1, False),
                ("tu-reuse-2", "Explore", None, None, skip_2, True),
            ), 1):
                ti = {"subagent_type": role_name, "prompt": f"Replay {idx}\n{line}"}
                if model_arg:
                    ti["model"] = model_arg
                if eff_arg:
                    ti["effort"] = eff_arg
                denied = routing_gate.pre_tool_use({
                    "session_id": session_id,
                    "tool_name": "Agent",
                    "tool_use_id": tu,
                    "_switchboard_host": "claude",
                    "tool_input": ti,
                })
                self.assertEqual(denied["hookSpecificOutput"]["permissionDecision"], "deny")
                if expect_consumed_msg:
                    self.assertIn("already been consumed", denied["hookSpecificOutput"]["permissionDecisionReason"])

    def _post_panel_result(self, session_id: str, entries: list) -> None:
        routing_gate.post_tool_use({
            "session_id": session_id,
            "tool_name": "mcp__agent_switchboard__route_agent_task",
            "tool_input": {"target_agent": "antigravity", "task_kind": "review", "work_package_id": "WP-G8"},
            "tool_response": json.dumps({
                "status": "panel_running",
                "work_package_id": "WP-G8",
                "native_reviews_needed": entries,
            }),
        })

    def test_review_panel_entry_with_empty_role_or_native_role_is_ignored(self) -> None:
        session_id = "sess-gate-panel-empty"
        good = "mix:" + "3" * 32
        no_native = "mix:" + "4" * 32
        unmapped = "mix:" + "5" * 32
        self._post_panel_result(session_id, [
            {"receipt": good, "role": "workhorse", "native_role": "economy-worker", "work_package_id": "WP-G8__a"},
            {"receipt": no_native, "role": "workhorse", "native_role": "", "work_package_id": "WP-G8__b"},
            {"receipt": unmapped, "role": "", "native_role": "no-such-agent-type", "work_package_id": "WP-G8__c"},
        ])
        assigned = routing_gate._read_state(session_id).get("mix_assignments", {})
        self.assertIn(good, assigned)
        self.assertNotIn(no_native, assigned)
        self.assertNotIn(unmapped, assigned)

    def test_review_panel_receipt_is_not_rearmed_after_eviction_or_consumption(self) -> None:
        session_id = "sess-gate-panel-seen"
        receipt = "mix:" + "6" * 32
        entry = {"receipt": receipt, "role": "workhorse", "native_role": "economy-worker", "work_package_id": "WP-G8__d"}
        self._post_panel_result(session_id, [entry])
        self.assertIn(receipt, routing_gate._read_state(session_id)["mix_assignments"])
        self.assertIn(receipt, routing_gate._read_state(session_id)["seen_mix_receipts"])

        def evict(state: dict) -> None:
            state["mix_assignments"].pop(receipt, None)

        routing_gate._update_state(session_id, evict)
        self._post_panel_result(session_id, [entry])
        self.assertNotIn(receipt, routing_gate._read_state(session_id)["mix_assignments"])

        other = "mix:" + "7" * 32
        entry2 = dict(entry, receipt=other)
        self._post_panel_result(session_id, [entry2])

        def consume(state: dict) -> None:
            state["mix_assignments"][other]["consumed"] = True

        routing_gate._update_state(session_id, consume)
        self._post_panel_result(session_id, [entry2])
        self.assertTrue(routing_gate._read_state(session_id)["mix_assignments"][other]["consumed"])


if __name__ == "__main__":
    unittest.main()
