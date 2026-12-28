"""Synthetic source and replay tests for Project Atlas."""

from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess

import pytest

import project_atlas_sources as atlas
import project_map_events as events
import project_map_import as importer
import project_map_index as index
import project_notes as notes


PROJECT = "sample-broker"
MEMBER = "sample-service"
OTHER = "other-service"
STAMP = "2026-01-02T12:00:00Z"


@pytest.fixture
def home(tmp_path, monkeypatch):
    path = tmp_path / "atlas-home"
    path.mkdir()
    monkeypatch.setenv("AGENT_BROKER_HOME", str(path))
    monkeypatch.delenv("AGENT_BROKER_CODE_GRAPH_PROJECTS", raising=False)
    monkeypatch.delenv("AGENT_BROKER_CODE_GRAPH_HOME", raising=False)
    return path


def write_registry(home, repo, block):
    registry = home / "code-graph" / "projects.json"
    registry.parent.mkdir(exist_ok=True)
    registry.write_text(json.dumps({
        PROJECT: {"root": str(repo), "out_dir": str(home / "graph-a"),
                  "aliases": ["Sample Tools"], "atlas": block},
        MEMBER: {"root": str(home / "service"), "out_dir": str(home / "graph-b")},
        OTHER: {"root": str(home / "other"), "out_dir": str(home / "graph-c")},
    }), encoding="utf-8")


def imported(home):
    return [event for segment in events.list_segments(PROJECT, home)
            for event, _ in events.iter_events(segment)]


def state_path(home):
    return home / "projects" / PROJECT / "map" / "import_state.json"


def read_state(home):
    return json.loads(state_path(home).read_text(encoding="utf-8"))


def git(repo, *args):
    return subprocess.run(
        ["git", "-C", str(repo), *args], check=True, stdin=subprocess.DEVNULL,
        capture_output=True, text=True, env={
            **os.environ, "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
        },
    ).stdout.strip()


def commit(repo, name):
    (repo / name).write_text(name, encoding="utf-8")
    git(repo, "add", name)
    git(repo, "-c", "user.name=Example", "-c", "user.email=example@example.invalid",
        "commit", "-m", f"Add {name}")
    return git(repo, "rev-parse", "HEAD")


def make_ledger(db):
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("CREATE TABLE flash_requests (id TEXT, project TEXT, root_path TEXT, topic TEXT, "
                     "status TEXT, created_at TEXT, completed_at TEXT)")
        conn.execute("CREATE TABLE consultations (id INTEGER PRIMARY KEY, project TEXT, "
                     "consulted_model TEXT, status TEXT, finished_at TEXT)")


def insert_ledger(db, rows):
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.executemany("INSERT INTO flash_requests VALUES (?, ?, ?, 'build', 'completed', ?, ?)", [
            (row_id, project, root, STAMP, STAMP) for row_id, project, root in rows
        ])
        conn.executemany("INSERT INTO consultations VALUES (NULL, ?, 'example-model', 'completed', ?)", [
            (project, STAMP) for _, project, _ in rows
        ])


