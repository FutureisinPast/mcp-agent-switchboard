"""Focused tests for WP-1078-GATEFIX (F3, F4, F9) in routing_gate.py."""
from __future__ import annotations

import json
import sqlite3
import sys
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import routing_gate  # noqa: E402


class GateFix1078TestBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.state_dir = root / "routing-gate"
        self.evidence_dir = root / "context-evidence"
        self.db_path = root / "state.sqlite"
        for name, value in (
            ("STATE_DIR", self.state_dir),
            ("EVIDENCE_DIR", self.evidence_dir),
            ("DB_PATH", self.db_path),
        ):
            patcher = mock.patch.object(routing_gate, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    @staticmethod
    def pre_payload(
        tool_use_id: str,
        tool_name: str = "Read",
        tool_input: dict | None = None,
        session_id: str = "session-1",
        host: str = "codex",
    ) -> dict:
        return {
            "session_id": session_id,
            "tool_use_id": tool_use_id,
            "tool_name": tool_name,
            "tool_input": tool_input if tool_input is not None else {"path": "source.py"},
            "_switchboard_host": host,
        }


class F3RoutingOverrideCommandTests(GateFix1078TestBase):
    EXE_WIN = r"C:\Users\alice\.agent-broker\agent-switchboard.exe"
    EXE_WIN_SPACES = r"C:\Users\alice smith\.agent-broker\agent-switchboard.exe"
    EXE_POSIX = "/home/alice/.agent-broker/agent-switchboard"
    ARGS = 'routing-override --session s1 --package WP-1078 --reason "retained for gate fix"'

    def test_positive_forms_are_exempt_from_direct_labour(self):
        cases = (
            ("PowerShell", f"& '{self.EXE_WIN}' {self.ARGS}"),
            ("PowerShell", f'& "{self.EXE_WIN}" {self.ARGS}'),
            ("PowerShell", f"& '{self.EXE_WIN_SPACES}' {self.ARGS}"),
            ("PowerShell", f'& "{self.EXE_WIN_SPACES}" {self.ARGS}'),
            ("PowerShell", f"{self.EXE_WIN} {self.ARGS}"),
            ("Bash", f"'{self.EXE_WIN}' {self.ARGS}"),
            ("Bash", f"'{self.EXE_POSIX}' {self.ARGS}"),
            ("Bash", f'"{self.EXE_POSIX}" {self.ARGS}'),
            ("Bash", f"{self.EXE_POSIX} {self.ARGS}"),
            ("Bash", f"agent-switchboard {self.ARGS}"),
            ("PowerShell", f"& 'agent-switchboard.exe' {self.ARGS}"),
            (
                "PowerShell",
                f"& '{self.EXE_WIN}' routing-override --session s1 --package WP-1 "
                '--reason "fix a; b && c | d"',
            ),
        )
        for tool_name, command in cases:
            with self.subTest(tool=tool_name, command=command):
                self.assertIsNone(
                    routing_gate._direct_labour_category(tool_name, {"command": command})
                )

    def test_call_operator_override_not_blocked_past_direct_labour_limit(self):
        with mock.patch.object(routing_gate, "DIRECT_LABOUR_LIMIT", 1):
            self.assertEqual(routing_gate.pre_tool_use(self.pre_payload("r-1")), {})
            cmd = f"& '{self.EXE_WIN}' {self.ARGS}"
            res = routing_gate.pre_tool_use(
                self.pre_payload("ps-override", "PowerShell", {"command": cmd})
            )
            self.assertEqual(res, {})

    def test_negative_forms_are_still_classified_as_labour(self):
        cases = (
            ("PowerShell", f"& '{self.EXE_WIN}' {self.ARGS}; Write-Output hi"),
            ("PowerShell", f"& '{self.EXE_WIN}' {self.ARGS} && echo hi"),
            ("PowerShell", f"& '{self.EXE_WIN}' {self.ARGS} || echo hi"),
            ("PowerShell", f"& '{self.EXE_WIN}' {self.ARGS} | Out-Null"),
            ("PowerShell", f"& '{self.EXE_WIN}' routing-override;ls"),
            ("PowerShell", f"echo hi; & '{self.EXE_WIN}' {self.ARGS}"),
            ("Bash", f"echo hi && '{self.EXE_POSIX}' {self.ARGS}"),
            ("Bash", f"echo hi | '{self.EXE_POSIX}' {self.ARGS}"),
            ("PowerShell", f"& '{self.EXE_WIN}' {self.ARGS}\necho second"),
            ("PowerShell", f"& 'C:\\Users\\alice\\other.exe' {self.ARGS}"),
            ("PowerShell", f"& 'C:\\Users\\alice\\other-agent-switchboard.exe' {self.ARGS}"),
            ("Bash", f"'/tmp/fake-agent-switchboard' {self.ARGS}"),
            ("PowerShell", f"& '{self.EXE_WIN}' routing-report --table"),
            ("Bash", f"'{self.EXE_POSIX}' routing-report --session s1"),
            ("PowerShell", f"& '{self.EXE_WIN}' --help routing-override"),
        )
        for tool_name, command in cases:
            with self.subTest(tool=tool_name, command=command):
                self.assertEqual(
                    routing_gate._direct_labour_category(tool_name, {"command": command}),
                    "other",
                )


class F4RequestResultDecisionReceiptTests(GateFix1078TestBase):
    def _seed_decision_events(
        self,
        session_id: str = "session-1",
        parent_id: int = 1083,
        terminal_id: int = 1085,
    ) -> None:
        conn = sqlite3.connect(self.db_path)
        try:
            conn.execute(
                "CREATE TABLE agent_events (id INTEGER PRIMARY KEY, event_type TEXT, details TEXT)"
            )
            conn.executemany(
                "INSERT INTO agent_events VALUES (?, ?, ?)",
                [
                    (
                        parent_id,
                        "flagship_consultation",
                        json.dumps({"session_id": session_id}),
                    ),
                    (
                        terminal_id,
                        "flagship_consultation_terminal",
                        json.dumps({
                            "session_id": session_id,
                            "parent_ledger_ref": f"event:{parent_id}",
                        }),
                    ),
                ],
            )
            conn.commit()
        finally:
            conn.close()

    def test_request_result_terminal_decision_update_satisfies_stop_gate(self):
        self._seed_decision_events("session-1", 1083, 1085)
        routing_gate.user_prompt_submit({"session_id": "session-1", "task_kind": "architecture"})

        post_res = routing_gate.post_tool_use({
            "session_id": "session-1",
            "tool_use_id": "rr-1",
            "tool_name": "mcp__agent_switchboard__request_result",
            "tool_input": {"request_id": "req-arch-1"},
            "tool_response": {
                "id": "req-arch-1",
                "found": True,
                "kind": "codex",
                "status": "ok",
                "state": "completed",
                "decision_update": {
                    "parent_ledger_ref": "event:1083",
                    "terminal_ledger_ref": "event:1085",
                    "terminal_overall_status": "complete",
                    "updated_target_status": "completed",
                },
            },
            "_switchboard_host": "claude",
        })
        self.assertIn(
            "Important-decision completion receipt recorded: event:1083 (complete).",
            post_res.get("hookSpecificOutput", {}).get("additionalContext", ""),
        )
        self.assertEqual(
            routing_gate._read_state("session-1").get("decision_receipts"),
            ["event:1083"],
        )
        self.assertEqual(
            routing_gate.stop({"session_id": "session-1", "last_assistant_message": "Done."}),
            {},
        )

    def test_request_result_pending_or_missing_decision_update_does_not_satisfy_stop(self):
        self._seed_decision_events("session-pending", 1083, 1085)
        routing_gate.user_prompt_submit({
            "session_id": "session-pending",
            "task_kind": "architecture",
        })
        routing_gate.post_tool_use({
            "session_id": "session-pending",
            "tool_use_id": "rr-pending",
            "tool_name": "mcp__agent_switchboard__request_result",
            "tool_input": {"request_id": "req-arch-2"},
            "tool_response": {
                "id": "req-arch-2",
                "status": "ok",
                "decision_update": {
                    "parent_ledger_ref": "event:1083",
                    "terminal_ledger_ref": "event:1085",
                    "terminal_overall_status": "pending",
                    "updated_target_status": "completed",
                },
            },
            "_switchboard_host": "codex",
        })
        self.assertFalse(routing_gate._read_state("session-pending").get("decision_receipts"))
        stop_pending = routing_gate.stop({
            "session_id": "session-pending",
            "last_assistant_message": "Done.",
        })
        self.assertEqual(stop_pending.get("decision"), "block")

        routing_gate.user_prompt_submit({
            "session_id": "session-missing",
            "task_kind": "architecture",
        })
        routing_gate.post_tool_use({
            "session_id": "session-missing",
            "tool_use_id": "rr-missing",
            "tool_name": "mcp__agent_switchboard__request_result",
            "tool_input": {"request_id": "req-arch-3"},
            "tool_response": {"id": "req-arch-3", "status": "ok", "state": "completed"},
            "_switchboard_host": "codex",
        })
        self.assertFalse(routing_gate._read_state("session-missing").get("decision_receipts"))
        stop_missing = routing_gate.stop({
            "session_id": "session-missing",
            "last_assistant_message": "Done.",
        })
        self.assertEqual(stop_missing.get("decision"), "block")


class F9AsyncCodexClaudeDispatchReliefTests(GateFix1078TestBase):
    def _route_post(
        self,
        tool_input: dict,
        tool_response: dict,
        session_id: str = "session-1",
    ) -> dict:
        return routing_gate.post_tool_use({
            "session_id": session_id,
            "tool_use_id": f"route-{uuid.uuid4()}",
            "tool_name": routing_gate.CREDITABLE_DISPATCH_TOOL,
            "tool_input": tool_input,
            "tool_response": tool_response,
            "_switchboard_host": "claude",
        })

    def test_async_codex_start_grants_relief_once_per_request_id(self):
        rid = str(uuid.uuid4())
        with mock.patch.object(routing_gate, "DIRECT_LABOUR_LIMIT", 1):
            self.assertEqual(routing_gate.pre_tool_use(self.pre_payload("r-1")), {})
            denied = routing_gate.pre_tool_use(self.pre_payload("r-2"))
            self.assertEqual(denied["hookSpecificOutput"]["permissionDecision"], "deny")

            credit = self._route_post(
                {"target_agent": "codex", "task_kind": "review", "work_package_id": "WP-REV-1"},
                {
                    "status": "pending",
                    "state": "running",
                    "request_id": rid,
                    "id": rid,
                    "route": "codex_cli",
                    "work_package_id": "WP-REV-1",
                    "async_worker": {"started": True, "pid": 4321},
                },
            )
            self.assertIn("Routing credit", credit["hookSpecificOutput"]["additionalContext"])
            self.assertIn(f"broker:{rid}", credit["hookSpecificOutput"]["additionalContext"])

            state = routing_gate._read_state("session-1")
            self.assertEqual(state.get("direct_labour_since_relief"), 0)
            self.assertEqual(state.get("labour_relief_sequence"), 1)

            # Bounded block is open again.
            self.assertEqual(routing_gate.pre_tool_use(self.pre_payload("r-3")), {})

            # Exhaust the block again, then replay the exact same request_id -> no second relief.
            denied_2 = routing_gate.pre_tool_use(self.pre_payload("r-4"))
            self.assertEqual(denied_2["hookSpecificOutput"]["permissionDecision"], "deny")

            replay = self._route_post(
                {"target_agent": "codex", "task_kind": "review", "work_package_id": "WP-REV-1"},
                {
                    "status": "pending",
                    "state": "running",
                    "request_id": rid,
                    "id": rid,
                    "route": "codex_cli",
                    "work_package_id": "WP-REV-1",
                    "async_worker": {"started": True, "pid": 4321},
                },
            )
            self.assertNotIn("Routing credit", json.dumps(replay))
            self.assertEqual(routing_gate._read_state("session-1").get("labour_relief_sequence"), 1)
            still_denied = routing_gate.pre_tool_use(self.pre_payload("r-5"))
            self.assertEqual(still_denied["hookSpecificOutput"]["permissionDecision"], "deny")

    def test_async_claude_start_pending_with_request_id_grants_relief_once(self):
        rid = str(uuid.uuid4())
        credit = self._route_post(
            {"target_agent": "claude", "task_kind": "review"},
            {
                "status": "pending",
                "async": True,
                "request_id": rid,
                "id": rid,
                "route": "claude_code",
            },
        )
        self.assertIn("Routing credit", credit["hookSpecificOutput"]["additionalContext"])
        self.assertEqual(routing_gate._read_state("session-1").get("labour_relief_sequence"), 1)

        replay = self._route_post(
            {"target_agent": "claude", "task_kind": "review"},
            {"status": "pending", "async": True, "request_id": rid, "id": rid},
        )
        self.assertNotIn("Routing credit", json.dumps(replay))
        self.assertEqual(routing_gate._read_state("session-1").get("labour_relief_sequence"), 1)

    def test_failed_blocked_rejected_unavailable_codex_claude_dispatches_earn_no_relief(self):
        bad_responses = (
            {
                "status": "error",
                "request_id": str(uuid.uuid4()),
                "error": "codex failed",
                "async_worker": {"started": False},
            },
            {
                "status": "failed",
                "request_id": str(uuid.uuid4()),
                "outcome": "failed",
            },
            {
                "status": "blocked",
                "request_id": str(uuid.uuid4()),
                "outcome": "blocked",
            },
            {
                "status": "rejected",
                "request_id": str(uuid.uuid4()),
                "outcome": "rejected",
            },
            {
                "status": "unavailable",
                "request_id": str(uuid.uuid4()),
                "outcome": "unavailable",
            },
            {
                "status": "pending",
                "request_id": str(uuid.uuid4()),
                "async_worker": {"started": False, "reason": "spawn failed"},
            },
            {
                "status": "pending",
                "state": "running",
                "async_worker": {"started": True},
            },
            {
                "status": "pending",
                "request_id": str(uuid.uuid4()),
                "isError": True,
            },
        )
        for idx, resp in enumerate(bad_responses):
            with self.subTest(idx=idx, resp=resp):
                res = self._route_post(
                    {"target_agent": "codex" if idx % 2 == 0 else "claude", "task_kind": "review"},
                    resp,
                )
                self.assertNotIn("Routing credit", json.dumps(res))
        self.assertEqual(routing_gate._read_state("session-1").get("labour_relief_sequence", 0), 0)


if __name__ == "__main__":
    unittest.main()
