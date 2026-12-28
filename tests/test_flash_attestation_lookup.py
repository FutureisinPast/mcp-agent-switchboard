"""Tests for boundary-aware Flash package lookup, bounded attestation polling,
slug fallback on empty/missing catalog, and single-line attestation diagnostics
(WP-1078-ATTEST).

All filesystem state lives under pytest's tmp_path and external CLI / catalog /
home / clock / sleep helpers are monkeypatched; no real agy or home files are used.
"""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path
from unittest import mock

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import agent_broker_mcp as broker  # noqa: E402
import flash_manifest as fm  # noqa: E402

HYDROGEN_ID = "gemini-4-hydrogen-high"
HYDROGEN_DISPLAY = "Gemini 4 Hydrogen (High)"
HYDROGEN_XHIGH_ID = "gemini-4-hydrogen-xhigh"
HYDROGEN_XHIGH_DISPLAY = "Gemini 4 Hydrogen (XHigh)"
OTHER_ID = "gemini-3.6-flash-high"
OTHER_DISPLAY = "Gemini 3.6 Flash (High)"
CRITERIA = ["Focused tests pass.", "No files outside the allowlist change."]


def _settings_sentence(display: str, old: str = "None") -> str:
    sentence = (
        f"The user changed setting `Model Selection` from {old} to {display}. "
        "No need to comment on this change if the user doesn't ask about it."
    )
    match = broker._ANTIGRAVITY_MODEL_SELECTION_RE.search(sentence)
    assert match is not None and match.group("display") == display
    return sentence


def _user_record(
    package_id: str,
    display: str | None = None,
    *,
    body_text: str = "Execute the bounded work package.",
    pad_to_chars: int = 0,
) -> str:
    parts = ["P" * 700, f"Package ID: {package_id}", body_text]
    if pad_to_chars > 0:
        current = sum(len(p) for p in parts)
        if current < pad_to_chars:
            parts.append("X" * (pad_to_chars - current))
    if display is not None:
        parts.append(f"<USER_SETTINGS_CHANGE>\n{_settings_sentence(display)}\n</USER_SETTINGS_CHANGE>")
    return json.dumps(
        {
            "type": "USER_INPUT",
            "source": "USER_EXPLICIT",
            "step_index": 0,
            "created_at": "2026-01-01T00:00:00Z",
            "status": "DONE",
            "truncated_fields": [],
            "content": "\n".join(parts),
        }
    )


def _model_record(content: str, step_index: int = 1) -> str:
    return json.dumps(
        {
            "type": "GENERIC",
            "source": "MODEL",
            "step_index": step_index,
            "content": content,
        }
    )


def _write_session(
    agy_home: Path,
    conv_id: str,
    *,
    compact_lines: list[str] | None = None,
    full_lines: list[str] | None = None,
    mtime: float | None = None,
) -> tuple[Path | None, Path | None]:
    compact_path: Path | None = None
    full_path: Path | None = None
    if compact_lines is not None:
        compact_path = broker._flash_transcript_path(conv_id, "transcript.jsonl")
        compact_path.parent.mkdir(parents=True, exist_ok=True)
        compact_path.write_text("\n".join(compact_lines) + "\n", encoding="utf-8")
        if mtime is not None:
            os.utime(compact_path, (mtime, mtime))
    if full_lines is not None:
        full_path = broker._flash_transcript_path(conv_id, "transcript_full.jsonl")
        full_path.parent.mkdir(parents=True, exist_ok=True)
        full_path.write_text("\n".join(full_lines) + "\n", encoding="utf-8")
        if mtime is not None:
            os.utime(full_path, (mtime, mtime))
    if mtime is not None:
        session_dir = agy_home / "brain" / conv_id
        if session_dir.exists():
            os.utime(session_dir, (mtime, mtime))
    return compact_path, full_path


def _patch_env(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    *,
    catalog: list[dict] | None = None,
) -> tuple[Path, Path]:
    agy_home = tmp_path / "agy-home"
    log_path = tmp_path / "broker" / "agent-broker.log"
    monkeypatch.setenv("AGENT_BROKER_AGY_HOME", str(agy_home))
    monkeypatch.setattr(broker, "_antigravity_cli_home", lambda: agy_home)
    monkeypatch.setattr(broker, "BROKER_DIR", tmp_path / "broker")
    monkeypatch.setattr(broker, "LOG_PATH", log_path)
    monkeypatch.setattr(broker, "QUARANTINE_ROOT", tmp_path / "q" / "rejected")
    monkeypatch.setattr(broker, "QUARANTINE_LOCK_PATH", tmp_path / "q" / ".prune.lock")
    monkeypatch.setattr(broker, "_quarantine_last_prune_at", 0.0)
    monkeypatch.setattr(broker, "WORKER_LOG_DIR", tmp_path / "flash-logs")
    monkeypatch.setattr(broker, "load_config", lambda: {"compact_task_contract": False})
    monkeypatch.setattr(broker, "discover_antigravity_cli", lambda _cfg=None: "agy")
    models = (
        [
            broker.model_entry(HYDROGEN_ID, HYDROGEN_DISPLAY),
            broker.model_entry(HYDROGEN_XHIGH_ID, HYDROGEN_XHIGH_DISPLAY),
            broker.model_entry(OTHER_ID, OTHER_DISPLAY),
        ]
        if catalog is None
        else catalog
    )
    monkeypatch.setattr(broker, "discover_antigravity_models", lambda *a, **k: list(models))
    return agy_home, log_path


