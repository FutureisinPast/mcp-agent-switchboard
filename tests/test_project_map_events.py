"""tests/test_project_map_events.py

Tests for project_map_events module using isolated tmp_path homes only.
"""

from __future__ import annotations

import ast
import json
import multiprocessing
import os
from pathlib import Path
import subprocess
import sys
import threading
import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import project_map_events as pme  # noqa: E402
import project_notes  # noqa: E402


@pytest.fixture(autouse=True)
def _isolate_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGENT_BROKER_HOME", str(tmp_path))
    pme._WRITERS_CACHE.clear()


def _mp_append_worker(home_str: str, project: str, host: str, count: int, worker_tag: str) -> str:
    """Top-level importable worker for Windows 'spawn' multiprocessing tests."""
    writer = pme.EventWriter(project=project, home=home_str, host=host)
    for i in range(count):
        writer.append(
            "issue.opened",
            {"title": f"{worker_tag}-{i}", "text": f"body {i}", "status": "open", "kind": "bug"},
            actor={"host": host, "author": worker_tag},
            event_id=f"{worker_tag}-{os.getpid()}-{i:04d}",
        )
    return str(writer.segment_path)


def test_ac1_fsync_before_return_offset_and_layout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    project = "proj-alpha"
    # Verify placement next to project_notes' notes.jsonl when using default home (AGENT_BROKER_HOME=tmp_path)
    project_notes.add_note(project, "worked", "baseline note")
    notes_path = tmp_path / "projects" / project / "notes.jsonl"
    assert notes_path.is_file()

    calls: list[tuple[str, int]] = []
    real_fsync = os.fsync

    def spy_fsync(fd: int) -> None:
        size_at_fsync = os.fstat(fd).st_size
        calls.append(("fsync", size_at_fsync))
        real_fsync(fd)

    monkeypatch.setattr(os, "fsync", spy_fsync)

    writer = pme.EventWriter(project, host="antigravity")
    assert calls == []
    res1 = writer.append("issue.opened", {"title": "First issue", "text": "details"})
    assert len(calls) == 1
    seg_path = Path(res1["segment"])
    assert seg_path.parent == notes_path.parent / "events"
    assert seg_path.name == f"antigravity-{writer.pid}-{writer.start_ms}.jsonl"
    assert calls[0][1] == seg_path.stat().st_size
    assert res1["offset_end"] == seg_path.stat().st_size

    res2 = writer.append("issue.updated", {"status": "triaged"})
    assert len(calls) == 2
    assert res2["offset_end"] == seg_path.stat().st_size
    assert calls[1][1] == res2["offset_end"] > res1["offset_end"]

    # If fsync fails, append does not return normally
    def failing_fsync(fd: int) -> None:
        raise OSError("simulated fsync failure")

    monkeypatch.setattr(os, "fsync", failing_fsync)
    with pytest.raises(OSError, match="simulated fsync failure"):
        writer.append("issue.updated", {"status": "blocked"})
    monkeypatch.setattr(os, "fsync", spy_fsync)

    # Also verify explicit home argument
    custom_home = tmp_path / "explicit-home"
    w_explicit = pme.EventWriter(project, home=custom_home, host="cli")
    res3 = w_explicit.append("area.declared", {"name": "core", "path_globs": ["src/*.py"]})
    expected_dir = custom_home / "projects" / project / "events"
    assert Path(res3["segment"]).parent == expected_dir
    assert res3["offset_end"] == Path(res3["segment"]).stat().st_size


def test_ac2_two_spawned_processes_append_400_events(tmp_path: Path) -> None:
    project = "proj-mp"
    ctx = multiprocessing.get_context("spawn")
    p1 = ctx.Process(target=_mp_append_worker, args=(str(tmp_path), project, "host-a", 200, "workerA"))
    p2 = ctx.Process(target=_mp_append_worker, args=(str(tmp_path), project, "host-b", 200, "workerB"))
    p1.start()
    p2.start()
    p1.join(timeout=30)
    p2.join(timeout=30)
    assert p1.exitcode == 0
    assert p2.exitcode == 0

    segments = pme.list_segments(project, home=tmp_path)
    assert len(segments) == 2

    all_events = []
    for seg in segments:
        raw_lines = seg.read_text(encoding="utf-8").splitlines()
        assert len(raw_lines) == 200
        for raw_line in raw_lines:
            parsed = json.loads(raw_line)
            assert parsed["project"] == project
        events = [ev for ev, _ in pme.iter_events(seg)]
        assert len(events) == 200
        assert all("_corrupt" not in ev for ev in events)
        all_events.extend(events)

    assert len(all_events) == 400
    assert len({ev["id"] for ev in all_events}) == 400


