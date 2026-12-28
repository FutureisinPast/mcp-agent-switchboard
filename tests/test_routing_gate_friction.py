"""Tests for routing gate friction fixes (WP-FRIC-GATE-FIX-2)."""
from __future__ import annotations

import contextlib
import os
import sqlite3
import sys
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest import mock

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import availability_reset  # noqa: E402
import routing_gate  # noqa: E402


@pytest.fixture(autouse=True)
def _enforce_friction_gate_env(monkeypatch):
    monkeypatch.setenv("AGENT_BROKER_OVERRIDE_CAP", "enforce")
    monkeypatch.setenv("AGENT_BROKER_GATE_MODE", "enforce")
    monkeypatch.delenv("AGENT_BROKER_OVERRIDE_MAX_BUDGET", raising=False)
    monkeypatch.delenv("AGENT_BROKER_OVERRIDE_HOURLY_BUDGET", raising=False)


class RoutingGateFrictionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.state_dir = root / "routing-gate"
        self.evidence_dir = root / "context-evidence"
        self.db_path = root / "state.sqlite"
        self.stack = contextlib.ExitStack()
        self.addCleanup(self.stack.close)
        for attr, value in (
            ("STATE_DIR", self.state_dir),
            ("EVIDENCE_DIR", self.evidence_dir),
            ("DB_PATH", self.db_path),
            ("DIRECT_LABOUR_LIMIT", routing_gate.DIRECT_LABOUR_LIMIT_DEFAULT),
        ):
            self.stack.enter_context(mock.patch.object(routing_gate, attr, value))
        self.stack.enter_context(
            mock.patch.dict(
                os.environ,
                {
                    "AGENT_BROKER_CHILD": "",
                    routing_gate.GATE_MODE_ENV: "enforce",
                    routing_gate.OVERRIDE_CAP_ENV: "enforce",
                    "AGENT_BROKER_PROJECT_CONTEXT": "0",
                    "AGENT_BROKER_PROJECT_NOTE_REMINDER": "0",
                },
                clear=False,
            )
        )

    @staticmethod
    def _pre_payload(
        session_id: str,
        tool_use_id: str,
        tool_name: str = "Read",
        tool_input: dict | None = None,
        host: str = "codex",
        **extra,
    ) -> dict:
        payload = {
            "session_id": session_id,
            "tool_use_id": tool_use_id,
            "tool_name": tool_name,
            "tool_input": tool_input if tool_input is not None else {"path": "src/a.py"},
            "_switchboard_host": host,
        }
        payload.update(extra)
        return payload

    def _consume_reads(self, session_id: str, prefix: str, count: int) -> None:
        for i in range(count):
            res = routing_gate.pre_tool_use(
                self._pre_payload(session_id, f"{prefix}-{i}", "Read", {"path": f"src/{prefix}-{i}.py"})
            )
            self.assertEqual(res, {})

    def test_ac1_two_overrides_of_6_using_2_calls_each_leave_8_hourly_capacity(self):
        session_id = "s-two-6-used-2-each"
        self.assertTrue(
            routing_gate.register_brain_override(
                session_id, "WP-U1", "valid override reason >= 12 chars", budget=6
            )
        )
        self._consume_reads(session_id, "u1", 2)

        self.assertTrue(
            routing_gate.register_brain_override(
                session_id, "WP-U2", "valid override reason >= 12 chars", budget=6
            )
        )
        self._consume_reads(session_id, "u2", 2)

        state = routing_gate._read_state(session_id)
        grants = state.get("override_grants", [])
        self.assertEqual([g.get("used") for g in grants], [2, 2])

        # Remaining hourly capacity is 12 - (2 + 2) = 8: a 6-call override gets full 6.
        out3: dict = {}
        self.assertTrue(
            routing_gate.register_brain_override(
                session_id, "WP-U3", "valid override reason >= 12 chars", budget=6, out=out3
            )
        )
        self.assertEqual(out3["budget"], 6)
        self.assertEqual(routing_gate._read_state(session_id).get("relief_budget"), 6)

        # With per-override max raised to 12, remaining capacity of 8 caps granted budget at 8.
        out4: dict = {}
        with mock.patch.dict(os.environ, {"AGENT_BROKER_OVERRIDE_MAX_BUDGET": "12"}):
            self.assertTrue(
                routing_gate.register_brain_override(
                    session_id, "WP-U4", "valid override reason >= 12 chars", budget=12, out=out4
                )
            )
        self.assertEqual(out4["budget"], 8)

    def test_ac1_non_override_blocks_do_not_increment_override_used(self):
        session_id = "s-non-override-unchanged"
        # Initial 4-call block is not override-charged
        self._consume_reads(session_id, "init", 4)

        self.assertTrue(
            routing_gate.register_brain_override(
                session_id, "WP-O1", "valid override reason >= 12 chars", budget=6
            )
        )
        self._consume_reads(session_id, "ov", 2)

        # Dispatch credit opens a non-override block; calls in it do not increment grant['used']
        req_id = str(uuid.uuid4())
        conn = sqlite3.connect(self.db_path)
        try:
            conn.execute("CREATE TABLE consultations (request_id TEXT)")
            conn.execute("INSERT INTO consultations (request_id) VALUES (?)", (req_id,))
            conn.commit()
        finally:
            conn.close()

        credit = routing_gate.post_tool_use({
            "session_id": session_id,
            "tool_use_id": "disp-1",
            "tool_name": routing_gate.CREDITABLE_DISPATCH_TOOL,
            "tool_input": {"target_agent": "antigravity", "surface": "cli"},
            "tool_response": {
                "receipt": f"broker:{req_id}",
                "outcome": routing_gate.CREDITABLE_OUTCOME,
                "work_package_id": "WP-FLASH",
            },
            "_switchboard_host": "codex",
        })
        self.assertIn("Routing credit", str(credit))
        self._consume_reads(session_id, "post-credit", 3)

        grants = routing_gate._read_state(session_id).get("override_grants", [])
        self.assertEqual(len(grants), 1)
        self.assertEqual(grants[0]["used"], 2)

    def test_ac1_legacy_grant_without_used_counts_as_budget(self):
        session_id = "s-legacy-grant"
        now = 1_700_000_000.0
        with mock.patch("time.time", return_value=now):
            routing_gate._update_state(
                session_id,
                lambda st: st.__setitem__("override_grants", [{"ts": now, "budget": 10}]),
            )
            out: dict = {}
            ok = routing_gate.register_brain_override(
                session_id, "WP-LEG-1", "valid override reason >= 12 chars", budget=6, out=out
            )
            self.assertTrue(ok)
            self.assertEqual(out["budget"], 2)
            self.assertEqual(routing_gate._read_state(session_id).get("relief_budget"), 2)
            self._consume_reads(session_id, "leg", 2)

            # Now 10 (legacy) + 2 (used) = 12 -> next registration is refused
            out_refused: dict = {}
            ok_refused = routing_gate.register_brain_override(
                session_id, "WP-LEG-2", "valid override reason >= 12 chars", budget=6, out=out_refused
            )
            self.assertFalse(ok_refused)
            self.assertIn("12/12", out_refused["reason"])
            expected_utc = availability_reset.fmt_utc(now + 3600.0, now=now)
            self.assertIn(expected_utc, out_refused["reason"])

    def test_ac1_override_charged_call_refused_at_cap_with_oldest_counted_utc(self):
        session_id = "s-call-refused-cap"
        t0 = 1_700_000_000.0  # Unused grant
        t1 = t0 + 600.0       # Oldest counted call
        t2 = t0 + 1200.0      # Second counted call + active override

        with mock.patch("time.time", return_value=t0):
            self.assertTrue(
                routing_gate.register_brain_override(
                    session_id, "WP-UNUSED", "valid override reason >= 12 chars", budget=6
                )
            )
        with mock.patch("time.time", return_value=t1):
            self.assertTrue(
                routing_gate.register_brain_override(
                    session_id, "WP-COUNTED-1", "valid override reason >= 12 chars", budget=6
                )
            )
            self._consume_reads(session_id, "c1", 6)
        with mock.patch("time.time", return_value=t2):
            self.assertTrue(
                routing_gate.register_brain_override(
                    session_id, "WP-COUNTED-2", "valid override reason >= 12 chars", budget=6
                )
            )
            self._consume_reads(session_id, "c2", 6)

            # Register one more override in warn mode so an active override block exists,
            # then enforce mode must refuse the override-charged call itself.
            with mock.patch.dict(os.environ, {"AGENT_BROKER_OVERRIDE_CAP": "warn"}):
                self.assertTrue(
                    routing_gate.register_brain_override(
                        session_id, "WP-ACTIVE", "valid override reason >= 12 chars", budget=6
                    )
                )
            denied = routing_gate.pre_tool_use(
                self._pre_payload(session_id, "call-over-cap", "Read", {"path": "src/z.py"})
            )
            self.assertEqual(denied["hookSpecificOutput"]["permissionDecision"], "deny")
            reason = denied["hookSpecificOutput"]["permissionDecisionReason"]
            self.assertIn("12/12", reason)
            expected_utc = availability_reset.fmt_utc(t1 + 3600.0, now=t2)
            unused_utc = availability_reset.fmt_utc(t0 + 3600.0, now=t2)
            self.assertNotEqual(expected_utc, unused_utc)
            self.assertIn(expected_utc, reason)
            state_after = routing_gate._read_state(session_id)
            self.assertEqual(state_after.get("direct_labour_since_relief"), 0)
            self.assertEqual(state_after["override_grants"][-1]["used"], 0)

            # Cap mode 'off' remains unchanged (allows both registration and calls)
            with mock.patch.dict(os.environ, {"AGENT_BROKER_OVERRIDE_CAP": "off"}):
                self.assertEqual(
                    routing_gate.pre_tool_use(
                        self._pre_payload(session_id, "call-off-mode", "Read", {"path": "src/off.py"})
                    ),
                    {},
                )

    def test_ac2_registration_lowers_relief_budget_below_4_from_used_calls(self):
        session_id = "s-ac2-lowers-below-4"
        self.assertTrue(
            routing_gate.register_brain_override(
                session_id, "WP-B1", "valid override reason >= 12 chars", budget=6
            )
        )
        self._consume_reads(session_id, "b1", 6)
        self.assertTrue(
            routing_gate.register_brain_override(
                session_id, "WP-B2", "valid override reason >= 12 chars", budget=6
            )
        )
        self._consume_reads(session_id, "b2", 4)

        # 10 calls used -> remaining hourly capacity is 2 (< 4)
        out: dict = {}
        self.assertTrue(
            routing_gate.register_brain_override(
                session_id, "WP-B3", "valid override reason >= 12 chars", budget=None, out=out
            )
        )
        self.assertEqual(out["budget"], 2)
        self.assertEqual(routing_gate._read_state(session_id).get("relief_budget"), 2)

        self._consume_reads(session_id, "b3", 2)
        denied = routing_gate.pre_tool_use(
            self._pre_payload(session_id, "b3-denied", "Read", {"path": "src/b3-denied.py"})
        )
        self.assertEqual(denied["hookSpecificOutput"]["permissionDecision"], "deny")

        # Non-override turn reset strips relief_budget < 4 while keeping override_grants
        routing_gate.reset_turn_state(session_id)
        state = routing_gate._read_state(session_id)
        self.assertNotIn("relief_budget", state)
        self.assertEqual(len(state.get("override_grants", [])), 3)
        self._consume_reads(session_id, "new-turn", 4)

    def test_ac4_web_fetch_child_not_charged_while_brain_call_is(self):
        self.assertNotIn("web-fetch", routing_gate.NATIVE_CHEAP_AGENT_TYPES)

        session_id = "s-web-fetch-child"
        # Exhaust parent 4-call block budget
        self._consume_reads(session_id, "parent", 4)

        # Child web-fetch call (non-empty agent_id and agent_type='web-fetch') is neither charged nor denied
        for idx, host in enumerate(("claude", "codex")):
            child_res = routing_gate.pre_tool_use(
                self._pre_payload(
                    session_id,
                    f"wf-{idx}",
                    "WebFetch",
                    {"url": "https://example.com"},
                    host=host,
                    agent_id=f"agent-wf-{idx}",
                    agent_type="web-fetch",
                )
            )
            self.assertEqual(child_res, {})

        state = routing_gate._read_state(session_id)
        self.assertEqual(state.get("direct_labour_since_relief"), 4)
        self.assertEqual(state.get("labour_gate_denials", 0), 0)

        # SubagentStart for web-fetch must not relieve parent block budget
        routing_gate.subagent_start({
            "session_id": session_id,
            "agent_id": "agent-wf-start",
            "agent_type": "web-fetch",
            "turn_id": "t1",
        })
        self.assertEqual(routing_gate._read_state(session_id).get("direct_labour_since_relief"), 4)

        # Missing agent_id with agent_type='web-fetch' and plain brain call are both denied
        missing_id_res = routing_gate.pre_tool_use(
            self._pre_payload(
                session_id,
                "wf-no-id",
                "WebFetch",
                {"url": "https://example.com"},
                host="claude",
                agent_id="",
                agent_type="web-fetch",
            )
        )
        self.assertEqual(missing_id_res["hookSpecificOutput"]["permissionDecision"], "deny")

        brain_res = routing_gate.pre_tool_use(
            self._pre_payload(session_id, "brain-5", "Read", {"path": "src/brain.py"}, host="claude")
        )
        self.assertEqual(brain_res["hookSpecificOutput"]["permissionDecision"], "deny")

    def test_ac5_multi_remote_commands_and_quote_handling(self):
        free_commands = [
            "ssh h1 ls; ssh h2 uptime",
            "ssh h1 ls && scp a.txt h2:/tmp/a.txt",
            "ssh h1 ls\nrsync -av src/ h2:/dst/\nsftp h3",
            r'cmd /c "ssh h1 ls && ssh h2 uptime"',
            'ssh -i key user@host "cd /srv && ls; echo a\nb"',
            'ssh h "echo ok; rm -rf /tmp/x" && scp a h:/tmp/',
        ]
        for cmd in free_commands:
            self.assertTrue(routing_gate._is_live_remote_command(cmd), cmd)
            self.assertIsNone(routing_gate._direct_labour_category("bash", {"command": cmd}), cmd)

        charged_commands = [
            "ssh h x; rm y",
            "ssh h1 ls && echo local",
            "ssh h1 ls || ssh h2 ls",
            "ssh h1 ls | grep foo",
            "ssh h1 ls && ssh -o ProxyCommand=evil h2",
            "ssh h1 ls; ssh -oLocalCommand=evil h2",
            "ssh h1 ls > out.txt && ssh h2 ls",
            "ssh h1 ls;",
            "ssh h1 ls &&",
        ]
        for cmd in charged_commands:
            self.assertFalse(routing_gate._is_live_remote_command(cmd), cmd)
            self.assertIsNotNone(routing_gate._direct_labour_category("bash", {"command": cmd}), cmd)

        # Verify multi-ssh logs live-remote and does not consume budget
        session_id = "s-multi-ssh"
        res = routing_gate.pre_tool_use(
            self._pre_payload(session_id, "ssh-multi", "bash", {"command": "ssh h1 ls && ssh h2 uptime"})
        )
        self.assertEqual(res, {})
        self.assertEqual(routing_gate._read_state(session_id).get("direct_labour_since_relief", 0), 0)
        records = routing_gate._read_session_log(routing_gate._session_log_path(session_id))
        self.assertEqual(records[-1].get("decision"), "live-remote")

    def test_ac2_turn_reset_clears_active_override_grant_and_free_block_not_counted(self):
        session_id = "s-turn-reset-override"
        self.assertTrue(
            routing_gate.register_brain_override(
                session_id, "WP-R1", "valid override reason >= 12 chars", budget=6
            )
        )
        self._consume_reads(session_id, "ov", 2)
        state = routing_gate._read_state(session_id)
        self.assertTrue(state.get("active_override_grant_id"))
        self.assertEqual([g.get("used") for g in state["override_grants"]], [2])

        routing_gate.reset_turn_state(session_id)
        state = routing_gate._read_state(session_id)
        self.assertNotIn("active_override_grant_id", state)

        self._consume_reads(session_id, "free", 4)
        state = routing_gate._read_state(session_id)
        self.assertEqual([g.get("used") for g in state["override_grants"]], [2])

    def test_ac2_native_relief_clears_active_override_grant(self):
        session_id = "s-credit-override"
        self.assertTrue(
            routing_gate.register_brain_override(
                session_id, "WP-R2", "valid override reason >= 12 chars", budget=6
            )
        )
        self._consume_reads(session_id, "ov", 1)

        with mock.patch.object(routing_gate, "native_flash_skip_mode", return_value="off"):
            routing_gate.subagent_start(
                {
                    "session_id": session_id,
                    "agent_id": "agent-r2",
                    "agent_type": "Explore",
                    "_switchboard_host": "claude",
                }
            )
        state = routing_gate._read_state(session_id)
        self.assertNotIn("active_override_grant_id", state)
        self.assertEqual(state.get("direct_labour_since_relief", 0), 0)
        self._consume_reads(session_id, "free", 4)
        state = routing_gate._read_state(session_id)
        self.assertEqual([g.get("used") for g in state["override_grants"]], [1])

    def test_ac6_safe_git_commands_free_and_unsafe_or_mixed_charged(self):
        free_git_commands = [
            "git status",
            "git log -n 5",
            "git diff",
            "git show HEAD",
            "git add .",
            'git commit -m "fix; bug && test"',
            "git status && git diff",
            "git -C repo commit -m x",
            "git --no-pager -C repo log -n 3",
            "git add a.py\ngit commit -m msg\ngit status",
            "ssh box uptime && git status && scp box:/tmp/out .",
        ]
        for cmd in free_git_commands:
            self.assertIsNone(routing_gate._direct_labour_category("bash", {"command": cmd}), cmd)

        # Safe git is NOT misclassified as live-remote
        self.assertFalse(routing_gate._is_live_remote_command("git status"))

        charged_git_commands = [
            "git push",
            "git pull",
            "git fetch",
            "git reset --hard",
            "git checkout main",
            "git switch main",
            "git restore a.py",
            "git clean -fd",
            "git rebase main",
            "git merge feat",
            "git stash",
            "git branch -D old",
            "git branch -d old",
            "git tag v1",
            "git rm a.py",
            "git mv a.py b.py",
            "git worktree list",
            "git gc",
            "git filter-branch",
            "git status; python x.py",
            "git status && git push",
            "git status || git diff",
            "git diff | head -n 10",
            "git status > status.txt",
            "git --exec-path=/tmp status",
            "git -c diff.external=x diff",
            "git -cdiff.external=x diff",
            "git --no-pager -c user.name=Bot -C repo log -n 3",
        ]
        for cmd in charged_git_commands:
            self.assertIsNotNone(routing_gate._direct_labour_category("bash", {"command": cmd}), cmd)

        # Free git calls do not consume parent direct labour budget
        session_id = "s-safe-git"
        self.assertEqual(
            routing_gate.pre_tool_use(
                self._pre_payload(session_id, "git-1", "bash", {"command": "git status && git diff"})
            ),
            {},
        )
        self.assertEqual(
            routing_gate.pre_tool_use(
                self._pre_payload(session_id, "git-2", "bash", {"command": "git -C repo commit -m x"})
            ),
            {},
        )
        self.assertEqual(routing_gate._read_state(session_id).get("direct_labour_since_relief", 0), 0)

        # Other gate checks still run on git commands (mutation tracking + self-approval/agy guards)
        routing_gate.post_tool_use({
            "session_id": session_id,
            "tool_use_id": "git-commit-post",
            "tool_name": "bash",
            "tool_input": {"command": "git commit -m x"},
            "tool_response": {"exit_code": 0},
            "_switchboard_host": "codex",
        })
        self.assertTrue(routing_gate.has_mutation(session_id))

        for idx, blocked_cmd in enumerate((
            "git status && agy --print hi",
            "git add rules/rulebook.jsonl && agent-switchboard rules confirm r1",
        )):
            denied = routing_gate.pre_tool_use(
                self._pre_payload(session_id, f"git-guard-{idx}", "bash", {"command": blocked_cmd})
            )
            self.assertEqual(denied["hookSpecificOutput"]["permissionDecision"], "deny", blocked_cmd)


if __name__ == "__main__":
    unittest.main()
