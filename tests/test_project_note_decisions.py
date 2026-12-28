"""tests/test_project_note_decisions.py

Tests for WP-NOTE-DECISIONS:
- Rule 1: verified decisions in project_notes.render_brief first_touch.
- Rule 2: per-session active_project tracking, 6h cooldown, decision-id change re-emit,
  reset_turn_state survival, and PostToolUse project_map/project_brief/code_graph updates.
- Rule 3: file name beats folder in project_resolver.resolve.
- Safety: unreadable notes, corrupt state, child sessions fail open without raising.
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from unittest import mock

import pytest

import project_notes
import project_resolver
import routing_gate


@pytest.fixture(autouse=True)
def _isolate_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Isolate broker home, state dir, and registry strictly to tmp_path."""
    broker_home = tmp_path / "broker-home"
    state_dir = broker_home / "routing-gate"
    state_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("AGENT_BROKER_HOME", str(broker_home))
    monkeypatch.setattr(routing_gate, "BROKER_HOME", broker_home)
    monkeypatch.setattr(routing_gate, "STATE_DIR", state_dir)
    monkeypatch.setattr(routing_gate, "DB_PATH", broker_home / "state.sqlite")
    monkeypatch.setattr(routing_gate, "EVIDENCE_DIR", broker_home / "context-evidence")
    monkeypatch.delenv("AGENT_BROKER_CHILD", raising=False)
    monkeypatch.delenv("AGENT_BROKER_PROJECT_CONTEXT", raising=False)
    monkeypatch.delenv("AGENT_BROKER_PROJECT_NOTE_REMINDER", raising=False)
    project_resolver.clear_cache()
    yield
    project_resolver.clear_cache()


@pytest.fixture
def synthetic_registry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict:
    root_a = tmp_path / "synthetic-repos" / "alpha"
    out_a = tmp_path / "synthetic-out" / "alpha"
    root_b = tmp_path / "synthetic-repos" / "beta"
    out_b = tmp_path / "synthetic-out" / "beta"

    for d in (root_a, out_a, root_b, out_b):
        d.mkdir(parents=True, exist_ok=True)

    data = {
        "alpha": {
            "root": str(root_a),
            "out_dir": str(out_a),
            "aliases": ["big folder", "alpha-alias"],
            "group": "synth-group",
            "related": ["beta"],
            "start_here": "docs/alpha_start.md",
            "label": "Alpha Project",
        },
        "beta": {
            "root": str(root_b),
            "out_dir": str(out_b),
            "aliases": ["river map", "beta-alias"],
            "group": "synth-group",
            "related": ["alpha"],
            "start_here": "docs/beta_start.md",
            "label": "Beta Project",
        },
    }
    reg_file = tmp_path / "code-graph" / "projects.json"
    reg_file.parent.mkdir(parents=True, exist_ok=True)
    reg_file.write_text(json.dumps(data), encoding="utf-8")
    monkeypatch.setenv("AGENT_BROKER_CODE_GRAPH_PROJECTS", str(reg_file))
    project_resolver.clear_cache()
    return data


# --- AC1: Decisions in render_brief first_touch ---