def test_atlas_pins_all_source_revisions_before_append(home, monkeypatch):
    if not shutil.which("git"):
        pytest.skip("git CLI not installed")
    repo = home / "repo"
    repo.mkdir()
    git(repo, "init")
    head = commit(repo, "first.txt")
    docs = repo / "docs"
    docs.mkdir()
    handoff = docs / "HANDOFF_build_2026-01-02.md"
    first_doc = "## Current work\nInitial section.\n"
    handoff.write_bytes(first_doc.encode())
    db = home / "state.sqlite"
    make_ledger(db)
    insert_ledger(db, [("first", PROJECT, str(repo))])
    notes.add_note(PROJECT, "decision", "Initial note", now=STAMP)
    first_notes_revision = hashlib.sha256(notes.read_note_log(PROJECT, home)).hexdigest()
    quarantine = home / "quarantine" / "rejected" / "20260102"
    quarantine.mkdir(parents=True)
    write_registry(home, repo, atlas.switchboard_atlas(PROJECT))

    original = importer.import_areas

    def change_after_pin(*args, **kwargs):
        commit(repo, "second.txt")
        handoff.write_bytes((first_doc.replace("Initial", "Updated") + "\n## New section\nNew work.\n").encode())
        insert_ledger(db, [("second", PROJECT, str(repo))])
        notes.add_note(PROJECT, "progress", "Second note", now=STAMP)
        bundle = quarantine / "new-bundle"
        bundle.mkdir()
        (bundle / "structured_output.json").write_text(json.dumps({"project": PROJECT}), encoding="utf-8")
        return original(*args, **kwargs)

    monkeypatch.setattr(importer, "import_areas", change_after_pin)
    result = importer.run_import(PROJECT, home=home)
    assert result["errors"] == []
    checkpoint = read_state(home)["atlas"]
    assert checkpoint["repo"]["git"] == {"HEAD": head}
    assert checkpoint["docs"]["handoffs"] == {"docs/" + handoff.name: hashlib.sha256(first_doc.encode()).hexdigest()}
    assert checkpoint["broker"]["switchboard"]["flash_requests"]["rowid"] == 1
    assert checkpoint["broker"]["switchboard"]["consultations"] == 1
    assert checkpoint["broker"]["quarantine"] == {}
    assert checkpoint["notes"]["notes"] == {PROJECT: first_notes_revision}
    assert importer.make_event_id("sb", "flash_requests", "second", "start") not in {
        event["id"] for event in imported(home)
    }

    monkeypatch.setattr(importer, "import_areas", original)
    assert importer.run_import(PROJECT, home=home)["errors"] == []
    checkpoint = read_state(home)["atlas"]
    assert checkpoint["repo"]["git"]["HEAD"] == git(repo, "rev-parse", "HEAD")
    assert checkpoint["broker"]["switchboard"]["flash_requests"]["rowid"] == 2
    assert checkpoint["broker"]["switchboard"]["consultations"] == 2
    assert "20260102/new-bundle" in checkpoint["broker"]["quarantine"]
    assert {"Updated section.", "New work."} <= {event["payload"].get("summary") for event in imported(home)}
    assert importer.run_import(PROJECT, home=home)["emitted"] == 0


def test_atlas_crash_after_durable_append_replays_without_duplicates(home, monkeypatch):
    docs = home / "repo" / "docs"
    docs.mkdir(parents=True)
    (docs / "HANDOFF_build_2026-01-02.md").write_text("## First\nInitial work.\n", encoding="utf-8")
    write_registry(home, docs.parent, atlas.switchboard_atlas(PROJECT))
    save_state = importer._save_state

    def crash_before_save(path, state):
        assert state["atlas"]["docs"]["handoffs"]
        assert [event["type"] for event in imported(home)] == ["issue.opened", "handoff.stage"]
        raise OSError("simulated crash before cursor save")

    monkeypatch.setattr(importer, "_save_state", crash_before_save)
    with pytest.raises(OSError, match="simulated crash"):
        importer.run_import(PROJECT, home=home, sources=["handoffs"])
    assert not state_path(home).exists()
    durable = imported(home)
    monkeypatch.setattr(importer, "_save_state", save_state)
    replay = importer.run_import(PROJECT, home=home, sources=["handoffs"])
    assert (replay["emitted"], replay["skipped_existing"], replay["errors"]) == (0, 2, [])
    assert imported(home) == durable
    assert read_state(home)["atlas"]["docs"]["handoffs"]


def test_atlas_failure_register_current_handoff_and_symbol_anchors(home):
    docs = home / "repo" / "docs"
    docs.mkdir(parents=True)
    latest = docs / "HANDOFF_build_2026-01-02.md"
    latest.write_text(r"""
## 8. Failure register
| ID | Behavior | Disposition |
| --- | --- | --- |
| F12 | A \| B failed | Investigate |
| F13 | Reproduced | Fix proposed |
## Notes
| F99 | Unrelated sample | Ignore |
""", encoding="utf-8")
    for filename in ("HANDOFF_build_2026-01-01.md", "SESSION_HANDOFF_2026-01-01.md"):
        (docs / filename).write_text("## Failure register\n| F77 | Old | History |\n", encoding="utf-8")
    block = atlas.switchboard_atlas(PROJECT)
    block["sources"][1]["allowlist"] = ["docs/*HANDOFF_*.md"]
    write_registry(home, docs.parent, block)
    assert importer.run_import(PROJECT, home=home, sources=["areas", "handoffs"])["errors"] == []
    history = imported(home)
    failures = [event for event in history if event["payload"].get("kind") == "failure"]
    assert [event["payload"]["title"] for event in failures] == ["F12", "F13"]
    assert failures[0]["payload"]["text"] == "A | B failed"
    assert all(event["trust"] == event["payload"]["status"] == "pending" for event in failures)
    assert all(latest.name in event["refs"]["handoff"] for event in failures)
    areas = {event["refs"]["area"]: event["payload"] for event in history if event["type"] == "area.declared"}
    assert set(areas) == set(atlas.SWITCHBOARD_AREAS)
    assert "agent_broker_mcp.py:compact_topic" in areas["context-manager"]["entrypoints"]
    assert {"agent_broker_mcp.py:" + name for name in (
        "GENERIC_GROUND_RULES", "TASK_CONTRACTS", "TASK_BUDGETS", "apply_response_envelope_budget",
    )} <= set(areas["output-discipline"]["entrypoints"])
    assert any(event["type"] == "anchor.proposed" and event["refs"]["area"] == "output-discipline"
               and event["payload"]["qualname"] == "TASK_CONTRACTS" for event in history)

    state_path(home).unlink()
    assert importer.run_import(PROJECT, home=home, sources=["areas", "handoffs"])["emitted"] == 0
    assert imported(home) == history
    latest.write_text(latest.read_text(encoding="utf-8").replace("Investigate", "Awaiting evidence"), encoding="utf-8")
    assert importer.run_import(PROJECT, home=home, sources=["handoffs"])["errors"] == []
    updated = imported(home)[-1]
    assert updated["refs"]["issue"] == failures[0]["refs"]["issue"]
    assert updated["id"] != failures[0]["id"]


