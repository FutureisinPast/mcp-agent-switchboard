"""tests/test_project_map_error_hints.py

Actionable argument and allowlist hints on project_map.dispatch() and project_map_events.EventWriter.append().
"""

from __future__ import annotations

from pathlib import Path
import sys

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import project_map as pm  # noqa: E402
import project_map_events as pme  # noqa: E402

PROJECT = "proj-error-hints"


@pytest.fixture(autouse=True)
def _isolate_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGENT_BROKER_HOME", str(tmp_path))
    pme._WRITERS_CACHE.clear()


def test_brief_unknown_field_returns_accepted_args_with_project(tmp_path: Path) -> None:
    out = pm.dispatch("brief", project=PROJECT, not_a_real_field=1, home=tmp_path)
    assert out["ok"] is False
    assert out["code"] == "bad_args"
    assert out["error"] == "op=brief does not take not_a_real_field"
    assert out["accepted_args"] == ["project"]
    assert "home" not in out["accepted_args"]
    assert "max_chars" not in out["accepted_args"]


def test_intake_live_extra_query_returns_accepted_args_with_title(tmp_path: Path) -> None:
    out = pm.dispatch("intake", project=PROJECT, title="Quokka rejected", query="x", home=tmp_path)
    assert out["ok"] is False
    assert out["code"] == "bad_args"
    assert out["error"] == "op=intake does not take query"
    accepted = out["accepted_args"]
    assert accepted == sorted(accepted)
    assert "title" in accepted
    assert "home" not in accepted
    assert "max_chars" not in accepted

    found = pm.dispatch("search", project=PROJECT, query="Quokka rejected", home=tmp_path)
    assert found["count"] == 0


def test_why_unknown_field_even_with_query_returns_why_accepted_args(tmp_path: Path) -> None:
    out = pm.dispatch("why", project=PROJECT, query="x", bogus=1, home=tmp_path)
    assert out["ok"] is False
    assert out["code"] == "bad_args"
    assert out["error"] == "op=why does not take bogus"
    accepted = out["accepted_args"]
    assert accepted == sorted(accepted)
    assert "issue_id" in accepted
    assert "home" not in accepted
    assert "max_chars" not in accepted


@pytest.mark.parametrize("bad_key", ["issue_id", "issue", "issue_ref"])
def test_record_deploy_with_payload_issue_key_returns_allowed_keys_and_hint(
    tmp_path: Path, bad_key: str
) -> None:
    out = pm.dispatch(
        "record",
        project=PROJECT,
        type="deploy.recorded",
        payload={"target": "prod", "release_id": f"rel-{bad_key}", "status": "ok", bad_key: "iss-123"},
        home=tmp_path,
    )
    assert out["ok"] is True
    assert out["op"] == "record"
    assert out["dropped_keys"] == [f"payload.{bad_key}"]
    assert out["allowed_keys"] == {
        "payload": sorted(pme.PAYLOAD_FIELDS["deploy.recorded"]),
        "refs": sorted(pme.REFS_KEYS),
        "actor": sorted(pme.ACTOR_KEYS),
    }
    assert out["hint"] == "link an issue with refs.issue"


def test_record_non_issue_dropped_key_returns_allowed_keys_without_hint(tmp_path: Path) -> None:
    out = pm.record(
        PROJECT,
        "commit.recorded",
        {"sha": "a" * 40, "extra_field": "ignored"},
        refs={"bogus_ref": "x"},
        actor={"host": "cli", "bogus_actor": "y"},
        home=tmp_path,
    )
    assert set(out["dropped_keys"]) == {
        "actor.bogus_actor",
        "refs.bogus_ref",
        "payload.extra_field",
    }
    assert out["allowed_keys"] == {
        "payload": sorted(pme.PAYLOAD_FIELDS["commit.recorded"]),
        "refs": sorted(pme.REFS_KEYS),
        "actor": sorted(pme.ACTOR_KEYS),
    }
    assert "hint" not in out


def test_record_with_refs_issue_links_without_dropping(tmp_path: Path) -> None:
    opened = pm.open_issue(PROJECT, "Deploy tracking issue", actor="alice", home=tmp_path)
    iss_id = opened["issue_id"]

    rec = pm.dispatch(
        "record",
        project=PROJECT,
        type="deploy.recorded",
        payload={"target": "prod", "release_id": "rel-linked", "status": "ok"},
        refs={"issue": iss_id},
        home=tmp_path,
    )
    assert rec["ok"] is True
    assert rec["dropped_keys"] == []
    assert "allowed_keys" not in rec
    assert "hint" not in rec

    tl = pm.dispatch("timeline", project=PROJECT, issue=iss_id, home=tmp_path)
    assert tl["ok"] is True
    deploy_events = [ev for ev in tl["events"] if ev["type"] == "deploy.recorded"]
    assert len(deploy_events) == 1
    assert deploy_events[0]["id"] == rec["id"]
    assert deploy_events[0]["refs"]["issue"] == iss_id


def test_ops_schema_record_mentions_refs_issue() -> None:
    record_schema = pm.OPS_SCHEMA["record"]
    assert "refs.issue" in record_schema["description"]
    props = record_schema["parameters"]["properties"]
    assert "refs.issue" in props["payload"]["description"]
    assert "refs.issue" in props["refs"]["description"]