def test_ac1_first_touch_verified_decisions_newest_first_cap_and_filters():
    pid = "proj-dec"
    entry = {"start_here": "docs/start.md"}

    # Non-verified decisions and non-decision notes must never appear under Owner decisions.
    project_notes.add_note(pid, "decision", "Pending decision hidden", status="pending", now="2026-10-07T09:00:00Z")
    project_notes.add_note(pid, "decision", "Disputed decision hidden", status="disputed", now="2026-10-07T09:01:00Z")
    project_notes.add_note(pid, "decision", "Superseded decision hidden", status="superseded", now="2026-10-07T09:02:00Z")
    project_notes.add_note(pid, "decision", "Expired decision hidden", status="expired", now="2026-10-07T09:03:00Z")
    project_notes.add_note(pid, "worked", "Verified worked is not a decision", status="verified", now="2026-10-07T09:04:00Z")

    ft_none = project_notes.render_brief(pid, entry=entry)["first_touch"]
    assert "Owner decisions:" not in ft_none
    for hidden in ("Pending decision", "Disputed decision", "Superseded decision", "Expired decision"):
        assert hidden not in ft_none

    # Add 3 verified decisions + 1 verified failed note.
    project_notes.add_note(pid, "decision", "Oldest verified decision", status="verified", now="2026-10-07T10:00:00Z")
    project_notes.add_note(pid, "decision", "Middle verified decision", status="verified", now="2026-10-07T11:00:00Z")
    project_notes.add_note(pid, "decision", "Newest verified decision", status="verified", now="2026-10-07T12:00:00Z")
    project_notes.add_note(pid, "failed", "Do not skip unit tests", status="verified", now="2026-10-07T12:05:00Z")

    ft = project_notes.render_brief(pid, entry=entry)["first_touch"]
    assert "Owner decisions: 1) Newest verified decision 2) Middle verified decision" in ft
    assert "Oldest verified decision" not in ft
    assert ft.index("Start: docs/start.md.") < ft.index("Owner decisions:") < ft.index("Avoid:")


def test_ac1_decision_word_boundary_truncation_sanitizing_and_480_growth(tmp_path: Path):
    cg_dir = tmp_path / "broker-home" / "code-graph"
    cg_dir.mkdir(parents=True, exist_ok=True)
    (cg_dir / "redact_terms.json").write_text(json.dumps(["secretword"]), encoding="utf-8")

    pid = "proj-dec-cap"
    entry = {"start_here": "docs/guide.md", "group": "grp", "related": ["other-proj"]}

    # Long text (>220 chars) with spaces -> cut on a word boundary to <=220 chars + "..."
    long_words = " ".join(f"word{i:03d}" for i in range(40))
    assert len(long_words) > 220
    project_notes.add_note(
        pid,
        "decision",
        long_words,
        status="verified",
        now="2026-10-07T12:00:00Z",
    )
    # Second decision with secret/path/redact term -> must be sanitized
    long_words_2 = ("Use secretword via C:\\Users\\dev\\file.py and " + " ".join(f"tok{i:03d}" for i in range(35)))[:390]
    project_notes.add_note(
        pid,
        "decision",
        long_words_2,
        status="verified",
        now="2026-10-07T11:00:00Z",
    )

    # Also add verified Avoid lessons so we confirm +480 cap allows decisions without crowding out Avoid/Brief
    project_notes.add_note(pid, "failed", "Avoid unverified migration " + "m" * 100, author="owner", status="verified")
    project_notes.add_note(pid, "pitfall", "Avoid lock contention " + "l" * 100, author="owner", status="verified")

    ft = project_notes.render_brief(pid, entry=entry)["first_touch"]
    assert "secretword" not in ft
    assert "<masked>" in ft
    assert "C:\\Users\\dev\\file.py" not in ft
    assert "<path>" in ft
    assert "Avoid:" in ft
    assert "Brief: project_brief op=get" in ft
    assert len(ft) <= 700 + 480

    # Verify each rendered decision item is at most 220 chars + "..."
    dec_start = ft.index("Owner decisions: ") + len("Owner decisions: ")
    dec_end = ft.index(" Avoid:")
    dec_body = ft[dec_start:dec_end]
    _, rest = dec_body.split("1) ", 1)
    item1, item2 = rest.split(" 2) ", 1)
    for item in (item1, item2):
        assert item.endswith("...")
        prefix = item[:-3]
        assert len(prefix) <= 220
        assert not prefix.endswith(" ")
    # Ensure word boundary on item1 (every token is whole "wordNNN")
    for tok in item1[:-3].split():
        assert tok.startswith("word") and len(tok) == 7


