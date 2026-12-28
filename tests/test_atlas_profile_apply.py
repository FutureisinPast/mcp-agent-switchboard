"""Atlas profile installation against a synthetic broker home and registry."""

import json
import sys

import pytest

import agent_broker_entry
import atomic_io
import project_atlas as atlas
import project_atlas_registry as registry
import project_resolver


@pytest.fixture
def local_registry(tmp_path, monkeypatch):
    home = tmp_path / "home"
    monkeypatch.setenv("AGENT_BROKER_HOME", str(home))
    monkeypatch.delenv("AGENT_BROKER_CODE_GRAPH_HOME", raising=False)
    target = home / "code-graph" / "projects.json"
    monkeypatch.setenv("AGENT_BROKER_CODE_GRAPH_PROJECTS", str(target))
    target.parent.mkdir(parents=True)
    legacy = {
        "component": {
            "root": str(home / "repo"), "out_dir": str(home / "component-index"),
            "aliases": ["old-component"], "group": "old-group", "extension": {"keep": True},
        },
        "metadata": ["retained"],
    }
    target.write_bytes((json.dumps(legacy, indent=4) + "\n").replace("\n", "\r\n").encode("utf-8"))
    return home, target, legacy


def profile_block(*sources):
    return {
        "schema_version": 1,
        "display_name": "Research Group",
        "members": ["component"],
        "workstreams": [{"id": "research", "label": "Research", "areas": ["shared", "new-area"]}],
        "sources": [{"workstream": "research", "allowlist": [], **source} for source in sources],
    }


def test_grouped_atlas_keeps_map_jobs_and_adds_distinct_sources(local_registry):
    home, target, _ = local_registry
    store = home / "projects" / "research"
    store.mkdir(parents=True)
    (store / "map_config.json").write_text(json.dumps({
        "areas": [{"name": "shared", "description": "Map area", "path_globs": []}],
        "git": {"repo": str(home / "repo"), "branches": ["main"]},
        "handoff_globs": [str(home / "guides" / "HANDOFF_*.md")],
        "switchboard": {
            "state_db": str(home / "state.sqlite"),
            "quarantine_dir": str(home / "quarantine"),
            "notes_projects": ["research"],
        },
    }), encoding="utf-8")
    registry.merge_atlas("research", profile_block(
        {"id": "same-repo", "kind": "git", "ref": "component"},
        {"id": "git", "kind": "git", "root": str(home / "extra-repo")},
        {"id": "same-docs", "kind": "docs", "root": str(home / "guides"), "allowlist": ["*.md"]},
        {"id": "other-docs", "kind": "docs", "root": str(home / "extra-guides"), "allowlist": ["*.md"]},
        {"id": "same-db", "kind": "ledger", "ref": "state.sqlite", "quarantine": "quarantine"},
        {"id": "all-notes", "kind": "notes", "ref": "members"},
    ), target)

    project, display, page, jobs, config, _ = atlas._target("old-component", home)
    assert (project, display, page.parent.parent) == ("research", "Research Group", store)
    map_jobs = [job for job in jobs if not job.config.get("atlas_mode")]
    assert [job.importer for job in map_jobs] == list(atlas.importer.ALL_SOURCES)
    assert all(job.config is config for job in map_jobs)
    assert config["git"]["branches"] == ["main"]
    assert config["areas"][0]["description"] == "Map area"
    extras = {job.id: job for job in jobs if job.config.get("atlas_mode")}
    assert set(extras) == {"atlas-areas", "git", "other-docs", "all-notes"}
    assert [area["name"] for area in extras["atlas-areas"].config["areas"]] == ["new-area"]
    assert extras["all-notes"].config["switchboard"]["notes_projects"] == ["component"]
    assert len({atlas._job_key(job) for job in jobs}) == len(jobs)


def test_merge_creates_resolvable_owner_and_preserves_legacy_entries(local_registry):
    home, target, legacy = local_registry
    block = profile_block({"id": "repo", "kind": "git", "ref": "component"})
    assert registry.merge_atlas("research", block, target) == block
    entries = registry.load_registry(target)
    owner = entries.pop("research")
    assert entries == legacy
    assert owner["atlas"] == block
    assert project_resolver.load_registry(target)["research"].root == home / "projects" / "research"
    project, _, _, jobs, _, _ = atlas._target("research", home)
    assert project == "research"
    assert [(job.id, job.importer) for job in jobs] == [("areas", "areas"), ("repo", "git")]


