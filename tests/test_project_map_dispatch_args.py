"""tests/test_project_map_dispatch_args.py

dispatch() tolerates fields from the flattened MCP schema that the chosen op does not take.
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

PROJECT = "proj-dispatch-args"


@pytest.fixture(autouse=True)
def _isolate_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGENT_BROKER_HOME", str(tmp_path))
    pme._WRITERS_CACHE.clear()


@pytest.fixture()
def issue_id(tmp_path: Path) -> str:
    res = pm.open_issue(PROJECT, "Zebrafish cache eviction bug", area="core", actor="alice", home=tmp_path)
    return res["issue_id"]


def test_brief_ignores_query(tmp_path: Path, issue_id: str) -> None:
    out = pm.dispatch("brief", project=PROJECT, query="anything", max_chars=4000, home=tmp_path)
    assert out["ok"] is True
    assert out["op"] == "brief"
    assert out["ignored_args"] == ["query"]
    assert "op=search" in out["note"]


def test_why_with_only_query_redirects_to_search(tmp_path: Path, issue_id: str) -> None:
    out = pm.dispatch("why", project=PROJECT, query="Zebrafish", home=tmp_path)
    assert out["ok"] is True
    assert out["op"] == "search"
    assert out["redirected_from"] == "why"


def test_why_with_issue_id_keeps_why(tmp_path: Path, issue_id: str) -> None:
    out = pm.dispatch("why", project=PROJECT, issue_id=issue_id, query="x", home=tmp_path)
    assert out["ok"] is True
    assert out["op"] == "why"
    assert "query" in out["ignored_args"]
    assert "redirected_from" not in out


def test_unknown_field_is_bad_args(tmp_path: Path, issue_id: str) -> None:
    out = pm.dispatch("brief", project=PROJECT, not_a_real_field=1, home=tmp_path)
    assert out["ok"] is False
    assert out["code"] == "bad_args"


def test_search_has_no_ignored_args(tmp_path: Path, issue_id: str) -> None:
    out = pm.dispatch("search", project=PROJECT, query="x", home=tmp_path)
    assert "ignored_args" not in out


def test_write_op_rejects_live_extra_and_writes_nothing(tmp_path: Path, issue_id: str) -> None:
    out = pm.dispatch("intake", project=PROJECT, title="Quokkarejected", query="x", home=tmp_path)
    assert out["ok"] is False
    assert out["code"] == "bad_args"
    assert "query" in out["error"]
    found = pm.dispatch("search", project=PROJECT, query="Quokkarejected", home=tmp_path)
    assert found["count"] == 0
    assert found["results"] == []


def test_write_op_accepts_null_extra(tmp_path: Path, issue_id: str) -> None:
    out = pm.dispatch("intake", project=PROJECT, title="Narwhal accepted", query=None, home=tmp_path)
    assert out["ok"] is True
    assert "ignored_args" not in out


def test_failed_read_op_keeps_ignored_args(tmp_path: Path, issue_id: str) -> None:
    out = pm.dispatch("why", project=PROJECT, issue_id="does-not-exist", query="x", home=tmp_path)
    assert out["ok"] is False
    assert out["ignored_args"] == ["query"]


def test_why_blank_query_not_redirected(tmp_path: Path, issue_id: str) -> None:
    out = pm.dispatch("why", project=PROJECT, query="  ", home=tmp_path)
    assert out["ok"] is False
    assert "redirected_from" not in out


def test_unknown_field_rejected_even_with_query_on_why(tmp_path: Path, issue_id: str) -> None:
    out = pm.dispatch("why", project=PROJECT, query="x", bogus=1, home=tmp_path)
    assert out["ok"] is False
    assert out["code"] == "bad_args"
