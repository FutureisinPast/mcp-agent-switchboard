"""Tests for cli_copies."""

from __future__ import annotations

import ctypes
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import time

import pytest

import cli_copies


def _pid_alive(pid: int) -> bool:
    if os.name == "nt":
        handle = ctypes.windll.kernel32.OpenProcess(0x1000, False, int(pid))
        if not handle:
            return False
        try:
            code = ctypes.c_ulong()
            if not ctypes.windll.kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return False
            return code.value == 259  # STILL_ACTIVE
        finally:
            ctypes.windll.kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def _write_fake_claude_launcher(directory: Path, script_body: str) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    script = directory / "fake_claude.py"
    script.write_text(script_body, encoding="utf-8")
    if os.name == "nt":
        launcher = directory / "fake_claude.cmd"
        launcher.write_text(f'@echo off\r\n"{sys.executable}" "{script}" %*\r\n', encoding="utf-8")
        return launcher
    launcher = directory / "fake_claude"
    launcher.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{script}" "$@"\n', encoding="utf-8")
    launcher.chmod(0o755)
    return launcher


def test_extension_roots_env_and_default(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGENT_BROKER_IDE_EXTENSION_ROOTS", "")
    assert cli_copies.extension_roots() == []

    r1 = tmp_path / "ext1"
    r2 = tmp_path / "ext2"
    missing = tmp_path / "missing"
    r1.mkdir()
    r2.mkdir()
    monkeypatch.setenv("AGENT_BROKER_IDE_EXTENSION_ROOTS", f"{r1}{os.pathsep}{missing}{os.pathsep}{r2}")
    assert cli_copies.extension_roots() == [r1, r2]

    monkeypatch.delenv("AGENT_BROKER_IDE_EXTENSION_ROOTS", raising=False)
    fake_home = tmp_path / "home"
    (fake_home / ".antigravity-ide" / "extensions").mkdir(parents=True)
    (fake_home / ".vscode" / "extensions").mkdir(parents=True)
    (fake_home / ".cursor" / "extensions").mkdir(parents=True)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))
    assert cli_copies.extension_roots() == [
        fake_home / ".antigravity-ide" / "extensions",
        fake_home / ".vscode" / "extensions",
        fake_home / ".cursor" / "extensions",
    ]


def test_extension_copies_side_by_side_and_numeric_rank(tmp_path: Path) -> None:
    root_a = tmp_path / "root_a"
    root_b = tmp_path / "root_b"
    missing_root = tmp_path / "does_not_exist"

    old_codex = root_a / "openai.chatgpt-26.1209.3-win32-x64" / "bin" / "windows-x86_64" / "codex.exe"
    new_codex = root_a / "openai.chatgpt-26.1209.22210-win32-x64" / "bin" / "windows-x86_64" / "codex.exe"
    broken_codex = root_a / "openai.chatgpt-99.0.0-win32-x64"
    other_codex = root_b / "openai.chatgpt-26.1210.1" / "bin" / "linux-x64" / "codex"
    for exe in (old_codex, new_codex, other_codex):
        exe.parent.mkdir(parents=True, exist_ok=True)
        exe.write_bytes(b"bin")
    broken_codex.mkdir(parents=True)

    assert cli_copies.codex_extension_copies([root_a, missing_root, root_b]) == [
        str(new_codex),
        str(other_codex),
    ]

    old_claude = root_a / "anthropic.claude-code-2.1.3" / "resources" / "native-binary" / "claude.exe"
    new_claude = root_a / "anthropic.claude-code-2.1.12-win32-x64" / "resources" / "native-binary" / "claude.exe"
    broken_claude = root_a / "anthropic.claude-code-9.9.9"
    other_claude = root_b / "anthropic.claude-code-2.2.0" / "resources" / "native-binary" / "claude"
    for exe in (old_claude, new_claude, other_claude):
        exe.parent.mkdir(parents=True, exist_ok=True)
        exe.write_bytes(b"bin")
    broken_claude.mkdir(parents=True)

    assert cli_copies.claude_extension_copies([root_a, missing_root, root_b]) == [
        str(new_claude),
        str(other_claude),
    ]


