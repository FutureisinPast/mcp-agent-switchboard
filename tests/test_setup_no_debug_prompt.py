"""Regression coverage for the installer debug-port opt-in."""

from unittest.mock import Mock, call

import pytest

import setup


@pytest.mark.parametrize(
    ("flags", "expected_debug_calls"),
    [([], []), (["--debug-port"], [call(False)])],
)
def test_install_only_sets_up_debug_port_with_explicit_flag(
    monkeypatch, tmp_path, flags, expected_debug_calls
):
    def unexpected_input(prompt):
        pytest.fail(f"Installer prompted for input: {prompt}")

    monkeypatch.setattr("builtins.input", unexpected_input)
    monkeypatch.setattr(setup.sys, "stdin", Mock(isatty=lambda: True))
    monkeypatch.setattr(setup, "antigravity_user_dir", lambda: tmp_path)
    monkeypatch.setattr(setup, "FROZEN", False)
    monkeypatch.setattr(setup, "server_path", lambda: tmp_path)
    monkeypatch.setattr(setup, "show_detected", Mock())
    monkeypatch.setattr(setup, "require_ide_windows_closed", Mock(return_value=True))
    monkeypatch.setattr(setup, "install_self_if_frozen", Mock(return_value=None))
    monkeypatch.setattr(setup, "broker_command", Mock(return_value=("broker", [])))
    monkeypatch.setattr(setup, "refresh_hierarchy", Mock(return_value={}))
    for name in (
        "register_codex",
        "register_claude",
        "register_claude_desktop",
        "register_antigravity",
        "register_vscode",
        "install_bridge",
        "write_config",
    ):
        monkeypatch.setattr(setup, name, Mock(return_value="ok"))
    setup_debug_port = Mock(return_value="ok")
    monkeypatch.setattr(setup, "setup_debug_port", setup_debug_port)

    assert setup.main(["install", *flags]) == 0
    assert setup_debug_port.call_args_list == expected_debug_calls


def test_menu_routes_install_and_preview_without_debug_port(monkeypatch, capsys):
    choices = iter(["1", "2", "0"])
    monkeypatch.setattr("builtins.input", lambda prompt: next(choices))
    do_install = Mock(return_value=True)
    monkeypatch.setattr(setup, "do_install", do_install)

    assert setup.main([]) == 0
    assert do_install.call_args_list == [
        call(dry=False, debug_port=False),
        call(dry=True, debug_port=False),
    ]
    assert "debug port" not in capsys.readouterr().out.lower()
