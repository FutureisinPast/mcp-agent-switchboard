"""Unversioned agy model displays ("Gemini Hydrogen (High)") in the write-path attestation."""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import agent_broker_mcp as broker  # noqa: E402
from test_flash_attestation_lookup import (  # noqa: E402
    _patch_env,
    _real_agy_user_record,
    _write_session,
)

H4 = "gemini-4-hydrogen-high"
H5 = "gemini-5-hydrogen-high"
HELIUM = "gemini-helium-high"
HELIUM5 = "gemini-5-helium-high"


def _entries(ids):
    return [broker.model_entry(i, f"id:{i}") for i in ids]


def _attest(
    monkeypatch,
    tmp_path,
    display,
    ids,
    requested,
    *,
    live=True,
    run_started_at=0.0,
    require_bound=True,
    conversation_id="bound",
):
    agy_home, _ = _patch_env(monkeypatch, tmp_path, catalog=_entries(ids))
    if live is not None:
        monkeypatch.setattr(broker, "_unversioned_catalog_live", lambda queued_at=None: live)
    wp = "WP-UNVERSIONED"
    _write_session(agy_home, "bound", compact_lines=[_real_agy_user_record(wp, display)], mtime=run_started_at + 1.0)
    return broker._resolve_flash_attestation(
        wp,
        conversation_id,
        run_started_at,
        wait_seconds=0.0,
        require_bound=require_bound,
        requested_model=requested,
    )


def test_unversioned_hydrogen_maps_to_only_versioned_catalog_id(monkeypatch, tmp_path):
    model, _, diag = _attest(monkeypatch, tmp_path, "Gemini Hydrogen (High)", [H4], H4)
    assert model == H4
    assert diag["reason"] is None
    assert diag["mapped_by"] == "family_tier"


def test_two_hydrogen_versions_are_ambiguous(monkeypatch, tmp_path):
    model, _, diag = _attest(monkeypatch, tmp_path, "Gemini Hydrogen (High)", [H4, H5], H4)
    assert model is None
    assert diag["reason"] == "display_ambiguous"


def test_unversioned_helium_maps(monkeypatch, tmp_path):
    model, _, diag = _attest(monkeypatch, tmp_path, "Gemini Helium (High)", [HELIUM], HELIUM)
    assert model == HELIUM
    assert diag["reason"] is None


def test_helium_with_versioned_helium_is_ambiguous(monkeypatch, tmp_path):
    model, _, diag = _attest(monkeypatch, tmp_path, "Gemini Helium (High)", [HELIUM, HELIUM5], HELIUM)
    assert model is None
    assert diag["reason"] == "display_ambiguous"


def test_no_matching_family_is_unmappable(monkeypatch, tmp_path):
    model, _, diag = _attest(monkeypatch, tmp_path, "Gemini Helium (High)", [H4], H4)
    assert model is None
    assert diag["reason"] == "display_unmappable"


def test_attested_family_must_equal_requested_model(monkeypatch, tmp_path):
    model, _, diag = _attest(monkeypatch, tmp_path, "Gemini Helium (High)", [HELIUM, H4], H4)
    assert model is None
    assert diag["reason"] == "model_conflict"


def test_stale_or_fallback_catalog_is_refused(monkeypatch, tmp_path):
    model, _, diag = _attest(monkeypatch, tmp_path, "Gemini Hydrogen (High)", [H4], H4, live=False)
    assert model is None
    assert diag["reason"] == "catalog_not_live"


def _status(**over):
    base = {
        "catalog_source": "live",
        "catalog_observed_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "catalog_fallback": False,
        "catalog_stale": False,
    }
    base.update(over)
    return base


