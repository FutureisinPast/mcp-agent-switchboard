"""Tests for read-only `atlas list [--json]` CLI subcommand."""

from __future__ import annotations

import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

import agent_broker_entry
import project_atlas as atlas


def _atlas_block(display_name: str) -> dict:
    return {
        "schema_version": 1,
        "display_name": display_name,
        "workstreams": [],
        "sources": [],
    }


def _forbid_refresh_or_publish(monkeypatch: pytest.MonkeyPatch) -> None:
    def _fail(*_args, **_kwargs):
        pytest.fail("atlas list must never refresh or publish")

    monkeypatch.setattr(atlas, "refresh_atlas", _fail)
    monkeypatch.setattr(atlas, "refresh_all", _fail)
    monkeypatch.setattr(atlas, "_refresh", _fail)
    monkeypatch.setattr(atlas, "_publish", _fail)
    monkeypatch.setattr(atlas.exporter, "write_viewer", _fail)
    monkeypatch.setattr(atlas.index, "open_projection", _fail)


def test_atlas_list_json_and_text_with_published_and_unpublished(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    home = tmp_path / "atlas-home"
    home.mkdir(parents=True, exist_ok=True)
    monkeypatch.delenv("AGENT_BROKER_CODE_GRAPH_HOME", raising=False)
    monkeypatch.delenv("AGENT_BROKER_CODE_GRAPH_PROJECTS", raising=False)
    monkeypatch.setenv("AGENT_BROKER_HOME", str(home))

    alpha_root = tmp_path / "alpha-repo"
    beta_root = tmp_path / "beta-repo"
    legacy_root = tmp_path / "legacy-repo"
    for path in (alpha_root, beta_root, legacy_root):
        path.mkdir()

    registry = {
        "alpha": {
            "root": str(alpha_root),
            "out_dir": str(home / "alpha-graph"),
            "atlas": _atlas_block("Alpha App"),
        },
        "beta": {
            "root": str(beta_root),
            "out_dir": str(home / "beta-graph"),
            "atlas": _atlas_block("Beta App\u00e9"),
        },
        "legacy-only": {
            "root": str(legacy_root),
            "out_dir": str(home / "legacy-graph"),
        },
    }
    reg_file = home / "code-graph" / "projects.json"
    reg_file.parent.mkdir(parents=True)
    reg_file.write_text(json.dumps(registry), encoding="utf-8")

    alpha_html = home / "projects" / "alpha" / "atlas" / "Alpha App Project.html"
    alpha_html.parent.mkdir(parents=True)
    alpha_html.write_text("<html></html>", encoding="utf-8")
    fixed_mtime = 1_760_000_000
    os.utime(alpha_html, (fixed_mtime, fixed_mtime))
    expected_iso = datetime.fromtimestamp(fixed_mtime, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    beta_html = home / "projects" / "beta" / "atlas" / "Beta App\u00e9 Project.html"

    _forbid_refresh_or_publish(monkeypatch)

    assert atlas.main(["list", "--json"], home=home) == 0
    raw_json = capsys.readouterr().out.strip()
    assert raw_json.isascii()
    items = json.loads(raw_json)
    assert items == [
        {
            "id": "alpha",
            "name": "Alpha App",
            "root": str(alpha_root),
            "html_path": str(alpha_html),
            "exists": True,
            "updated_at": expected_iso,
        },
        {
            "id": "beta",
            "name": "Beta App\u00e9",
            "root": str(beta_root),
            "html_path": str(beta_html),
            "exists": False,
            "updated_at": None,
        },
    ]

    assert atlas.main(["list"], home=home) == 0
    lines = capsys.readouterr().out.splitlines()
    assert len(lines) == 2
    assert "alpha" in lines[0] and "yes" in lines[0] and str(alpha_html) in lines[0]
    assert "beta" in lines[1] and "no" in lines[1] and str(beta_html) in lines[1]

    monkeypatch.setattr(sys, "argv", ["agent-switchboard", "atlas", "list", "--json"])
    assert agent_broker_entry.run() == 0
    assert json.loads(capsys.readouterr().out) == items


def test_atlas_list_empty_registry(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    home = tmp_path / "empty-home"
    home.mkdir(parents=True, exist_ok=True)
    monkeypatch.delenv("AGENT_BROKER_CODE_GRAPH_HOME", raising=False)
    monkeypatch.delenv("AGENT_BROKER_CODE_GRAPH_PROJECTS", raising=False)
    monkeypatch.setenv("AGENT_BROKER_HOME", str(home))
    _forbid_refresh_or_publish(monkeypatch)

    assert atlas.main(["list", "--json"], home=home) == 0
    assert capsys.readouterr().out.strip() == "[]"

    assert atlas.main(["list"], home=home) == 0
    assert capsys.readouterr().out.strip() == "no atlases registered"
