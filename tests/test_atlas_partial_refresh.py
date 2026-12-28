"""Partial-publish refresh tests against synthetic temporary homes."""

from contextlib import closing
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
from unittest.mock import Mock
from urllib.parse import parse_qs, urlsplit

import pytest

import project_atlas as atlas
import project_map_events as events
import project_map_index as index


PROJECT = "synth-partial"
DISPLAY = "Synthetic Partial"


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        env={**os.environ, "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull},
    ).stdout.strip()


def _commit(repo: Path, name: str, content: str) -> str:
    (repo / name).write_text(content, encoding="utf-8")
    _git(repo, "add", name)
    _git(
        repo,
        "-c", "user.name=Synthetic",
        "-c", "user.email=synthetic@example.invalid",
        "commit", "-m", f"Add {name}",
    )
    return _git(repo, "rev-parse", "HEAD")


def _read_graph(page: Path) -> dict:
    raw = page.read_text(encoding="utf-8")
    return json.loads(re.search(r'<script id="map-data" type="application/json">(.*?)</script>', raw)[1])


def _read_generation(page: Path) -> dict:
    raw = page.read_text(encoding="utf-8")
    return json.loads(re.search(r'<script id="atlas-generation" type="application/json">(.*?)</script>', raw)[1])


def _events(home: Path, event_type: str) -> list[dict]:
    return [
        ev
        for seg in events.list_segments(PROJECT, home)
        for ev, _ in events.iter_events(seg)
        if ev.get("type") == event_type
    ]


@pytest.fixture
def synthetic_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "atlas-home"
    home.mkdir()
    monkeypatch.setenv("AGENT_BROKER_HOME", str(home))
    monkeypatch.delenv("AGENT_BROKER_CODE_GRAPH_HOME", raising=False)
    monkeypatch.delenv("AGENT_BROKER_CODE_GRAPH_PROJECTS", raising=False)
    monkeypatch.setattr(atlas, "open_in_default_browser", lambda _u: pytest.fail("Tests must never open a browser"))
    return home


def test_missing_inventory_manifest_partial_publishes_folder_and_git(synthetic_home: Path, capsys) -> None:
    if not shutil.which("git"):
        pytest.skip("git CLI not installed")
    home = synthetic_home
    git_repo = home / "work-git"
    folder_root = home / "work-folder"
    manifest_root = home / "manifest-dir"
    git_repo.mkdir()
    folder_root.mkdir()
    manifest_root.mkdir()

    _git(git_repo, "init")
    _commit(git_repo, "service.py", "print('v1')\n")
    (folder_root / "worker.py").write_text("def run():\n    return 1\n", encoding="utf-8")

    registry = home / "code-graph" / "projects.json"
    registry.parent.mkdir(parents=True)
    registry.write_text(
        json.dumps(
            {
                PROJECT: {
                    "root": str(git_repo),
                    "out_dir": str(home / "graph-out"),
                    "atlas": {
                        "schema_version": 1,
                        "display_name": DISPLAY,
                        "workstreams": [{"id": "core", "label": "Core", "areas": ["code", "data"]}],
                        "sources": [
                            {"id": "work-git", "kind": "git", "root": str(git_repo),
                             "workstream": "core", "allowlist": []},
                            {"id": "work-folder", "kind": "folder", "root": str(folder_root),
                             "workstream": "core", "area": "code", "allowlist": ["**/*.py"]},
                            {"id": "missing-manifest", "kind": "manifest", "root": str(manifest_root),
                             "workstream": "core", "area": "data", "allowlist": ["inventory.json"]},
                        ],
                    },
                }
            }
        ),
        encoding="utf-8",
    )

    page = home / "projects" / PROJECT / "atlas" / f"{DISPLAY} Project.html"
    md_path = page.with_name("ATLAS.md")

    assert atlas.main(["refresh", PROJECT]) == 0
    cap = capsys.readouterr()
    err_lines = [line for line in cap.err.splitlines() if line.strip()]
    assert len(err_lines) == 1
    assert err_lines[0].startswith("PARTIAL:")
    assert "missing-manifest" in err_lines[0]
    assert "work-folder" not in err_lines[0]
    assert "work-git" not in err_lines[0]

    url = cap.out.strip()
    assert url.startswith(page.absolute().as_uri() + "#")
    assert parse_qs(urlsplit(url).fragment) == {"atlas": ["sources"], "sources": ["missing-manifest"]}

    assert page.is_file()
    assert md_path.is_file()

    gen1 = _read_generation(page)
    graph1 = _read_graph(page)
    assert gen1["outstanding_sources"] == ["missing-manifest"]
    assert graph1["meta"]["outstanding_sources"] == ["missing-manifest"]
    assert graph1["meta"]["atlas_revision"] == gen1["revision"][:12]

    gaps = _events(home, "capture.gap")
    assert len(gaps) == 1
    assert gaps[0]["payload"]["source"] == "missing-manifest"
    assert gaps[0]["payload"]["reason"] == "unavailable"
    assert [(ev["payload"]["path"], ev["payload"]["change"]) for ev in _events(home, "folder.file")] == [
        ("worker.py", "added")
    ]
    assert len(_events(home, "commit.recorded")) == 1

    md1 = md_path.read_text(encoding="utf-8")
    md_lines = md1.splitlines()
    as_of_idx = next(i for i, line in enumerate(md_lines) if line.startswith("- **As-of Time**:"))
    assert md_lines[as_of_idx + 1] == "- **Outstanding sources**: missing-manifest"

    # Second update while manifest is still missing publishes a newer generation and `atlas open` opens it.
    (folder_root / "helper.py").write_text("def help_me():\n    return 2\n", encoding="utf-8")
    _commit(git_repo, "service2.py", "print('v2')\n")
    opener = Mock()
    assert atlas.main(["open", PROJECT], opener=opener) == 0
    cap2 = capsys.readouterr()
    assert cap2.err.strip().startswith("PARTIAL:")
    assert "missing-manifest" in cap2.err
    opener.assert_called_once()
    opened_url = opener.call_args.args[0]
    assert parse_qs(urlsplit(opened_url).fragment) == {"atlas": ["sources"], "sources": ["missing-manifest"]}

    gen2 = _read_generation(page)
    graph2 = _read_graph(page)
    assert gen2["revision"] != gen1["revision"]
    assert graph2["meta"]["outstanding_sources"] == ["missing-manifest"]
    assert len(_events(home, "capture.gap")) == 1
    assert len(_events(home, "commit.recorded")) == 2
    assert [(ev["payload"]["path"], ev["payload"]["change"]) for ev in _events(home, "folder.file")] == [
        ("worker.py", "added"),
        ("helper.py", "added"),
    ]

    # Recovering the producer inventory publishes a clean generation without outstanding sources.
    (manifest_root / "inventory.json").write_text(
        json.dumps({"files": [{"path": "shard-0.bin", "size": 128, "mtime_ns": 500}]}),
        encoding="utf-8",
    )
    assert atlas.main(["refresh", PROJECT]) == 0
    cap3 = capsys.readouterr()
    assert cap3.err == ""
    assert cap3.out.strip() == page.absolute().as_uri()
    graph3 = _read_graph(page)
    assert "outstanding_sources" not in graph3["meta"]
    assert "Outstanding sources" not in md_path.read_text(encoding="utf-8")
    assert len(_events(home, "manifest.summary")) == 1