@pytest.mark.parametrize(("over", "expected"), [
    ({}, True),
    ({"catalog_fallback": True}, False),
    ({"catalog_stale": True}, False),
    ({"catalog_source": "bundled_static"}, False),
    ({"catalog_observed_at": None}, False),
    ({"catalog_observed_at": "2020-01-01T00:00:00Z"}, False),
])
def test_catalog_liveness_uses_status_metadata(monkeypatch, over, expected):
    monkeypatch.setattr(broker, "antigravity_catalog_status", lambda: _status(**over))
    assert broker._unversioned_catalog_live(time.time()) is expected


def test_catalog_observed_within_margin_before_queue_is_live(monkeypatch):
    queued = time.time()
    observed = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(queued - 600))
    monkeypatch.setattr(broker, "antigravity_catalog_status", lambda: _status(catalog_observed_at=observed))
    assert broker._unversioned_catalog_live(queued) is True
    older = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(queued - 1200))
    monkeypatch.setattr(broker, "antigravity_catalog_status", lambda: _status(catalog_observed_at=older))
    assert broker._unversioned_catalog_live(queued) is False


def test_attest_path_uses_real_liveness_check(monkeypatch, tmp_path):
    monkeypatch.setattr(broker, "antigravity_catalog_status", lambda: _status(catalog_fallback=True))
    model, _, diag = _attest(monkeypatch, tmp_path, "Gemini Hydrogen (High)", [H4], H4, live=None)
    assert model is None
    assert diag["reason"] == "catalog_not_live"
    monkeypatch.setattr(broker, "antigravity_catalog_status", lambda: _status())
    model, _, diag = _attest(monkeypatch, tmp_path, "Gemini Hydrogen (High)", [H4], H4, live=None)
    assert model == H4


def test_versioned_display_path_is_unchanged(monkeypatch, tmp_path):
    # Versioned displays never consult catalog liveness.
    def boom(*_a, **_k):
        raise AssertionError("liveness must not be consulted for versioned displays")

    monkeypatch.setattr(broker, "antigravity_catalog_status", boom)
    model, _, diag = _attest(monkeypatch, tmp_path, "Gemini 4 Hydrogen (High)", [H4, H5], H4, live=None)
    assert model == H4
    assert diag["reason"] is None
    assert diag["mapped_by"] == "slug"


def test_unversioned_slug_round_trip_has_no_double_dash():
    identity = broker._canonical_gemini_identity(HELIUM)
    assert identity == ("", "helium", "high")
    assert broker._gemini_slug_from_identity(identity) == HELIUM
    assert broker._canonical_gemini_identity("Gemini Helium (High)") == identity
    assert broker._gemini_slug_from_identity(broker._canonical_gemini_identity(H4)) == H4
    entry = broker.antigravity_model_entry_from_slug(HELIUM)
    assert entry["display"] == "Gemini Helium (High)"
    versioned = broker.antigravity_model_entry_from_slug(H4)
    assert versioned["display"] == "Gemini 4 Hydrogen (High)"
    assert "--" not in "".join(entry["aliases"])


@pytest.mark.parametrize("statement", [
    "No claim is made about which defects correspond to the two failing tests or whether any behavior is intentional.",
    "Whether the retry is intentional is not determined here.",
    "The fallback exists, keeping design intent open.",
    "The skip is treated as observed behavior only and not as intentional.",
    "Original workspace locations outside the staged directory were intentionally not accessed per the "
    "working-copy instructions.",
])
def test_by_design_validator_skips_non_claims(statement):
    assert broker._unsupported_intent_claim_clauses(statement) == []


@pytest.mark.parametrize("statement", [
    "This fallback is intentional by design.",
    "The retry is likely intentional.",
    "The code intentionally skips empty rows.",
    "It appears to be by design, and the second branch may be intentional.",
    "No issue found, and this is intentional.",
    "If the input is empty, the function returns None, which is intentional.",
    "This does not crash because the guard is intentional.",
    "We found the retry loop intentionally skips the last item.",
    "Per the task, the timeout is intentional.",
    "Closing is skipped intentionally, leaving the socket open.",
    "Inputs were intentionally not validated.",
])
def test_by_design_validator_flags_claims(statement):
    assert broker._unsupported_intent_claim_clauses(statement)


