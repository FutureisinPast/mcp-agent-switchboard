"""Refresh and publication tests against a synthetic local Atlas."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
import subprocess
import sqlite3
import sys
from threading import Event
import time
from urllib.parse import parse_qs, urlsplit
from unittest.mock import Mock

import pytest

import agent_broker_entry
import project_atlas as atlas
import project_map_events as events


PROJECT = "example-app"
DISPLAY = "Example App"


@pytest.fixture
def sample(tmp_path, monkeypatch):
    home = tmp_path / "atlas-home"
    home.mkdir()
    monkeypatch.setenv("AGENT_BROKER_HOME", str(home))
    monkeypatch.delenv("AGENT_BROKER_CODE_GRAPH_HOME", raising=False)
    monkeypatch.delenv("AGENT_BROKER_CODE_GRAPH_PROJECTS", raising=False)

    def browser_forbidden(_url):
        pytest.fail("Tests must never open a browser")

    monkeypatch.setattr(atlas, "open_in_default_browser", browser_forbidden)
    roots = [home / "guide-a", home / "guide-b"]
    for root in roots:
        root.mkdir()
    registry = home / "code-graph" / "projects.json"
    registry.parent.mkdir()
    registry.write_text(json.dumps({
        PROJECT: {
            "root": str(roots[0]), "out_dir": str(home / "graph"),
            "atlas": {
                "schema_version": 1, "display_name": DISPLAY, "members": ["example-member"],
                "workstreams": [{"id": "guide", "label": "Guide", "areas": ["docs"]}],
                "sources": [
                    {"id": root.name, "kind": "docs", "root": str(root),
                     "workstream": "guide", "allowlist": ["*.md"]}
                    for root in roots
                ],
            },
        },
        "example-member": {"root": str(roots[1]), "out_dir": str(home / "other-graph")},
    }), encoding="utf-8")
    write_docs(roots, "Initial")
    return home, roots, home / "projects" / PROJECT / "atlas" / f"{DISPLAY} Project.html"


def write_docs(roots, label):
    for index, root in enumerate(roots):
        (root / f"HANDOFF_topic-{index}_2026-01-02.md").write_text(
            f"## {label} guide {index}\n{label} text {index}.\n", encoding="utf-8"
        )


def read_graph(page):
    raw = page.read_text(encoding="utf-8")
    return json.loads(re.search(r'<script id="map-data" type="application/json">(.*?)</script>', raw)[1])


def assert_banner(result, reason, source_names):
    assert result.reason == reason
    assert not result.published
    assert parse_qs(urlsplit(result.url).fragment) == {
        "atlas": [reason], "sources": [",".join(source_names)],
    }


def test_stable_path_atomic_replace_and_unchanged_refresh(sample, monkeypatch):
    _, roots, page = sample
    real_replace = os.replace
    generations = []

    def watch_replace(stage, target):
        if Path(target) == page:
            assert Path(stage).parent == page.parent
            assert page.exists() == bool(generations)
            generations.append(read_graph(Path(stage))["meta"]["atlas_revision"])
        return real_replace(stage, target)

    monkeypatch.setattr(atlas.os, "replace", watch_replace)
    assert atlas.refresh_atlas(DISPLAY).published
    prior = page.read_bytes()

    def import_forbidden(*args, **kwargs):
        pytest.fail("Covered revisions must skip import")

    with monkeypatch.context() as patch:
        patch.setattr(atlas.importer, "_import_jobs", import_forbidden)
        joined = atlas.refresh_atlas("example-member")
    assert joined.path == page
    assert not joined.published
    assert page.read_bytes() == prior

    write_docs(roots, "Updated")
    assert atlas.refresh_atlas(PROJECT).published
    assert page.read_bytes() != prior
    assert len(set(generations)) == 2
    assert not list(page.parent.glob(".atlas-stage-*.tmp"))


def test_concurrent_opens_publish_consistent_generations(sample, monkeypatch):
    _, roots, page = sample
    original_lock = atlas._project_lock
    original_publish = atlas._publish
    first_staging, allow_first, second_waiting = Event(), Event(), Event()
    graphs = []

    @contextmanager
    def signal_lock(path, timeout):
        if first_staging.is_set():
            second_waiting.set()
        with original_lock(path, timeout):
            yield

    def watch_publish(*args):
        if not first_staging.is_set():
            first_staging.set()
            assert allow_first.wait(10)
        original_publish(*args)
        graphs.append(read_graph(page))

    monkeypatch.setattr(atlas, "_project_lock", signal_lock)
    monkeypatch.setattr(atlas, "_publish", watch_publish)
    with ThreadPoolExecutor(max_workers=2) as threads:
        first = threads.submit(atlas.refresh_atlas, PROJECT)
        try:
            assert first_staging.wait(10)
            write_docs(roots, "Later")
            second = threads.submit(atlas.refresh_atlas, DISPLAY)
            assert second_waiting.wait(10)
            assert not page.exists()
        finally:
            allow_first.set()
        assert first.result(timeout=10).path == second.result(timeout=10).path == page
    assert len(graphs) == 2
    first_labels, second_labels = ({node["label"] for node in graph["nodes"]} for graph in graphs)
    assert {"Initial text 0.", "Initial text 1."} <= first_labels
    assert not {"Later text 0.", "Later text 1."} & first_labels
    assert {"Later text 0.", "Later text 1."} <= second_labels
    assert read_graph(page) == graphs[1]


def test_killed_refresh_preserves_page_and_releases_lock(sample):
    home, roots, page = sample
    assert atlas.refresh_atlas(PROJECT).published
    prior = page.read_bytes()
    write_docs(roots, "Later")
    ready = home / "staged"
    child_code = """