def test_ac3_validation_errors_write_nothing(tmp_path: Path) -> None:
    # Missing / invalid projects
    for bad_project in ("", None, "../escape", "HasUpper"):
        with pytest.raises(ValueError):
            pme.EventWriter(bad_project, home=tmp_path)  # type: ignore[arg-type]

    writer = pme.EventWriter("proj-valid", home=tmp_path)

    # Unknown event type
    with pytest.raises(ValueError):
        writer.append("issue.deleted", {"title": "nope"})

    # Trust outside the 3 allowed values
    for bad_trust in ("trusted", "owner", "", None):
        with pytest.raises(ValueError):
            writer.append("issue.opened", {"title": "x"}, trust=bad_trust)  # type: ignore[arg-type]

    # Correction without refs.target_event
    for bad_refs in (None, {}, {"issue": "iss-1"}, {"target_event": ""}, {"target_event": "   "}):
        with pytest.raises(ValueError):
            writer.append("correction", {"reason": "fix"}, refs=bad_refs)

    # Invalid caller event_id
    for bad_id in ("short", "has spaces here", "newline_id_123\n", "a" * 121, "bad/slash/id"):
        with pytest.raises(ValueError):
            writer.append("issue.opened", {"title": "x"}, event_id=bad_id)

    # Line over 16 KB
    huge_list = ["a" * 1900 for _ in range(10)]  # 10 * 1900 > 16 KB
    with pytest.raises(ValueError):
        writer.append("attempt.finished", {"changed_files": huge_list})

    # Nothing should have been written or created
    assert not writer.segment_path.exists()
    assert pme.list_segments("proj-valid", home=tmp_path) == []

    # After one valid write, another failing write leaves segment bytes untouched
    ok = writer.append("issue.opened", {"title": "baseline"})
    before = writer.segment_path.read_bytes()
    with pytest.raises(ValueError):
        writer.append("attempt.finished", {"changed_files": huge_list})
    assert writer.segment_path.read_bytes() == before
    assert len(before) == ok["offset_end"]


def test_ac4_allowlists_drop_unknown_keys_and_bound_strings_lists_depth(tmp_path: Path) -> None:
    writer = pme.EventWriter("proj-bounds", home=tmp_path)
    long_text = "x" * 2500
    exact_2000 = "y" * 2000
    long_list = list(range(75))
    deep_fields = {"lvl1": {"lvl2": {"lvl3": {"lvl4": "deep-value"}}}}

    res = writer.append(
        "correction",
        {
            "reason": long_text,
            "summary": exact_2000,
            "fields": deep_fields,
            "unknown_payload_key": "secret-or-junk",
        },
        refs={"target_event": "evt-00000001", "bogus_ref": "drop-me"},
        actor={"host": "cli", "bogus_actor": "drop-me-too"},
    )
    assert set(res["dropped_keys"]) == {
        "actor.bogus_actor",
        "refs.bogus_ref",
        "payload.unknown_payload_key",
    }

    res2 = writer.append("commit.recorded", {"sha": "a" * 40, "files": long_list})
    assert res2["dropped_keys"] == []

    events = [ev for ev, _ in pme.iter_events(writer.segment_path)]
    assert len(events) == 2

    ev1 = events[0]
    assert "unknown_payload_key" not in ev1["payload"]
    assert "bogus_ref" not in ev1["refs"]
    assert "bogus_actor" not in ev1["actor"]
    assert len(ev1["payload"]["reason"]) <= pme.MAX_STRING_CHARS
    assert "truncated" in ev1["payload"]["reason"]
    assert ev1["payload"]["summary"] == exact_2000
    # Nesting depth > 3 is collapsed to a string
    assert isinstance(ev1["payload"]["fields"]["lvl1"]["lvl2"]["lvl3"], str)

    ev2 = events[1]
    assert ev2["payload"]["files"] == list(range(50))