def _ro_dispatch(monkeypatch, tmp_path, display, ids, requested, *, status_fn=None, conversation_id="conv-ro"):
    agy_home, _ = _patch_env(monkeypatch, tmp_path, catalog=_entries(ids))
    monkeypatch.setattr(broker, "FLASH_TRANSCRIPT_WAIT_SECONDS", 0.0)
    monkeypatch.setattr(broker, "antigravity_catalog_status", status_fn or (lambda: _status()))
    ws = tmp_path / "ws"
    target = ws / "src" / "worker.py"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("value = 1\n", encoding="utf-8")
    monkeypatch.setattr(broker, "resolve_project", lambda _p=None: broker.ProjectInfo("p", str(ws)))
    pkg = broker.prepare_flash_work_package(
        {
            "work_package_id": "WP-RO-UNVERSIONED",
            "read_context": [str(target)],
            "workspace_root": str(ws),
            "acceptance_criteria": ["Inspect worker.py."],
        },
        "quick_check",
        "Inspect worker.py.",
    )
    outer = {
        "status": "SUCCESS",
        "structured_output": {
            "package_id": pkg["package_id"],
            "status": "completed",
            "summary": "Inspected.",
            "acceptance_criteria": [
                {"criterion": "Inspect worker.py.", "status": "passed", "evidence": ["src/worker.py:1"]}
            ],
            "files_changed": [],
            "checks": [],
            "evidence": [{"claim": "checked", "path": "src/worker.py", "line": "1", "observation": "value = 1"}],
            "claims": [],
            "research_coverage": [],
            "ambiguities": [],
            "risks": [],
            "next_action": "Brain verifies.",
            "brain_verification_required": "required",
        },
        "duration_seconds": 1.0,
        "num_turns": 1,
        "usage": {"total_tokens": 15},
    }
    if conversation_id is not None:
        outer["conversation_id"] = conversation_id

    def fake_run(*_a, **_k):
        _write_session(
            agy_home,
            conversation_id or "conv-ro-search",
            compact_lines=[_real_agy_user_record(pkg["package_id"], display)],
            mtime=time.time() + 1.0,
        )
        return (0, json.dumps(outer), "")

    monkeypatch.setattr(broker, "run_process", fake_run)
    return broker.consult_antigravity_cli("p", "Inspect.", "plan", requested, "high", 60, pkg)


def test_read_only_unversioned_hydrogen_attests_with_live_catalog(monkeypatch, tmp_path):
    monkeypatch.setattr(broker, "antigravity_catalog_status", lambda: _status())
    for conv in ("bound", None):
        model, _, diag = _attest(
            monkeypatch,
            tmp_path / ("with_conv" if conv else "search"),
            "Gemini Hydrogen (High)",
            [H4],
            H4,
            live=None,
            run_started_at=time.time(),
            require_bound=False,
            conversation_id=conv,
        )
        assert model == H4
        assert diag["reason"] is None
        assert diag["mapped_by"] == "family_tier"

    env = json.loads(_ro_dispatch(monkeypatch, tmp_path / "e2e", "Gemini Hydrogen (High)", [H4], H4, conversation_id=None))
    assert env["disposition"] == "accepted"
    assert env["caveats"] == []
    assert env["cli"]["model"] == H4
    assert env["cli"]["attestation"] == "transcript"
    assert env["cli"]["model_attested"] is True


