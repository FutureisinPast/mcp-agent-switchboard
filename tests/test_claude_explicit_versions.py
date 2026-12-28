"""WP-SB9: versioned Claude requests must resolve to an explicit model id,
never to a bare CLI alias. Bug: a Codex host asking for "opus 5.5" matched the
bare "opus" catalog alias, and `claude --model opus` resolved inside the
installed Claude CLI's own (possibly stale) alias table -- silently running
Opus 4.8 instead of the named 5.5. Covers: static catalog matching, the
generic versioned-model parser, prompt-text detection, the argv actually
passed to the Claude CLI, attestation verified/mismatch, and the
never-fall-back-to-Opus frontier rule.
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import agent_broker_mcp as broker  # noqa: E402
import cli_copies  # noqa: E402
import model_releases  # noqa: E402


def claude_stream(model: str, response: str = "ok") -> str:
    return "\n".join(
        [
            json.dumps(
                {
                    "type": "assistant",
                    "message": {"model": model, "content": [{"text": response}]},
                }
            ),
            json.dumps({"type": "result", "result": response}),
        ]
    )


class MatchModelRequestVersionedTests(unittest.TestCase):
    """match_model_request(family="claude", ...) for versioned requests."""

    def setUp(self):
        self._env = mock.patch.dict(os.environ, {"AGENT_BROKER_MODEL_DISCOVERY": "0"}, clear=False)
        self._env.start()
        self.addCleanup(self._env.stop)

    def test_opus_5_5_variants_resolve_to_explicit_id(self):
        for value in ("opus 5.5", "Opus 5.5", "claude-opus-5-5", "opus5.5"):
            with self.subTest(value=value):
                result = broker.match_model_request("claude", value)
                self.assertEqual(result["status"], "matched")
                self.assertEqual(result["model"], "claude-opus-5-5")

    def test_static_verified_ids_resolve_explicitly(self):
        cases = [
            ("fable 5.2", "claude-fable-5-2"),
            ("opus 5.6", "claude-opus-5-6"),
            ("sonnet 5.6", "claude-sonnet-5-6"),
            ("haiku 5.5", "claude-haiku-5-5"),
        ]
        for value, expected_id in cases:
            with self.subTest(value=value):
                result = broker.match_model_request("claude", value)
                self.assertEqual(result["status"], "matched")
                self.assertEqual(result["model"], expected_id)

    def test_unknown_explicit_versions_are_refused_with_needs_model_selection(self):
        # Unknown explicit versions must never fall back to the bare family alias
        # or fabricate an unverified model id.
        for value in ("opus 4.8", "sonnet 5.2", "sonnet 9.9"):
            with self.subTest(value=value):
                match = broker.match_model_request("claude", value)
                self.assertEqual(match["status"], "unknown")
                resolved = broker.resolve_model_request(
                    {"project": "p", "target_agent": "claude", "target_model": value}
                )
                self.assertEqual(resolved["status"], "needs_model_selection")

    def test_bare_opus_still_resolves_to_bare_cli_alias(self):
        # Unversioned requests keep today's behaviour -- they mean "whatever
        # the installed CLI's own alias currently points to."
        result = broker.match_model_request("claude", "opus")
        self.assertEqual(result["status"], "matched")
        self.assertEqual(result["model"], "opus")

    def test_parse_claude_versioned_model_direct(self):
        self.assertEqual(
            broker.parse_claude_versioned_model("opus 4.8"), ("claude-opus-4-8", "Claude Opus 4.8")
        )
        self.assertEqual(
            broker.parse_claude_versioned_model("sonnet 5.2"), ("claude-sonnet-5-2", "Claude Sonnet 5.2")
        )
        self.assertEqual(
            broker.parse_claude_versioned_model("claude-haiku-4-5-20251001"),
            ("claude-haiku-4-5-20251001", "Claude Haiku 4.5"),
        )
        self.assertIsNone(broker.parse_claude_versioned_model("not a model"))


class PromptTextDetectionTests(unittest.TestCase):
    def test_opus_5_5_mention_detected_before_bare_pattern(self):
        self.assertEqual(broker.detect_model_in_prompt("please ask Opus 5.5 for a second opinion"), "opus 5.5")

    def test_bare_opus_mention_still_detected(self):
        self.assertEqual(broker.detect_model_in_prompt("please ask opus for a second opinion"), "opus")


class ArgvCarriesExplicitModelTests(unittest.TestCase):
    def test_claude_cli_invoked_with_explicit_opus_5_5_id(self):
        with tempfile.TemporaryDirectory() as tmpdir, \
             mock.patch.object(broker, "load_config", return_value={}), \
             mock.patch.object(broker, "find_executable", return_value="claude"), \
             mock.patch.object(broker, "resolve_project", return_value=broker.ProjectInfo("p", tmpdir)), \
             mock.patch.object(broker, "claude_empty_mcp_config_path", return_value=Path(tmpdir) / "empty.json"), \
             mock.patch.object(
                 broker, "run_process",
                 return_value=(0, claude_stream("claude-opus-5-5", "approved"), ""),
             ) as run:
            result = broker.consult_claude(tmpdir, "check", model_name="claude-opus-5-5", effort=None)
        argv = run.call_args[0][0]
        self.assertIn("--model", argv)
        self.assertEqual(argv[argv.index("--model") + 1], "claude-opus-5-5")
        self.assertTrue(result.model_attested)


class AttestationExplicitVersionTests(unittest.TestCase):
    def test_matching_explicit_id_is_verified(self):
        self.assertTrue(broker.claude_model_attested("claude-opus-5-5", "claude-opus-5-5"))

    def test_mismatched_explicit_id_is_surfaced_as_mismatch(self):
        # Requested the named 5.5 but the CLI actually ran 4.8 -- this must
        # NOT be silently accepted the way a bare "opus" alias would be.
        self.assertFalse(broker.claude_model_attested("claude-opus-5-5", "claude-opus-4-8"))

    def test_bare_alias_attestation_unaffected(self):
        self.assertTrue(broker.claude_model_attested("opus", "claude-opus-4-8"))


class FrontierNeverFallsBackToOpusTests(unittest.TestCase):
    def test_best_chain_has_no_opus(self):
        self.assertEqual(broker.claude_frontier_candidates("best"), ["best", "fable"])

    def test_fable_chain_has_no_opus(self):
        self.assertEqual(broker.claude_frontier_candidates("fable"), ["fable"])

    def test_explicit_opus_request_is_still_honoured(self):
        self.assertEqual(broker.claude_frontier_candidates("opus"), ["opus"])

    def test_explicit_versioned_opus_request_is_still_honoured(self):
        self.assertEqual(broker.claude_frontier_candidates("claude-opus-5-5"), ["claude-opus-5-5"])


class ColdClaudeCliCacheTests(unittest.TestCase):
    """Cold Claude CLI cache reuses previous copy provisionally while refreshing."""

    def test_static_claude_models_has_verified_ids_and_keeps_opus_5_5(self):
        by_id = {item["id"]: item for item in broker.STATIC_CLAUDE_MODELS}
        for required_id in (
            "best",
            "claude-fable-5-2",
            "fable",
            "claude-opus-5-6",
            "claude-opus-5-5",
            "opus",
            "claude-sonnet-5-6",
            "sonnet",
            "claude-haiku-5-5",
            "haiku",
        ):
            self.assertIn(required_id, by_id)

    def test_cold_copy_shows_previous_provisional_schedules_refresh_and_replaces_on_finish(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            broker_dir = root / "broker"
            broker_dir.mkdir(parents=True, exist_ok=True)
            prev_exe = root / "claude-old" / "claude.exe"
            curr_exe = root / "claude-new" / "claude.exe"
            prev_exe.parent.mkdir(parents=True, exist_ok=True)
            curr_exe.parent.mkdir(parents=True, exist_ok=True)
            prev_exe.write_bytes(b"old-cli")
            curr_exe.write_bytes(b"new-cli")

            cli_copies.claude_models(
                broker_dir,
                prev_exe,
                read_alias=lambda _e, a: {"opus": "claude-opus-5-5", "sonnet": "claude-sonnet-5-4"}.get(a),
                scan=lambda _e: ["claude-opus-5-5", "claude-sonnet-5-4", "claude-fable-5-1"],
                version_of=lambda _e: "2.2.0",
                now=1000.0,
            )

            started = threading.Event()
            release = threading.Event()

            def fake_read_alias(_exe, alias):
                started.set()
                release.wait(timeout=5.0)
                return {
                    "opus": "claude-opus-5-6",
                    "sonnet": "claude-sonnet-5-6",
                    "haiku": "claude-haiku-5-5",
                    "fable": "claude-fable-5-2",
                }.get(alias)

            broker._reset_discovery_caches()
            self.addCleanup(broker._reset_discovery_caches)
            with mock.patch.dict(os.environ, {"AGENT_BROKER_MODEL_DISCOVERY": "1"}, clear=False), \
                 mock.patch.object(broker, "BROKER_DIR", broker_dir), \
                 mock.patch.object(broker, "load_config", return_value={}), \
                 mock.patch.object(broker, "discover_claude_cli", return_value=str(curr_exe)), \
                 mock.patch.object(cli_copies, "cli_version", return_value="2.4.0"), \
                 mock.patch.object(cli_copies, "scan_claude_ids", return_value=["claude-sonnet-5-7"]), \
                 mock.patch.object(cli_copies, "read_claude_alias", side_effect=fake_read_alias):
                cold_models = broker.discover_claude_models()
                self.assertTrue(started.wait(timeout=3.0))
                threads = list(broker._CLAUDE_REFRESH_THREADS.values())
                self.assertEqual(len(threads), 1)

                by_id = {m["id"]: m for m in cold_models}
                self.assertEqual(by_id["claude-sonnet-5-4"]["source"], "claude-cli-previous")
                self.assertEqual(by_id["claude-fable-5-1"]["source"], "claude-cli-previous")
                self.assertEqual(by_id["claude-opus-5-5"]["source"], "claude-cli-previous")

                # Provisional entries must never decide bare-family newest or write release watermarks.
                self.assertEqual(broker.match_model_request("claude", "sonnet")["model"], "sonnet")
                self.assertEqual(model_releases.load_releases(broker_dir)["vendors"], {})

                release.set()
                for thread in threads:
                    thread.join(timeout=3.0)
                    self.assertFalse(thread.is_alive())

                refreshed_models = broker.discover_claude_models()
                refreshed_by_id = {m["id"]: m for m in refreshed_models}
                self.assertNotIn("claude-sonnet-5-4", refreshed_by_id)
                self.assertNotIn("claude-fable-5-1", refreshed_by_id)
                self.assertEqual(refreshed_by_id["claude-sonnet-5-7"]["source"], "claude-cli")
                self.assertEqual(refreshed_by_id["claude-opus-5-6"]["source"], "claude-cli")
                self.assertIsNone(refreshed_by_id["claude-opus-5-5"].get("source"))
                self.assertFalse(
                    any(m.get("source") == "claude-cli-previous" for m in refreshed_models)
                )


if __name__ == "__main__":
    unittest.main()
