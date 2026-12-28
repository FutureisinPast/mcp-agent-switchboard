"""Atlas filesystem capture against synthetic roots only."""

from contextlib import closing
import json
import os
from pathlib import Path
import subprocess

import pytest

import project_atlas as atlas
import project_atlas_registry as registry
import project_atlas_sources as sources
import project_map_events as events
import project_map_index as index


PROJECT = "sample-project"


@pytest.fixture
def setup(tmp_path, monkeypatch):
    home = tmp_path / "home"
    root = tmp_path / "source"
    root.mkdir()
    registry_file = home / "code-graph" / "projects.json"
    registry_file.parent.mkdir(parents=True)
    monkeypatch.setenv("AGENT_BROKER_CODE_GRAPH_PROJECTS", str(registry_file))
    monkeypatch.delenv("AGENT_BROKER_CODE_GRAPH_HOME", raising=False)
    source = {"id": "local-code", "kind": "folder", "root": str(root),
              "allowlist": ["**/*.py"], "workstream": "analysis"}
    data = {PROJECT: {"root": str(tmp_path / "repo"), "out_dir": str(tmp_path / "index"), "atlas": {
        "schema_version": 1, "display_name": "Sample Project",
        "workstreams": [{"id": "analysis", "label": "Analysis", "areas": ["research"]}],
        "sources": [source],
    }}}

    def configure(**changes):
        source.update(changes)
        registry_file.write_text(json.dumps(data), encoding="utf-8")

    configure()
    return home, root, configure


def _events(home, event_type):
    return [event for segment in events.list_segments(PROJECT, home)
            for event, _ in events.iter_events(segment) if event.get("type") == event_type]


def _changes(home):
    return [(event["payload"]["path"], event["payload"]["change"])
            for event in _events(home, "folder.file")]


def _checkpoint(home):
    return home / "projects" / PROJECT / "atlas" / "import_state.json"


def test_first_scan_allowlist_edit_delete_rename_and_workstream(setup):
    home, root, _ = setup
    (root / "nested").mkdir()
    changed = root / "nested" / "script.py"
    changed.write_text("one", encoding="utf-8")
    (root / "gone.py").touch()
    (root / "ignored.txt").touch()
    assert atlas.refresh_atlas(PROJECT, home=home).published
    assert _changes(home) == [("gone.py", "added"), ("nested/script.py", "added")]
    assert not atlas.refresh_atlas(PROJECT, home=home).published

    changed.write_text("two", encoding="utf-8")  # Same size, different digest.
    (root / "gone.py").unlink()
    atlas.refresh_atlas(PROJECT, home=home)
    assert _changes(home)[-2:] == [("gone.py", "deleted"), ("nested/script.py", "edited")]

    changed.rename(root / "renamed.py")
    atlas.refresh_atlas(PROJECT, home=home)
    assert _changes(home)[-2:] == [("nested/script.py", "deleted"), ("renamed.py", "added")]
    captured = _events(home, "folder.file")
    script = [ev for ev in captured if ev["payload"]["path"] == "nested/script.py"]
    assert len({ev["payload"]["item_id"] for ev in script}) == 1
    assert all(ev["payload"]["workstream"] == "analysis" and ev["refs"]["area"] == "research" for ev in captured)
    with closing(index.open_projection(PROJECT, home=home)) as conn:
        rows = conn.execute("SELECT kind, label, area, status FROM nodes WHERE kind = 'file' ORDER BY label")
        assert [tuple(row) for row in rows] == [
            ("file", "gone.py", "research", "deleted"),
            ("file", "nested/script.py", "research", "deleted"),
            ("file", "renamed.py", "research", "present"),
        ]
        assert conn.execute("SELECT COUNT(*) FROM edges WHERE kind = 'in_area' AND dst = 'area:research'").fetchone()[0] == 3


def _junction(link: Path, target: Path):
    if os.name == "nt":
        link_string = str(link).replace("'", "''")
        target_string = str(target).replace("'", "''")
        result = subprocess.run([
            "powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
            f"New-Item -ItemType Junction -Path '{link_string}' -Target '{target_string}' -ErrorAction Stop",
        ], stdin=subprocess.DEVNULL, capture_output=True)
        if result.returncode:
            pytest.skip("OS could not create a junction")
    else:
        try:
            link.symlink_to(target, target_is_directory=True)
        except OSError:
            pytest.skip("OS could not create a directory symlink")


