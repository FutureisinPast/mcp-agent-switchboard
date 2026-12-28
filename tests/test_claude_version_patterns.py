"""Tests for generic versioned Claude prompt-text patterns and exact catalog resolution."""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import agent_broker_mcp as broker  # noqa: E402


@pytest.fixture(autouse=True)
def _isolated_broker(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    broker_dir = tmp_path / "broker"
    broker_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(broker, "BROKER_DIR", broker_dir)
    monkeypatch.setattr(broker, "DB_PATH", broker_dir / "state.sqlite")
    monkeypatch.setattr(broker, "LOG_PATH", broker_dir / "agent-broker.log")
    monkeypatch.setattr(broker, "CONFIG_PATH", broker_dir / "config.json")
    monkeypatch.setenv("AGENT_BROKER_HOME", str(broker_dir))
    monkeypatch.setenv("AGENT_BROKER_MODEL_DISCOVERY", "0")


def _with_catalog(monkeypatch: pytest.MonkeyPatch, extra_entries: list[dict]) -> None:
    catalog = [dict(item) for item in broker.STATIC_CLAUDE_MODELS] + [dict(e) for e in extra_entries]
    monkeypatch.setattr(broker, "discover_claude_models", lambda: list(catalog))


def test_sonnet_5_5_resolves_when_in_catalog_and_refuses_when_absent(monkeypatch: pytest.MonkeyPatch) -> None:
    assert broker.detect_model_in_prompt("use sonnet 5.5") == "sonnet 5.5"
    assert broker.detect_model_in_prompt("use sonnet 5 5") == "sonnet 5.5"
    assert broker.detect_model_in_prompt("use claude-sonnet-5-5") == "claude-sonnet-5-5"

    missing = broker.resolve_model_request(
        {"project": "p", "target_agent": "claude", "target_model": broker.detect_model_in_prompt("use sonnet 5.5")}
    )
    assert missing["status"] == "needs_model_selection"

    _with_catalog(
        monkeypatch,
        [broker._claude_model_entry_from_id("claude-sonnet-5-5")],
    )
    for prompt in ("use sonnet 5.5", "use sonnet 5 5", "use claude-sonnet-5-5"):
        detected = broker.detect_model_in_prompt(prompt)
        resolved = broker.resolve_model_request(
            {"project": "p", "target_agent": "claude", "target_model": detected}
        )
        assert resolved["status"] == "resolved"
        assert resolved["target_model"] == "claude-sonnet-5-5"

    # Also resolves when the catalog carries only the explicit id without generated aliases.
    _with_catalog(
        monkeypatch,
        [{"id": "claude-sonnet-5-5", "display": "claude-sonnet-5-5", "aliases": [], "source": "claude-cli"}],
    )
    resolved_id_only = broker.resolve_model_request(
        {"project": "p", "target_agent": "claude", "target_model": broker.detect_model_in_prompt("use sonnet 5.5")}
    )
    assert resolved_id_only["status"] == "resolved"
    assert resolved_id_only["target_model"] == "claude-sonnet-5-5"


def test_fable_5_2_resolves_to_claude_fable_5_2() -> None:
    assert broker.detect_model_in_prompt("use fable 5.2") == "fable 5.2"
    assert broker.detect_model_in_prompt("use claude-fable-5-2") == "claude-fable-5-2"

    for model_req in ("fable 5.2", "claude-fable-5-2"):
        resolved = broker.resolve_model_request(
            {"project": "p", "target_agent": "claude", "target_model": model_req}
        )
        assert resolved["status"] == "resolved"
        assert resolved["target_model"] == "claude-fable-5-2"


def test_claude_haiku_dated_id_stays_exact(monkeypatch: pytest.MonkeyPatch) -> None:
    dated_id = "claude-haiku-4-5-20251001"
    assert broker.detect_model_in_prompt(f"use {dated_id}") == dated_id

    # Unknown to static catalog (only claude-haiku-5-5 exists) -> must not collapse to haiku or 5.5.
    absent = broker.resolve_model_request(
        {"project": "p", "target_agent": "claude", "target_model": dated_id}
    )
    assert absent["status"] == "needs_model_selection"

    # Even if undated claude-haiku-4-5 exists, the dated request stays exact.
    _with_catalog(monkeypatch, [broker._claude_model_entry_from_id("claude-haiku-4-5")])
    undated_only = broker.resolve_model_request(
        {"project": "p", "target_agent": "claude", "target_model": dated_id}
    )
    assert undated_only["status"] == "needs_model_selection"

    # When the exact dated id is in the catalog, it resolves to that exact id.
    _with_catalog(
        monkeypatch,
        [
            broker._claude_model_entry_from_id("claude-haiku-4-5"),
            broker._claude_model_entry_from_id(dated_id),
        ],
    )
    present = broker.resolve_model_request(
        {"project": "p", "target_agent": "claude", "target_model": dated_id}
    )
    assert present["status"] == "resolved"
    assert present["target_model"] == dated_id


def test_unknown_explicit_version_gives_needs_model_selection_not_bare_alias(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    detected = broker.detect_model_in_prompt("use sonnet 9.9")
    assert detected == "sonnet 9.9"
    resolved = broker.resolve_model_request(
        {"project": "p", "target_agent": "claude", "target_model": detected}
    )
    assert resolved["status"] == "needs_model_selection"

    # Partial major-only prefix like "sonnet 5" must not substring-match "claude-sonnet-5-6".
    partial = broker.resolve_model_request(
        {"project": "p", "target_agent": "claude", "target_model": "sonnet 5"}
    )
    assert partial["status"] == "needs_model_selection"

    # End-to-end route_agent_task path also stops on needs_model_selection.
    monkeypatch.setenv("AGENT_BROKER_CALLER", "codex")
    monkeypatch.setattr(broker, "_MCP_CLIENT_NAME", "codex")
    routed = broker.route_agent_task(
        {"prompt": "use sonnet 9.9 to review", "target_agent": "claude", "native_unavailable_reason": "test"}
    )
    assert routed["status"] == "needs_model_selection"


def test_bare_sonnet_resolves_to_newest_moving_alias() -> None:
    assert broker.detect_model_in_prompt("use sonnet") == "sonnet"
    resolved = broker.resolve_model_request(
        {"project": "p", "target_agent": "claude", "target_model": "sonnet"}
    )
    assert resolved["status"] == "resolved"
    assert resolved["target_model"] == "sonnet"


def test_semvers_counts_and_longer_versions_not_captured_as_versions() -> None:
    assert broker.detect_model_in_prompt("release 1.0.108") is None
    assert broker.detect_model_in_prompt("opus 3 times") is None
    assert broker.parse_claude_versioned_model("release 1.0.108") is None
    assert broker.parse_claude_versioned_model("opus 3 times") is None

    # Semvers and longer version strings never capture a shorter version prefix.
    assert broker.detect_model_in_prompt("use sonnet for release 1.0.108") == "sonnet"
    assert broker.detect_model_in_prompt("use sonnet 1.0.108") == "sonnet"
    assert broker.detect_model_in_prompt("use sonnet 5.5.2") == "sonnet"
    assert broker.detect_model_in_prompt("use claude-sonnet-5-5-1") == "sonnet"
    assert broker.detect_model_in_prompt("use claude-haiku-4-5-202510012") == "haiku"

    # Counts stay bare family aliases instead of becoming explicit versions.
    assert broker.detect_model_in_prompt("use opus 3 times") == "opus"
    assert broker.detect_model_in_prompt("ask sonnet 3 times") == "sonnet"
    assert broker.detect_model_in_prompt("ask opus 5 questions") == "opus"
    assert broker.detect_model_in_prompt("ask sonnet 5 for a second opinion") == "sonnet 5"