def test_ac1_prefix_collision_prefers_exact_first_line_marker(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    agy_home, _ = _patch_env(monkeypatch, tmp_path)
    t0 = 2_000_000_000.0

    # conv-x runs WP-X; conv-decision runs WP-X-DECISION with newer mtime,
    # and BOTH tails mention WP-X.
    _write_session(
        agy_home,
        "conv-x",
        compact_lines=[_user_record("WP-X", HYDROGEN_DISPLAY)],
        full_lines=[_user_record("WP-X", HYDROGEN_DISPLAY), _model_record("completed WP-X")],
        mtime=t0 + 1.0,
    )
    _write_session(
        agy_home,
        "conv-decision",
        compact_lines=[_user_record("WP-X-DECISION", OTHER_DISPLAY)],
        full_lines=[
            _user_record("WP-X-DECISION", OTHER_DISPLAY),
            _model_record("reviewing WP-X implementation"),
        ],
        mtime=t0 + 2.0,
    )

    assert broker._find_flash_transcript_by_package("WP-X", t0) == "conv-x"
    assert broker._find_flash_transcript_by_package("WP-X-DECISION", t0) == "conv-decision"

    timeout_path = broker._find_flash_timeout_transcript("WP-X", t0)
    assert timeout_path == broker._flash_transcript_path("conv-x", "transcript.jsonl")
    decision_timeout_path = broker._find_flash_timeout_transcript("WP-X-DECISION", t0)
    assert decision_timeout_path == broker._flash_transcript_path("conv-decision", "transcript.jsonl")

    # Optional whitespace in marker and regex-special characters in package id.
    _write_session(
        agy_home,
        "conv-regex",
        compact_lines=[json.dumps({"type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "Package ID:WP-1.2+a\n"})],
        mtime=t0 + 3.0,
    )
    _write_session(
        agy_home,
        "conv-regex-decoy",
        compact_lines=[json.dumps({"type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "Package ID: WP-1X2+a\n"})],
        mtime=t0 + 4.0,
    )
    assert broker._find_flash_transcript_by_package("WP-1.2+a", t0) == "conv-regex"
    assert broker._find_flash_timeout_transcript("WP-1.2+a", t0) == broker._flash_transcript_path(
        "conv-regex", "transcript.jsonl"
    )


def test_ac2_duplicate_markers_and_boundary_aware_tail_matching(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    agy_home, _ = _patch_env(monkeypatch, tmp_path)
    t0 = 2_000_000_100.0

    # Two genuine first-line marker matches -> None.
    _write_session(
        agy_home,
        "conv-dup-a",
        compact_lines=[_user_record("WP-X", HYDROGEN_DISPLAY)],
        full_lines=[_user_record("WP-X", HYDROGEN_DISPLAY)],
        mtime=t0 + 1.0,
    )
    _write_session(
        agy_home,
        "conv-dup-b",
        compact_lines=[_user_record("WP-X", HYDROGEN_DISPLAY)],
        full_lines=[_user_record("WP-X", HYDROGEN_DISPLAY)],
        mtime=t0 + 2.0,
    )
    assert broker._find_flash_transcript_by_package("WP-X", t0) is None

    # Zero markers: 'WP-X-DECISION' in a tail must not match 'WP-X';
    # other adjacent identifier chars (_, ., alphanumeric) must not match either.
    _write_session(
        agy_home,
        "conv-tail-collision",
        full_lines=[_model_record("WP-X-DECISION"), _model_record("FOO-WP-X WP-X_1 WP-X.bak 2WP-X")],
        mtime=t0 + 3.0,
    )
    assert broker._find_flash_transcript_by_package("WP-Y", t0) is None

    _write_session(
        agy_home,
        "conv-tail-decision-only",
        full_lines=[_model_record("Package ID: WP-Z-DECISION")],
        mtime=t0 + 4.0,
    )
    assert broker._find_flash_transcript_by_package("WP-Z", t0) is None

    # Zero markers + exactly one boundary-aware tail match -> that conversation.
    _write_session(
        agy_home,
        "conv-tail-exact",
        full_lines=[_model_record("finished WP-Z cleanly")],
        mtime=t0 + 5.0,
    )
    assert broker._find_flash_transcript_by_package("WP-Z", t0) == "conv-tail-exact"

    # Session qualifying via transcript.jsonl alone (without transcript_full.jsonl).
    _write_session(
        agy_home,
        "conv-compact-only",
        compact_lines=[_user_record("WP-COMPACT-ONLY", HYDROGEN_DISPLAY)],
        mtime=t0 + 6.0,
    )
    assert broker._find_flash_transcript_by_package("WP-COMPACT-ONLY", t0) == "conv-compact-only"


def test_ac3_realistic_long_transcript_ignores_model_records(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    agy_home, _ = _patch_env(monkeypatch, tmp_path)
    t0 = 2_000_000_200.0

    first_record = _user_record("WP-LONG-1", HYDROGEN_XHIGH_DISPLAY, pad_to_chars=12_100)
    assert 12_000 <= len(first_record) <= 13_500

    # Build > 600 KB of MODEL records, including quoted settings sentences for a DIFFERENT model.
    spoof_line = _model_record(
        f'Quoted fixture: {_settings_sentence(OTHER_DISPLAY, old=HYDROGEN_XHIGH_DISPLAY)} ' + ("y" * 2000),
        step_index=1,
    )
    padding_record = _model_record("tool output " + ("z" * 4000), step_index=2)
    lines = [first_record, spoof_line]
    total_bytes = sum(len(x) + 1 for x in lines)
    idx = 3
    while total_bytes <= 620 * 1024:
        rec = _model_record("step " + str(idx) + " " + ("z" * 4000), step_index=idx)
        lines.append(rec)
        total_bytes += len(rec) + 1
        idx += 1
    lines.append(spoof_line)

    _write_session(
        agy_home,
        "conv-long",
        compact_lines=lines,
        full_lines=lines,
        mtime=t0 + 1.0,
    )

    assert broker._extract_model_from_transcript_text("\n".join(lines)) == HYDROGEN_XHIGH_ID
    assert broker._attest_flash_model_from_transcript("conv-long") == HYDROGEN_XHIGH_ID

    attested, conv_used, diag = broker._resolve_flash_attestation(
        "WP-LONG-1", None, t0, wait_seconds=1.0
    )
    assert attested == HYDROGEN_XHIGH_ID
    assert conv_used == "conv-long"
    assert diag["settings_record_found"] is True
    assert diag["display_name"] == HYDROGEN_XHIGH_DISPLAY
    assert diag["mapped_by"] == "catalog"


def test_ac4_late_flush_without_conversation_id_polls_and_respects_bound(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    agy_home, _ = _patch_env(monkeypatch, tmp_path)
    t0 = 2_000_000_300.0
    now = [1000.0]
    sleeps: list[float] = []

    def fake_clock() -> float:
        return now[0]

    def fake_sleep(dt: float) -> None:
        sleeps.append(dt)
        now[0] += dt
        if len(sleeps) == 2:
            # Transcript files appear only after the 2nd poll.
            _write_session(
                agy_home,
                "conv-late",
                compact_lines=[_user_record("WP-LATE", HYDROGEN_DISPLAY)],
                full_lines=[_user_record("WP-LATE", HYDROGEN_DISPLAY)],
                mtime=t0 + 1.0,
            )

    real_start = time.monotonic()
    attested, conv_used, diag = broker._resolve_flash_attestation(
        "WP-LATE",
        None,
        t0,
        wait_seconds=5.0,
        sleep=fake_sleep,
        clock=fake_clock,
    )
    real_elapsed = time.monotonic() - real_start

    assert real_elapsed < 2.0
    assert attested == HYDROGEN_ID
    assert conv_used == "conv-late"
    assert sleeps == [0.5, 0.5]
    assert diag["poll_attempts"] == 3
    assert diag["elapsed_seconds"] == 1.0
    assert diag["branch"] == "package_search"

    # Nothing ever appearing -> returns None after the bound (uses FLASH_TRANSCRIPT_WAIT_SECONDS if wait_seconds=None).
    monkeypatch.setattr(broker, "FLASH_TRANSCRIPT_WAIT_SECONDS", 2.0)
    now2 = [500.0]
    sleeps2: list[float] = []

    def fake_clock2() -> float:
        return now2[0]

    def fake_sleep2(dt: float) -> None:
        sleeps2.append(dt)
        now2[0] += dt

    real_start2 = time.monotonic()
    attested2, conv_used2, diag2 = broker._resolve_flash_attestation(
        "WP-NEVER",
        None,
        t0,
        sleep=fake_sleep2,
        clock=fake_clock2,
    )
    real_elapsed2 = time.monotonic() - real_start2

    assert real_elapsed2 < 2.0
    assert attested2 is None
    assert conv_used2 is None
    assert sleeps2 == [0.5, 0.5, 0.5, 0.5]
    assert diag2["poll_attempts"] == 4
    assert diag2["elapsed_seconds"] == 2.0


def test_ac5_known_conversation_id_retries_when_settings_record_lands_later(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    agy_home, _ = _patch_env(monkeypatch, tmp_path)
    t0 = 2_000_000_400.0

    # Transcript already exists on disk, but without the settings record yet.
    _write_session(
        agy_home,
        "conv-known-late",
        compact_lines=[_user_record("WP-KNOWN-LATE", display=None)],
        full_lines=[_user_record("WP-KNOWN-LATE", display=None)],
        mtime=t0 + 0.1,
    )

    now = [200.0]
    sleeps: list[float] = []

    def fake_clock() -> float:
        return now[0]

    def fake_sleep(dt: float) -> None:
        sleeps.append(dt)
        now[0] += dt
        if len(sleeps) == 2:
            # Settings record lands on a later poll.
            _write_session(
                agy_home,
                "conv-known-late",
                compact_lines=[_user_record("WP-KNOWN-LATE", HYDROGEN_DISPLAY)],
                full_lines=[_user_record("WP-KNOWN-LATE", HYDROGEN_DISPLAY)],
                mtime=t0 + 1.0,
            )

    attested, conv_used, diag = broker._resolve_flash_attestation(
        "WP-KNOWN-LATE",
        "conv-known-late",
        t0,
        wait_seconds=5.0,
        sleep=fake_sleep,
        clock=fake_clock,
        require_bound=True,
        requested_model=HYDROGEN_ID,
    )

    assert attested == HYDROGEN_ID
    assert conv_used == "conv-known-late"
    assert sleeps == [0.5, 0.5]
    assert diag["branch"] == "conversation"
    assert diag["poll_attempts"] == 3
    assert diag["settings_record_found"] is True
    assert diag["display_name"] == HYDROGEN_DISPLAY


def test_ac6_empty_catalog_slug_fallback_and_non_gemini_rejection(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    agy_home, _ = _patch_env(monkeypatch, tmp_path, catalog=[])
    t0 = 2_000_000_500.0

    _write_session(
        agy_home,
        "conv-slug-hydrogen",
        compact_lines=[_user_record("WP-SLUG-1", "Gemini 4 Hydrogen (High)")],
        mtime=t0 + 1.0,
    )
    attested, conv_used, diag = broker._resolve_flash_attestation(
        "WP-SLUG-1", "conv-slug-hydrogen", t0, wait_seconds=0.0
    )
    assert attested == "gemini-4-hydrogen-high"
    assert conv_used == "conv-slug-hydrogen"
    assert diag["catalog_size"] == 0
    assert diag["mapped_id"] == "gemini-4-hydrogen-high"
    assert diag["mapped_by"] == "slug"
    assert broker._extract_model_from_transcript_text(_user_record("WP-SLUG-1", "Gemini 4 Hydrogen (High)")) == (
        "gemini-4-hydrogen-high"
    )

    # Dotted version also maps cleanly when catalog discovery fails.
    monkeypatch.setattr(
        broker,
        "discover_antigravity_models",
        mock.Mock(side_effect=RuntimeError("discovery failed")),
    )
    _write_session(
        agy_home,
        "conv-slug-versioned",
        compact_lines=[_user_record("WP-SLUG-2", "Gemini 3.8 Flash (XHigh)")],
        mtime=t0 + 2.0,
    )
    attested_v, _, diag_v = broker._resolve_flash_attestation(
        "WP-SLUG-2", "conv-slug-versioned", t0, wait_seconds=0.0
    )
    assert attested_v == "gemini-3.8-flash-xhigh"
    assert diag_v["catalog_size"] == 0
    assert diag_v["mapped_by"] == "slug"

    # Displays whose slugs do not match ^gemini-[0-9]+(\.[0-9]+)*-[a-z]+-(low|medium|high|xhigh)$ -> None.
    for bad_display in (
        "Claude Opus 4.6 (Thinking)",
        "Gemini 9.9 Flash (Ultra)",
        "Custom Picker Model",
        "Gemini Hydrogen (High)",
    ):
        assert broker._extract_model_from_transcript_text(_user_record("WP-BAD-SLUG", bad_display)) is None
        model_id, meta = broker._extract_model_from_transcript_text_with_meta(
            _user_record("WP-BAD-SLUG", bad_display)
        )
        assert model_id is None
        assert meta["mapped_by"] is None


def test_ac7_diagnostics_log_line_has_all_fields_and_no_transcript_content(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    agy_home, log_path = _patch_env(monkeypatch, tmp_path)
    t0 = 2_000_000_600.0
    secret_body = "TRANSCRIPT_SECRET_BODY_DO_NOT_LOG_98765"

    _write_session(
        agy_home,
        "conv-log-search",
        compact_lines=[_user_record("WP-LOG-1", HYDROGEN_DISPLAY, body_text=secret_body)],
        full_lines=[
            _user_record("WP-LOG-1", HYDROGEN_DISPLAY, body_text=secret_body),
            _model_record(f"model saw {secret_body}"),
        ],
        mtime=t0 + 1.0,
    )

    attested, conv_used, diag = broker._resolve_flash_attestation(
        "WP-LOG-1", None, t0, wait_seconds=0.0
    )
    assert attested == HYDROGEN_ID
    assert conv_used == "conv-log-search"

    # Also exercise conversation and backend branches and verify one log line per call.
    broker._resolve_flash_attestation("WP-LOG-2", "conv-log-search", t0, wait_seconds=0.0)
    broker._resolve_flash_attestation(
        "WP-LOG-3", "conv-backend", t0, wait_seconds=0.0, backend_model=HYDROGEN_ID
    )

    lines = log_path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 3

    required_keys = (
        "package_id",
        "branch",
        "elapsed_seconds",
        "poll_attempts",
        "candidate_count",
        "marker_match_count",
        "tail_match_count",
        "bound_by",
        "conversation_id",
        "transcript_jsonl_size",
        "transcript_full_jsonl_size",
        "settings_record_found",
        "display_name",
        "catalog_size",
        "mapped_id",
        "mapped_by",
        "reason",
    )
    for key in required_keys:
        assert key in diag
        assert f"{key}=" in lines[0]

    assert "branch=package_search" in lines[0]
    assert "bound_by=json_first_occurrence" in lines[0]
    assert "branch=conversation" in lines[1]
    assert "bound_by=none" in lines[1]
    assert "branch=backend" in lines[2]
    assert "bound_by=none" in lines[2]
    assert HYDROGEN_DISPLAY in lines[0]
    for line in lines:
        assert secret_body not in line


def test_ac8_failure_semantics_unchanged(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _patch_env(monkeypatch, tmp_path, catalog=[])
    monkeypatch.setattr(broker, "FLASH_TRANSCRIPT_WAIT_SECONDS", 0.0)

    ws = tmp_path / "ws"
    target = ws / "src" / "worker.py"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("value = 1\n", encoding="utf-8")
    monkeypatch.setattr(broker, "resolve_project", lambda _p=None: broker.ProjectInfo("p", str(ws)))

    pkg_fail = broker.prepare_flash_work_package(
        {
            "work_package_id": "WP-IMPL-NO-ATTEST",
            "allowed_writes": [str(target)],
            "workspace_root": str(ws),
            "acceptance_criteria": list(CRITERIA),
        },
        "implementation",
        "Update value.",
    )

    def _make_outer(pkg_id: str, conversation_id: str | None = None) -> dict:
        outer = {
            "status": "SUCCESS",
            "structured_output": {
                "package_id": pkg_id,
                "status": "completed",
                "summary": "Done.",
                "acceptance_criteria": [
                    {"criterion": c, "status": "passed", "evidence": ["src/worker.py:1"]}
                    for c in CRITERIA
                ],
                "files_changed": [{"path": "src/worker.py", "change": "Updated value."}],
                "checks": [],
                "evidence": [
                    {"claim": "checked", "path": "src/worker.py", "line": "1", "observation": "value = 1"}
                ],
                "claims": [],
                "research_coverage": [],
                "ambiguities": [],
                "risks": [],
                "next_action": "Brain verifies.",
                "brain_verification_required": "required",
            },
            "duration_seconds": 1.0,
            "num_turns": 1,
            "usage": {"total_tokens": 20},
        }
        if conversation_id is not None:
            outer["conversation_id"] = conversation_id
        return outer

    # 1. No attestation in implementation_mode + model_name (both without and with conversation_id)
    #    refuses before apply_changes with _FLASH_ATTESTATION_UNAVAILABLE_ERROR.
    apply_spy = mock.Mock(side_effect=AssertionError("apply_changes must not run without attestation"))
    captured_reasons: list[list[str]] = []
    real_quarantine = broker._quarantine_rejected

    def spy_quarantine(pkg_id, stdout, stderr, outer_obj, reasons, salvage=None):
        captured_reasons.append(list(reasons))
        return real_quarantine(pkg_id, stdout, stderr, outer_obj, reasons, salvage=salvage)

    monkeypatch.setattr(broker, "_quarantine_rejected", spy_quarantine)

    for conv in (None, "conv-missing"):
        def fake_run_unattested(_command, cwd, *_args, _conv=conv, **_kwargs):
            (Path(cwd) / "src" / "worker.py").write_text("value = 99\n", encoding="utf-8")
            return (0, json.dumps(_make_outer(pkg_fail["package_id"], _conv)), "")

        monkeypatch.setattr(broker, "run_process", fake_run_unattested)
        with mock.patch.object(fm, "apply_changes", apply_spy):
            resp_fail = broker.consult_antigravity_cli(
                "p", "Update.", "accept-edits", HYDROGEN_ID, "high", 60, pkg_fail
            )
        apply_spy.assert_not_called()
        assert broker._FLASH_ATTESTATION_UNAVAILABLE_ERROR in resp_fail
        assert "NOTHING was written back" in resp_fail
        assert target.read_text(encoding="utf-8") == "value = 1\n"

    assert captured_reasons == [
        [broker._FLASH_ATTESTATION_UNAVAILABLE_ERROR, "conversation_id_missing"],
        [broker._FLASH_ATTESTATION_UNAVAILABLE_ERROR, "transcript_not_found"],
    ]

    # 2. Plan mode with no conversation_id and no attestation keeps model_unattested caveat.
    ro_pkg = broker.prepare_flash_work_package(
        {
            "work_package_id": "WP-PLAN-NO-ATTEST",
            "read_context": [str(target)],
            "workspace_root": str(ws),
            "acceptance_criteria": [CRITERIA[0]],
        },
        "quick_check",
        "Inspect value.",
    )
    ro_outer = _make_outer(ro_pkg["package_id"])
    ro_outer["structured_output"]["acceptance_criteria"] = [
        {"criterion": CRITERIA[0], "status": "passed", "evidence": ["src/worker.py:1"]}
    ]
    ro_outer["structured_output"]["files_changed"] = []
    monkeypatch.setattr(broker, "run_process", lambda *_a, **_k: (0, json.dumps(ro_outer), ""))
    env_ro = json.loads(broker.consult_antigravity_cli("p", "Inspect.", "plan", HYDROGEN_ID, "high", 60, ro_pkg))
    assert env_ro["disposition"] == "accepted_with_caveats"
    assert [c["code"] for c in env_ro["caveats"]] == ["model_unattested"]


@pytest.mark.parametrize("later_selection", [None, HYDROGEN_ID, HYDROGEN_XHIGH_DISPLAY])
def test_end_to_end_checks_full_log_before_applying(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, later_selection: str | None,
) -> None:
    agy_home, _ = _patch_env(monkeypatch, tmp_path, catalog=[])
    monkeypatch.setattr(broker, "FLASH_TRANSCRIPT_WAIT_SECONDS", 0.0)

    ws = tmp_path / "ws"
    target = ws / "src" / "worker.py"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("value = 1\n", encoding="utf-8")
    monkeypatch.setattr(broker, "resolve_project", lambda _p=None: broker.ProjectInfo("p", str(ws)))

    pkg_ok = broker.prepare_flash_work_package(
        {
            "work_package_id": "WP-1078",
            "allowed_writes": [str(target)],
            "workspace_root": str(ws),
            "acceptance_criteria": list(CRITERIA),
        },
        "implementation",
        "Update value.",
    )
    outer_ok = {
        "status": "SUCCESS",
        "conversation_id": "conv-wp-1078",
        "structured_output": {
            "package_id": pkg_ok["package_id"],
            "status": "completed",
            "summary": "Done.",
            "acceptance_criteria": [
                {"criterion": c, "status": "passed", "evidence": ["src/worker.py:1"]}
                for c in CRITERIA
            ],
            "files_changed": [{"path": "src/worker.py", "change": "Updated value."}],
            "checks": [],
            "evidence": [
                {"claim": "checked", "path": "src/worker.py", "line": "1", "observation": "value = 1"}
            ],
            "claims": [],
            "research_coverage": [],
            "ambiguities": [],
            "risks": [],
            "next_action": "Brain verifies.",
            "brain_verification_required": "required",
        },
        "duration_seconds": 1.0,
        "num_turns": 1,
        "usage": {"total_tokens": 20},
    }

    def fake_run_ok(_command, cwd, *_args, **_kwargs):
        (Path(cwd) / "src" / "worker.py").write_text("value = 2\n", encoding="utf-8")
        full_lines = [_user_record("WP-1078", HYDROGEN_DISPLAY), _model_record("WP-1078")]
        if later_selection:
            full_lines.extend([
                _user_record("WP-1078", later_selection),
                _user_record("WP-1078", HYDROGEN_DISPLAY),
            ])
        _write_session(
            agy_home,
            "conv-wp-1078",
            compact_lines=[_user_record("WP-1078", HYDROGEN_DISPLAY)],
            full_lines=full_lines,
        )
        _write_session(
            agy_home,
            "conv-wp-1078-decision",
            compact_lines=[_user_record("WP-1078-DECISION", OTHER_DISPLAY)],
            full_lines=[_user_record("WP-1078-DECISION", OTHER_DISPLAY), _model_record("about WP-1078")],
        )
        return (0, json.dumps(outer_ok), "")

    monkeypatch.setattr(broker, "run_process", fake_run_ok)
    resp_ok = broker.consult_antigravity_cli(
        "p", "Update.", "accept-edits", HYDROGEN_ID, "high", 60, pkg_ok
    )
    if later_selection == HYDROGEN_XHIGH_DISPLAY:
        assert "model_changed_mid_run" in resp_ok
        assert target.read_text(encoding="utf-8") == "value = 1\n"
        return
    env_ok = json.loads(resp_ok)
    assert env_ok["disposition"] == "accepted"
    assert env_ok["cli"]["model"] == HYDROGEN_ID
    assert env_ok["cli"]["attestation"] == "transcript"
    assert env_ok["cli"]["conversation_id"] == "conv-wp-1078"
    assert target.read_text(encoding="utf-8") == "value = 2\n"


def _real_agy_user_record(
    package_id: str,
    display: str | None = None,
    *,
    prefix_chars: int = 700,
    extra_body: str = "",
    closed_settings: bool = True,
) -> str:
    """Build a JSONL record matching real `agy` layout: USER_INPUT + USER_EXPLICIT,
    'Package ID: <id>' near offset ~700, and a closed <USER_SETTINGS_CHANGE> block at the end."""
    preamble = ("P" * max(0, prefix_chars - len("<flash_workhorse_contract>\n")))
    parts = [
        f"<flash_workhorse_contract>\n{preamble}\nPackage ID: {package_id}\nTask kind: implementation",
        extra_body or "Execute the bounded work package.",
    ]
    if display is not None:
        closing = "\n</USER_SETTINGS_CHANGE>" if closed_settings else ""
        parts.append(f"<USER_SETTINGS_CHANGE>\n{_settings_sentence(display)}{closing}")
    return json.dumps(
        {
            "type": "USER_INPUT",
            "source": "USER_EXPLICIT",
            "step_index": 0,
            "created_at": "2026-01-01T00:00:00Z",
            "status": "DONE",
            "truncated_fields": [],
            "content": "\n".join(parts),
        }
    )


def test_harden3_ac1_wrong_model_conflict_end_to_end_and_non_gemini(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    carbon_xhigh_id = "gemini-4-carbon-xhigh"
    carbon_xhigh_display = "Gemini 4 Carbon (XHigh)"
    agy_home, _ = _patch_env(
        monkeypatch,
        tmp_path,
        catalog=[
            broker.model_entry(HYDROGEN_XHIGH_ID, HYDROGEN_XHIGH_DISPLAY),
            broker.model_entry(HYDROGEN_ID, HYDROGEN_DISPLAY),
            broker.model_entry(carbon_xhigh_id, carbon_xhigh_display),
        ],
    )
    monkeypatch.setattr(broker, "FLASH_TRANSCRIPT_WAIT_SECONDS", 0.0)

    ws = tmp_path / "ws"
    target = ws / "src" / "worker.py"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("value = 1\n", encoding="utf-8")
    monkeypatch.setattr(broker, "resolve_project", lambda _p=None: broker.ProjectInfo("p", str(ws)))

    def _make_impl(wp_id: str) -> tuple[dict, dict]:
        pkg = broker.prepare_flash_work_package(
            {
                "work_package_id": wp_id,
                "allowed_writes": [str(target)],
                "workspace_root": str(ws),
                "acceptance_criteria": list(CRITERIA),
            },
            "implementation",
            "Update value.",
        )
        outer = {
            "status": "SUCCESS",
            "conversation_id": f"conv-{wp_id}",
            "structured_output": {
                "package_id": pkg["package_id"],
                "status": "completed",
                "summary": "Done.",
                "acceptance_criteria": [
                    {"criterion": c, "status": "passed", "evidence": ["src/worker.py:1"]}
                    for c in CRITERIA
                ],
                "files_changed": [{"path": "src/worker.py", "change": "Updated value."}],
                "checks": [],
                "evidence": [
                    {"claim": "checked", "path": "src/worker.py", "line": "1", "observation": "value = 1"}
                ],
                "claims": [],
                "research_coverage": [],
                "ambiguities": [],
                "risks": [],
                "next_action": "Brain verifies.",
                "brain_verification_required": "required",
            },
            "duration_seconds": 1.0,
            "num_turns": 1,
            "usage": {"total_tokens": 20},
        }
        return pkg, outer

    # 1. Requested gemini-4-hydrogen-xhigh vs attested gemini-4-hydrogen-high -> refused before write.
    # 2. Requested gemini-4-hydrogen-xhigh vs attested gemini-4-carbon-xhigh -> refused before write.
    for wp_id, attested_display in (
        ("WP-CONFLICT-TIER", HYDROGEN_DISPLAY),
        ("WP-CONFLICT-FAMILY", carbon_xhigh_display),
    ):
        pkg, outer = _make_impl(wp_id)
        apply_spy = mock.Mock(side_effect=AssertionError("apply_changes must not run on conflict"))

        def fake_run_conflict(_command, cwd, *_a, _pkg=pkg, _outer=outer, _disp=attested_display, **_k):
            (Path(cwd) / "src" / "worker.py").write_text("value = 99\n", encoding="utf-8")
            _write_session(
                agy_home,
                f"conv-{_pkg['package_id']}",
                compact_lines=[_real_agy_user_record(_pkg["package_id"], _disp)],
            )
            return (0, json.dumps(_outer), "")

        monkeypatch.setattr(broker, "run_process", fake_run_conflict)
        with mock.patch.object(fm, "apply_changes", apply_spy):
            resp = broker.consult_antigravity_cli(
                "p", "Update.", "accept-edits", HYDROGEN_XHIGH_ID, "xhigh", 60, pkg
            )
        apply_spy.assert_not_called()
        assert "model_conflict" in resp
        assert "NOTHING was written back" in resp
        assert target.read_text(encoding="utf-8") == "value = 1\n"

    # 3. Exact match gemini-4-hydrogen-xhigh -> accepted and written.
    pkg_ok, outer_ok = _make_impl("WP-EXACT-MATCH")

    def fake_run_ok(_command, cwd, *_a, **_k):
        (Path(cwd) / "src" / "worker.py").write_text("value = 42\n", encoding="utf-8")
        _write_session(
            agy_home,
            f"conv-{pkg_ok['package_id']}",
            compact_lines=[_real_agy_user_record(pkg_ok["package_id"], HYDROGEN_XHIGH_DISPLAY)],
        )
        return (0, json.dumps(outer_ok), "")

    monkeypatch.setattr(broker, "run_process", fake_run_ok)
    env_ok = json.loads(
        broker.consult_antigravity_cli("p", "Update.", "accept-edits", HYDROGEN_XHIGH_ID, "xhigh", 60, pkg_ok)
    )
    assert env_ok["disposition"] == "accepted"
    assert env_ok["cli"]["model"] == HYDROGEN_XHIGH_ID
    assert target.read_text(encoding="utf-8") == "value = 42\n"

    # 4. Existing logic preserved for other id shapes.
    assert broker.attested_model_conflict("gemini-3.6-flash-high", "Gemini 3.6 Flash (High)") is None
    assert broker.attested_model_conflict("gemini-3.6-flash-high", "Gemini 3.6 Pro (High)") is not None


def test_harden3_ac2_trusted_records_tags_and_plaintext_ruling(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _patch_env(
        monkeypatch,
        tmp_path,
        catalog=[
            broker.model_entry(HYDROGEN_ID, HYDROGEN_DISPLAY),
            broker.model_entry(HYDROGEN_XHIGH_ID, HYDROGEN_XHIGH_DISPLAY),
            broker.model_entry(OTHER_ID, OTHER_DISPLAY),
        ],
    )

    # source=MODEL + type=USER_INPUT never attests.
    spoof_model_source = json.dumps(
        {
            "type": "USER_INPUT",
            "source": "MODEL",
            "content": f"<USER_SETTINGS_CHANGE>\n{_settings_sentence(HYDROGEN_DISPLAY)}\n</USER_SETTINGS_CHANGE>",
        }
    )
    assert broker._extract_model_from_transcript_text(spoof_model_source) is None

    # source=USER_EXPLICIT + type=MODEL never attests.
    spoof_model_type = json.dumps(
        {
            "type": "MODEL",
            "source": "USER_EXPLICIT",
            "content": f"<USER_SETTINGS_CHANGE>\n{_settings_sentence(HYDROGEN_DISPLAY)}\n</USER_SETTINGS_CHANGE>",
        }
    )
    assert broker._extract_model_from_transcript_text(spoof_model_type) is None

    # Text before <USER_SETTINGS_CHANGE> is ignored even in a trusted record.
    before_only = _real_agy_user_record(
        "WP-BEFORE",
        display=None,
        extra_body=f"Quoted prompt: {_settings_sentence(OTHER_DISPLAY)}",
    )
    assert broker._extract_model_from_transcript_text(before_only) is None

    # A closed settings block followed by caller text is not trailing.
    before_and_after_tag = json.dumps(
        {
            "type": "USER_INPUT",
            "source": "USER_EXPLICIT",
            "content": (
                f"Before tag: {_settings_sentence(OTHER_DISPLAY)}\n"
                f"<USER_SETTINGS_CHANGE>\n{_settings_sentence(HYDROGEN_XHIGH_DISPLAY)}\n</USER_SETTINGS_CHANGE>\n"
                f"After tag: {_settings_sentence(OTHER_DISPLAY)}"
            ),
        }
    )
    assert broker._extract_model_from_transcript_text(before_and_after_tag) is None

    # Unclosed <USER_SETTINGS_CHANGE> block reads to the end of that record's content.
    unclosed = _real_agy_user_record(
        "WP-UNCLOSED",
        HYDROGEN_XHIGH_DISPLAY,
        extra_body=f"Before tag: {_settings_sentence(OTHER_DISPLAY)}",
        closed_settings=False,
    )
    assert broker._extract_model_from_transcript_text(unclosed) == HYDROGEN_XHIGH_ID

    # Unparseable lines are skipped.
    with_unparseable = "\n".join(
        [
            "{not valid json",
            "plain non-json noise",
            _real_agy_user_record("WP-SKIP", HYDROGEN_DISPLAY),
        ]
    )
    assert broker._extract_model_from_transcript_text(with_unparseable) == HYDROGEN_ID

    # Input with at least one JSON object line disables plaintext attestation.
    mixed_json_and_plaintext = "\n".join(
        [
            _settings_sentence(HYDROGEN_DISPLAY),
            _model_record("model step"),
        ]
    )
    assert broker._extract_model_from_transcript_text(mixed_json_and_plaintext) is None

    # Pure-plaintext legacy fixture still attests.
    assert broker._extract_model_from_transcript_text(_settings_sentence(HYDROGEN_DISPLAY)) == HYDROGEN_ID


def test_harden3_ac3_exact_first_token_binding_and_no_tail_escape(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    agy_home, _ = _patch_env(monkeypatch, tmp_path)
    t0 = 2_000_001_000.0

    # JSON first record whose first 'Package ID:' token is WP-X-DECISION and which quotes
    # 'Package ID: WP-X' later in the same content + mentions WP-X in the tail must NEVER bind to WP-X.
    quoted_decision = _real_agy_user_record(
        "WP-X-DECISION",
        HYDROGEN_DISPLAY,
        extra_body="Investigating why Package ID: WP-X failed in an earlier run.",
    )
    _write_session(
        agy_home,
        "conv-x-decision",
        compact_lines=[quoted_decision],
        full_lines=[quoted_decision, _model_record("finished reviewing WP-X")],
        mtime=t0 + 1.0,
    )
    conv_id, find_diag = broker._find_flash_transcript_by_package_with_diag("WP-X", t0)
    assert conv_id is None
    assert find_diag["bound_by"] == "none"
    assert find_diag["marker_match_count"] == 0
    assert find_diag["tail_match_count"] == 0
    assert broker._find_flash_timeout_transcript("WP-X", t0) is None
    assert broker._find_flash_transcript_by_package("WP-X-DECISION", t0) == "conv-x-decision"
    assert broker._find_flash_timeout_transcript("WP-X-DECISION", t0) == broker._flash_transcript_path(
        "conv-x-decision", "transcript.jsonl"
    )

    # Exact-token binding works for ids with arbitrary non-whitespace characters (e.g. '/', '+', ':').
    special_id = "WP-1/2+a:b"
    _write_session(
        agy_home,
        "conv-special-exact",
        compact_lines=[_real_agy_user_record(special_id, HYDROGEN_DISPLAY)],
        mtime=t0 + 2.0,
    )
    assert broker._find_flash_transcript_by_package("WP-1", t0) is None
    assert broker._find_flash_transcript_by_package(special_id, t0) == "conv-special-exact"
    assert broker._find_flash_timeout_transcript("WP-1", t0) is None
    assert broker._find_flash_timeout_transcript(special_id, t0) == broker._flash_transcript_path(
        "conv-special-exact", "transcript.jsonl"
    )

    # Tail-only match works ONLY when first line has no 'Package ID:' at all and exactly 1 tail matches.
    _write_session(
        agy_home,
        "conv-tail-no-header",
        compact_lines=[_model_record("no package header here")],
        full_lines=[_model_record("no package header here"), _model_record("completed WP-TAIL-ONLY")],
        mtime=t0 + 3.0,
    )
    tail_conv, tail_diag = broker._find_flash_transcript_by_package_with_diag("WP-TAIL-ONLY", t0)
    assert tail_conv == "conv-tail-no-header"
    assert tail_diag["bound_by"] == "tail_only"


def test_harden3_ac4_latest_trusted_record_16mb_cap_and_full_fallback(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    agy_home, _ = _patch_env(monkeypatch, tmp_path)

    # 1. Later of two trusted settings records in transcript.jsonl wins (even > 512 KB apart).
    spacer = _model_record("spacer " + ("a" * 300_000), step_index=1)
    _write_session(
        agy_home,
        "conv-two-trusted",
        compact_lines=[
            _real_agy_user_record("WP-TWO-1", HYDROGEN_DISPLAY),
            spacer,
            spacer,
            _real_agy_user_record("WP-TWO-1", HYDROGEN_XHIGH_DISPLAY),
        ],
    )
    assert broker._attest_flash_model_from_transcript("conv-two-trusted") == HYDROGEN_XHIGH_ID

    # 2. Fall back when compact has no trusted settings record, or is missing.
    _write_session(
        agy_home,
        "conv-compact-present-empty-model",
        compact_lines=[_real_agy_user_record("WP-NO-FALLBACK", display=None)],
        full_lines=[_real_agy_user_record("WP-NO-FALLBACK", HYDROGEN_DISPLAY)],
    )
    assert broker._attest_flash_model_from_transcript("conv-compact-present-empty-model") == HYDROGEN_ID

    _write_session(
        agy_home,
        "conv-full-only",
        full_lines=[_real_agy_user_record("WP-FULL-ONLY", HYDROGEN_DISPLAY)],
    )
    assert broker._attest_flash_model_from_transcript("conv-full-only") == HYDROGEN_ID

    # 3. Unread data makes the full 16 MB scan inconclusive.
    over_16mb_filler = json.dumps({"type": "GENERIC", "source": "MODEL", "content": "x" * (16 * 1024 * 1024)})
    _write_session(
        agy_home,
        "conv-over-16mb",
        compact_lines=[
            _real_agy_user_record("WP-16MB", HYDROGEN_DISPLAY),
            over_16mb_filler,
            _real_agy_user_record("WP-16MB", HYDROGEN_XHIGH_DISPLAY),
        ],
    )
    model, diag = broker._attest_flash_model_from_transcript_with_diag("conv-over-16mb", package_id="WP-16MB")
    assert model is None
    assert diag["reason"] == "scan_inconclusive_cap"


def test_harden3_ac5_no_live_catalog_discovery_and_real_time_bound(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    agy_home = tmp_path / "agy-home"
    broker_dir = tmp_path / "broker"
    monkeypatch.setenv("AGENT_BROKER_AGY_HOME", str(agy_home))
    monkeypatch.setattr(broker, "_antigravity_cli_home", lambda: agy_home)
    monkeypatch.setattr(broker, "BROKER_DIR", broker_dir)
    monkeypatch.setattr(broker, "LOG_PATH", broker_dir / "agent-broker.log")
    monkeypatch.setattr(broker, "ANTIGRAVITY_CATALOG_PATH", broker_dir / "antigravity-models.json")
    monkeypatch.setattr(broker, "ANTIGRAVITY_CATALOG_LOCK_PATH", broker_dir / "antigravity-models.lock")
    monkeypatch.setattr(broker, "_ANTIGRAVITY_MODEL_CACHE", None)
    monkeypatch.setattr(broker, "_ANTIGRAVITY_MODEL_CACHE_AT", 0.0)
    monkeypatch.setattr(broker, "load_config", lambda: {"compact_task_contract": False})
    monkeypatch.setattr(broker, "discover_antigravity_cli", lambda _cfg=None: "agy")

    def blocking_subprocess_run(*_a, **_k):
        time.sleep(30.0)
        raise AssertionError("live agy models discovery must never be called during attestation")

    sub_spy = mock.Mock(side_effect=blocking_subprocess_run)
    monkeypatch.setattr(broker.subprocess, "run", sub_spy)

    t0 = time.time() - 1.0
    _write_session(
        agy_home,
        "conv-no-live",
        compact_lines=[_real_agy_user_record("WP-NO-LIVE-HIT", HYDROGEN_XHIGH_DISPLAY)],
        mtime=t0 + 0.5,
    )
    attested_hit, conv_hit, _diag_hit = broker._resolve_flash_attestation(
        "WP-NO-LIVE-HIT", None, t0, wait_seconds=1.0
    )
    sub_spy.assert_not_called()
    assert attested_hit == HYDROGEN_XHIGH_ID
    assert conv_hit == "conv-no-live"

    # Missing package with a 1 s bound using real clock/sleep must return within 2 s and never call catalog stub.
    real_start = time.monotonic()
    attested_miss, conv_miss, _diag_miss = broker._resolve_flash_attestation(
        "WP-NO-LIVE-MISS", None, t0, wait_seconds=1.0
    )
    real_elapsed = time.monotonic() - real_start
    sub_spy.assert_not_called()
    assert attested_miss is None
    assert conv_miss is None
    assert real_elapsed < 2.0


def test_harden3_ac6_plan_single_pass_vs_impl_polling_and_bound_by(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    agy_home, log_path = _patch_env(monkeypatch, tmp_path)
    ws = tmp_path / "ws"
    target = ws / "src" / "worker.py"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("value = 1\n", encoding="utf-8")
    monkeypatch.setattr(broker, "resolve_project", lambda _p=None: broker.ProjectInfo("p", str(ws)))
    monkeypatch.setattr(broker, "FLASH_TRANSCRIPT_WAIT_SECONDS", 7.5)

    recorded_waits: list[float | None] = []
    real_resolve = broker._resolve_flash_attestation

    def spy_resolve(*args, **kwargs):
        recorded_waits.append(kwargs.get("wait_seconds"))
        return real_resolve(*args, **{**kwargs, "wait_seconds": 0.0})

    monkeypatch.setattr(broker, "_resolve_flash_attestation", spy_resolve)

    def _outer(pkg_id: str, files_changed: list[dict[str, str]]) -> dict:
        return {
            "status": "SUCCESS",
            "structured_output": {
                "package_id": pkg_id,
                "status": "completed",
                "summary": "Done.",
                "acceptance_criteria": [
                    {"criterion": CRITERIA[0], "status": "passed", "evidence": ["src/worker.py:1"]}
                ],
                "files_changed": files_changed,
                "checks": [],
                "evidence": [],
                "claims": [],
                "research_coverage": [],
                "ambiguities": [],
                "risks": [],
                "next_action": "Verify.",
                "brain_verification_required": "required",
            },
            "duration_seconds": 0.5,
            "num_turns": 1,
            "usage": {"total_tokens": 10},
        }

    ro_pkg = broker.prepare_flash_work_package(
        {"work_package_id": "WP-PLAN-PASS", "read_context": [str(target)], "workspace_root": str(ws),
         "acceptance_criteria": [CRITERIA[0]]},
        "quick_check",
        "Inspect.",
    )
    monkeypatch.setattr(broker, "run_process", lambda *_a, **_k: (0, json.dumps(_outer("WP-PLAN-PASS", [])), ""))
    broker.consult_antigravity_cli("p", "Inspect.", "plan", HYDROGEN_ID, "high", 60, ro_pkg)

    impl_pkg = broker.prepare_flash_work_package(
        {"work_package_id": "WP-IMPL-POLL", "allowed_writes": [str(target)], "workspace_root": str(ws),
         "acceptance_criteria": [CRITERIA[0]]},
        "implementation",
        "Edit.",
    )

    def fake_impl_run(_cmd, cwd, *_a, **_k):
        (Path(cwd) / "src" / "worker.py").write_text("value = 2\n", encoding="utf-8")
        _write_session(
            agy_home,
            "conv-impl-poll",
            compact_lines=[_real_agy_user_record("WP-IMPL-POLL", HYDROGEN_DISPLAY)],
        )
        outer = _outer("WP-IMPL-POLL", [{"path": "src/worker.py", "change": "edited"}])
        outer["conversation_id"] = "conv-impl-poll"
        return (0, json.dumps(outer), "")

    monkeypatch.setattr(broker, "run_process", fake_impl_run)
    broker.consult_antigravity_cli("p", "Edit.", "accept-edits", HYDROGEN_ID, "high", 60, impl_pkg)

    assert recorded_waits == [0.0, None]

    # Legacy raw evidence remains available to readers, but cannot approve a write.
    t0 = 2_000_002_000.0
    _write_session(
        agy_home,
        "conv-raw-first",
        compact_lines=[f"Package ID: WP-RAW-BIND\n{_settings_sentence(HYDROGEN_DISPLAY)}"],
        mtime=t0 + 1.0,
    )
    attested_raw, conv_raw, diag_raw = broker._resolve_flash_attestation(
        "WP-RAW-BIND", None, t0, wait_seconds=0.0
    )
    assert attested_raw == HYDROGEN_ID
    assert conv_raw == "conv-raw-first"
    assert diag_raw["bound_by"] == "raw_first_line"
    assert "bound_by=raw_first_line" in log_path.read_text(encoding="utf-8").splitlines()[-1]
    assert broker._resolve_flash_attestation(
        "WP-RAW-BIND", "conv-raw-first", t0, wait_seconds=0.0,
        backend_model=HYDROGEN_ID, require_bound=True,
    )[2]["reason"] == "conversation_unbound"


@pytest.mark.parametrize(("requested", "backend", "expected"), [
    (HYDROGEN_ID, HYDROGEN_DISPLAY, None),
    (HYDROGEN_DISPLAY, HYDROGEN_ID, None),
    (HYDROGEN_ID, "Gemini 4 Hydrogen", "model_conflict"),
    ("gemini-4-hydrogen", HYDROGEN_DISPLAY, "model_conflict"),
    (HYDROGEN_ID, "Gemini 5 Hydrogen (High)", "model_conflict"),
    (HYDROGEN_ID, "Gemini 4 Carbon (High)", "model_conflict"),
    (HYDROGEN_ID, HYDROGEN_XHIGH_DISPLAY, "model_conflict"),
    (HYDROGEN_ID, "claude-sonnet-5", "model_conflict"),
])
def test_write_gate_checks_canonical_backend_identity(monkeypatch, tmp_path, requested, backend, expected):
    agy_home, _ = _patch_env(monkeypatch, tmp_path)
    _write_session(agy_home, "bound", compact_lines=[_real_agy_user_record("WP-MODEL", HYDROGEN_DISPLAY)])
    model, conv, diag = broker._resolve_flash_attestation(
        "WP-MODEL", "bound", 0.0, wait_seconds=0.0,
        backend_model=backend, require_bound=True, requested_model=requested,
    )
    assert conv == "bound"
    assert model == (None if expected else HYDROGEN_ID)
    assert diag["mapped_by"] == "catalog"
    assert diag["reason"] == expected


def test_write_gate_refuses_tail_only_and_malformed_or_truncated_headers(monkeypatch, tmp_path):
    agy_home, _ = _patch_env(monkeypatch, tmp_path)
    wp = "WP-STRICT"
    _write_session(
        agy_home, "tail-only", full_lines=[_model_record("no binding"), _real_agy_user_record(wp, HYDROGEN_DISPLAY)],
    )
    assert broker._resolve_flash_attestation(
        wp, "tail-only", 0.0, wait_seconds=0.0, require_bound=True,
    )[2]["reason"] == "conversation_unbound"

    _write_session(agy_home, "unique-valid", compact_lines=[_real_agy_user_record(wp, HYDROGEN_DISPLAY)])
    record = json.loads(_real_agy_user_record(wp, HYDROGEN_DISPLAY))
    record["truncated_fields"] = ["content"]
    for header in ("{malformed JSON", json.dumps(record), _real_agy_user_record("WP-OTHER", HYDROGEN_DISPLAY)):
        _write_session(agy_home, "second-candidate", compact_lines=[header])
        model, _, diag = broker._resolve_flash_attestation(
            wp, "second-candidate", 0.0, wait_seconds=0.0, require_bound=True,
        )
        assert model is None
        assert diag["reason"] == "conversation_unbound"
        assert broker._resolve_flash_attestation(
            wp, "unique-valid", 0.0, wait_seconds=0.0, require_bound=True,
        )[0] == HYDROGEN_ID


def test_first_package_header_uses_full_spaced_id_for_plan_and_write(monkeypatch, tmp_path):
    agy_home, _ = _patch_env(monkeypatch, tmp_path)
    _write_session(agy_home, "spaced", compact_lines=[_real_agy_user_record("Release QA \t", HYDROGEN_DISPLAY)])
    assert broker._find_flash_transcript_by_package("Release", 0.0) is None
    assert broker._find_flash_transcript_by_package("Release QA", 0.0) == "spaced"
    assert broker._resolve_flash_attestation(
        "Release QA", "spaced", 0.0, wait_seconds=0.0, require_bound=True,
    )[0] == HYDROGEN_ID
    assert broker._resolve_flash_attestation(
        "Release", "spaced", 0.0, wait_seconds=0.0, require_bound=True,
    )[2]["reason"] == "conversation_unbound"


def test_oversized_first_header_has_dedicated_reason(monkeypatch, tmp_path):
    agy_home, _ = _patch_env(monkeypatch, tmp_path)
    wp = "WP-LARGE-HEADER"
    header = _real_agy_user_record(wp, HYDROGEN_DISPLAY, prefix_chars=1024 * 1024)
    _write_session(agy_home, "large-header", compact_lines=[header])
    model, _, diag = broker._resolve_flash_attestation(
        wp, "large-header", 0.0, wait_seconds=0.0, require_bound=True,
    )
    assert model is None
    assert diag["reason"] == "header_too_large"


@pytest.mark.parametrize("compact_has_selection", [False, True])
def test_full_transcript_shares_compact_budget_and_reports_mapping_failure(
    monkeypatch, tmp_path, compact_has_selection,
):
    agy_home, _ = _patch_env(monkeypatch, tmp_path, catalog=[])
    wp = "WP-SHARED-CAP"
    compact = _real_agy_user_record(
        wp, HYDROGEN_DISPLAY if compact_has_selection else None,
        extra_body="<USER_SETTINGS_CHANGE>Changed a setting other than the model.</USER_SETTINGS_CHANGE>",
    )
    full = _real_agy_user_record(wp, HYDROGEN_DISPLAY)
    compact_path, full_path = _write_session(agy_home, "bound", compact_lines=[compact], full_lines=[full])
    exact_bytes = compact_path.stat().st_size + full_path.stat().st_size
    monkeypatch.setattr(broker, "FLASH_ATTESTATION_STREAM_CAP_BYTES", exact_bytes)
    assert broker._resolve_flash_attestation(
        wp, "bound", 0.0, wait_seconds=0.0, require_bound=True,
    )[0] == HYDROGEN_ID
    monkeypatch.setattr(broker, "FLASH_ATTESTATION_STREAM_CAP_BYTES", exact_bytes - 1)
    assert broker._resolve_flash_attestation(
        wp, "bound", 0.0, wait_seconds=0.0, require_bound=True,
    )[2]["reason"] == "scan_inconclusive_cap"
    monkeypatch.setattr(broker, "FLASH_ATTESTATION_STREAM_CAP_BYTES", 16 * 1024 * 1024)
    _write_session(agy_home, "bound", compact_lines=[compact], full_lines=[_real_agy_user_record(wp, "Mystery")])
    assert broker._resolve_flash_attestation(
        wp, "bound", 0.0, wait_seconds=0.0, require_bound=True,
    )[2]["reason"] == "display_unmappable"


@pytest.mark.parametrize("phase", ["header", "full-stream"])
def test_deadline_after_positive_evidence_still_fails_closed(monkeypatch, tmp_path, phase):
    agy_home, _ = _patch_env(monkeypatch, tmp_path)
    wp = "WP-DEADLINE"
    record = _real_agy_user_record(wp, HYDROGEN_DISPLAY)
    _write_session(agy_home, "bound", compact_lines=[record], full_lines=[record])
    now = [0.0]
    name = "_first_flash_package_id" if phase == "header" else "_map_transcript_model"
    original = getattr(broker, name)
    calls = 0

    def expire_after_match(*args, **kwargs):
        nonlocal calls
        calls += 1
        result = original(*args, **kwargs)
        if phase == "header" or calls == 2:
            now[0] = 1.0
        return result

    monkeypatch.setattr(broker, name, expire_after_match)
    model, _, diag = broker._resolve_flash_attestation(
        wp, "bound", 0.0, wait_seconds=1.0, require_bound=True, clock=lambda: now[0],
    )
    assert model is None
    assert diag["reason"] == "scan_inconclusive_deadline"


@pytest.mark.parametrize("exc", [TypeError, ValueError])
def test_catalog_signature_or_value_failure_never_retries_live(monkeypatch, exc):
    catalog = mock.Mock(side_effect=exc)
    monkeypatch.setattr(broker, "discover_antigravity_models", catalog)
    assert broker._extract_model_from_transcript_text(_real_agy_user_record("WP-CATALOG", HYDROGEN_DISPLAY)) == HYDROGEN_ID
    catalog.assert_called_once_with(allow_live=False)


@pytest.mark.parametrize(("display", "catalog_id", "reason"), [
    ("Gemini Hydrogen (High)", HYDROGEN_ID, None),
    ("Gemini Hydrogen (High)", "gemini-4-hydrogen", "display_unmappable"),
    (HYDROGEN_DISPLAY, "gemini-4-hydrogen", None),
    (HYDROGEN_DISPLAY, HYDROGEN_XHIGH_ID, "model_conflict"),
])
def test_write_gate_requires_complete_catalog_identity_and_refuses_conflict(
    monkeypatch, tmp_path, display, catalog_id, reason,
):
    agy_home, _ = _patch_env(monkeypatch, tmp_path, catalog=[broker.model_entry(catalog_id, display)])
    # The unversioned display maps by family+tier, which needs a live catalog.
    monkeypatch.setattr(broker, "_unversioned_catalog_live", lambda queued_at=None: True)
    wp = "WP-CATALOG"
    _write_session(agy_home, "bound", compact_lines=[_real_agy_user_record(wp, display)])
    model, _, diag = broker._resolve_flash_attestation(
        wp, "bound", 0.0, wait_seconds=0.0, require_bound=True, requested_model=HYDROGEN_ID,
        backend_model=HYDROGEN_ID,
    )
    assert diag["reason"] == reason
    assert model == (None if reason else HYDROGEN_ID)


@pytest.fixture
def truncated_first_user_record():
    package_id = "WP-FULL-HEADER"
    full = json.loads(_real_agy_user_record(package_id, HYDROGEN_DISPLAY, prefix_chars=4200))
    del full["truncated_fields"]
    compact = {**full, "content": full["content"][:4120], "truncated_fields": ["content"]}
    return package_id, compact, full


@pytest.mark.parametrize(("full_display", "tail_display", "reason"), [
    (HYDROGEN_DISPLAY, None, None),
    (HYDROGEN_XHIGH_DISPLAY, None, "model_conflict"),
    (HYDROGEN_DISPLAY, HYDROGEN_XHIGH_DISPLAY, "model_changed_mid_run"),
])
def test_write_gate_uses_full_header_after_compact_truncation(
    monkeypatch, tmp_path, truncated_first_user_record, full_display, tail_display, reason,
):
    agy_home, log_path = _patch_env(monkeypatch, tmp_path)
    package_id, compact, full = truncated_first_user_record
    full["content"] = full["content"].replace(HYDROGEN_DISPLAY, full_display)
    full_lines = [json.dumps(full)]
    if tail_display:
        full_lines.append(_real_agy_user_record(package_id, tail_display))
    _write_session(agy_home, "bound", compact_lines=[json.dumps(compact)], full_lines=full_lines)

    model, conv, diag = broker._resolve_flash_attestation(
        package_id, "bound", 0.0, wait_seconds=0.0, require_bound=True, requested_model=HYDROGEN_ID,
    )

    assert conv == "bound"
    assert model == (None if reason else HYDROGEN_ID)
    assert diag["reason"] == reason
    assert diag["bound_by"] == "json_first_occurrence_full"
    assert "bound_by=json_first_occurrence_full" in log_path.read_text(encoding="utf-8").splitlines()[-1]


@pytest.mark.parametrize("full_problem", ["missing", "truncated", "wrong_package", "unreadable"])
def test_write_gate_requires_valid_full_header_after_compact_truncation(
    monkeypatch, tmp_path, truncated_first_user_record, full_problem,
):
    agy_home, _ = _patch_env(monkeypatch, tmp_path)
    package_id, compact, full = truncated_first_user_record
    if full_problem == "truncated":
        full["truncated_fields"] = ["content"]
    if full_problem == "wrong_package":
        full["content"] = full["content"].replace(package_id, f"{package_id} extra")
    _, full_path = _write_session(
        agy_home, "bound", compact_lines=[json.dumps(compact)],
        full_lines=None if full_problem == "missing" else [json.dumps(full)],
    )
    if full_problem == "unreadable":
        original_open = Path.open

        def open_without_full_log(path, *args, **kwargs):
            if path == full_path:
                raise PermissionError("cannot read full transcript")
            return original_open(path, *args, **kwargs)

        monkeypatch.setattr(Path, "open", open_without_full_log)

    model, _, diag = broker._resolve_flash_attestation(
        package_id, "bound", 0.0, wait_seconds=0.0, require_bound=True,
    )

    assert model is None
    assert diag["reason"] == "conversation_unbound"


@pytest.mark.parametrize("compact_overrides", [
    {"source": "MODEL", "truncated_fields": []},
    {"type": "GENERIC"},
    {"content": None},
    {"content": "Package ID: WP-OTHER\nCut off", "truncated_fields": []},
    {"content": "Package ID: WP-OTHER\nCut off"},
])
def test_write_gate_refuses_invalid_compact_header_without_reading_full_log(
    monkeypatch, tmp_path, truncated_first_user_record, compact_overrides,
):
    agy_home, _ = _patch_env(monkeypatch, tmp_path)
    package_id, compact, full = truncated_first_user_record
    _, full_path = _write_session(
        agy_home, "bound", compact_lines=[json.dumps({**compact, **compact_overrides})],
        full_lines=[json.dumps(full)],
    )
    original_open = Path.open

    def forbid_full_log(path, *args, **kwargs):
        assert path != full_path
        return original_open(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", forbid_full_log)
    model, _, diag = broker._resolve_flash_attestation(
        package_id, "bound", 0.0, wait_seconds=0.0, require_bound=True,
    )

    assert model is None
    assert diag["reason"] == "conversation_unbound"