@pytest.mark.parametrize("use_as_root", [False, True])
def test_rejects_junctions_including_registry_root_components(setup, use_as_root):
    home, root, configure = setup
    outside = root.parent / "outside"
    (outside / "nested").mkdir(parents=True)
    (outside / "nested" / "outside.py").touch()
    junction = root / "junction"
    _junction(junction, outside)
    (root / "ordinary.py").touch()
    if use_as_root:
        configure(root=str(junction / "nested"))
    try:
        atlas.refresh_atlas(PROJECT, home=home)
        assert _changes(home) == ([] if use_as_root else [("ordinary.py", "added")])
        assert _events(home, "capture.gap")[0]["payload"]["reason"] == (
            "rejected" if use_as_root else "rejected entries"
        )
    finally:
        if os.name == "nt":
            junction.rmdir()
        else:
            junction.unlink()


def test_rejects_hard_links_before_reading(setup, monkeypatch):
    home, root, _ = setup
    outside = root.parent / "outside.py"
    outside.write_text("outside", encoding="utf-8")
    try:
        os.link(outside, root / "alias.py")
    except OSError:
        pytest.skip("OS could not create a hard link")
    monkeypatch.setattr(sources._ScanBudget, "chunks", lambda *_: pytest.fail("Read a hard-linked file"))
    atlas.refresh_atlas(PROJECT, home=home)
    assert _changes(home) == []
    assert _events(home, "capture.gap")[0]["payload"]["count"] == 1


@pytest.mark.parametrize(("cap", "value", "reason"), [
    ("SCAN_MAX_FILES", 1, "files"), ("SCAN_MAX_BYTES", 1, "bytes"), ("SCAN_MAX_SECONDS", 0, "time"),
])
def test_overflow_uses_last_complete_snapshot(setup, monkeypatch, cap, value, reason):
    home, root, _ = setup
    (root / "first.py").write_text("one", encoding="utf-8")
    atlas.refresh_atlas(PROJECT, home=home)
    before = json.loads(_checkpoint(home).read_text())["_atlas_scans"]["folder:local-code"]["snapshot"]
    (root / "second.py").write_text("two", encoding="utf-8")
    monkeypatch.setattr(sources, cap, value)
    atlas.refresh_atlas(PROJECT, home=home)
    atlas.refresh_atlas(PROJECT, home=home)
    assert _changes(home) == [("first.py", "added")]
    assert [ev["payload"]["reason"] for ev in _events(home, "capture.gap")] == [f"overflow:{reason}"]
    assert json.loads(_checkpoint(home).read_text())["_atlas_scans"]["folder:local-code"]["snapshot"] == before


def test_missing_root_keeps_previous_snapshot_and_page(setup):
    home, root, _ = setup
    (root / "local.py").touch()
    initial = atlas.refresh_atlas(PROJECT, home=home)
    before = initial.path.read_bytes()
    offline = root.with_name("offline")
    root.rename(offline)
    first_partial = atlas.refresh_atlas(PROJECT, home=home)
    assert first_partial.published
    assert first_partial.reason == "sources" and first_partial.outstanding == ("local-code",)
    partial_bytes = first_partial.path.read_bytes()
    assert partial_bytes != before
    second_partial = atlas.refresh_atlas(PROJECT, home=home)
    assert not second_partial.published
    assert second_partial.reason == "sources" and second_partial.outstanding == ("local-code",)
    assert second_partial.path.read_bytes() == partial_bytes
    assert _changes(home) == [("local.py", "added")]
    assert [ev["payload"]["reason"] for ev in _events(home, "capture.gap")] == ["unavailable"]
    offline.rename(root)
    (root / "local.py").unlink()
    atlas.refresh_atlas(PROJECT, home=home)
    assert _changes(home)[-1] == ("local.py", "deleted")


