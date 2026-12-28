import json
from contextlib import closing
import sqlite3
import sys

import pytest

import agent_broker_mcp as broker
import atomic_io
from code_graph_bridge import CodeGraphBridge
import project_atlas_registry as atlas_registry
import project_resolver


PROJECT = "sample-project"
ALIAS = "sample-alias"


@pytest.fixture
def registry(tmp_path):
    return {
        PROJECT: {
            "root": str(tmp_path / "repo"),
            "out_dir": str(tmp_path / "index"),
            "aliases": [ALIAS],
            "group": "sample-group",
            "extension": {"enabled": True},
            "atlas": {
                "schema_version": 1,
                "display_name": "Sample Project",
                "extra": {"priority": 2},
                "workstreams": [
                    {"id": "core", "label": "Core", "areas": ["api", "cli"], "extra": "retained"},
                    {"id": "platform", "label": "Platform", "areas": []},
                ],
                "sources": [
                    {
                        "id": "repo",
                        "kind": "git",
                        "root": str(tmp_path / "repo"),
                        "workstream": "core",
                        "allowlist": ["src/**"],
                        "extra": [1],
                    },
                    {"id": "log", "kind": "ledger", "ref": "local-log", "workstream": "core", "allowlist": []},
                ],
            },
        },
        "older-project": {"root": "old-root", "out_dir": "old-index", "aliases": ["older-alias"]},
        "extension-metadata": ["sample"],
    }


def _write_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value), encoding="utf-8")


def test_load_valid_atlas_and_legacy_entry(tmp_path, registry):
    path = tmp_path / "projects.json"
    _write_json(path, registry)
    assert atlas_registry.load_registry(path) == registry
    entries = project_resolver.load_registry(path)
    assert entries[PROJECT].atlas == registry[PROJECT]["atlas"]
    assert entries["older-project"].atlas is None
    assert project_resolver.canonical_project("older-alias", registry=entries) == ("older-project", "alias", [])


@pytest.mark.parametrize(
    ("field", "value", "message"),
    [
        ("atlas", None, r"atlas must be an object"),
        ("schema_version", True, r"schema_version must be 1"),
        ("schema_version", 2, r"schema_version must be 1"),
        ("display_name", " ", r"display_name must be a non-empty string"),
        ("workstreams.0.id", "bad/id", r"workstreams\[0\].id must be a stable identifier"),
        ("workstreams.1.id", "core", r"workstreams contains duplicate id 'core'"),
        ("workstreams.0.areas", "api", r"areas must be a list of strings"),
        ("sources.0.kind", "unrecognized", r"kind must be one of git, docs, ledger, notes, folder, manifest"),
        ("sources.0.workstream", "missing", r"workstream must name a declared workstream ID"),
        ("sources.0.allowlist", [42], r"allowlist\[0\] must be a non-empty string"),
        ("sources.0.root", "relative/root", r"root must be an absolute path"),
        ("sources.0.ref", "duplicate-location", r"must define exactly one of root or ref"),
        ("sources.1.id", "repo", r"sources contains duplicate id 'repo'"),
    ],
)
def test_invalid_atlas_reports_field_and_is_rejected(tmp_path, registry, field, value, message):
    entry = registry[PROJECT]
    if field == "atlas":
        entry["atlas"] = value
    else:
        *parts, name = field.split(".")
        container = entry["atlas"]
        for part in parts:
            container = container[int(part)] if part.isdecimal() else container[part]
        container[name] = value
    path = tmp_path / "projects.json"
    _write_json(path, registry)
    with pytest.raises(atlas_registry.AtlasRegistryError, match=message):
        atlas_registry.load_registry(path)
    assert project_resolver.load_registry(path) == {}


def test_source_root_traversal_is_rejected(tmp_path, registry):
    registry[PROJECT]["atlas"]["sources"][0]["root"] = str(tmp_path / "repo" / ".." / "outside")
    with pytest.raises(atlas_registry.AtlasRegistryError, match=r"sources\[repo\].root.*parent traversal"):
        atlas_registry.validate_registry(registry)


@pytest.mark.parametrize("source_output", [False, True])
def test_source_root_inside_output_is_rejected(tmp_path, registry, source_output):
    output = tmp_path / "published"
    sources = registry[PROJECT]["atlas"]["sources"]
    if source_output:
        sources[1]["out_dir"] = str(output)
        field = r"sources\[log\].out_dir"
    else:
        registry["older-project"]["out_dir"] = str(output)
        field = r"older-project.out_dir"
    sources[0]["root"] = str(tmp_path / "published-sibling" / "repo")
    atlas_registry.validate_registry(registry)
    for root in (output, output / "nested"):
        sources[0]["root"] = str(root)
        with pytest.raises(atlas_registry.AtlasRegistryError, match=rf"sources\[repo\].root.*{field}"):
            atlas_registry.validate_registry(registry)


def test_merge_preserves_project_and_record_metadata(tmp_path, registry):
    path = tmp_path / "projects.json"
    _write_json(path, registry)
    previous = project_resolver.load_registry(path)[PROJECT]
    merged = atlas_registry.merge_atlas(
        PROJECT,
        {
            "display_name": "Updated Project",
            "workstreams": [{"id": "core", "label": "Core Updated"}],
            "sources": [{"id": "repo", "allowlist": ["lib/**"]}],
        },
        path,
    )
    assert merged["extra"] == {"priority": 2}
    assert merged["workstreams"] == [
        {"id": "core", "label": "Core Updated", "areas": ["api", "cli"], "extra": "retained"},
        registry[PROJECT]["atlas"]["workstreams"][1],
    ]
    assert merged["sources"][0] == {**registry[PROJECT]["atlas"]["sources"][0], "allowlist": ["lib/**"]}
    assert merged["sources"][1] == registry[PROJECT]["atlas"]["sources"][1]
    registry[PROJECT]["atlas"] = merged
    assert atlas_registry.load_registry(path) == registry
    updated = project_resolver.load_registry(path)[PROJECT]
    assert updated.atlas == merged
    assert updated.aliases == previous.aliases
    assert updated.group == previous.group


