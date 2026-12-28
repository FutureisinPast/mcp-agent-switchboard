"""Regression tests for WP-FRIC-EOL-CRITERIA (AC1-AC5):
- AC1: CRLF/LF line endings on modified declared write targets survive apply-back;
  mixed, non-UTF-8, binary, and newly created files are untouched.
- AC2: Salvage/quarantine diff decodes real and staged bytes identically so a
  one-line edit in a CRLF file yields a small diff.
- AC3: validate_flash_workhorse_result restores dispatched acceptance_criteria
  wording on matched entries (keeping acceptance_criterion_paraphrased caveat)
  and appends missing criteria as status='not_reported'.
- AC4: _normalized_decision_brief / _decision_string_list field-limit errors name
  the failing item, field, actual length, and limit.
- AC5: On Windows, pytest sessions default TemporaryDirectory(ignore_cleanup_errors=True)
  unless the caller explicitly passes ignore_cleanup_errors.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import agent_broker_mcp as broker  # noqa: E402
import flash_manifest as fm  # noqa: E402

MODEL = "gemini-3.7-flash-high"
CRITERIA = [
    "Focused tests pass.",
    "No files outside the allowlist change.",
]


class _TempWorkspaceCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.ws = self.root / "ws"
        self.ws.mkdir(parents=True, exist_ok=True)
        self.agy_home = self.root / "agy"
        self.staged_roots: list[Path] = []
        patches = (
            mock.patch.object(broker, "BROKER_DIR", self.root / "broker"),
            mock.patch.object(broker, "QUARANTINE_ROOT", self.root / "q" / "rejected"),
            mock.patch.object(broker, "QUARANTINE_LOCK_PATH", self.root / "q" / ".prune.lock"),
            mock.patch.object(broker, "WORKER_LOG_DIR", self.root / "logs"),
            mock.patch.object(broker, "_flash_apply_dir", return_value=self.root / "flash-apply"),
            mock.patch.object(broker, "FLASH_TRANSCRIPT_WAIT_SECONDS", 0.0),
            mock.patch.object(broker, "_antigravity_cli_home", return_value=self.agy_home),
            mock.patch.object(broker, "_quarantine_last_prune_at", 0.0),
            mock.patch.dict(broker._FLASH_APPLY_MEMORY, {}, clear=True),
        )
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)

    def tearDown(self) -> None:
        for root in self.staged_roots:
            shutil.rmtree(root, ignore_errors=True)

    def write_bytes(self, rel: str, data: bytes) -> Path:
        path = self.ws / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return path

    def stage_impl(self, *, writes: list[Path] | None = None, creates: list[Path] | None = None):
        manifest = fm.build_manifest(
            {
                "allowed_writes": [str(p) for p in (writes or [])],
                "allowed_creates": [str(p) for p in (creates or [])],
            },
            str(self.ws),
            implementation_mode=True,
        )
        staged = fm.stage(manifest)
        self.staged_roots.append(staged.root)
        return staged

    def _write_bound_transcript(self, package_id: str, conversation_id: str) -> None:
        transcript = (
            self.agy_home / "brain" / conversation_id / ".system_generated" / "logs" / "transcript.jsonl"
        )
        transcript.parent.mkdir(parents=True, exist_ok=True)
        record = {
            "source": "USER_EXPLICIT",
            "type": "USER_INPUT",
            "content": (
                f"Package ID: {package_id}\n"
                "<USER_SETTINGS_CHANGE>\n"
                "The user changed setting `Model Selection` from None to Gemini 3.7 Flash (High).\n"
                "</USER_SETTINGS_CHANGE>"
            ),
        }
        transcript.write_text(json.dumps(record) + "\n", encoding="utf-8")


class LineEndingPreservationTests(_TempWorkspaceCase):
    """AC1: pure CRLF<->LF restoration on modified declared write targets."""

    def test_crlf_original_with_lf_staged_applies_crlf_and_matches_hashes(self) -> None:
        target = self.write_bytes("src/crlf.py", b"line1\r\nline2\r\nline3\r\n")
        staged = self.stage_impl(writes=[target])
        staged_file = staged.staged_path("src/crlf.py")
        staged_file.write_bytes(b"line1\nline2_edited\nline3\n")

        changes = fm.collect_changes(staged)
        self.assertEqual(changes["modified"], ["src/crlf.py"])
        expected_bytes = b"line1\r\nline2_edited\r\nline3\r\n"
        self.assertEqual(staged_file.read_bytes(), expected_bytes)

        report = fm.apply_changes(staged, changes)
        self.assertFalse(report["refused"], report["reasons"])
        self.assertEqual(report["integrity"], "verified")
        self.assertEqual(target.read_bytes(), expected_bytes)

    def test_lf_original_with_crlf_staged_applies_lf(self) -> None:
        target = self.write_bytes("src/lf.py", b"alpha\nbeta\ngamma\n")
        staged = self.stage_impl(writes=[target])
        staged_file = staged.staged_path("src/lf.py")
        staged_file.write_bytes(b"alpha\r\nbeta_edited\r\ngamma\r\n")

        changes = fm.collect_changes(staged)
        self.assertEqual(changes["modified"], ["src/lf.py"])
        expected_bytes = b"alpha\nbeta_edited\ngamma\n"
        self.assertEqual(staged_file.read_bytes(), expected_bytes)

        report = fm.apply_changes(staged, changes)
        self.assertFalse(report["refused"], report["reasons"])
        self.assertEqual(target.read_bytes(), expected_bytes)

    def test_mixed_endings_original_or_staged_are_untouched(self) -> None:
        mixed_orig = self.write_bytes("src/mixed_orig.py", b"one\r\ntwo\nthree\r\n")
        mixed_staged_target = self.write_bytes("src/crlf_orig.py", b"one\r\ntwo\r\nthree\r\n")
        staged = self.stage_impl(writes=[mixed_orig, mixed_staged_target])

        (staged.staged_path("src/mixed_orig.py")).write_bytes(b"one\ntwo_edit\nthree\n")
        (staged.staged_path("src/crlf_orig.py")).write_bytes(b"one\r\ntwo_edit\nthree\r\n")

        changes = fm.collect_changes(staged)
        report = fm.apply_changes(staged, changes)
        self.assertFalse(report["refused"], report["reasons"])
        self.assertEqual(mixed_orig.read_bytes(), b"one\ntwo_edit\nthree\n")
        self.assertEqual(mixed_staged_target.read_bytes(), b"one\r\ntwo_edit\nthree\r\n")

    def test_non_utf8_and_binary_files_are_untouched(self) -> None:
        non_utf8 = self.write_bytes("src/latin1.bin", b"head\r\n\xff\xfe\r\n")
        nul_bin = self.write_bytes("src/nul.bin", b"head\r\n\x00body\r\n")
        staged = self.stage_impl(writes=[non_utf8, nul_bin])

        staged.staged_path("src/latin1.bin").write_bytes(b"head\n\xff\xfe\n")
        staged.staged_path("src/nul.bin").write_bytes(b"head\n\x00body_2\n")

        changes = fm.collect_changes(staged)
        report = fm.apply_changes(staged, changes)
        self.assertFalse(report["refused"], report["reasons"])
        self.assertEqual(non_utf8.read_bytes(), b"head\n\xff\xfe\n")
        self.assertEqual(nul_bin.read_bytes(), b"head\n\x00body_2\n")

    def test_newly_created_files_are_untouched(self) -> None:
        existing = self.write_bytes("src/mod.py", b"x = 1\r\n")
        new_lf = self.ws / "src" / "new_lf.py"
        new_crlf = self.ws / "src" / "new_crlf.py"
        staged = self.stage_impl(writes=[existing], creates=[new_lf, new_crlf])

        staged.staged_path("src/mod.py").write_bytes(b"x = 2\n")
        staged.staged_path("src/new_lf.py").write_bytes(b"a = 1\nb = 2\n")
        staged.staged_path("src/new_crlf.py").write_bytes(b"c = 1\r\nd = 2\r\n")

        changes = fm.collect_changes(staged)
        report = fm.apply_changes(staged, changes)
        self.assertFalse(report["refused"], report["reasons"])
        self.assertEqual(existing.read_bytes(), b"x = 2\r\n")
        self.assertEqual(new_lf.read_bytes(), b"a = 1\nb = 2\n")
        self.assertEqual(new_crlf.read_bytes(), b"c = 1\r\nd = 2\r\n")

    def test_accept_edits_dispatch_preserves_crlf_end_to_end(self) -> None:
        target = self.write_bytes("src/app.py", b"a = 1\r\nb = 2\r\n")
        package = broker.prepare_flash_work_package(
            {
                "work_package_id": "WP-EOL-E2E",
                "allowed_writes": [str(target)],
                "workspace_root": str(self.ws),
                "acceptance_criteria": list(CRITERIA),
            },
            "implementation",
            "Edit app.py.",
        )

        def fake_run(command, cwd, *args, **kwargs):
            (Path(cwd) / "src" / "app.py").write_bytes(b"a = 1\nb = 99\n")
            self._write_bound_transcript(package["package_id"], "conv-eol-1")
            outer = {
                "conversation_id": "conv-eol-1",
                "status": "SUCCESS",
                "model": MODEL,
                "structured_output": {
                    "package_id": package["package_id"],
                    "status": "completed",
                    "summary": "Updated b.",
                    "acceptance_criteria": [
                        {"id": "AC1", "criterion": CRITERIA[0], "status": "passed", "evidence": ["ok"]},
                        {"id": "AC2", "criterion": CRITERIA[1], "status": "passed", "evidence": ["ok"]},
                    ],
                    "files_changed": [{"path": "src/app.py", "change": "Updated b."}],
                    "checks": [],
                    "evidence": [],
                    "claims": [],
                    "research_coverage": [],
                    "ambiguities": [],
                    "risks": [],
                    "next_action": "Verify.",
                    "brain_verification_required": "required",
                },
            }
            return (0, json.dumps(outer), "")

        with mock.patch.object(broker, "load_config", return_value={}), \
             mock.patch.object(broker, "discover_antigravity_cli", return_value="agy"), \
             mock.patch.object(broker, "resolve_project", return_value=broker.ProjectInfo("p", str(self.ws))), \
             mock.patch.object(broker, "run_process", side_effect=fake_run):
            raw = broker.consult_antigravity_cli(
                "p", "Edit app.py.", "accept-edits", MODEL, "high", 60, package
            )

        envelope = json.loads(raw)
        self.assertEqual(envelope["disposition"], "accepted")
        self.assertEqual(target.read_bytes(), b"a = 1\r\nb = 99\r\n")


class SalvageDiffLineEndingTests(_TempWorkspaceCase):
    """AC2: salvage/quarantine diff decodes real and staged bytes symmetrically."""

    def test_salvage_diff_of_one_line_crlf_edit_is_small(self) -> None:
        lines = [f"line_{i:02d} = {i}" for i in range(40)]
        original = ("\r\n".join(lines) + "\r\n").encode("utf-8")
        target = self.write_bytes("src/big_crlf.py", original)

        package = broker.prepare_flash_work_package(
            {
                "work_package_id": "WP-SALVAGE-EOL",
                "allowed_writes": [str(target)],
                "workspace_root": str(self.ws),
                "acceptance_criteria": list(CRITERIA),
            },
            "implementation",
            "Edit line 20.",
        )

        edited_lines = list(lines)
        edited_lines[20] = "line_20 = 999"
        edited_lf = ("\n".join(edited_lines) + "\n").encode("utf-8")

        def fake_run(command, cwd, *args, **kwargs):
            # Worker edits one line and writes with LF; package fails validation so salvage runs.
            (Path(cwd) / "src" / "big_crlf.py").write_bytes(edited_lf)
            bad = {
                "conversation_id": "conv-salvage",
                "status": "SUCCESS",
                "model": MODEL,
                "structured_output": {
                    "package_id": package["package_id"],
                    "status": "completed",
                    "summary": "Edited.",
                    "acceptance_criteria": [
                        {"id": "AC1", "criterion": CRITERIA[0], "status": "passed", "evidence": ["ok"]},
                    ],
                    "files_changed": [{"path": "src/big_crlf.py", "change": "Edited line 20."}],
                    "checks": [],
                    "evidence": [],
                    "claims": [],
                    "research_coverage": [],
                    "ambiguities": [],
                    "risks": [],
                    "next_action": "Verify.",
                    "brain_verification_required": "required",
                },
            }
            return (0, json.dumps(bad), "")

        with mock.patch.object(broker, "load_config", return_value={}), \
             mock.patch.object(broker, "discover_antigravity_cli", return_value="agy"), \
             mock.patch.object(broker, "resolve_project", return_value=broker.ProjectInfo("p", str(self.ws))), \
             mock.patch.object(broker, "run_process", side_effect=fake_run):
            response = broker.consult_antigravity_cli(
                "p", "Edit line 20.", "accept-edits", MODEL, "high", 60, package
            )

        self.assertIn("validation failed", response)
        self.assertEqual(target.read_bytes(), original)
        q_path = Path(broker._QUARANTINE_SUFFIX_RE.search(response).group("path"))
        diff_text = (q_path / "changes.diff").read_bytes().decode("utf-8")
        diff_lines = diff_text.splitlines()
        removed = [ln for ln in diff_lines if ln.startswith("-") and not ln.startswith("---")]
        added = [ln for ln in diff_lines if ln.startswith("+") and not ln.startswith("+++")]
        self.assertEqual(removed, ["-line_20 = 20"])
        self.assertEqual(added, ["+line_20 = 999"])
        self.assertLess(len(diff_lines), 15)

    def test_collect_flash_salvage_decodes_real_and_staged_bytes_symmetrically(self) -> None:
        lines = [f"row_{i:02d} = {i}" for i in range(30)]
        original = ("\r\n".join(lines) + "\r\n").encode("utf-8")
        target = self.write_bytes("src/direct_crlf.py", original)
        staged = self.stage_impl(writes=[target])

        edited_lines = list(lines)
        edited_lines[15] = "row_15 = 777"
        staged.staged_path("src/direct_crlf.py").write_bytes(
            ("\r\n".join(edited_lines) + "\r\n").encode("utf-8")
        )
        salvage = broker._collect_flash_salvage(staged, {"modified": ["src/direct_crlf.py"], "created": []})
        diff_lines = salvage["diff"].splitlines()
        removed = [ln for ln in diff_lines if ln.startswith("-") and not ln.startswith("---")]
        added = [ln for ln in diff_lines if ln.startswith("+") and not ln.startswith("+++")]
        self.assertEqual(removed, ["-row_15 = 15"])
        self.assertEqual(added, ["+row_15 = 777"])
        self.assertLess(len(diff_lines), 15)


class AcceptanceCriteriaRestorationTests(unittest.TestCase):
    """AC3: dispatched criterion wording restored; missing criteria added as not_reported."""

    def _package(self) -> dict:
        return broker.prepare_flash_work_package(
            {
                "work_package_id": "WP-CRIT-RESTORE",
                "allowed_writes": ["src/worker.py"],
                "acceptance_criteria": list(CRITERIA),
            },
            "implementation",
            "Implement change.",
        )

    def _outer(self, package: dict, criteria: list[dict], *, status: str = "completed") -> dict:
        return {
            "status": "SUCCESS",
            "model": MODEL,
            "structured_output": {
                "package_id": package["package_id"],
                "status": status,
                "summary": "done",
                "acceptance_criteria": criteria,
                "files_changed": [{"path": "src/worker.py", "change": "edited"}],
                "checks": [],
                "evidence": [],
                "claims": [],
                "research_coverage": [],
                "ambiguities": [],
                "risks": [],
                "next_action": "verify",
                "brain_verification_required": "required",
            },
        }

    def test_paraphrased_criterion_restored_by_id_and_caveat_kept(self) -> None:
        package = self._package()
        outer = self._outer(
            package,
            [
                {"id": "AC1", "criterion": "Focused unit tests pass cleanly.", "status": "passed", "evidence": ["pytest"]},
                {"id": "AC2", "criterion": "  NO FILES outside the allowlist change. ", "status": "passed", "evidence": ["diff"]},
            ],
        )
        caveats: list[dict[str, str]] = []
        structured, errors = broker.validate_flash_workhorse_result(outer, package, caveats_out=caveats)
        self.assertEqual(errors, [])
        self.assertEqual([c["code"] for c in caveats], ["acceptance_criterion_paraphrased"])
        self.assertEqual(structured["acceptance_criteria"][0]["criterion"], CRITERIA[0])
        self.assertEqual(structured["acceptance_criteria"][1]["criterion"], CRITERIA[1])

    def test_paraphrased_criterion_restored_by_position_without_ids(self) -> None:
        package = self._package()
        outer = self._outer(
            package,
            [
                {"criterion": "Focused unit tests pass cleanly.", "status": "passed", "evidence": ["pytest"]},
                {"criterion": CRITERIA[1], "status": "passed", "evidence": ["diff"]},
            ],
        )
        caveats: list[dict[str, str]] = []
        structured, errors = broker.validate_flash_workhorse_result(outer, package, caveats_out=caveats)
        self.assertEqual(errors, [])
        self.assertEqual([c["code"] for c in caveats], ["acceptance_criterion_paraphrased"])
        self.assertEqual(structured["acceptance_criteria"][0]["criterion"], CRITERIA[0])
        self.assertEqual(structured["acceptance_criteria"][1]["criterion"], CRITERIA[1])

    def test_missing_criterion_with_ids_added_as_not_reported_and_still_rejects(self) -> None:
        package = self._package()
        outer = self._outer(
            package,
            [
                {"id": "AC2", "criterion": "Files outside allowlist stay unchanged.", "status": "passed", "evidence": ["diff"]},
            ],
        )
        structured, errors = broker.validate_flash_workhorse_result(outer, package)
        self.assertTrue(any("missing acceptance criterion id(s): AC1" in e for e in errors), errors)
        ac_by_id = {item["id"]: item for item in structured["acceptance_criteria"]}
        self.assertEqual(set(ac_by_id), {"AC1", "AC2"})
        self.assertEqual(ac_by_id["AC2"]["criterion"], CRITERIA[1])
        self.assertEqual(ac_by_id["AC2"]["status"], "passed")
        self.assertEqual(ac_by_id["AC1"]["criterion"], CRITERIA[0])
        self.assertEqual(ac_by_id["AC1"]["status"], "not_reported")

    def test_missing_criterion_without_ids_added_as_not_reported_and_still_rejects(self) -> None:
        package = self._package()
        outer = self._outer(
            package,
            [
                {"criterion": "Focused unit tests pass.", "status": "passed", "evidence": ["pytest"]},
            ],
        )
        structured, errors = broker.validate_flash_workhorse_result(outer, package)
        self.assertTrue(any("count differs" in e for e in errors), errors)
        items = structured["acceptance_criteria"]
        self.assertEqual(len(items), 2)
        self.assertEqual(items[0]["criterion"], CRITERIA[0])
        self.assertEqual(items[0]["status"], "passed")
        self.assertEqual(items[1]["criterion"], CRITERIA[1])
        self.assertEqual(items[1]["status"], "not_reported")


class DecisionBriefFieldLimitErrorsTests(unittest.TestCase):
    """AC4: consult_decision brief validation errors name failing item, field, length, and limit."""

    def _valid_brief(self) -> dict:
        return {
            "decision": "Pick staging format.",
            "constraints": ["Keep hashes exact."],
            "options": [
                {"id": "A", "summary": "Option A"},
                {"id": "B", "summary": "Option B"},
            ],
            "proposed_choice": "A",
            "questions": ["Is A reversible?"],
            "evidence": [
                {"ref": "a.py:L1", "claim": "First", "excerpt": "ok"},
                {"ref": "b.py:L2", "claim": "Second", "excerpt": "ok"},
                {"ref": "c.py:L3", "claim": "Third", "excerpt": "ok"},
            ],
            "uncertainties": ["None."],
        }

    def test_evidence_claim_error_names_item_field_length_and_limit(self) -> None:
        brief = self._valid_brief()
        brief["evidence"][2]["claim"] = "c" * 751
        with self.assertRaises(ValueError) as ctx:
            broker._normalized_decision_brief(brief)
        self.assertEqual(
            str(ctx.exception),
            "brief evidence[2].claim is 751 characters; the limit is 750 (target 500)",
        )

    def test_evidence_ref_and_excerpt_errors_name_item_field_length_and_limit(self) -> None:
        brief_ref = self._valid_brief()
        brief_ref["evidence"][1]["ref"] = "r" * 751
        with self.assertRaises(ValueError) as ctx_ref:
            broker._normalized_decision_brief(brief_ref)
        self.assertEqual(
            str(ctx_ref.exception),
            "brief evidence[1].ref is 751 characters; the limit is 750 (target 500)",
        )

        brief_exc = self._valid_brief()
        brief_exc["evidence"][0]["excerpt"] = "e" * 1801
        with self.assertRaises(ValueError) as ctx_exc:
            broker._normalized_decision_brief(brief_exc)
        self.assertEqual(
            str(ctx_exc.exception),
            "brief evidence[0].excerpt is 1801 characters; the limit is 1800 (target 1200)",
        )

    def test_other_brief_field_limit_errors_name_field_length_and_limit(self) -> None:
        brief_dec = self._valid_brief()
        brief_dec["decision"] = "d" * 3001
        with self.assertRaisesRegex(
            ValueError, re.escape("brief.decision is 3001 characters; the limit is 3000 (target 2000)")
        ):
            broker._normalized_decision_brief(brief_dec)

        brief_opt_id = self._valid_brief()
        brief_opt_id["options"][1]["id"] = "i" * 85
        with self.assertRaisesRegex(
            ValueError, re.escape("brief options[1].id is 85 characters; the limit is 80")
        ):
            broker._normalized_decision_brief(brief_opt_id)

        brief_opt_sum = self._valid_brief()
        brief_opt_sum["options"][0]["summary"] = "s" * 1501
        with self.assertRaisesRegex(
            ValueError, re.escape("brief options[0].summary is 1501 characters; the limit is 1500 (target 1000)")
        ):
            broker._normalized_decision_brief(brief_opt_sum)

        for list_field, idx, length in (
            ("constraints", 0, 751),
            ("questions", 0, 751),
            ("uncertainties", 0, 751),
        ):
            with self.subTest(field=list_field):
                brief_list = self._valid_brief()
                brief_list[list_field][idx] = "x" * length
                with self.assertRaisesRegex(
                    ValueError,
                    re.escape(f"brief.{list_field}[{idx}] is {length} characters; the limit is 750 (target 500)"),
                ):
                    broker._normalized_decision_brief(brief_list)


def test_windows_temporary_directory_defaults_ignore_cleanup_errors() -> None:
    if os.name != "nt" or "PYTEST_CURRENT_TEST" not in os.environ:
        raise unittest.SkipTest("Windows pytest conftest TemporaryDirectory default applies only under pytest on Windows")
    td_default = tempfile.TemporaryDirectory()
    try:
        assert td_default._ignore_cleanup_errors is True
    finally:
        td_default.cleanup()

    td_explicit_false = tempfile.TemporaryDirectory(ignore_cleanup_errors=False)
    try:
        assert td_explicit_false._ignore_cleanup_errors is False
    finally:
        td_explicit_false.cleanup()

    # Real Windows WinError 32 sharing violation while a handle is open:
    # default ignores cleanup error; explicit ignore_cleanup_errors=False raises.
    td_race = tempfile.TemporaryDirectory()
    locked_handle = (Path(td_race.name) / "locked.txt").open("wb")
    try:
        td_race.cleanup()
    finally:
        locked_handle.close()
        td_race.cleanup()

    td_strict = tempfile.TemporaryDirectory(ignore_cleanup_errors=False)
    strict_handle = (Path(td_strict.name) / "locked.txt").open("wb")
    try:
        with unittest.TestCase().assertRaises(OSError):
            td_strict.cleanup()
    finally:
        strict_handle.close()
        td_strict.cleanup()


if __name__ == "__main__":
    unittest.main()