def test_refresh_keeps_the_map_cursor_and_ingests_an_added_source(local_registry):
    home, target, _ = local_registry
    store = home / "projects" / "research"
    store.mkdir(parents=True)
    legacy_docs, new_docs = home / "legacy-docs", home / "new-docs"
    for label, root in [("legacy", legacy_docs), ("extra", new_docs)]:
        root.mkdir()
        (root / f"HANDOFF_{label}_2026-01-02.md").write_text(
            f"## {label} handoff\n\nSynthetic handoff text.\n", encoding="utf-8",
        )
    (store / "map_config.json").write_text(json.dumps({
        "handoff_globs": [str(legacy_docs / "*.md")],
    }), encoding="utf-8")
    first = atlas.refresh_atlas("research", home=home)
    checkpoint = first.path.parent / "import_state.json"
    assert first.published
    before = json.loads(checkpoint.read_bytes())

    registry.merge_atlas("research", profile_block({
        "id": "handoffs", "kind": "docs", "root": str(new_docs), "allowlist": ["*.md"],
    }), target)
    updated = atlas.refresh_atlas("old-component", home=home)

    assert updated.published
    state = json.loads(checkpoint.read_bytes())
    assert state["handoffs"] == before["handoffs"]
    assert state["atlas"]["handoffs"]["handoffs"]
    assert {"handoffs:map-config:handoffs", "handoffs:handoffs"} <= state["_atlas_revisions"].keys()


def _apply(tmp_path, monkeypatch, block, *arguments):
    profile = tmp_path / "profile.json"
    profile.write_text(json.dumps({"project_id": "research", "atlas": block}), encoding="utf-8")
    monkeypatch.setattr(sys, "argv", ["agent-switchboard", "atlas", "profile", "apply", str(profile), *arguments])
    return agent_broker_entry.run()


def test_apply_backs_up_exact_bytes_and_replaces_registry_atomically(local_registry, tmp_path, monkeypatch, capsys):
    _, target, legacy = local_registry
    before = target.read_bytes()
    replace = atomic_io.os.replace
    replaces = []

    def verify_replace(source, destination):
        if destination == str(target):
            replaces.append(source)
            assert target.read_bytes() == before
            backup, = target.parent.glob("projects.json.*Z.bak")
            assert backup.read_bytes() == before
        return replace(source, destination)

    monkeypatch.setattr(atomic_io.os, "replace", verify_replace)
    block = profile_block({"id": "repo", "kind": "git", "ref": "component"})
    assert _apply(tmp_path, monkeypatch, block) == 0
    assert len(replaces) == 1
    entries = registry.load_registry(target)
    assert entries.pop("research")["atlas"] == block
    assert entries == legacy
    assert capsys.readouterr().out.strip() == (
        "Applied research (Research Group) | workstreams: research | sources: 1 (git=1)"
    )


def test_dry_run_leaves_registry_untouched(local_registry, tmp_path, monkeypatch, capsys):
    _, target, _ = local_registry
    before = target.read_bytes()
    block = profile_block({"id": "repo", "kind": "git", "ref": "component"})
    assert _apply(tmp_path, monkeypatch, block, "--dry-run") == 0
    assert capsys.readouterr().out.strip() == (
        "Would apply research (Research Group) | workstreams: research | sources: 1 (git=1)"
    )
    assert target.read_bytes() == before
    assert set(target.parent.iterdir()) == {target}


@pytest.mark.parametrize("override", [{"schema_version": 0}, {"members": ["unknown"]}])
def test_invalid_profile_changes_nothing(local_registry, tmp_path, monkeypatch, capsys, override):
    _, target, _ = local_registry
    before = target.read_bytes()
    assert _apply(tmp_path, monkeypatch, {**profile_block(), **override}) == 1
    assert next(iter(override)) in capsys.readouterr().err
    assert target.read_bytes() == before
    assert set(target.parent.iterdir()) == {target}