def test_version_key_ordering_and_alpha() -> None:
    ordered = [
        "0.176.9",
        "0.177.0-1",
        "0.177.0-alpha",
        "0.177.0-alpha.1",
        "0.177.0-alpha.2",
        "0.177.0-alpha.2.1",
        "0.177.0-alpha.10",
        "0.177.0-beta.1",
        "codex-cli 0.177.0",
        "26.1209.3",
        "26.1209.22210",
    ]
    keys = [cli_copies.version_key(v) for v in ordered]
    assert all(k is not None for k in keys)
    assert keys == sorted(keys)
    assert cli_copies.version_key("no-version") is None
    assert cli_copies.version_key(None) is None


def test_newest_copy_ties_and_unknowns() -> None:
    versions = {"a": "0.177.0-alpha.2", "b": "0.177.0", "c": "0.177.0", "u1": None, "u2": "invalid"}
    assert cli_copies.newest_copy(["u1", "a", "b", "c"], version_of=versions.get) == "b"
    assert cli_copies.newest_copy(["u1", "u2"], version_of=versions.get) == "u1"
    assert cli_copies.newest_copy([], version_of=versions.get) is None


def test_cli_version_caching_and_failure_ttl(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    exe = tmp_path / "tool.exe"
    exe.write_bytes(b"v1")

    calls: list[list[str]] = []
    fake_now = [1000.0]
    mode = ["ok"]

    def fake_run(cmd, **kwargs):
        calls.append(cmd)
        assert kwargs["stdin"] is subprocess.DEVNULL
        if os.name == "nt":
            assert kwargs["creationflags"] == cli_copies.WINDOWS_NO_WINDOW
        if mode[0] == "fail":
            return subprocess.CompletedProcess(cmd, 1, "", "err")
        if mode[0] == "raise":
            raise subprocess.TimeoutExpired(cmd, 10)
        return subprocess.CompletedProcess(cmd, 0, f"{mode[0]}\n", "")

    monkeypatch.setattr(cli_copies.subprocess, "run", fake_run)
    monkeypatch.setattr(cli_copies.time, "monotonic", lambda: fake_now[0])

    mode[0] = "codex-cli 0.177.0"
    assert cli_copies.cli_version(exe) == "codex-cli 0.177.0"
    assert cli_copies.cli_version(exe) == "codex-cli 0.177.0"
    assert len(calls) == 1

    # Changed file signature forces re-probe; failure caches <= 60 s.
    exe.write_bytes(b"v2-longer")
    mode[0] = "fail"
    assert cli_copies.cli_version(exe) is None
    assert len(calls) == 2
    fake_now[0] += 30.0
    assert cli_copies.cli_version(exe) is None
    assert len(calls) == 2

    fake_now[0] += 31.0
    mode[0] = "codex-cli 0.178.0"
    assert cli_copies.cli_version(exe) == "codex-cli 0.178.0"
    assert len(calls) == 3

    # Exception also fails cleanly.
    exe.write_bytes(b"v3-even-longer")
    mode[0] = "raise"
    assert cli_copies.cli_version(exe) is None


def test_cli_version_real_script(tmp_path: Path) -> None:
    launcher = _write_fake_claude_launcher(
        tmp_path / "ver_real",
        'import sys\nif "--version" in sys.argv:\n    print("codex-cli 0.177.0-alpha.2.1")\n',
    )
    assert cli_copies.cli_version(launcher) == "codex-cli 0.177.0-alpha.2.1"


def test_probe_many_deadline_with_hanging_item() -> None:
    release = threading.Event()

    def work(item: str) -> str:
        if item == "hang":
            release.wait(timeout=5.0)
            return "late"
        if item == "boom":
            raise RuntimeError("fail")
        return f"ok:{item}"

    t0 = time.monotonic()
    try:
        res = cli_copies.probe_many(["fast", "boom", "hang"], work, deadline_seconds=0.15)
    finally:
        release.set()
    elapsed = time.monotonic() - t0
    assert res == {"fast": "ok:fast"}
    assert elapsed < 1.15


def test_codex_copies_cache_stale_empty_sig_and_prune(tmp_path: Path) -> None:
    home = tmp_path / "broker"
    p1 = tmp_path / "codex1.exe"
    p2 = tmp_path / "codex2.exe"
    p3 = tmp_path / "codex3.exe"
    p1.write_bytes(b"one")
    p2.write_bytes(b"two")
    p3.write_bytes(b"three")

    fetches: list[str] = []

    def fetch_ok(path: str):
        fetches.append(path)
        return [{"slug": "gpt-6-sol", "id": "gpt-6-sol", "priority": 1, "secret_junk": "drop"}]

    versions = {str(p1): "0.176.0", str(p2): "0.177.0", str(p3): "0.175.0"}
    res1 = cli_copies.codex_copies(home, [p1, p3], fetch_ok, version_of=versions.get, now=1000.0)
    assert [c.path for c in res1] == [str(p1), str(p3)]
    assert all(c.fresh for c in res1)
    assert res1[0].models == [{"slug": "gpt-6-sol", "id": "gpt-6-sol", "priority": 1}]
    assert len(fetches) == 2

    # Within TTL and unchanged signature: reused without calling fetch.
    fetches.clear()
    res2 = cli_copies.codex_copies(home, [p1], fetch_ok, version_of=versions.get, now=1200.0)
    assert fetches == []
    assert res2[0].fresh is True
    assert res2[0].models == [{"slug": "gpt-6-sol", "id": "gpt-6-sol", "priority": 1}]

    # p3 omitted from paths: out of result, kept on disk while file exists, pruned once deleted.
    cache_data = json.loads((home / "codex-models.json").read_text(encoding="utf-8"))
    assert os.path.normcase(os.path.abspath(str(p3))) in cache_data["copies"]
    p3.unlink()
    cli_copies.codex_copies(home, [p1], fetch_ok, version_of=versions.get, now=1201.0)
    cache_data = json.loads((home / "codex-models.json").read_text(encoding="utf-8"))
    assert os.path.normcase(os.path.abspath(str(p3))) not in cache_data["copies"]

    # Stale-on-failure and empty list never replace stored non-empty list.
    def fetch_none(path: str):
        return None

    def fetch_empty(path: str):
        return []

    stale_fail = cli_copies.codex_copies(home, [p1, p2], fetch_none, version_of=versions.get, now=2000.0)
    assert stale_fail[0].fresh is False
    assert stale_fail[0].models == [{"slug": "gpt-6-sol", "id": "gpt-6-sol", "priority": 1}]
    assert stale_fail[1].fresh is False
    assert stale_fail[1].models == []

    stale_empty = cli_copies.codex_copies(home, [p1], fetch_empty, version_of=versions.get, now=2001.0)
    assert stale_empty[0].fresh is False
    assert stale_empty[0].models == [{"slug": "gpt-6-sol", "id": "gpt-6-sol", "priority": 1}]

    # Changed file signature within TTL forces a fetch.
    p1.write_bytes(b"one-updated-size")
    fetches.clear()
    updated = cli_copies.codex_copies(home, [p1], fetch_ok, version_of=versions.get, now=1250.0)
    assert fetches == [str(p1)]
    assert updated[0].fresh is True

    # Write OSError never raises (home points to a regular file).
    bad_home = tmp_path / "not_a_dir"
    bad_home.write_text("x", encoding="utf-8")
    res_bad = cli_copies.codex_copies(bad_home, [p2], fetch_ok, version_of=versions.get, now=1000.0)
    assert len(res_bad) == 1 and res_bad[0].fresh is True


def test_best_codex_copy_and_copy_for_model() -> None:
    c_empty = cli_copies.CodexCopy("e", "9.9.9", [], True)
    c_unknown = cli_copies.CodexCopy("u", None, [{"slug": "m-u"}], True)
    c_old = cli_copies.CodexCopy("old", "0.176.0", [{"slug": "GPT-6-Sol", "id": "gpt-6-sol"}], True)
    c_new1 = cli_copies.CodexCopy("new1", "0.177.0", [{"id": "gpt-6-astra"}], True)
    c_new2 = cli_copies.CodexCopy("new2", "0.177.0", [{"slug": "gpt-6-sol"}], True)

    assert cli_copies.best_codex_copy([c_empty]) is None
    assert cli_copies.best_codex_copy([c_empty, c_unknown]) is c_unknown
    assert cli_copies.best_codex_copy([c_empty, c_unknown, c_old, c_new1, c_new2]) is c_new1

    assert cli_copies.copy_for_model([c_empty, c_old, c_new2], "gpt-6-sol") == "old"
    assert cli_copies.copy_for_model([c_old, c_new1], "GPT-6-ASTRA") == "new1"
    assert cli_copies.copy_for_model([c_old], "missing") is None


def test_read_claude_alias_kills_after_init_and_on_timeout(tmp_path: Path) -> None:
    pid_file = tmp_path / "child.pid"
    survived_file = tmp_path / "survived.txt"

    init_script = f"""
import json, os, sys, time
from pathlib import Path
Path({str(pid_file)!r}).write_text(str(os.getpid()), encoding="utf-8")
print("noise before json", flush=True)
print(json.dumps({{"type": "progress", "step": 1}}), flush=True)
print(json.dumps({{"type": "system", "subtype": "init", "model": "claude-opus-4-6[1m]"}}), flush=True)
time.sleep(30)
Path({str(survived_file)!r}).write_text("alive", encoding="utf-8")
"""
    launcher_init = _write_fake_claude_launcher(tmp_path / "init_case", init_script)

    t0 = time.monotonic()
    model = cli_copies.read_claude_alias(launcher_init, "opus", timeout=10)
    assert model == "claude-opus-4-6"
    assert time.monotonic() - t0 < 5.0
    pid = int(pid_file.read_text(encoding="utf-8"))
    time.sleep(0.1)
    assert not _pid_alive(pid)
    assert not survived_file.exists()

    pid_timeout = tmp_path / "timeout.pid"
    hang_dir = tmp_path / "timeout_case"
    hang_dir.mkdir()
    hang_script = f"""
import os, time
from pathlib import Path
Path({str(pid_timeout)!r}).write_text(str(os.getpid()), encoding="utf-8")
time.sleep(30)
"""
    launcher_hang = _write_fake_claude_launcher(hang_dir, hang_script)
    t1 = time.monotonic()
    assert cli_copies.read_claude_alias(launcher_hang, "opus", timeout=0.3) is None
    assert time.monotonic() - t1 < 5.0
    pid2 = int(pid_timeout.read_text(encoding="utf-8"))
    time.sleep(0.1)
    assert not _pid_alive(pid2)


def test_read_claude_alias_env_and_bad_output(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, object] = {}

    class FakeProc:
        def __init__(self, cmd, **kwargs):
            captured["cmd"] = cmd
            captured["kwargs"] = kwargs
            self.stdout = io.StringIO("not-json\n")
            self.killed = False

        def poll(self):
            return None if not self.killed else 1

        def kill(self):
            self.killed = True

        def wait(self, timeout=None):
            return 1

    fake_proc_holder: list[FakeProc] = []

    def fake_popen(cmd, **kwargs):
        proc = FakeProc(cmd, **kwargs)
        fake_proc_holder.append(proc)
        return proc

    monkeypatch.setattr(cli_copies.subprocess, "Popen", fake_popen)
    base_env = {
        "PATH": "x",
        "CLAUDECODE": "1",
        "CLAUDE_CODE_SESSION": "abc",
        "KEEP_ME": "yes",
    }
    res = cli_copies.read_claude_alias("claude.exe", "fable", env=base_env, timeout=5)
    assert res is None
    assert fake_proc_holder[0].killed is True
    assert captured["cmd"] == [
        "claude.exe",
        "-p",
        "ok",
        "--model",
        "fable",
        "--output-format",
        "stream-json",
        "--verbose",
        "--strict-mcp-config",
        "--no-session-persistence",
        "--setting-sources",
        "",
        "--tools",
        "",
    ]
    child_env = captured["kwargs"]["env"]  # type: ignore[index]
    assert "CLAUDECODE" not in child_env
    assert "CLAUDE_CODE_SESSION" not in child_env
    assert child_env["KEEP_ME"] == "yes"
    assert child_env["AGENT_BROKER_CHILD"] == "1"
    assert captured["kwargs"]["stdin"] is subprocess.DEVNULL  # type: ignore[index]


def test_scan_claude_ids_chunk_border_and_launchers(tmp_path: Path) -> None:
    chunk = cli_copies._SCAN_CHUNK_BYTES
    # Place valid and invalid IDs straddling exact chunk boundaries.
    buf = bytearray(b"\x00" * (chunk * 2 + 1024))
    split_valid = b"claude-opus-4-6"
    buf[chunk - 6 : chunk - 6 + len(split_valid)] = split_valid
    # Followed by -20251001 across chunk*2 boundary -> must be rejected.
    split_dated = b"claude-haiku-4-5-20251001"
    buf[chunk * 2 - 16 : chunk * 2 - 16 + len(split_dated)] = split_dated
    # Extra valid and invalid IDs in tail.
    tail_samples = (
        b" claude-fable-5-2 claude-sonnet-5 claude-opus-4-6 "
        b"claude-sonnet-4-123 claude-opus-123 claude-opus-4-20250514 "
    )
    buf[-len(tail_samples) :] = tail_samples

    binary = tmp_path / "claude.exe"
    binary.write_bytes(bytes(buf))
    assert cli_copies.scan_claude_ids(binary) == [
        "claude-opus-4-6",
        "claude-fable-5-2",
        "claude-sonnet-5",
    ]

    # Small text launcher without node_modules target returns [].
    shim_dir = tmp_path / "npm"
    shim_dir.mkdir()
    cmd_shim = shim_dir / "claude.cmd"
    cmd_shim.write_text("@echo off\r\nrem claude-opus-4-6\r\n", encoding="utf-8")
    ps1_shim = shim_dir / "claude.ps1"
    ps1_shim.write_text("# claude-opus-4-6\n", encoding="utf-8")
    text_shim = shim_dir / "claude"
    text_shim.write_text("#!/bin/sh\n# claude-opus-4-6\n", encoding="utf-8")
    assert cli_copies.scan_claude_ids(cmd_shim) == []
    assert cli_copies.scan_claude_ids(ps1_shim) == []
    assert cli_copies.scan_claude_ids(text_shim) == []

    # With bundled binary next to shim, scans bundled binary.
    bundled = shim_dir / "node_modules" / "@anthropic-ai" / "claude-code" / "bin" / "claude.exe"
    bundled.parent.mkdir(parents=True)
    bundled.write_bytes(b"\x00claude-sonnet-4-6\x00claude-fable-5-2\x00")
    assert cli_copies.scan_claude_ids(cmd_shim) == ["claude-sonnet-4-6", "claude-fable-5-2"]
    assert cli_copies.scan_claude_ids(ps1_shim) == ["claude-sonnet-4-6", "claude-fable-5-2"]
    assert cli_copies.scan_claude_ids(text_shim) == ["claude-sonnet-4-6", "claude-fable-5-2"]

    # Extensionless binary with NUL bytes is scanned directly, not treated as a text launcher.
    raw_bin = tmp_path / "claude"
    raw_bin.write_bytes(b"\x00ELF\x00claude-opus-4-6\x00")
    assert cli_copies.scan_claude_ids(raw_bin) == ["claude-opus-4-6"]


def test_claude_models_cache_partial_fallback_and_stale(tmp_path: Path) -> None:
    home = tmp_path / "broker"
    exe = tmp_path / "claude.exe"
    exe.write_bytes(b"v1")

    alias_calls: list[str] = []
    scan_calls: list[str] = []

    alias_map = {
        "opus": "claude-opus-4-6",
        "sonnet": "claude-sonnet-4-6",
        "haiku": "claude-haiku-4-5",
        "fable": "claude-fable-5-2",
    }
    scanned = ["claude-opus-4-6", "claude-fable-5-2"]

    def fake_read(path: str, alias: str):
        alias_calls.append(alias)
        return alias_map.get(alias)

    def fake_scan(path: str):
        scan_calls.append(path)
        return list(scanned)

    res1 = cli_copies.claude_models(
        home,
        exe,
        read_alias=fake_read,
        scan=fake_scan,
        version_of=lambda p: "2.1.50 (Claude Code)",
        now=1000.0,
    )
    assert res1 == {
        "path": str(exe),
        "version": "2.1.50 (Claude Code)",
        "aliases": alias_map,
        "ids": ["claude-opus-4-6", "claude-fable-5-2"],
        "fresh": True,
    }
    assert set(alias_calls) == set(cli_copies.CLAUDE_ALIASES)

    saved = json.loads((home / "claude-models.json").read_text(encoding="utf-8"))
    assert saved["schema"] == 1
    assert os.path.normcase(os.path.abspath(str(exe))) in saved["copies"]

    # Cache hit within TTL.
    alias_calls.clear()
    scan_calls.clear()
    res2 = cli_copies.claude_models(
        home, exe, read_alias=fake_read, scan=fake_scan, version_of=lambda p: "2.1.50", now=2000.0
    )
    assert alias_calls == []
    assert scan_calls == []
    assert res2["fresh"] is True

    # Partial failure + empty scan keeps previous alias and stored non-empty ids.
    alias_map = {"opus": "claude-opus-5-5", "sonnet": None, "haiku": None, "fable": "claude-fable-5-2"}
    scanned = []
    res3 = cli_copies.claude_models(
        home, exe, read_alias=fake_read, scan=fake_scan, version_of=lambda p: "2.1.50", now=30000.0
    )
    assert res3["fresh"] is True
    assert res3["aliases"]["opus"] == "claude-opus-5-5"
    assert res3["aliases"]["sonnet"] == "claude-sonnet-4-6"
    assert res3["ids"] == ["claude-opus-4-6", "claude-fable-5-2"]

    # Total failure marks fresh=False and retains stored values.
    alias_map = {}
    res4 = cli_copies.claude_models(
        home, exe, read_alias=fake_read, scan=fake_scan, version_of=lambda p: None, now=60000.0
    )
    assert res4["fresh"] is False
    assert res4["aliases"]["opus"] == "claude-opus-5-5"
    assert res4["ids"] == ["claude-opus-4-6", "claude-fable-5-2"]

    # Changed file signature forces refresh.
    exe.write_bytes(b"v2-updated")
    alias_calls.clear()
    alias_map = {"opus": "claude-opus-6-0"}
    res5 = cli_copies.claude_models(
        home, exe, read_alias=fake_read, scan=fake_scan, version_of=lambda p: "2.2.0", now=60010.0
    )
    assert set(alias_calls) == set(cli_copies.CLAUDE_ALIASES)

    saved = json.loads((home / "claude-models.json").read_text(encoding="utf-8"))
    assert saved["schema"] == 1
    assert os.path.normcase(os.path.abspath(str(exe))) in saved["copies"]
    assert res5["aliases"]["opus"] == "claude-opus-6-0"


def test_stored_codex_copies_signature_and_missing_cache(tmp_path: Path) -> None:
    home = tmp_path / "broker"
    p1 = tmp_path / "codex1.exe"
    p2 = tmp_path / "codex2.exe"
    p1.write_bytes(b"one")
    p2.write_bytes(b"two")
    assert cli_copies.stored_codex_copies(home, [p1, p2]) == []

    cli_copies.codex_copies(
        home, [p1], lambda _p: [{"slug": "gpt-6-sol"}], version_of=lambda _p: "0.176.0", now=1000.0
    )
    stored = cli_copies.stored_codex_copies(home, [p2, p1])
    assert [(c.path, c.version, c.fresh) for c in stored] == [(str(p1), "0.176.0", False)]
    assert stored[0].models == [{"slug": "gpt-6-sol"}]

    p1.write_bytes(b"one-updated-size")
    assert cli_copies.stored_codex_copies(home, [p1]) == []


def test_stored_claude_models_signature_and_missing_cache(tmp_path: Path) -> None:
    home = tmp_path / "broker"
    exe = tmp_path / "claude.exe"
    exe.write_bytes(b"claude")
    assert cli_copies.stored_claude_models(home, exe) is None

    cli_copies.claude_models(
        home,
        exe,
        read_alias=lambda _e, alias: "claude-opus-5-6" if alias == "opus" else None,
        scan=lambda _e: ["claude-opus-5-6"],
        version_of=lambda _p: "2.3.0",
        now=1000.0,
    )
    assert cli_copies.stored_claude_models(home, exe) == {
        "aliases": {"opus": "claude-opus-5-6"},
        "ids": ["claude-opus-5-6"],
        "version": "2.3.0",
    }

    exe.write_bytes(b"claude-updated-size")
    assert cli_copies.stored_claude_models(home, exe) is None
