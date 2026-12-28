"""Windows background-process lifecycle regressions."""
from __future__ import annotations

import ast
import contextlib
import ctypes
import inspect
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import agent_broker_entry as entry  # noqa: E402
import agent_broker_mcp as broker  # noqa: E402

_REAL_START_FLASH_WORKER = broker.start_flash_request_worker


class _Kernel32:
    def __init__(self, attached: int):
        self.attached = attached

    @staticmethod
    def GetConsoleWindow():
        return 123

    def GetConsoleProcessList(self, _buffer, _length):
        return self.attached


class _User32:
    def __init__(self):
        self.calls = []

    def ShowWindow(self, hwnd, mode):
        self.calls.append((hwnd, mode))
        return 1


class BackgroundConsoleTests(unittest.TestCase):
    def test_private_frozen_serve_console_is_hidden(self):
        user32 = _User32()
        windll = mock.Mock(kernel32=_Kernel32(1), user32=user32)
        with mock.patch.object(entry.os, "name", "nt"), \
             mock.patch.object(entry.sys, "frozen", True, create=True), \
             mock.patch.object(ctypes, "windll", windll, create=True):
            hidden = entry._hide_private_console_for_background_mode("serve")
        self.assertTrue(hidden)
        self.assertEqual(user32.calls, [(123, 0)])

    def test_shared_user_console_is_never_hidden(self):
        user32 = _User32()
        windll = mock.Mock(kernel32=_Kernel32(2), user32=user32)
        with mock.patch.object(entry.os, "name", "nt"), \
             mock.patch.object(entry.sys, "frozen", True, create=True), \
             mock.patch.object(ctypes, "windll", windll, create=True):
            hidden = entry._hide_private_console_for_background_mode("bridge")
        self.assertFalse(hidden)
        self.assertEqual(user32.calls, [])

    def test_every_production_subprocess_declares_windows_creation_flags(self):
        for name in ("agent_broker_mcp.py", "setup.py", "evidence_probe.py"):
            source = (REPO_ROOT / name).read_text(encoding="utf-8")
            tree = ast.parse(source)
            # ast.get_source_segment re-splits the whole file per call (quadratic on a
            # 19k-line module); split once and slice.
            source_lines = source.encode("utf-8").splitlines(True)

            def segment(node):
                if node.end_lineno is None:
                    return None
                if node.lineno == node.end_lineno:
                    return source_lines[node.lineno - 1][node.col_offset:node.end_col_offset].decode("utf-8")
                parts = [source_lines[node.lineno - 1][node.col_offset:]]
                parts.extend(source_lines[node.lineno:node.end_lineno - 1])
                parts.append(source_lines[node.end_lineno - 1][:node.end_col_offset])
                return b"".join(parts).decode("utf-8")

            missing = []
            weak = []
            flag_assignments = {}
            for candidate in ast.walk(tree):
                if isinstance(candidate, (ast.Assign, ast.AnnAssign)):
                    targets = candidate.targets if isinstance(candidate, ast.Assign) else [candidate.target]
                    value = candidate.value
                    for target in targets:
                        if isinstance(target, ast.Name) and value is not None:
                            flag_assignments.setdefault(target.id, []).append(segment(value) or "")
            for node in ast.walk(tree):
                func = node.func if isinstance(node, ast.Call) else None
                if not (
                    isinstance(func, ast.Attribute)
                    and isinstance(func.value, ast.Name)
                    and func.value.id == "subprocess"
                    and func.attr in {"run", "Popen"}
                ):
                    continue
                if not any(keyword.arg == "creationflags" for keyword in node.keywords):
                    missing.append(node.lineno)
                    continue
                value = next(keyword.value for keyword in node.keywords if keyword.arg == "creationflags")
                expression = segment(value) or ""
                carries_no_window = "NO_WINDOW" in expression
                if isinstance(value, ast.Name):
                    carries_no_window = carries_no_window or any(
                        "NO_WINDOW" in assignment for assignment in flag_assignments.get(value.id, [])
                    )
                if not carries_no_window:
                    weak.append((node.lineno, expression))
            self.assertEqual(missing, [], f"{name} subprocess calls missing creationflags")
            self.assertEqual(weak, [], f"{name} subprocess calls lack a CREATE_NO_WINDOW contract")

    def test_run_detached_call_sites_are_only_persistent_ui_launchers(self):
        tree = ast.parse((REPO_ROOT / "agent_broker_mcp.py").read_text(encoding="utf-8"))
        parents = []
        for function in (node for node in ast.walk(tree) if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))):
            for node in ast.walk(function):
                if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "run_detached":
                    parents.append(function.name)
        self.assertEqual(sorted(parents), ["launch_ide_host", "launch_ide_host", "launch_windows_app"])

    def test_run_detached_returns_explicit_persistent_unmanaged_metadata(self):
        proc = mock.Mock(pid=4321)
        with mock.patch.object(broker.os, "name", "nt"), \
             mock.patch.object(broker.subprocess, "CREATE_NO_WINDOW", 0x08000000, create=True), \
             mock.patch.object(broker.subprocess, "Popen", return_value=proc) as popen:
            result = broker.run_detached(["ui.exe", "--open"], cwd="C:\\workspace")
        self.assertTrue(result["ok"])
        self.assertEqual(result["pid"], 4321)
        self.assertEqual(result["lifecycle"], "persistent_external_ui")
        self.assertFalse(result["managed"])
        self.assertIn("not waited or terminated", result["reconciliation"])
        kwargs = popen.call_args.kwargs
        self.assertEqual(kwargs["creationflags"], 0x08000000)
        self.assertIs(kwargs["stdin"], subprocess.DEVNULL)
        self.assertIs(kwargs["stdout"], subprocess.DEVNULL)
        self.assertIs(kwargs["stderr"], subprocess.DEVNULL)
        proc.wait.assert_not_called()
        proc.terminate.assert_not_called()
        proc.kill.assert_not_called()

    def test_run_process_timeout_kills_tree_then_communicates_to_reap(self):
        proc = mock.Mock(pid=77, returncode=None)
        proc.communicate.side_effect = [
            subprocess.TimeoutExpired(["worker"], 3, output="partial", stderr="warning"),
            ("after-kill", "after-error"),
        ]
        with mock.patch.object(broker.subprocess, "Popen", return_value=proc), \
             mock.patch.object(broker, "kill_process_tree") as kill_tree:
            code, stdout, stderr = broker.run_process(["worker"], ".", timeout=3)
        self.assertEqual(code, 124)
        kill_tree.assert_called_once_with(proc)
        self.assertEqual(proc.communicate.call_count, 2)
        self.assertIn("partial", stdout)
        self.assertIn("after-kill", stdout)
        self.assertIn("timed out after 3 seconds", stderr)

    def test_async_worker_launchers_keep_hidden_detached_pid_and_completion_contracts(self):
        for start_name, run_name, table in (
            ("start_codex_request_worker", "run_codex_request_worker", "codex_requests"),
            ("start_claude_request_worker", "run_claude_request_worker", "claude_requests"),
        ):
            start_source = inspect.getsource(getattr(broker, start_name))
            run_source = inspect.getsource(getattr(broker, run_name))
            for marker in ("CREATE_NO_WINDOW", "CREATE_NEW_PROCESS_GROUP"):
                self.assertIn(marker, start_source, f"{start_name}: {marker}")
            for forbidden in ("DETACHED_PROCESS", "CREATE_NEW_CONSOLE"):
                self.assertNotIn(forbidden, start_source, f"{start_name}: {forbidden}")
            self.assertIn("worker_pid = ?", start_source)
            self.assertIn("proc.pid", start_source)
            self.assertIn("status = 'error'", start_source)
            self.assertIn(table, run_source)
            self.assertIn("worker_completed_at", run_source)
            self.assertIn("completed_at", run_source)

        flash_start_source = inspect.getsource(_REAL_START_FLASH_WORKER)
        for marker in ("CREATE_NO_WINDOW", "CREATE_NEW_PROCESS_GROUP"):
            self.assertIn(marker, flash_start_source, f"start_flash_request_worker: {marker}")
        for forbidden in ("DETACHED_PROCESS", "CREATE_NEW_CONSOLE"):
            self.assertNotIn(forbidden, flash_start_source, f"start_flash_request_worker: {forbidden}")
        self.assertIn("worker_pid = ?", flash_start_source)
        self.assertIn("proc.pid", flash_start_source)
        self.assertIn("_flash_finalize_failure", flash_start_source)
        for run_verb in ("run-flash-request", "run-decision-evaluator", "run-gemini-consult"):
            self.assertIn(run_verb, flash_start_source)

        finalize_source = inspect.getsource(broker._flash_finalize_row)
        self.assertIn("flash_requests", finalize_source)
        self.assertIn("worker_completed_at", finalize_source)
        self.assertIn("completed_at", finalize_source)
        for run_name in (
            "run_flash_request_worker",
            "run_decision_evaluator_worker",
            "run_gemini_consult_worker",
        ):
            run_source = inspect.getsource(getattr(broker, run_name))
            self.assertIn("flash_requests", run_source, run_name)

    def test_no_worker_or_helper_launch_uses_detached_or_new_console(self):
        source = (REPO_ROOT / "agent_broker_mcp.py").read_text(encoding="utf-8")
        self.assertNotIn("DETACHED_PROCESS", source)
        self.assertNotIn("CREATE_NEW_CONSOLE", source)

    def test_worker_launchers_use_no_window_and_new_process_group_on_windows(self):
        no_window = 0x08000000
        new_group = 0x00000200
        expected_flags = no_window | new_group
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_root = Path(tmpdir)
            db_path = tmp_root / "state.sqlite"
            opened_conns = []
            orig_db_connect = broker.db_connect

            def tracked_connect():
                conn = orig_db_connect()
                opened_conns.append(conn)
                return conn

            try:
                with mock.patch.object(broker, "BROKER_DIR", tmp_root), \
                     mock.patch.object(broker, "DB_PATH", db_path), \
                     mock.patch.object(broker, "LOG_PATH", tmp_root / "broker.log"), \
                     mock.patch.object(broker, "CONFIG_PATH", tmp_root / "config.json"), \
                     mock.patch.object(broker, "_worker_log_path", side_effect=lambda kind, rid, *_a, **_kw: tmp_root / f"{kind}-{rid}.log"), \
                     mock.patch.object(broker, "db_connect", side_effect=tracked_connect), \
                     mock.patch.object(broker.os, "name", "nt"), \
                     mock.patch.object(broker.subprocess, "CREATE_NO_WINDOW", no_window, create=True), \
                     mock.patch.object(broker.subprocess, "CREATE_NEW_PROCESS_GROUP", new_group, create=True):
                    broker.init_db()
                    with contextlib.closing(broker.db_connect()) as conn, conn:
                        conn.execute(
                            "INSERT INTO codex_requests (id, project, root_path, prompt, status, created_at) "
                            "VALUES (?, ?, ?, ?, 'queued', '2026-12-25T00:00:00Z')",
                            ("codex-1", "proj", tmpdir, "prompt"),
                        )
                        conn.execute(
                            "INSERT INTO claude_requests (id, project, root_path, prompt, status, created_at, target_model, cli_model) "
                            "VALUES (?, ?, ?, ?, 'queued', '2026-12-25T00:00:00Z', 'sonnet', 'sonnet')",
                            ("claude-1", "proj", tmpdir, "prompt"),
                        )
                        for rid, task_kind in (
                            ("flash-1", "research"),
                            ("eval-1", broker.DECISION_EVALUATOR_TASK_KIND),
                            ("gemini-1", broker.GEMINI_CONSULT_TASK_KIND),
                        ):
                            conn.execute(
                                "INSERT INTO flash_requests (id, project, root_path, prompt, status, created_at, task_kind) "
                                "VALUES (?, ?, ?, ?, 'queued', '2026-12-25T00:00:00Z', ?)",
                                (rid, "proj", tmpdir, "prompt", task_kind),
                            )

                    cases = [
                        (broker.start_codex_request_worker, "codex-1", "run-codex-request"),
                        (broker.start_claude_request_worker, "claude-1", "run-claude-request"),
                        (_REAL_START_FLASH_WORKER, "flash-1", "run-flash-request"),
                        (_REAL_START_FLASH_WORKER, "eval-1", "run-decision-evaluator"),
                        (_REAL_START_FLASH_WORKER, "gemini-1", "run-gemini-consult"),
                    ]
                    for idx, (starter, rid, expected_verb) in enumerate(cases, start=9001):
                        proc = mock.Mock(pid=idx)
                        with mock.patch.object(broker.subprocess, "Popen", return_value=proc) as popen:
                            res = starter(rid)
                        self.assertTrue(res.get("started"), f"{rid}: {res}")
                        self.assertEqual(res.get("pid"), idx)
                        args = popen.call_args.args[0]
                        kwargs = popen.call_args.kwargs
                        self.assertIn(expected_verb, args)
                        self.assertEqual(kwargs["creationflags"], expected_flags)
                        self.assertIs(kwargs["stdin"], subprocess.DEVNULL)
                        self.assertEqual(kwargs["env"].get("PYINSTALLER_RESET_ENVIRONMENT"), "1")
            finally:
                for conn in opened_conns:
                    try:
                        conn.close()
                    except Exception:
                        pass

    def test_worker_run_modes_hide_private_console_and_preserve_shared_console(self):
        worker_modes = (
            "bridge",
            "run-codex-request",
            "run-claude-request",
            "run-flash-request",
            "run-decision-evaluator",
            "run-gemini-consult",
        )
        for mode in worker_modes:
            user32_private = _User32()
            windll_private = mock.Mock(kernel32=_Kernel32(1), user32=user32_private)
            with mock.patch.object(entry.os, "name", "nt"), \
                 mock.patch.object(entry.sys, "frozen", True, create=True), \
                 mock.patch.object(ctypes, "windll", windll_private, create=True):
                self.assertTrue(entry._hide_private_console_for_background_mode(mode), mode)
            self.assertEqual(user32_private.calls, [(123, 0)], mode)

            user32_shared = _User32()
            windll_shared = mock.Mock(kernel32=_Kernel32(2), user32=user32_shared)
            with mock.patch.object(entry.os, "name", "nt"), \
                 mock.patch.object(entry.sys, "frozen", True, create=True), \
                 mock.patch.object(ctypes, "windll", windll_shared, create=True):
                self.assertFalse(entry._hide_private_console_for_background_mode(mode), mode)
            self.assertEqual(user32_shared.calls, [], mode)

        for interactive_mode in ("doctor", "version", "setup"):
            user32_interactive = _User32()
            windll_interactive = mock.Mock(kernel32=_Kernel32(1), user32=user32_interactive)
            with mock.patch.object(entry.os, "name", "nt"), \
                 mock.patch.object(entry.sys, "frozen", True, create=True), \
                 mock.patch.object(ctypes, "windll", windll_interactive, create=True):
                self.assertFalse(
                    entry._hide_private_console_for_background_mode(interactive_mode),
                    interactive_mode,
                )
            self.assertEqual(user32_interactive.calls, [], interactive_mode)


if __name__ == "__main__":
    unittest.main()