def test_merge_adds_atlas_to_an_existing_legacy_entry(tmp_path, registry, monkeypatch):
    path = tmp_path / "projects.json"
    initial_atlas = registry[PROJECT].pop("atlas")
    _write_json(path, registry)
    monkeypatch.setenv("AGENT_BROKER_CODE_GRAPH_PROJECTS", str(path))

    assert atlas_registry.merge_atlas(PROJECT, initial_atlas) == initial_atlas
    registry[PROJECT]["atlas"] = initial_atlas
    assert atlas_registry.load_registry() == registry


def test_failed_merge_leaves_registry_intact(tmp_path, registry, monkeypatch):
    path = tmp_path / "registry" / "projects.json"
    _write_json(path, registry)
    before = path.read_bytes()

    with pytest.raises(atlas_registry.AtlasRegistryError, match="schema_version"):
        atlas_registry.merge_atlas(PROJECT, {"schema_version": 2}, path)
    assert path.read_bytes() == before

    def fail_replace(source, destination):
        assert destination == str(path)
        assert len(list(path.parent.glob(".projects.json.*.tmp"))) == 1
        assert path.read_bytes() == before
        raise OSError("test replace failure")

    with monkeypatch.context() as patch:
        patch.setattr(atomic_io.os, "replace", fail_replace)
        with pytest.raises(OSError, match="test replace failure"):
            atlas_registry.merge_atlas(PROJECT, {"display_name": "Unpublished"}, path)
    assert path.read_bytes() == before
    assert list(path.parent.iterdir()) == [path]


@pytest.mark.parametrize("with_atlas", [False, True])
def test_map_fallback_and_code_graph_share_registry_override(tmp_path, registry, monkeypatch, with_atlas):
    broker_home = tmp_path / "broker-home"
    runtime_home = tmp_path / "runtime"
    default_path = broker_home / "code-graph" / "projects.json"
    runtime_path = runtime_home / "projects.json"
    override_path = tmp_path / "custom" / "registry.json"
    _write_json(default_path, {})
    _write_json(runtime_path, {})
    if not with_atlas:
        registry[PROJECT].pop("atlas")
    _write_json(override_path, registry)
    monkeypatch.setenv("AGENT_BROKER_HOME", str(broker_home))
    monkeypatch.delenv("AGENT_BROKER_CODE_GRAPH_PROJECTS", raising=False)
    monkeypatch.delenv("AGENT_BROKER_CODE_GRAPH_HOME", raising=False)

    graph_bridge = CodeGraphBridge()
    assert graph_bridge._resolve_paths()[3] == project_resolver.registry_path() == default_path
    monkeypatch.setenv("AGENT_BROKER_CODE_GRAPH_HOME", str(runtime_home))
    assert graph_bridge._resolve_paths()[3] == project_resolver.registry_path() == runtime_path
    monkeypatch.setenv("AGENT_BROKER_CODE_GRAPH_PROJECTS", str(override_path))
    assert graph_bridge._resolve_paths()[3] == project_resolver.registry_path() == override_path
    assert project_resolver.load_registry(default_path) == {}

    def call(tool, **arguments):
        return json.loads(broker.handle_tool(tool, arguments)["content"][0]["text"])

    resolved = call("code_graph", op="resolve", query=ALIAS)
    assert resolved["projects"][0]["id"] == PROJECT
    assert resolved["projects"][0]["group"] == "sample-group"

    ledger = tmp_path / "ledger.sqlite"
    with closing(sqlite3.connect(ledger)) as connection, connection:
        connection.execute(
            "CREATE TABLE flash_requests (id TEXT, project TEXT, topic TEXT, status TEXT, created_at TEXT)"
        )
        connection.execute(
            "INSERT INTO flash_requests VALUES (?, ?, ?, ?, ?)",
            ("row-1", ALIAS, "unmatched-by-topic", "failed", "2026-01-01T00:00:00Z"),
        )
    map_config = broker_home / "projects" / PROJECT / "map_config.json"
    _write_json(map_config, {"switchboard": {"state_db": str(ledger)}})
    imported = call("project_map", op="import_history", project=PROJECT, sources=["switchboard"])
    assert imported["project"] == PROJECT
    assert imported["counts"]["sources"]["switchboard"]["emitted"] == 1


def test_bridge_validates_registry_before_launch(tmp_path, registry, monkeypatch):
    path = tmp_path / "projects.json"
    registry[PROJECT]["atlas"]["sources"][0]["root"] = "relative"
    _write_json(path, registry)
    graph_bridge = CodeGraphBridge()

    def unexpected_spawn(*args, **kwargs):
        pytest.fail("an invalid registry reached the adapter")

    monkeypatch.setattr("code_graph_bridge.subprocess.Popen", unexpected_spawn)
    with pytest.raises(atlas_registry.AtlasRegistryError, match="root must be an absolute path"):
        graph_bridge._start_process(sys.executable, tmp_path / "adapter.py", path)
