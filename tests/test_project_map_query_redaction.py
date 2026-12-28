"""Regression tests for redacted project-map anchor lookups."""

from __future__ import annotations

import json
from pathlib import Path
import sys

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import project_map as pm  # noqa: E402
import project_map_events as pme  # noqa: E402


@pytest.fixture
def map_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("AGENT_BROKER_HOME", str(tmp_path))
    pme._WRITERS_CACHE.clear()
    redact_file = tmp_path / "code-graph" / "redact_terms.json"
    redact_file.parent.mkdir()
    redact_file.write_text(json.dumps(["PrivateFolder"]), encoding="utf-8")
    return tmp_path


@pytest.mark.parametrize(
    ("path", "stored_path"),
    [
        ("PrivateFolder/scripts/x.py", "[REDACTED]/scripts/x.py"),
        ("public/scripts/x.py", "public/scripts/x.py"),
    ],
)
def test_relate_finds_commit_by_file_anchor(map_home: Path, path: str, stored_path: str) -> None:
    project = "proj-query-redaction"
    sha = "deadbeef1234"
    recorded = pm.record(project, "commit.recorded", {"sha": sha, "files": [path]}, home=map_home)
    event, _ = next(pme.iter_events(recorded["segment"]))
    assert event["payload"]["files"] == [stored_path]

    for anchor in (
        {"anchor_kind": "file", "path": path},
        {"anchor_kind": "file", "path": stored_path},
        f"file:{path}",
    ):
        related = pm.relate(project, anchors=[anchor], home=map_home)
        assert related["tier"] == "direct"
        assert [item["id"] for item in related["direct"]] == [f"commit:{sha}"]
        assert related["direct"][0]["path"][0] == ["target", "touches", f"file:{stored_path}"]
        assert "PrivateFolder" not in json.dumps(related)


def test_verify_anchor_returns_stored_symbol_id(map_home: Path) -> None:
    project = "proj-query-redaction"
    issue = pm.open_issue(project, "Sample issue", home=map_home)
    anchor = {
        "anchor_kind": "sym",
        "path": "PrivateFolder/scripts/x.py",
        "qualname": "PrivateFolder." + "x" * pme.MAX_STRING_CHARS,
    }
    result = pm.verify_anchor(project, issue["issue_id"], anchor, actor="tester", home=map_home)

    verified = next(
        event for event, _ in pme.iter_events(result["segment"]) if event["type"] == "anchor.verified"
    )
    stored = verified["payload"]
    assert stored["path"] == "[REDACTED]/scripts/x.py"
    assert stored["qualname"].startswith("[REDACTED].")
    assert stored["qualname"].endswith(pme.TRUNCATED_MARKER)
    assert result["anchor_id"] == f"sym:{stored['path']}::{stored['qualname']}"
    assert "PrivateFolder" not in json.dumps(result)


def test_relate_invalid_anchor_does_not_echo_input(map_home: Path) -> None:
    result = pm.dispatch(
        "relate", project="proj-query-redaction", anchors=["sym:PrivateFolder/scripts/x.py"], home=map_home
    )

    assert result["code"] == "bad_args"
    assert "PrivateFolder" not in json.dumps(result)