def test_locked_output_keeps_previous_page_with_nonzero_exit(
    synthetic_home: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    home = synthetic_home
    folder_root = home / "work-folder"
    folder_root.mkdir()
    (folder_root / "one.py").write_text("x = 1\n", encoding="utf-8")

    registry = home / "code-graph" / "projects.json"
    registry.parent.mkdir(parents=True)
    registry.write_text(
        json.dumps(
            {
                PROJECT: {
                    "root": str(folder_root),
                    "out_dir": str(home / "graph-out"),
                    "atlas": {
                        "schema_version": 1,
                        "display_name": DISPLAY,
                        "workstreams": [{"id": "core", "label": "Core", "areas": ["code"]}],
                        "sources": [
                            {"id": "work-folder", "kind": "folder", "root": str(folder_root),
                             "workstream": "core", "area": "code", "allowlist": ["**/*.py"]},
                        ],
                    },
                }
            }
        ),
        encoding="utf-8",
    )

    first = atlas.refresh_atlas(PROJECT, home=home)
    assert first.published
    page = first.path
    md_path = page.with_name("ATLAS.md")
    prior_page = page.read_bytes()
    prior_md = md_path.read_bytes()

    (folder_root / "two.py").write_text("y = 2\n", encoding="utf-8")
    if os.name != "nt":
        real_replace = os.replace

        def fail_replace(src, dst):
            if Path(dst) == page:
                raise PermissionError("output is busy")
            return real_replace(src, dst)

        monkeypatch.setattr(atlas.os, "replace", fail_replace)

    with page.open("rb"):
        res = atlas.refresh_atlas(PROJECT, home=home)
        assert not res.published
        assert res.reason == "publish"
        assert page.read_bytes() == prior_page
        assert md_path.read_bytes() == prior_md

        rc = atlas.main(["refresh", PROJECT], home=home)
        assert rc != 0
        err = capsys.readouterr().err
        assert "Using previous Atlas." in err
        assert not err.startswith("PARTIAL:")
        assert page.read_bytes() == prior_page
        assert md_path.read_bytes() == prior_md
    assert not list(page.parent.glob(".atlas-stage-*.tmp"))


def test_missing_root_with_existing_snapshot_is_not_treated_as_deletion(synthetic_home: Path) -> None:
    home = synthetic_home
    primary = home / "primary"
    secondary = home / "secondary"
    primary.mkdir()
    secondary.mkdir()
    (primary / "keep.py").write_text("keep = True\n", encoding="utf-8")
    (secondary / "alpha.py").write_text("a = 1\n", encoding="utf-8")

    registry = home / "code-graph" / "projects.json"
    registry.parent.mkdir(parents=True)
    registry.write_text(
        json.dumps(
            {
                PROJECT: {
                    "root": str(primary),
                    "out_dir": str(home / "graph-out"),
                    "atlas": {
                        "schema_version": 1,
                        "display_name": DISPLAY,
                        "workstreams": [{"id": "core", "label": "Core", "areas": ["code"]}],
                        "sources": [
                            {"id": "primary-folder", "kind": "folder", "root": str(primary),
                             "workstream": "core", "area": "code", "allowlist": ["**/*.py"]},
                            {"id": "secondary-folder", "kind": "folder", "root": str(secondary),
                             "workstream": "core", "area": "code", "allowlist": ["**/*.py"]},
                        ],
                    },
                }
            }
        ),
        encoding="utf-8",
    )

    first = atlas.refresh_atlas(PROJECT, home=home)
    assert first.published
    prior = first.path.read_bytes()
    checkpoint = first.path.parent / "import_state.json"

    offline = primary.with_name("primary-offline")
    primary.rename(offline)
    (secondary / "beta.py").write_text("b = 2\n", encoding="utf-8")

    partial = atlas.refresh_atlas(PROJECT, home=home)
    assert partial.published
    assert partial.reason == "sources"
    assert partial.outstanding == ("primary-folder",)
    assert partial.path.read_bytes() != prior

    changes = [(ev["payload"]["path"], ev["payload"]["change"]) for ev in _events(home, "folder.file")]
    assert ("keep.py", "deleted") not in changes
    assert ("beta.py", "added") in changes
    assert [(ev["payload"]["source"], ev["payload"]["reason"]) for ev in _events(home, "capture.gap")] == [
        ("primary-folder", "unavailable")
    ]
    scans = json.loads(checkpoint.read_text(encoding="utf-8"))["_atlas_scans"]
    assert "keep.py" in scans["folder:primary-folder"]["snapshot"]
    with closing(index.open_projection(PROJECT, home=home)) as conn:
        statuses = dict(conn.execute("SELECT label, status FROM nodes WHERE kind = 'file'").fetchall())
    assert statuses["keep.py"] == "present"
    assert statuses["beta.py"] == "present"

    # Once root returns and file is genuinely removed, deletion is recorded and outstanding clears.
    offline.rename(primary)
    (primary / "keep.py").unlink()
    recovered = atlas.refresh_atlas(PROJECT, home=home)
    assert recovered.published
    assert recovered.reason is None
    assert recovered.outstanding == ()
    changes_after = [(ev["payload"]["path"], ev["payload"]["change"]) for ev in _events(home, "folder.file")]
    assert changes_after[-1] == ("keep.py", "deleted")


def test_unavailable_non_scan_source_records_capture_gap_and_publishes_working_sources(
    synthetic_home: Path, capsys
) -> None:
    if not shutil.which("git"):
        pytest.skip("git CLI not installed")
    home = synthetic_home
    missing_git = home / "offline-git"
    folder_root = home / "work-folder"
    folder_root.mkdir()
    (folder_root / "main.py").write_text("ok = True\n", encoding="utf-8")

    registry = home / "code-graph" / "projects.json"
    registry.parent.mkdir(parents=True)
    registry.write_text(
        json.dumps(
            {
                PROJECT: {
                    "root": str(folder_root),
                    "out_dir": str(home / "graph-out"),
                    "atlas": {
                        "schema_version": 1,
                        "display_name": DISPLAY,
                        "workstreams": [{"id": "core", "label": "Core", "areas": ["code"]}],
                        "sources": [
                            {"id": "missing-git", "kind": "git", "root": str(missing_git),
                             "workstream": "core", "allowlist": []},
                            {"id": "work-folder", "kind": "folder", "root": str(folder_root),
                             "workstream": "core", "area": "code", "allowlist": ["**/*.py"]},
                        ],
                    },
                }
            }
        ),
        encoding="utf-8",
    )

    assert atlas.main(["refresh", PROJECT]) == 0
    err1 = capsys.readouterr().err
    assert err1.startswith("PARTIAL:")
    assert "missing-git" in err1

    assert atlas.main(["refresh", PROJECT]) == 0
    err2 = capsys.readouterr().err
    assert err2.startswith("PARTIAL:")
    assert [(ev["payload"]["source"], ev["payload"]["reason"]) for ev in _events(home, "capture.gap")] == [
        ("missing-git", "unavailable")
    ]

    missing_git.mkdir()
    _git(missing_git, "init")
    _commit(missing_git, "readme.txt", "hello\n")
    res = atlas.refresh_atlas(PROJECT, home=home)
    assert res.published
    assert res.reason is None
    assert res.outstanding == ()
    assert len(_events(home, "commit.recorded")) == 1