def test_read_only_unversioned_stale_catalog_kept_unattested(monkeypatch, tmp_path):
    now = time.time()
    stale_observed = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - 1200))
    monkeypatch.setattr(broker, "antigravity_catalog_status", lambda: _status(catalog_observed_at=stale_observed))
    model, _, diag = _attest(
        monkeypatch,
        tmp_path / "resolve",
        "Gemini Hydrogen (High)",
        [H4],
        H4,
        live=None,
        run_started_at=now,
        require_bound=False,
    )
    assert model is None
    assert diag["reason"] == "catalog_not_live"

    resp = _ro_dispatch(
        monkeypatch,
        tmp_path / "e2e",
        "Gemini Hydrogen (High)",
        [H4],
        H4,
        status_fn=lambda: _status(catalog_stale=True),
    )
    env = json.loads(resp)
    assert env["disposition"] == "accepted_with_caveats"
    assert env["caveats"] == [{"code": "model_unattested", "detail": "catalog_not_live"}]
    assert env["cli"]["model"] is None
    assert env["cli"]["attestation"] == "none"
    assert env["cli"]["model_attested"] is False


def test_read_only_unversioned_two_hydrogen_ids_kept_unattested(monkeypatch, tmp_path):
    model, _, diag = _attest(
        monkeypatch,
        tmp_path / "resolve",
        "Gemini Hydrogen (High)",
        [H4, H5],
        H4,
        live=True,
        require_bound=False,
    )
    assert model is None
    assert diag["reason"] == "display_ambiguous"

    resp = _ro_dispatch(monkeypatch, tmp_path / "e2e", "Gemini Hydrogen (High)", [H4, H5], H4)
    env = json.loads(resp)
    assert env["disposition"] == "accepted_with_caveats"
    assert env["caveats"] == [{"code": "model_unattested", "detail": "display_ambiguous"}]
    assert env["cli"]["model"] is None
    assert env["cli"]["attestation"] == "none"
    assert env["cli"]["model_attested"] is False


def test_read_only_unversioned_conflict_refused(monkeypatch, tmp_path):
    model, _, diag = _attest(
        monkeypatch,
        tmp_path / "conflict",
        "Gemini Helium (High)",
        [HELIUM, H4],
        H4,
        live=True,
        require_bound=False,
    )
    assert model is None
    assert diag["reason"] == "model_conflict"

    resp = _ro_dispatch(monkeypatch, tmp_path / "e2e_conflict", "Gemini Helium (High)", [HELIUM, H4], H4)
    assert resp.startswith("Antigravity CLI structured-output validation failed:")
    assert "backend attested" in resp


def test_read_only_no_run_start_callers_and_versioned_unchanged(monkeypatch, tmp_path):
    # Callers with no run start (_extract_model_from_transcript_text and
    # _attest_flash_model_from_transcript) use _unversioned_catalog_live(None):
    # freshness flags only, so an older observed timestamp still attests if fresh.
    agy_home, _ = _patch_env(monkeypatch, tmp_path / "no_start", catalog=_entries([H4]))
    old_observed = "2020-01-01T00:00:00Z"
    monkeypatch.setattr(broker, "antigravity_catalog_status", lambda: _status(catalog_observed_at=old_observed))
    record = _real_agy_user_record("WP-NO-START", "Gemini Hydrogen (High)")
    assert broker._extract_model_from_transcript_text(record) == H4
    _write_session(agy_home, "conv-no-start", compact_lines=[record])
    assert broker._attest_flash_model_from_transcript("conv-no-start") == H4

    monkeypatch.setattr(broker, "antigravity_catalog_status", lambda: _status(catalog_stale=True))
    assert broker._extract_model_from_transcript_text(record) is None
    assert broker._attest_flash_model_from_transcript("conv-no-start") is None

    # Versioned displays on read-only path still bypass catalog liveness.
    monkeypatch.setattr(
        broker,
        "antigravity_catalog_status",
        lambda: (_ for _ in ()).throw(AssertionError("liveness must not be consulted for versioned displays")),
    )
    ver_model, _, ver_diag = _attest(
        monkeypatch,
        tmp_path / "versioned",
        "Gemini 4 Hydrogen (High)",
        [H4, H5],
        H4,
        live=None,
        require_bound=False,
    )
    assert ver_model == H4
    assert ver_diag["reason"] is None
    assert ver_diag["mapped_by"] == "slug"