def test_ac5_redaction_and_malformed_redact_terms(tmp_path: Path) -> None:
    cg_dir = tmp_path / "code-graph"
    cg_dir.mkdir(parents=True, exist_ok=True)
    redact_file = cg_dir / "redact_terms.json"
    redact_file.write_text(json.dumps(["OwnerPrivateCodename"]), encoding="utf-8")

    writer = pme.EventWriter("proj-redact", home=tmp_path)
    pem_block = "-----BEGIN RSA " "PRIVATE KEY-----\nMIIEfakeSecretBody123456\n-----END RSA PRIVATE KEY-----"
    sk_ant = "sk-ant-" "api03-FakeSecretValue987654"
    ghp_tok = "ghp_" "FakeGitHubToken1234567890"
    akia_key = "AKIA" + "0123456789ABCDEF"
    bearer_tok = "Bearer myTopSecretBearerToken999"
    pw_kv = "password=hunter2"
    keylike_hex = "api_key: " + "0123456789abcdef" * 2
    git_sha = "a1b2c3d4e5f60718293a4b5c6d7e8f9012345678"

    res = writer.append(
        "attempt.finished",
        {
            "status": "ok",
            "result_commit": git_sha,
            "summary": (
                f"keys: {sk_ant} {ghp_tok} {akia_key} {pw_kv} "
                f"auth={bearer_tok} pem={pem_block} {keylike_hex} "
                f"custom=ownerprivatecodename"
            ),
            "risks": ["xoxb-" "123456789-abcdef", "github_pat_" "1234567890abcd"],
        },
        actor={"author": "ownerprivatecodename", "host": "cli"},
        refs={"commit": git_sha, "receipt": "passwd=secret99"},
    )
    assert res["redactions"] >= 9

    raw = Path(res["segment"]).read_bytes()
    assert b"[REDACTED]" in raw
    for leaked in (
        b"sk-ant-",
        b"FakeSecretValue987654",
        b"ghp_",
        b"FakeGitHubToken",
        b"AKIA" b"0123456789ABCDEF",
        b"hunter2",
        b"myTopSecretBearerToken999",
        b"MIIEfakeSecretBody123456",
        b"PRIVATE KEY",
        b"ownerprivatecodename",
        b"OwnerPrivateCodename",
        b"xoxb-",
        b"github_pat_",
        b"secret99",
        b"0123456789abcdef0123456789abcdef",
    ):
        assert leaked not in raw
    # Standalone git SHA is preserved
    assert git_sha.encode("utf-8") in raw

    # Malformed redact_terms.json must not raise
    redact_file.write_text("{broken json", encoding="utf-8")
    res_malformed = writer.append("issue.opened", {"title": "still works"})
    assert res_malformed["redactions"] == 0

    redact_file.write_text(json.dumps({"not": "a list"}), encoding="utf-8")
    res_wrong_shape = writer.append("issue.opened", {"title": "also works"})
    assert res_wrong_shape["redactions"] == 0


def test_ac6_torn_tail_handling(tmp_path: Path) -> None:
    writer = pme.EventWriter("proj-torn", home=tmp_path)
    res1 = writer.append("issue.opened", {"title": "Complete event 1"}, event_id="evt-complete-0001")
    seg = Path(res1["segment"])

    # Append a torn partial line (no trailing newline)
    ev2_obj = {
        "v": 1,
        "id": "evt-complete-0002",
        "ts": "2026-11-25T10:00:00Z",
        "project": "proj-torn",
        "type": "issue.closed",
        "actor": {},
        "refs": {},
        "causes": [],
        "trust": "machine",
        "payload": {"status": "closed"},
    }
    ev2_line = (json.dumps(ev2_obj, separators=(",", ":")) + "\n").encode("utf-8")
    split = len(ev2_line) // 2
    with open(seg, "ab") as f:
        f.write(ev2_line[:split])

    first_pass = list(pme.iter_events(seg))
    assert len(first_pass) == 1
    assert first_pass[0][0]["id"] == "evt-complete-0001"
    last_offset = first_pass[-1][1]
    assert last_offset == res1["offset_end"]

    # Complete the torn line and resume from last_offset
    with open(seg, "ab") as f:
        f.write(ev2_line[split:])

    second_pass = list(pme.iter_events(seg, start_offset=last_offset))
    assert len(second_pass) == 1
    assert second_pass[0][0]["id"] == "evt-complete-0002"
    assert second_pass[0][1] == seg.stat().st_size