def test_ac1_without_verified_decisions_first_touch_byte_identical():
    pid = "proj-byte-ident"
    entry = {"start_here": "README.md", "group": "g1", "related": ["r1"]}
    project_notes.add_note(pid, "failed", "Lesson one", author="owner", status="verified")
    ft_no_dec = project_notes.render_brief(pid, entry=entry)["first_touch"]

    # Adding pending/disputed/superseded/expired decisions must leave first_touch byte-identical
    project_notes.add_note(pid, "decision", "Pending dec", status="pending")
    project_notes.add_note(pid, "decision", "Disputed dec", status="disputed")
    project_notes.add_note(pid, "decision", "Superseded dec", status="superseded")
    project_notes.add_note(pid, "decision", "Expired dec", status="expired")
    ft_after = project_notes.render_brief(pid, entry=entry)["first_touch"]

    assert ft_after == ft_no_dec
    assert len(ft_after) <= 700


# --- AC2 & AC4: Active project decision reminder, 6h cooldown, change re-emit ---


def test_ac2_active_project_decisions_cooldown_and_change(
    synthetic_registry: dict, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    d1 = project_notes.add_note("beta", "decision", "Always keep beta schema immutable.", status="verified", now="2026-10-07T10:00:00Z")
    reg = project_resolver.load_registry()
    project_notes.write_cache("beta", entry=reg["beta"])

    fake_now = [1_000_000.0]
    monkeypatch.setattr(time, "time", lambda: fake_now[0])

    sess = "sess-ac2"
    # Baseline unmatched prompt without active_project
    baseline = routing_gate.user_prompt_submit({
        "session_id": "sess-baseline",
        "prompt": "give me the status report now",
        "cwd": str(tmp_path),
    })
    baseline_ctx = baseline["hookSpecificOutput"]["additionalContext"]
    assert "Active project:" not in baseline_ctx

    # Turn 1: matches beta -> sets active_project and shows Rule 1 cached brief
    t1 = routing_gate.user_prompt_submit({
        "session_id": sess,
        "prompt": "inspect beta-alias now",
        "cwd": str(tmp_path),
    })
    t1_ctx = t1["hookSpecificOutput"]["additionalContext"]
    assert "Owner decisions: 1) Always keep beta schema immutable." in t1_ctx
    assert routing_gate._read_state(sess).get("active_project") == "beta"

    # Turn 2: unmatched prompt -> adds the one Active project line
    t2 = routing_gate.user_prompt_submit({
        "session_id": sess,
        "prompt": "give me the status report now",
        "cwd": str(tmp_path),
    })
    t2_ctx = t2["hookSpecificOutput"]["additionalContext"]
    active_lines = [ln for ln in t2_ctx.splitlines() if ln.startswith("Active project: ")]
    assert len(active_lines) == 1
    assert active_lines[0] == "Active project: beta. Owner decisions: 1) Always keep beta schema immutable."
    assert t2_ctx == f"{baseline_ctx}\n{active_lines[0]}"

    # Turn 3: within 6 hours -> does NOT repeat the Active project line
    fake_now[0] += 5 * 3600 + 59 * 60
    t3 = routing_gate.user_prompt_submit({
        "session_id": sess,
        "prompt": "give me the status report now",
        "cwd": str(tmp_path),
    })
    t3_ctx = t3["hookSpecificOutput"]["additionalContext"]
    assert "Active project:" not in t3_ctx
    assert t3_ctx == baseline_ctx

    # Turn 4: after 6 hours -> appears again
    fake_now[0] += 120.0
    t4 = routing_gate.user_prompt_submit({
        "session_id": sess,
        "prompt": "give me the status report now",
        "cwd": str(tmp_path),
    })
    t4_ctx = t4["hookSpecificOutput"]["additionalContext"]
    active_lines_4 = [ln for ln in t4_ctx.splitlines() if ln.startswith("Active project: ")]
    assert len(active_lines_4) == 1
    assert "Active project: beta. Owner decisions: 1) Always keep beta schema immutable." in active_lines_4[0]

    # Turn 5: within 6 hours of Turn 4, add a new verified decision -> appears again immediately
    fake_now[0] += 60.0
    d2 = project_notes.add_note(
        "beta",
        "decision",
        "Run beta smoke checks before merge.",
        status="verified",
        now="2026-10-07T11:00:00Z",
    )
    assert d2["id"] != d1["id"]
    t5 = routing_gate.user_prompt_submit({
        "session_id": sess,
        "prompt": "give me the status report now",
        "cwd": str(tmp_path),
    })
    t5_ctx = t5["hookSpecificOutput"]["additionalContext"]
    active_lines_5 = [ln for ln in t5_ctx.splitlines() if ln.startswith("Active project: ")]
    assert len(active_lines_5) == 1
    assert active_lines_5[0] == (
        "Active project: beta. Owner decisions: "
        "1) Run beta smoke checks before merge. "
        "2) Always keep beta schema immutable."
    )


def test_ac4_no_active_or_no_verified_decisions_matches_today(
    synthetic_registry: dict, tmp_path: Path
):
    base = routing_gate.user_prompt_submit({
        "session_id": "sess-ac4-base",
        "prompt": "give me the status report now",
        "cwd": str(tmp_path),
    })

    # alpha has only pending decision, no verified decisions
    project_notes.add_note("alpha", "decision", "Pending only", status="pending")
    sess = "sess-ac4-alpha"
    routing_gate.user_prompt_submit({
        "session_id": sess,
        "prompt": "check alpha-alias",
        "cwd": str(tmp_path),
    })
    assert routing_gate._read_state(sess).get("active_project") == "alpha"

    unmatched = routing_gate.user_prompt_submit({
        "session_id": sess,
        "prompt": "give me the status report now",
        "cwd": str(tmp_path),
    })
    assert unmatched == base


# --- AC3: reset_turn_state & PostToolUse tools ---


def test_ac3_reset_turn_state_and_post_tool_use_sets_active_project(
    synthetic_registry: dict, tmp_path: Path
):
    # 1. reset_turn_state keeps valid active_project & active_decisions_emitted, drops invalid
    sess_ok = "sess-ac3-reset-ok"
    routing_gate._write_state(
        sess_ok,
        {
            "active_project": "beta",
            "active_decisions_emitted": {"beta": {"ts": 12345.0, "note_ids": ["n_111111111111"]}},
            "mutated": True,
            "direct_labour_since_relief": 3,
        },
    )
    routing_gate.reset_turn_state(sess_ok)
    st_ok = routing_gate._read_state(sess_ok)
    assert st_ok.get("active_project") == "beta"
    assert st_ok.get("active_decisions_emitted") == {
        "beta": {"ts": 12345.0, "note_ids": ["n_111111111111"]}
    }
    assert "mutated" not in st_ok
    assert "direct_labour_since_relief" not in st_ok

    for idx, bad_ap in enumerate(("INVALID!", "", 123, ["beta"])):
        sid = f"sess-ac3-bad-ap-{idx}"
        routing_gate._write_state(sid, {"active_project": bad_ap, "active_decisions_emitted": "bad"})
        routing_gate.reset_turn_state(sid)
        st_bad = routing_gate._read_state(sid)
        assert "active_project" not in st_bad
        assert "active_decisions_emitted" not in st_bad

    # 2. Successful project_map, project_brief, code_graph with id or alias set active_project
    cases = [
        ("project_map", {"op": "brief", "project": "river map"}, {"ok": True}, "beta"),
        ("mcp__agent-switchboard__project_brief", {"op": "get", "project": "alpha-alias"}, {"content": [{"type": "text", "text": "{\"ok\": true}"}]}, "alpha"),
        ("mcp__agent_switchboard__code_graph", {"op": "locate", "project": "beta", "symbol": "fn"}, {"ok": True}, "beta"),
    ]
    for idx, (tool_name, tool_input, tool_resp, expected_id) in enumerate(cases):
        sid = f"sess-ac3-tool-{idx}"
        routing_gate.post_tool_use({
            "session_id": sid,
            "tool_name": tool_name,
            "tool_input": tool_input,
            "tool_response": tool_resp,
            "_switchboard_host": "claude",
        })
        assert routing_gate._read_state(sid).get("active_project") == expected_id

    # 3. Unregistered name or failed tool call does NOT set active_project
    sid_unreg = "sess-ac3-unreg"
    routing_gate.post_tool_use({
        "session_id": sid_unreg,
        "tool_name": "project_map",
        "tool_input": {"op": "brief", "project": "not-registered"},
        "tool_response": {"ok": True},
    })
    assert "active_project" not in routing_gate._read_state(sid_unreg)

    sid_fail = "sess-ac3-fail"
    routing_gate.post_tool_use({
        "session_id": sid_fail,
        "tool_name": "project_brief",
        "tool_input": {"op": "get", "project": "beta"},
        "tool_response": {"ok": False, "error": "failed"},
    })
    assert "active_project" not in routing_gate._read_state(sid_fail)

    # 4. Subsequent unmatched prompt after project_map(alias) emits beta's verified decision
    project_notes.add_note("beta", "decision", "Tool-activated beta decision", status="verified")
    sid_flow = "sess-ac3-flow"
    routing_gate.post_tool_use({
        "session_id": sid_flow,
        "tool_name": "mcp__agent_switchboard__project_map",
        "tool_input": {"op": "brief", "project": "river map"},
        "tool_response": {"ok": True},
    })
    res = routing_gate.user_prompt_submit({
        "session_id": sid_flow,
        "prompt": "give me the status report now",
        "cwd": str(tmp_path),
    })
    ctx = res["hookSpecificOutput"]["additionalContext"]
    assert "Active project: beta. Owner decisions: 1) Tool-activated beta decision" in ctx


# --- AC5: File name beats folder ---


def test_ac5_file_name_beats_folder_and_variants(synthetic_registry: dict, tmp_path: Path):
    reg = project_resolver.load_registry()

    # Exact Rule 3 example
    prompt = r"continue C:\work\Big Folder\docs\HANDOFF_river-map_2026.md"
    res = project_resolver.resolve(prompt, registry=reg)
    assert res.ids[0] == "beta"
    assert "alpha" in res.ids[1:]

    # End-to-end via routing_gate: primary is beta, alpha is in Also matched, active_project is beta
    sess = "sess-ac5"
    pointer = routing_gate._project_context_pointer(sess, prompt, cwd=str(tmp_path))
    assert "Switchboard project context: beta, alpha" in pointer or "project=beta" in pointer
    assert "Also matched: alpha" in pointer
    assert routing_gate._read_state(sess).get("active_project") == "beta"

    # Underscores and spaces equal hyphens in file names (POSIX path too)
    res_posix = project_resolver.resolve(
        "continue /work/Big Folder/docs/HANDOFF_river_map_2026.md", registry=reg
    )
    assert res_posix.ids[0] == "beta"
    assert "alpha" in res_posix.ids[1:]

    # Prompt naming only alpha (via folder or prose) still gives alpha
    res_folder_only = project_resolver.resolve(
        r"continue C:\work\Big Folder\docs\notes.md", registry=reg
    )
    assert res_folder_only.ids == ["alpha"]

    res_prose_alpha = project_resolver.resolve("check big folder", registry=reg)
    assert res_prose_alpha.ids == ["alpha"]

    # Prompt naming alpha in prose outside the path keeps today's order
    res_prose_and_path = project_resolver.resolve(
        r"check alpha and C:\work\Big Folder\docs\HANDOFF_river-map_2026.md", registry=reg
    )
    assert res_prose_and_path.ids[0] == "alpha"


# --- AC6: Fail-open on unreadable notes, corrupt state, and child sessions ---


def test_ac6_unreadable_notes_corrupt_state_and_child_session_fail_open(
    synthetic_registry: dict, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    # 1. Corrupt & unreadable notes.jsonl for beta
    notes_dir = tmp_path / "broker-home" / "projects" / "beta"
    notes_dir.mkdir(parents=True, exist_ok=True)
    notes_file = notes_dir / "notes.jsonl"
    notes_file.write_bytes(b"\xff\xfe{corrupt\n" + json.dumps({"type": "note", "id": "n_1", "kind": "decision", "status": "verified", "text": 123, "created_at": 999}).encode() + b"\n")

    assert project_notes.verified_decisions_summary("beta")["text"] == ""
    brief = project_notes.render_brief("beta")
    assert "Owner decisions:" not in brief["first_touch"]

    # Simulate OSError when reading notes log
    with mock.patch("builtins.open", side_effect=OSError("unreadable")):
        assert project_notes.verified_decisions_summary("beta")["text"] == ""
        assert project_notes.read_cached_first_touch("beta") is None

    # 2. Corrupt session state (non-JSON and wrong JSON types)
    for idx, corrupt_raw in enumerate((
        "{broken json",
        "[]",
        "null",
        json.dumps({"active_project": 123, "active_decisions_emitted": "oops", "project_context": "bad"}),
        json.dumps({"active_project": "nonexistent-proj", "active_decisions_emitted": {"beta": {"ts": "nan", "note_ids": 1}}}),
    )):
        sid = f"sess-corrupt-{idx}"
        routing_gate._session_path(sid).write_text(corrupt_raw, encoding="utf-8")
        routing_gate.reset_turn_state(sid)
        out = routing_gate.user_prompt_submit({
            "session_id": sid,
            "prompt": "give me the status report now",
            "cwd": str(tmp_path),
        })
        ctx = out.get("hookSpecificOutput", {}).get("additionalContext", "")
        assert "Active project:" not in ctx

    # 3. Child session adds nothing and never sets active_project
    project_notes.add_note("beta", "decision", "Child must not see this", status="verified")
    monkeypatch.setenv("AGENT_BROKER_CHILD", "1")
    child_sess = "sess-child-ac6"
    child_res = routing_gate.user_prompt_submit({
        "session_id": child_sess,
        "prompt": "inspect beta-alias",
        "cwd": str(tmp_path),
    })
    assert child_res["hookSpecificOutput"]["additionalContext"] == (
        "You are a Switchboard child: answer the request; do not delegate or consult."
    )
    routing_gate.post_tool_use({
        "session_id": child_sess,
        "tool_name": "project_map",
        "tool_input": {"op": "brief", "project": "beta"},
        "tool_response": {"ok": True},
    })
    assert routing_gate._project_context_pointer(child_sess, "give me the status report now") == ""
    assert "active_project" not in routing_gate._read_state(child_sess)


# --- WP-NOTE-DECISIONS-PERF: Linear-time path extraction & bounds ---


_PATHOLOGICAL_CASES = [
    ("unmatched_quote_slashes", "don't " + "ab/cd " * 10000),
    ("repeated_hyphen", "/ " + "a-" * 30000),
    ("repeated_plus", "/ " + "a+" * 30000),
    ("unmatched_quote_x_slash", "'" + "x/" * 30000),
    ("many_quoted_a_over_b", "It's the old a/b path. " * 9000),
    ("many_windows_dir_names", "C:\\" + "dir name\\" * 8000),
]


@pytest.mark.parametrize(
    "label,text",
    _PATHOLOGICAL_CASES,
    ids=[case[0] for case in _PATHOLOGICAL_CASES],
)
def test_perf_pathological_texts_linear_bounds(
    synthetic_registry: dict, label: str, text: str
):
    reg = project_resolver.load_registry()

    t0 = time.perf_counter()
    paths = project_resolver._extract_paths_from_text(text, set(), True)
    extract_elapsed = time.perf_counter() - t0
    assert extract_elapsed < 0.25, f"{label}: _extract_paths_from_text took {extract_elapsed:.3f}s"
    assert len(paths) <= 200

    t1 = time.perf_counter()
    res = project_resolver.resolve(text, registry=reg)
    resolve_elapsed = time.perf_counter() - t1
    assert resolve_elapsed < 1.0, f"{label}: resolve() took {resolve_elapsed:.3f}s"
    assert isinstance(res, project_resolver.Resolution)


def test_perf_100k_tail_path_offsets_and_file_name_beats_folder(synthetic_registry: dict):
    reg = project_resolver.load_registry()

    prefix = "ordinary prose without slashes. " * 3200
    assert len(prefix) > 100_000
    tail_folder = "C:\\work\\Big Folder\\docs\\"
    tail_file = "HANDOFF_river-map_2026.md"
    text = f"{prefix}{tail_folder}{tail_file}"
    assert len(text) > 100_000

    paths = project_resolver._extract_paths_from_text(text, set(), True)
    assert len(paths) == 1
    folder_start, folder_end, file_name = paths[0]
    assert file_name == tail_file
    assert text[folder_start:folder_end] == tail_folder
    assert text[folder_end:] == tail_file

    res = project_resolver.resolve(text, registry=reg)
    assert res.ids[0] == "beta"
    assert "alpha" in res.ids[1:]


def test_perf_100k_tail_path_preserved_when_head_exceeds_cap(synthetic_registry: dict):
    reg = project_resolver.load_registry()

    head_paths = "".join(f"dir{i}/file{i}.txt " for i in range(300))
    filler = "x " * 50_000
    tail_folder = "C:\\work\\Big Folder\\docs\\"
    tail_file = "HANDOFF_river-map_2026.md"
    text = f"{head_paths}{filler}{tail_folder}{tail_file}"
    assert len(text) > 100_000

    paths = project_resolver._extract_paths_from_text(text, set(), True)
    assert len(paths) <= 200
    folder_start, folder_end, file_name = paths[-1]
    assert file_name == tail_file
    assert text[folder_start:folder_end] == tail_folder

    res = project_resolver.resolve(text, registry=reg)
    assert res.ids[0] == "beta"
    assert "alpha" in res.ids[1:]


def test_perf_unscanned_middle_counts_as_ordinary_text(synthetic_registry: dict):
    reg = project_resolver.load_registry()

    head = "a " * 7000  # 14,000 chars (> 12,000)
    middle = "C:\\work\\Big Folder\\mid-docs\\notes.md "  # unscanned middle
    tail_padding = "b " * 7000  # 14,000 chars (> 12,000)
    tail_folder = "C:\\work\\Big Folder\\tail-docs\\"
    tail_file = "HANDOFF_river-map_2026.md"
    text = f"{head}{middle}{tail_padding}{tail_folder}{tail_file}"
    assert len(text) > 24_000

    paths = project_resolver._extract_paths_from_text(text, set(), True)
    assert len(paths) == 1
    fs, fe, fn = paths[0]
    assert fn == tail_file
    assert text[fs:fe] == tail_folder

    masked = project_resolver._mask_folder_spans(text, paths)
    assert middle in masked
    assert tail_folder not in masked
    assert tail_file in masked

    # Unscanned middle still matches alpha as ordinary text (not demoted to folder-only)
    res = project_resolver.resolve(text, registry=reg)
    assert "beta" in res.ids
    assert "alpha" in res.ids


def test_perf_bounds_quoted_segment_filename_folder_count():
    # Quoted path > 400 chars between quotes is not matched as quoted path
    long_quoted = '"dir (1)/' + ("a" * 393) + '"'
    assert len(long_quoted) == 403  # 401 inner chars
    assert project_resolver._QUOTED_PATH_RE.findall(long_quoted) == []

    ok_quoted = '"dir (1)/' + ("a" * 392) + '"'
    assert len(ok_quoted) == 402  # 400 inner chars
    assert len(project_resolver._QUOTED_PATH_RE.findall(ok_quoted)) == 1
    paths_ok = project_resolver._extract_paths_from_text(ok_quoted, set(), True)
    assert len(paths_ok) == 1
    assert paths_ok[0][2] == "a" * 392

    # Segment > 120 chars is not matched as a leading unquoted segment
    too_long_seg = ("s" * 121) + "/file.py"
    assert project_resolver._extract_paths_from_text(too_long_seg, set(), True) == []

    # File name capped at 160 chars
    long_fn = "dir/" + ("f" * 170)
    paths_fn = project_resolver._extract_paths_from_text(long_fn, set(), True)
    assert len(paths_fn) == 1
    assert len(paths_fn[0][2]) == 160

    # At most 40 folder segments in one unquoted path match
    forty_segs = "a/" * 40 + "tail.py"
    paths_40 = project_resolver._extract_paths_from_text(forty_segs, set(), True)
    assert len(paths_40) == 1
    assert paths_40[0][2] == "tail.py"
    assert forty_segs[paths_40[0][0] : paths_40[0][1]] == "a/" * 40