@pytest.mark.parametrize("root_is_file", [False, True])
def test_manifest_summarizes_producer_metadata_only(setup, monkeypatch, root_is_file):
    home, root, configure = setup
    manifest = root / "inventory.json"
    bulk_path = root / "part-00.data"
    bulk_path.write_text("synthetic bulk payload", encoding="utf-8")
    rows = [{"path": f"part-{n:02d}.data", "size": n + 1, "mtime_ns": 100 + n,
             "extra": "synthetic ignored payload"} for n in range(20)]
    manifest.write_text(json.dumps({"files": rows}), encoding="utf-8")
    if root_is_file:
        configure(kind="manifest", root=str(manifest), allowlist=[])
    else:
        configure(kind="manifest", allowlist=[manifest.name])
    opened = sources._open_scan_entry

    def tracked(name, parent):
        assert name != bulk_path.name
        return opened(name, parent)

    monkeypatch.setattr(sources, "_open_scan_entry", tracked)
    atlas.refresh_atlas(PROJECT, home=home)
    manifest.write_text(json.dumps({"files": rows[::-1]}), encoding="utf-8")
    atlas.refresh_atlas(PROJECT, home=home)
    summary, = _events(home, "manifest.summary")
    payload = summary["payload"]
    assert payload["file_count"] == 20 and payload["total_bytes"] == 210 and payload["newest_mtime_ns"] == 119
    assert payload["sample_names"] == [row["path"] for row in rows[:sources.MANIFEST_SAMPLE_SIZE]]
    assert summary["v"] == events.SCHEMA_VERSION and summary["refs"]["area"] == "research"
    assert "synthetic" not in json.dumps(summary)
    assert str(root) not in json.dumps(summary)

    rows[-1]["path"] = "last.data"  # Change outside the sample and keep the same aggregate statistics.
    manifest.write_text(json.dumps({"files": rows}), encoding="utf-8")
    atlas.refresh_atlas(PROJECT, home=home)
    assert len(_events(home, "manifest.summary")) == 2
    assert not _changes(home)
    with closing(index.open_projection(PROJECT, home=home)) as conn:
        node, = conn.execute("SELECT kind, area, data FROM nodes WHERE kind = 'data'")
        assert tuple(node)[:2] == ("data", "research")
        assert json.loads(node["data"])["total_bytes"] == 210


def test_replays_partial_append_before_ingesting_new_capture(setup, monkeypatch):
    home, root, _ = setup
    (root / "a.py").touch()
    (root / "b.py").touch()
    original = events.EventWriter.append

    def fail_second(self, *args, **kwargs):
        if kwargs.get("payload", {}).get("path") == "b.py":
            raise OSError("synthetic append failure")
        return original(self, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(events.EventWriter, "append", fail_second)
        with pytest.raises(atlas.AtlasError, match="No previous Atlas page"):
            atlas.refresh_atlas(PROJECT, home=home)
    assert _changes(home) == [("a.py", "added")]
    (root / "a.py").unlink()
    atlas.refresh_atlas(PROJECT, home=home)
    assert _changes(home) == [("a.py", "added"), ("b.py", "added"), ("a.py", "deleted")]
    assert not atlas.refresh_atlas(PROJECT, home=home).published
    index.rebuild(PROJECT, home=home)
    with closing(index.open_projection(PROJECT, home=home)) as conn:
        assert conn.execute("SELECT COUNT(*) FROM events WHERE type = 'folder.file'").fetchone()[0] == 3


def test_new_schema_preserves_old_events_and_redacts_new_payloads(setup):
    home, _, _ = setup
    writer = events.EventWriter(PROJECT, home=home)
    writer.append("issue.opened", {"title": "Legacy event"})
    (home / "code-graph" / "redact_terms.json").write_text('["synthetic-private-term"]', encoding="utf-8")
    writer.append("folder.file", {"item_id": "4" * 64, "source": "sample", "workstream": "analysis",
                                 "path": "synthetic-private-term.py", "change": "added", "secret": "discard"})
    old, new = [event for event, _ in events.iter_events(writer.segment_path)]
    assert old["v"] == 1 and events.upcast(old) is old
    assert new["v"] == events.SCHEMA_VERSION and new["payload"]["path"] == "[REDACTED].py"
    assert "secret" not in new["payload"]
    assert index.catch_up(PROJECT, home=home)["new_events"] == 2


@pytest.mark.parametrize("pattern", ["../outside.py", "C:/outside.py", "/outside.py", "inside.py:stream"])
def test_registry_rejects_unsafe_allowlist(setup, pattern):
    home, _, configure = setup
    configure(allowlist=[pattern])
    with pytest.raises(registry.AtlasRegistryError, match="relative patterns"):
        registry.load_registry(home / "code-graph" / "projects.json")