def test_ac7_corrupt_complete_line_and_reader_never_modifies_file(tmp_path: Path) -> None:
    writer = pme.EventWriter("proj-corrupt", home=tmp_path)
    r1 = writer.append("issue.opened", {"title": "good 1"}, event_id="evt-good-0001")
    seg = Path(r1["segment"])

    corrupt_offset_1 = seg.stat().st_size
    bad_json = b"{not valid json\n"
    corrupt_offset_2 = corrupt_offset_1 + len(bad_json)
    bad_envelope = b'{"v":1,"id":"evt-bad-0001","type":"unknown.type"}\n'

    with open(seg, "ab") as f:
        f.write(bad_json)
        f.write(bad_envelope)

    writer.append("issue.closed", {"status": "done"}, event_id="evt-good-0002")

    before_bytes = seg.read_bytes()
    items = list(pme.iter_events(seg))
    after_bytes = seg.read_bytes()

    assert after_bytes == before_bytes
    assert len(items) == 4
    assert items[0][0]["id"] == "evt-good-0001"

    m1, off1 = items[1]
    assert m1["_corrupt"] is True
    assert m1["offset"] == corrupt_offset_1
    assert "reason" in m1 and m1["reason"]
    assert off1 == corrupt_offset_2

    m2, _ = items[2]
    assert m2["_corrupt"] is True
    assert m2["offset"] == corrupt_offset_2

    assert items[3][0]["id"] == "evt-good-0002"


def test_ac8_deterministic_id_upcast_list_segments_and_get_writer(tmp_path: Path) -> None:
    writer = pme.get_writer("proj-misc", home=tmp_path, host="host1")
    assert writer is pme.get_writer("proj-misc", home=str(tmp_path), host="host1")
    assert writer is not pme.get_writer("proj-misc", home=tmp_path, host="host2")

    det_id = "import:commit:deadbeef1234"
    res = writer.append("commit.recorded", {"sha": "deadbeef" * 5}, event_id=det_id)
    assert res["id"] == det_id

    events = [ev for ev, _ in pme.iter_events(writer.segment_path)]
    assert events[0]["id"] == det_id

    # upcast passes v1 through and raises ValueError on v99 (and v0/v2)
    v1_ev = events[0]
    assert pme.upcast(v1_ev) is v1_ev
    for bad_v in (99, 0, 2, "1", True):
        with pytest.raises(ValueError):
            pme.upcast({**v1_ev, "v": bad_v})

    # list_segments sorted by name
    events_dir = tmp_path / "projects" / "proj-misc" / "events"
    (events_dir / "z-seg-3.jsonl").write_text("", encoding="utf-8")
    (events_dir / "a-seg-1.jsonl").write_text("", encoding="utf-8")
    listed = pme.list_segments("proj-misc", home=tmp_path)
    names = [p.name for p in listed]
    assert names == sorted(names)
    assert names[0] == "a-seg-1.jsonl"
    assert names[-1] == "z-seg-3.jsonl"


def test_ac9_imports_stdlib_and_project_notes_only(tmp_path: Path) -> None:
    src = (REPO_ROOT / "project_map_events.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom):
            if node.module:
                imported.add(node.module.split(".")[0])

    assert "agent_broker_mcp" not in imported
    allowed_local = {"project_notes", "atomic_io"}
    non_stdlib = imported - sys.stdlib_module_names
    assert non_stdlib <= allowed_local

    # Runtime check in clean Python interpreter
    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys, project_map_events; assert 'agent_broker_mcp' not in sys.modules",
        ],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr


def test_thread_safety_and_all_event_types_covered(tmp_path: Path) -> None:
    assert frozenset(pme.PAYLOAD_FIELDS.keys()) == pme.EVENT_TYPES

    writer = pme.EventWriter("proj-threads", home=tmp_path, host="mt")
    errors: list[BaseException] = []

    def _worker(tid: int) -> None:
        try:
            for i in range(25):
                writer.append("note.linked", {"note_id": f"n_{tid}_{i}", "kind": "worked"})
        except BaseException as exc:  # pragma: no cover
            errors.append(exc)

    threads = [threading.Thread(target=_worker, args=(t,)) for t in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert not errors
    events = [ev for ev, _ in pme.iter_events(writer.segment_path)]
    assert len(events) == 100
    assert len({ev["id"] for ev in events}) == 100
