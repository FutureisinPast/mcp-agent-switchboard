"""Exercise the installer with a synthetic registry and fake Windows links."""

import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

import setup


pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="Windows Start Menu shortcuts")


def _atlas(root, display):
    return {
        "root": str(root / "repo"),
        "out_dir": str(root / "index"),
        "atlas": {"schema_version": 1, "display_name": display, "workstreams": [], "sources": []},
    }


@pytest.fixture
def installer(tmp_path, monkeypatch):
    home = tmp_path / "Broker Home"
    home.mkdir()
    executable = home / "agent-switchboard.exe"
    executable.touch()
    registry = tmp_path / "Local Registry" / "projects.json"
    registry.parent.mkdir()
    folder = tmp_path / "Start Menu" / "Programs" / "Agent Switchboard"
    desktop = tmp_path / "Desktop"
    desktop.mkdir()
    desktop_link = desktop / "Sample One Project.lnk"
    desktop_link.write_text("desktop link", encoding="utf-8")
    monkeypatch.setenv("AGENT_BROKER_CODE_GRAPH_PROJECTS", str(registry))
    monkeypatch.setattr(setup, "HOME", tmp_path)
    monkeypatch.setattr(setup, "BROKER_HOME", home)
    monkeypatch.setattr(setup, "FROZEN", True)
    monkeypatch.setattr(setup, "install_self_if_frozen", lambda dry: None)
    monkeypatch.setattr(setup, "_atlas_shortcut_folder", lambda: folder)
    monkeypatch.setattr(setup, "require_ide_windows_closed", lambda *args: True)
    monkeypatch.setattr(setup, "show_detected", lambda: None)
    for name in ("refresh_hierarchy", "uninstall_hierarchy"):
        monkeypatch.setattr(setup, name, lambda **kwargs: {})
    for name in (
        "register_codex", "register_claude", "register_claude_desktop", "register_antigravity",
        "register_vscode", "install_bridge", "write_config", "unregister_codex", "_unregister_json",
        "unregister_antigravity", "uninstall_bridge",
    ):
        monkeypatch.setattr(setup, name, lambda *args: "ok")

    calls = []

    def fake_powershell(cmd, *, env, stdin, **kwargs):
        assert cmd[:4] == ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command"]
        assert stdin == subprocess.DEVNULL
        assert kwargs["check"] is True
        path = Path(env["SWITCHBOARD_LINK_PATH"])
        assert path.is_relative_to(folder)
        assert str(path) not in cmd[-1]
        props = {"target": env["SWITCHBOARD_LINK_TARGET"], "args": env["SWITCHBOARD_LINK_ARGS"]}
        calls.append((path.name, props))
        path.write_text(json.dumps(props), encoding="utf-8")

    monkeypatch.setattr(setup.subprocess, "run", fake_powershell)

    def register(projects):
        registry.write_text(json.dumps(projects), encoding="utf-8")

    return SimpleNamespace(
        home=home, executable=executable, folder=folder, desktop=desktop,
        desktop_link=desktop_link, manifest=home / "atlas-shortcuts.json",
        register=register, calls=calls,
    )


def _read_link(path):
    return json.loads(path.read_text(encoding="utf-8"))


def test_install_and_repair_atlas_shortcuts(installer):
    installer.register({
        "sample-one": _atlas(installer.home, "Sample One"),
        "sample-two": _atlas(installer.home, "Sample's Café"),
        "legacy": {"label": "Legacy", "root": "legacy", "out_dir": "index"},
    })

    assert setup.main(["install"]) == 0
    first = installer.folder / "Sample One Project.lnk"
    second = installer.folder / "Sample's Café Project.lnk"
    assert set(installer.folder.iterdir()) == {first, second}
    assert _read_link(first) == {"target": str(installer.executable), "args": "atlas open sample-one"}
    assert _read_link(second) == {"target": str(installer.executable), "args": "atlas open sample-two"}

    installer.register({
        "new-id": _atlas(installer.home, "Sample One"),
        "sample-two": _atlas(installer.home, "Renamed Atlas"),
    })
    assert setup.main(["install"]) == 0
    assert set(installer.folder.iterdir()) == {first, installer.folder / "Renamed Atlas Project.lnk"}
    assert _read_link(first)["args"] == "atlas open new-id"
    assert set(installer.desktop.iterdir()) == {installer.desktop_link}
    assert installer.desktop_link.read_text(encoding="utf-8") == "desktop link"


def test_source_install_quotes_entry_point_path(installer, monkeypatch):
    source = installer.home / "Source Code"
    python = installer.home / "Python Tools" / "python.exe"
    monkeypatch.setattr(setup, "FROZEN", False)
    monkeypatch.setattr(setup, "SETUP_DIR", source)
    monkeypatch.setattr(setup.sys, "executable", str(python))
    monkeypatch.setattr(setup, "server_path", lambda: installer.home)
    installer.register({"sample-one": _atlas(installer.home, "Sample One")})

    assert setup.main(["install"]) == 0
    assert _read_link(installer.folder / "Sample One Project.lnk") == {
        "target": str(python), "args": f'"{source / "agent_broker_entry.py"}" atlas open sample-one',
    }


def test_uninstall_only_removes_owned_atlas_shortcuts(installer):
    installer.register({
        "sample-one": _atlas(installer.home, "Sample One"),
        "sample-two": _atlas(installer.home, "Sample Two"),
    })
    assert setup.main(["install"]) == 0
    owned = installer.folder / "Sample One Project.lnk"
    replaced = installer.folder / "Sample Two Project.lnk"
    unrelated = installer.folder / "Other Project.lnk"
    replaced.write_text("replacement", encoding="utf-8")
    unrelated.write_text("unrelated", encoding="utf-8")
    installer.register({})

    assert setup.main(["uninstall", "--dry-run"]) == 0
    assert owned.is_file()
    assert installer.manifest.is_file()
    assert setup.main(["uninstall"]) == 0
    assert set(installer.folder.iterdir()) == {replaced, unrelated}
    assert replaced.read_text(encoding="utf-8") == "replacement"
    assert unrelated.read_text(encoding="utf-8") == "unrelated"
    assert not installer.manifest.exists()
    assert set(installer.desktop.iterdir()) == {installer.desktop_link}
    assert installer.desktop_link.read_text(encoding="utf-8") == "desktop link"


def test_install_preserves_preexisting_link_at_same_name(installer):
    installer.register({"sample-one": _atlas(installer.home, "Sample One")})
    installer.folder.mkdir(parents=True)
    other = installer.folder / "Sample One Project.lnk"
    other.write_text("preexisting", encoding="utf-8")

    assert setup.main(["install"]) == 1
    assert not installer.calls
    assert setup.main(["uninstall"]) == 0
    assert other.read_text(encoding="utf-8") == "preexisting"


def test_install_with_no_registered_atlases(installer):
    installer.register({"legacy": {"label": "Legacy", "root": "legacy", "out_dir": "index"}})

    assert setup.main(["install"]) == 0
    assert not installer.folder.exists()
    assert not installer.manifest.exists()
    assert not installer.calls


def test_dry_install_writes_no_atlas_shortcuts(installer):
    installer.register({"sample-one": _atlas(installer.home, "Sample One")})

    assert setup.main(["install", "--dry-run"]) == 0
    assert not installer.folder.exists()
    assert not installer.manifest.exists()
    assert not installer.calls