from pathlib import Path
import sys
from threading import Event
import project_atlas as atlas

replace = atlas.os.replace
def stop_before_publish(source, target):
    if Path(target).suffix == ".html":
        Path(sys.argv[2]).touch()
        Event().wait(30)
    return replace(source, target)
atlas.os.replace = stop_before_publish
atlas.refresh_atlas(sys.argv[1])
"""
    with subprocess.Popen(
        [sys.executable, "-c", child_code, PROJECT, str(ready)], stdin=subprocess.DEVNULL,
        cwd=Path(atlas.__file__).parent,
    ) as child:
        try:
            deadline = time.monotonic() + 15
            while not ready.exists() and child.poll() is None and time.monotonic() < deadline:
                time.sleep(0.05)
            assert ready.exists(), f"Child failed to stage the new generation (exit {child.poll()})"
            assert_banner(atlas.refresh_atlas(PROJECT, lock_timeout=0.05), "timeout", ("guide-a", "guide-b"))
        finally:
            if child.poll() is None:
                child.kill()
            child.wait(timeout=10)
    assert page.read_bytes() == prior
    assert atlas.refresh_atlas(PROJECT, lock_timeout=1).published
    assert page.read_bytes() != prior
    assert not list(page.parent.glob(".atlas-stage-*.tmp"))


def test_locked_output_preserves_page_and_opens_with_banner(sample, monkeypatch):
    _, roots, page = sample
    assert atlas.refresh_atlas(PROJECT).published
    prior = page.read_bytes()
    write_docs(roots[:1], "Updated")

    if os.name != "nt":
        real_replace = os.replace

        def replace(stage, target):
            if Path(target) == page:
                raise PermissionError("output is busy")
            return real_replace(stage, target)

        monkeypatch.setattr(atlas.os, "replace", replace)

    open_url = Mock()
    with page.open("rb"):  # The Windows CRT does not share delete access.
        assert_banner(atlas.refresh_atlas(PROJECT), "publish", ("guide-a",))
        assert atlas.main(["open", DISPLAY], opener=open_url) == 0
    open_url.assert_called_once()
    assert parse_qs(urlsplit(open_url.call_args.args[0]).fragment)["sources"] == ["guide-a"]
    assert page.read_bytes() == prior
    assert not list(page.parent.glob(".atlas-stage-*.tmp"))


def test_unavailable_source_retains_page(sample, capsys):
    _, roots, page = sample
    atlas.refresh_atlas(PROJECT)
    prior = page.read_bytes()
    (roots[0] / "HANDOFF_topic-0_2026-01-02.md").unlink()
    roots[0].rmdir()
    write_docs(roots[1:], "Updated")
    partial = atlas.refresh_atlas(PROJECT)
    assert partial.published
    assert partial.reason == "sources"
    assert partial.outstanding == ("guide-a",)
    assert parse_qs(urlsplit(partial.url).fragment) == {"atlas": ["sources"], "sources": ["guide-a"]}
    assert page.read_bytes() != prior
    graph = read_graph(page)
    assert graph["meta"]["outstanding_sources"] == ["guide-a"]
    assert "Updated text 0." in {node["label"] for node in graph["nodes"]}
    assert "- **Outstanding sources**: guide-a" in page.with_name("ATLAS.md").read_text(encoding="utf-8")
    assert atlas.main(["refresh", PROJECT]) == 0
    err = capsys.readouterr().err
    assert err.startswith("PARTIAL:")
    assert "guide-a" in err


def test_no_prior_page_is_clear_error(sample, capsys, monkeypatch):
    _, roots, page = sample
    roots[0].rename(roots[0].with_name("offline"))
    real_replace = os.replace

    def fail_page(stage, target):
        if Path(target) == page:
            raise PermissionError("output is busy")
        return real_replace(stage, target)

    monkeypatch.setattr(atlas.os, "replace", fail_page)
    assert atlas.main(["open", PROJECT, "--no-browser"]) == 1
    output = capsys.readouterr()
    assert "No previous Atlas page is available" in output.err
    assert "Outstanding sources: areas, guide-a, guide-b." in output.err
    assert str(roots[0]) not in output.err
    assert not page.exists()


def test_viewer_cap_counts_and_as_of(sample):
    home, _, page = sample
    writer = events.EventWriter(PROJECT, home=home)
    for number in range(4001):
        writer.append("area.declared", {"description": "Example"}, refs={"area": f"area-{number}"},
                      ts="2026-01-02T00:00:00Z")
    assert atlas.refresh_atlas(PROJECT).published
    graph = read_graph(page)
    assert graph["meta"]["truncated"]
    assert graph["meta"]["visible_nodes"] == len(graph["nodes"]) == 4000
    assert graph["meta"]["total_nodes"] == 4006
    assert graph["meta"]["atlas_revision"] and graph["meta"]["generated_at"]
    html = page.read_text(encoding="utf-8")
    assert '"As of " + DATA.meta.atlas_revision' in html
    assert '" nodes visible (display cap)"' in html
    assert "banner.textContent" in html


def test_cli_routes_open_and_refresh(sample, monkeypatch, capsys):
    _, _, page = sample
    for args in (["open", "--no-browser", DISPLAY], ["refresh", PROJECT]):
        monkeypatch.setattr(sys, "argv", ["agent-switchboard", "atlas", *args])
        assert agent_broker_entry.run() == 0
        assert capsys.readouterr().out.strip() == page.as_uri()
    monkeypatch.setattr(sys, "argv", ["agent-switchboard", "atlas", "open", PROJECT])
    opener = Mock()
    monkeypatch.setattr(atlas, "open_in_default_browser", opener)
    assert agent_broker_entry.run() == 0
    opener.assert_called_once_with(page.as_uri())
    monkeypatch.setenv("AGENT_BROKER_CHILD", "1")
    assert agent_broker_entry.run() == 0
    opener.assert_called_once()
    with pytest.raises(SystemExit) as error:
        atlas.main(["open", "--no-browser"])
    assert error.value.code == 2


def test_timing_helper(sample):
    home, _, page = sample
    timings = atlas.measure_refresh(PROJECT, home=home)
    assert timings.keys() == {"cold_seconds", "incremental_seconds"}
    assert all(value > 0 for value in timings.values())
    assert page.is_file()


def test_ledger_completion_without_new_row_advances_atlas(sample):
    home, _, page = sample
    registry_path = home / "code-graph" / "projects.json"
    registry = json.loads(registry_path.read_text(encoding="utf-8"))
    registry[PROJECT]["atlas"]["sources"].append({
        "id": "requests", "kind": "ledger", "ref": "test-state.sqlite",
        "workstream": "guide", "allowlist": [],
    })
    registry_path.write_text(json.dumps(registry), encoding="utf-8")
    stamp = "2026-01-02T00:00:00Z"
    db = sqlite3.connect(home / "test-state.sqlite")
    try:
        with db:
            db.execute("CREATE TABLE flash_requests (id TEXT, project TEXT, status TEXT, "
                       "created_at TEXT, completed_at TEXT)")
            db.execute("INSERT INTO flash_requests VALUES ('one', ?, 'running', ?, NULL)", (PROJECT, stamp))
        assert atlas.refresh_atlas(PROJECT).published
        assert not atlas.refresh_atlas(PROJECT).published
        with db:
            db.execute("UPDATE flash_requests SET status = 'completed', completed_at = ?", (stamp,))
        assert atlas.refresh_atlas(PROJECT).published
        assert not atlas.refresh_atlas(PROJECT).published
        attempts = [node for node in read_graph(page)["nodes"] if node["kind"] == "attempt"]
        assert [attempt["status"] for attempt in attempts] == ["completed"]
    finally:
        db.close()


def test_legacy_config_handoff_root_unavailable(sample):
    home, roots, _ = sample
    project = "example-legacy"
    directory = home / "projects" / project
    directory.mkdir(parents=True)
    (directory / "map_config.json").write_text(
        json.dumps({"handoff_globs": [str(roots[0] / "*.md")]}), encoding="utf-8",
    )
    first = atlas.refresh_atlas(project)
    assert first.published
    assert first.path == directory / "atlas" / f"{project} Project.html"
    prior = first.path.read_bytes()
    roots[0].rename(roots[0].with_name("offline"))
    second = atlas.refresh_atlas(project)
    assert second.published
    assert second.reason == "sources" and second.outstanding == ("handoffs",)
    assert parse_qs(urlsplit(second.url).fragment) == {"atlas": ["sources"], "sources": ["handoffs"]}
    assert first.path.read_bytes() != prior
    assert read_graph(first.path)["meta"]["outstanding_sources"] == ["handoffs"]