def test_atlas_groups_members_filters_ledger_and_dedupes_notes_by_origin(home):
    repo = home / "repo"
    db = home / "state.sqlite"
    make_ledger(db)
    insert_ledger(db, [("alias", "Sample Tools", None), ("member", MEMBER, None),
                       ("foreign", OTHER, str(repo)), ("missing", None, str(repo))])
    block = atlas.switchboard_atlas(PROJECT)
    block["members"] = [MEMBER]
    block["sources"][-1]["ref"] = "members"
    write_registry(home, repo, block)
    original = notes.add_note(PROJECT, "decision", "Example", now=STAMP, origin_id=12)
    copy = notes.add_note(MEMBER, "decision", "Example", now=STAMP, origin_id="12")
    separate = notes.add_note(MEMBER, "decision", "Example", now=STAMP)
    notes.review_note(MEMBER, copy["id"], "verified", reviewer="reviewer",
                      reason="Evidence checked", now="2026-01-03T12:00:00Z")

    result = importer.run_import(MEMBER, home=home, sources=["switchboard", "notes"])
    assert result["project"] == PROJECT
    assert result["display_name"] == "Switchboard"
    assert result["errors"] == []
    assert result["skipped_other_project"] == 4
    history = imported(home)
    assert {event["refs"]["project"] for event in history if "project" in event["refs"]} == {"Sample Tools", MEMBER}
    assert {event["id"] for event in history if event["type"] == "decision.recorded"} == {
        importer.make_event_id("sb-consult", 1), importer.make_event_id("sb-consult", 2)
    }
    additions = [event for event in history if event["type"] == "note.linked" and not event["causes"]]
    assert len(additions) == 2
    assert separate["id"] in {event["refs"]["note"] for event in additions}
    assert notes.list_notes(PROJECT)[0]["origin_id"] == original["origin_id"]
    review = next(event for event in history if event["type"] == "note.linked" and event["causes"])
    assert review["actor"]["author"] == "reviewer"
    assert review["payload"]["review_reason"] == "Evidence checked"
    assert index.get_node(PROJECT, f"note:{review['refs']['note']}", home=home)["status"] == "verified"
    assert importer.run_import("Switchboard", home=home, sources=["switchboard", "notes"])["emitted"] == 0

    notes.review_note(PROJECT, original["id"], "disputed", now="2026-01-04T12:00:00Z")
    assert importer.run_import(PROJECT, home=home, sources=["notes"])["emitted"] == 1
    assert index.get_node(PROJECT, f"note:{review['refs']['note']}", home=home)["status"] == "disputed"


def test_atlas_map_config_fallback_preserves_legacy_matching(home):
    db = home / "state.sqlite"
    make_ledger(db)
    insert_ledger(db, [("by-root", None, str(home / "repo"))])
    config_file = state_path(home).parent.parent / "map_config.json"
    config_file.parent.mkdir(parents=True)
    config_file.write_text(json.dumps({
        "switchboard": {"state_db": str(db), "match": {"root_prefixes": [str(home / "repo")]}},
    }), encoding="utf-8")
    result = importer.run_import(PROJECT, home=home, sources=["switchboard"])
    assert result["errors"] == []
    assert result["emitted"] == 3
    assert result["skipped_other_project"] == 0
    assert "atlas" not in read_state(home)
    assert any(event["id"] == importer.make_event_id("sb", "flash_requests", "by-root", "start")
               for event in imported(home))
