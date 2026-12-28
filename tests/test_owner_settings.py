"""Tests for owner_settings schema 2 storage, validation, migration, helpers, and atomic saves."""

from __future__ import annotations

import copy
import json
import os
import time
from datetime import datetime
from unittest import mock

import pytest

import owner_settings


@pytest.fixture(autouse=True)
def _clear_settings_cache():
    owner_settings.clear_cache()
    yield
    owner_settings.clear_cache()


def _set(obj, path, value):
    cur = obj
    for key in path[:-1]:
        cur = cur[key]
    cur[path[-1]] = value
    return obj


def _v1_settings(
    *,
    review_model: str = "neon",
    review_effort: str = "xhigh",
    bounded_evaluator: str = "auto",
    architecture_evaluator: str = "auto",
    fable: str = "on_request",
    revision: int = 3,
    updated_at: str | None = "2026-11-29T00:00:00+00:00",
) -> dict:
    cfg = {
        "schema": 1,
        "revision": revision,
        "labour_mix": {
            "enabled": True,
            "hosts": {
                "claude": [
                    {
                        "id": "hydrogen",
                        "agent": "antigravity",
                        "model": "hydrogen",
                        "effort": "high",
                        "role": "workhorse",
                        "percent": 50,
                    },
                    {
                        "id": "codex-read",
                        "agent": "codex",
                        "policy": "cheap_read",
                        "percent": 20,
                    },
                    {
                        "id": "codex-bal",
                        "agent": "codex",
                        "policy": "balanced",
                        "percent": 30,
                    },
                ],
                "codex": [
                    {
                        "id": "claude-read",
                        "agent": "claude",
                        "policy": "cheap_read",
                        "percent": 40,
                    },
                    {
                        "id": "claude-bal",
                        "agent": "claude",
                        "policy": "balanced",
                        "percent": 60,
                    },
                ],
                "gemini": [
                    {
                        "id": "hydrogen",
                        "agent": "antigravity",
                        "model": "hydrogen",
                        "effort": "high",
                        "role": "workhorse",
                        "percent": 100,
                    }
                ],
            },
        },
        "review": {
            "model": review_model,
            "effort": review_effort,
        },
        "decision": {
            "bounded_evaluator": bounded_evaluator,
            "architecture_evaluator": architecture_evaluator,
            "fable": fable,
        },
        "expensive_models": {
            "neon": {"allowed": True, "weekly_cap": 25},
            "carbon": {"allowed": False, "weekly_cap": 5},
        },
    }
    if updated_at is not None:
        cfg["updated_at"] = updated_at
    return cfg


def test_default_settings_shape_and_valid():
    assert owner_settings.SETTINGS_FILE == "settings/owner_settings.json"
    cfg = owner_settings.default_settings()
    assert owner_settings.validate(cfg) == []

    assert cfg["schema"] == 2
    assert cfg["revision"] == 0
    assert "updated_at" not in cfg
    assert cfg["labour_mix"]["enabled"] is True

    expected_three = [
        {
            "id": "hydrogen",
            "agent": "antigravity",
            "model": "hydrogen",
            "effort": "high",
            "role": "workhorse",
            "percent": 70,
        },
        {
            "id": "native-workhorse",
            "agent": "native",
            "role": "workhorse",
            "percent": 10,
        },
        {
            "id": "native-reader",
            "agent": "native",
            "role": "reader",
            "percent": 20,
        },
    ]
    assert cfg["labour_mix"]["hosts"]["claude"] == expected_three
    assert cfg["labour_mix"]["hosts"]["codex"] == expected_three
    assert cfg["labour_mix"]["hosts"]["gemini"] == [
        {
            "id": "hydrogen",
            "agent": "antigravity",
            "model": "hydrogen",
            "effort": "high",
            "role": "workhorse",
            "percent": 100,
        }
    ]
    expected_review = [
        {
            "id": "neon",
            "agent": "antigravity",
            "model": "neon",
            "effort": "xhigh",
            "percent": 100,
        }
    ]
    for host in ("claude", "codex", "gemini"):
        assert cfg["review_mix"]["hosts"][host] == expected_review

    assert cfg["decision"] == {
        "bounded": {
            "evaluators": [{"id": "auto", "agent": "auto", "percent": 100}],
            "verdicts": [
                {
                    "id": "astra",
                    "agent": "codex",
                    "model": "astra",
                    "effort": "high",
                    "percent": 100,
                }
            ],
        },
        "architecture": {
            "evaluators": [{"id": "auto", "agent": "auto", "percent": 100}],
            "verdicts": [
                {
                    "id": "astra",
                    "agent": "codex",
                    "model": "astra",
                    "effort": "xhigh",
                    "percent": 100,
                }
            ],
        },
        "critical": {
            "evaluators": [{"id": "auto", "agent": "auto", "percent": 100}],
            "verdicts": [
                {
                    "id": "astra",
                    "agent": "codex",
                    "model": "astra",
                    "effort": "max",
                    "percent": 100,
                }
            ],
        },
        "fable": "on_request",
    }
    assert cfg["expensive_models"] == {
        "neon": {"allowed": True, "weekly_cap": None},
        "carbon": {"allowed": True, "weekly_cap": None},
    }


@pytest.mark.parametrize(
    ("mutator", "expected_substr"),
    [
        (lambda c: "not-a-dict", "object"),
        (lambda c: {**c, "schema": 1}, "schema must be 2"),
        (lambda c: {**c, "schema": True}, "schema must be 2"),
        (lambda c: {**c, "revision": -1}, "revision"),
        (lambda c: {**c, "revision": True}, "revision"),
        (lambda c: {**c, "updated_at": 123}, "updated_at"),
        (lambda c: _set(c, ["labour_mix", "enabled"], "yes"), "labour_mix.enabled"),
        (lambda c: _set(c, ["labour_mix", "hosts", "grok"], []), "unknown host"),
        (lambda c: _set(c, ["labour_mix", "hosts", "gemini", 0, "id"], "Bad_Id"), "invalid slot id"),
        (lambda c: _set(c, ["labour_mix", "hosts", "gemini", 0, "id"], "a" * 33), "invalid slot id"),
        (
            lambda c: _set(c, ["labour_mix", "hosts", "claude", 1, "id"], "hydrogen"),
            "duplicate slot id",
        ),
        (lambda c: _set(c, ["labour_mix", "hosts", "gemini", 0, "agent"], "openai"), "invalid agent"),
        (
            lambda c: _set(c, ["labour_mix", "hosts", "gemini", 0, "model"], "bad$model"),
            "invalid antigravity model",
        ),
        (
            lambda c: _set(c, ["labour_mix", "hosts", "gemini", 0, "model"], "neon"),
            "not allowed",
        ),
        (
            lambda c: _set(c, ["labour_mix", "hosts", "gemini", 0, "model"], "Gemini 4 Carbon (High)"),
            "not allowed",
        ),
        (
            lambda c: _set(c, ["labour_mix", "hosts", "gemini", 0, "model"], "astra"),
            "not allowed",
        ),
        (
            lambda c: _set(c, ["labour_mix", "hosts", "gemini", 0, "effort"], "minimal"),
            "invalid antigravity effort",
        ),
        (
            lambda c: _set(c, ["labour_mix", "hosts", "gemini", 0, "role"], "admin"),
            "invalid antigravity role",
        ),
        (
            lambda c: _set(c, ["labour_mix", "hosts", "claude", 1, "role"], "admin"),
            "invalid native role",
        ),
        (
            lambda c: _set(
                c,
                ["labour_mix", "hosts", "gemini"],
                [{"id": "n1", "agent": "native", "role": "reader", "percent": 100}],
            ),
            "native slots are not allowed for gemini",
        ),
        (
            lambda c: _set(
                c,
                ["labour_mix", "hosts", "claude"],
                [{"id": "c1", "agent": "claude", "model": "bad", "effort": "high", "percent": 100}],
            ),
            "invalid claude model",
        ),
        (
            lambda c: _set(
                c,
                ["labour_mix", "hosts", "codex"],
                [{"id": "c1", "agent": "codex", "model": "o3", "effort": "high", "percent": 100}],
            ),
            "invalid codex model",
        ),
        (
            lambda c: _set(
                c,
                ["labour_mix", "hosts", "claude"],
                [{"id": "c1", "agent": "claude", "model": "sonnet", "effort": "minimal", "percent": 100}],
            ),
            "invalid claude effort",
        ),
        (
            lambda c: _set(
                c,
                ["labour_mix", "hosts", "claude"],
                [{"id": "c1", "agent": "codex", "model": "o3", "effort": "high", "percent": 100}],
            ),
            "invalid codex model",
        ),
        (
            lambda c: _set(
                c,
                ["labour_mix", "hosts", "claude"],
                [{"id": "c1", "agent": "codex", "model": "gpt-bad$", "effort": "high", "percent": 100}],
            ),
            "invalid codex model",
        ),
        (
            lambda c: _set(
                c,
                ["labour_mix", "hosts", "codex"],
                [{"id": "n1", "agent": "native", "model": "opus", "percent": 100}],
            ),
            "invalid native model",
        ),
        (
            lambda c: _set(
                c,
                ["labour_mix", "hosts", "codex"],
                [{"id": "n1", "agent": "native", "model": "fable", "percent": 100}],
            ),
            "invalid native model",
        ),
        (
            lambda c: _set(
                c,
                ["labour_mix", "hosts", "codex"],
                [{"id": "c1", "agent": "claude", "model": "bad", "effort": "high", "percent": 100}],
            ),
            "invalid claude model",
        ),
        (
            lambda c: _set(
                c,
                ["labour_mix", "hosts", "claude"],
                [{"id": "c1", "agent": "codex", "model": "luna", "effort": "ultra", "percent": 100}],
            ),
            "invalid codex effort",
        ),
        (
            lambda c: _set(
                c,
                ["labour_mix", "hosts", "claude"],
                [{"id": "c1", "agent": "codex", "policy": "cheap_read", "percent": 100}],
            ),
            "policy is not allowed in schema 2",
        ),
        (lambda c: _set(c, ["labour_mix", "hosts", "gemini", 0, "percent"], 101), "percent"),
        (lambda c: _set(c, ["labour_mix", "hosts", "gemini", 0, "percent"], True), "percent"),
        (
            lambda c: _set(c, ["labour_mix", "hosts", "claude", 2, "percent"], 10),
            "claude: percentages total 90, must be 100",
        ),
        (lambda c: _set(c, ["review_mix"], "bad"), "review_mix must be an object"),
        (lambda c: _set(c, ["review_mix", "hosts", "grok"], []), "unknown host"),
        (
            lambda c: _set(c, ["review_mix", "hosts", "claude", 0, "percent"], 90),
            "review claude: percentages total 90, must be 100",
        ),
        (
            lambda c: _set(c, ["review_mix", "hosts", "claude", 0, "model"], "carbon"),
            "not allowed",
        ),
        (
            lambda c: _set(c, ["review_mix", "hosts", "claude", 0, "model"], "astra"),
            "not allowed",
        ),
        (
            lambda c: _set(
                c,
                ["review_mix", "hosts", "claude"],
                [{"id": "n1", "agent": "native", "role": "admin", "percent": 100}],
            ),
            "invalid native role",
        ),
        (
            lambda c: _set(
                c,
                ["review_mix", "hosts", "codex"],
                [{"id": "n1", "agent": "native", "model": "opus", "percent": 100}],
            ),
            "invalid native model",
        ),
        (
            lambda c: _set(
                c,
                ["review_mix", "hosts", "codex"],
                [{"id": "n1", "agent": "native", "model": "fable", "percent": 100}],
            ),
            "invalid native model",
        ),
        (
            lambda c: _set(
                c,
                ["review_mix", "hosts", "gemini"],
                [{"id": "n1", "agent": "native", "role": "workhorse", "percent": 100}],
            ),
            "native slots are not allowed for gemini",
        ),
        (
            lambda c: _set(
                c,
                ["review_mix", "hosts", "claude"],
                [{"id": "c1", "agent": "claude", "model": "bad", "effort": "high", "percent": 100}],
            ),
            "invalid claude model",
        ),
        (
            lambda c: _set(
                c,
                ["review_mix", "hosts", "codex"],
                [{"id": "c1", "agent": "codex", "model": "o3", "effort": "high", "percent": 100}],
            ),
            "invalid codex model",
        ),
        (
            lambda c: _set(
                c,
                ["review_mix", "hosts", "claude"],
                [{"id": "c1", "agent": "codex", "model": "bad", "effort": "high", "percent": 100}],
            ),
            "invalid codex model",
        ),
        (
            lambda c: _set(c, ["decision", "bounded", "evaluators"], []),
            "must not be empty",
        ),
        (
            lambda c: _set(c, ["decision", "critical", "verdicts"], []),
            "must not be empty",
        ),
        (
            lambda c: _set(
                c,
                ["decision", "bounded", "evaluators"],
                [{"id": "auto", "agent": "auto", "model": "neon", "percent": 100}],
            ),
            "must not specify a model",
        ),
        (
            lambda c: _set(
                c,
                ["decision", "bounded", "evaluators"],
                [{"id": "nat", "agent": "native", "role": "workhorse", "percent": 100}],
            ),
            "invalid evaluator agent",
        ),
        (
            lambda c: _set(
                c,
                ["decision", "bounded", "evaluators"],
                [{"id": "hy", "agent": "antigravity", "model": "hydrogen", "effort": "high", "percent": 100}],
            ),
            "invalid antigravity evaluator model",
        ),
        (
            lambda c: _set(
                c,
                ["decision", "bounded", "evaluators"],
                [{"id": "ne", "agent": "antigravity", "model": "neon", "effort": "minimal", "percent": 100}],
            ),
            "invalid antigravity evaluator effort",
        ),
        (
            lambda c: _set(
                c,
                ["decision", "bounded", "evaluators"],
                [{"id": "cx", "agent": "codex", "model": "bad", "percent": 100}],
            ),
            "invalid codex evaluator model",
        ),
        (
            lambda c: _set(
                c,
                ["decision", "bounded", "evaluators"],
                [{"id": "cl", "agent": "claude", "model": "haiku", "percent": 100}],
            ),
            "invalid claude evaluator model",
        ),
        (
            lambda c: _set(
                c,
                ["decision", "bounded", "verdicts"],
                [{"id": "off", "agent": "off", "percent": 100}],
            ),
            "off is not allowed for verdicts",
        ),
        (
            lambda c: _set(
                c,
                ["decision", "architecture", "verdicts"],
                [{"id": "auto", "agent": "auto", "percent": 100}],
            ),
            "auto is not allowed for verdicts",
        ),
        (
            lambda c: _set(
                c,
                ["decision", "critical", "verdicts"],
                [{"id": "ag", "agent": "antigravity", "model": "carbon", "effort": "high", "percent": 100}],
            ),
            "invalid verdict agent",
        ),
        (
            lambda c: _set(
                c,
                ["decision", "bounded", "verdicts"],
                [{"id": "cx", "agent": "codex", "model": "bad", "effort": "high", "percent": 100}],
            ),
            "invalid codex verdict model",
        ),
        (
            lambda c: _set(
                c,
                ["decision", "bounded", "verdicts"],
                [{"id": "cl", "agent": "claude", "model": "sonnet", "effort": "high", "percent": 100}],
            ),
            "invalid claude verdict model",
        ),
        (
            lambda c: _set(
                c,
                ["decision", "bounded", "verdicts"],
                [{"id": "cl", "agent": "claude", "model": "opus", "effort": "minimal", "percent": 100}],
            ),
            "invalid claude verdict effort",
        ),
        (lambda c: _set(c, ["decision", "fable"], "always"), "fable"),
        (lambda c: _set(c, ["expensive_models", "neon", "allowed"], "true"), "allowed"),
        (lambda c: _set(c, ["expensive_models", "carbon", "weekly_cap"], -1), "weekly_cap"),
        (lambda c: _set(c, ["expensive_models", "carbon", "weekly_cap"], 10001), "weekly_cap"),
        (lambda c: _set(c, ["expensive_models", "carbon", "weekly_cap"], True), "weekly_cap"),
        (
            lambda c: _set(c, ["expensive_models", "hydrogen"], {"allowed": True, "weekly_cap": None}),
            "unknown model",
        ),
    ],
)
def test_validation_rules(mutator, expected_substr):
    cfg = copy.deepcopy(owner_settings.default_settings())
    mutated = mutator(cfg)
    errors = owner_settings.validate(mutated)
    assert errors, f"expected validation errors containing {expected_substr!r}"
    assert any(expected_substr in err for err in errors), f"got errors: {errors}"


def test_schema2_valid_variants_across_all_lanes():
    cfg = owner_settings.default_settings()
    cfg["labour_mix"]["hosts"]["claude"] = [
        {"id": "codex-luna", "agent": "codex", "model": "luna", "effort": "low", "percent": 40},
        {"id": "codex-sol", "agent": "codex", "model": "sol", "effort": "max", "percent": 10},
        {
            "id": "hydrogen",
            "agent": "antigravity",
            "model": "Gemini 4 Hydrogen (High)",
            "effort": "xhigh",
            "role": "workhorse",
            "percent": 50,
        },
    ]
    cfg["labour_mix"]["hosts"]["codex"] = [
        {"id": "claude-haiku", "agent": "claude", "model": "haiku", "effort": "low", "percent": 25},
        {"id": "claude-sonnet", "agent": "claude", "model": "sonnet", "effort": "medium", "percent": 25},
        {"id": "claude-opus", "agent": "claude", "model": "opus", "effort": "high", "percent": 25},
        {"id": "claude-fable", "agent": "claude", "model": "fable", "effort": "xhigh", "percent": 25},
    ]
    cfg["labour_mix"]["hosts"]["gemini"] = []

    cfg["review_mix"]["hosts"]["claude"] = [
        {"id": "neon", "agent": "antigravity", "model": "Gemini 4 Neon (XHigh)", "effort": "xhigh", "percent": 50},
        {"id": "native-wh", "agent": "native", "role": "workhorse", "percent": 25},
        {"id": "codex-sol", "agent": "codex", "model": "sol", "effort": "high", "percent": 25},
    ]
    cfg["review_mix"]["hosts"]["codex"] = [
        {"id": "claude-opus", "agent": "claude", "model": "opus", "effort": "max", "percent": 100},
    ]
    cfg["review_mix"]["hosts"]["gemini"] = [
        {"id": "hydrogen", "agent": "antigravity", "model": "hydrogen", "effort": "high", "percent": 100},
    ]

    cfg["decision"]["bounded"]["evaluators"] = [
        {"id": "off", "agent": "off", "percent": 50},
        {"id": "codex-sol", "agent": "codex", "model": "sol", "percent": 50},
    ]
    cfg["decision"]["architecture"]["evaluators"] = [
        {"id": "neon", "agent": "antigravity", "model": "neon", "effort": "high", "percent": 40},
        {"id": "claude-sonnet", "agent": "claude", "model": "sonnet", "effort": "high", "percent": 60},
    ]
    cfg["decision"]["critical"]["evaluators"] = [
        {"id": "carbon", "agent": "antigravity", "model": "carbon", "effort": "xhigh", "percent": 50},
        {"id": "claude-opus", "agent": "claude", "model": "opus", "effort": "xhigh", "percent": 50},
    ]
    cfg["decision"]["bounded"]["verdicts"] = [
        {"id": "sol", "agent": "codex", "model": "sol", "effort": "medium", "percent": 50},
        {"id": "opus", "agent": "claude", "model": "opus", "effort": "low", "percent": 50},
    ]
    cfg["decision"]["critical"]["verdicts"] = [
        {"id": "astra", "agent": "codex", "model": "astra", "effort": "max", "percent": 70},
        {"id": "fable", "agent": "claude", "model": "fable", "effort": "xhigh", "percent": 30},
    ]
    cfg["decision"]["fable"] = "never"
    cfg["expensive_models"]["neon"]["weekly_cap"] = 0
    cfg["expensive_models"]["carbon"]["weekly_cap"] = 10000

    assert owner_settings.validate(cfg) == []


def test_validate_v1_accepts_v1_and_rejects_invalid_v1():
    v1 = _v1_settings()
    assert owner_settings.validate_v1(v1) == []
    assert owner_settings.validate(v1)

    bad = copy.deepcopy(v1)
    bad["schema"] = 2
    assert any("schema must be 1" in e for e in owner_settings.validate_v1(bad))

    bad_eval = copy.deepcopy(v1)
    bad_eval["decision"]["bounded_evaluator"] = "hydrogen"
    assert any("bounded_evaluator" in e for e in owner_settings.validate_v1(bad_eval))


def test_migrate_policies_reviews_evaluators_and_purity():
    v1 = _v1_settings(
        review_model="native",
        review_effort="high",
        bounded_evaluator="neon",
        architecture_evaluator="carbon",
        fable="never",
        revision=7,
        updated_at="2026-11-29T10:15:00+00:00",
    )
    snapshot = copy.deepcopy(v1)

    migrated = owner_settings.migrate(v1)

    assert v1 == snapshot
    assert owner_settings.validate(migrated) == []
    assert migrated["schema"] == 2
    assert migrated["revision"] == 7
    assert migrated["updated_at"] == "2026-11-29T10:15:00+00:00"
    assert migrated["expensive_models"] == v1["expensive_models"]
    assert migrated["decision"]["fable"] == "never"

    claude_slots = migrated["labour_mix"]["hosts"]["claude"]
    assert claude_slots[1] == {
        "id": "codex-read",
        "agent": "codex",
        "model": "luna",
        "effort": "low",
        "percent": 20,
    }
    assert claude_slots[2] == {
        "id": "codex-bal",
        "agent": "codex",
        "model": "sol",
        "effort": "medium",
        "percent": 30,
    }
    codex_slots = migrated["labour_mix"]["hosts"]["codex"]
    assert codex_slots[0] == {
        "id": "claude-read",
        "agent": "claude",
        "model": "haiku",
        "effort": "low",
        "percent": 40,
    }
    assert codex_slots[1] == {
        "id": "claude-bal",
        "agent": "claude",
        "model": "sonnet",
        "effort": "medium",
        "percent": 60,
    }
    assert all("policy" not in s for h in migrated["labour_mix"]["hosts"].values() for s in h)

    assert migrated["review_mix"]["hosts"]["claude"] == [
        {"id": "native-workhorse", "agent": "native", "role": "workhorse", "percent": 100}
    ]
    assert migrated["review_mix"]["hosts"]["codex"] == [
        {"id": "native-workhorse", "agent": "native", "role": "workhorse", "percent": 100}
    ]
    assert migrated["review_mix"]["hosts"]["gemini"] == [
        {"id": "hydrogen", "agent": "antigravity", "model": "hydrogen", "effort": "high", "percent": 100}
    ]

    assert migrated["decision"]["bounded"]["evaluators"] == [
        {"id": "neon", "agent": "antigravity", "model": "neon", "effort": "xhigh", "percent": 100}
    ]
    assert migrated["decision"]["architecture"]["evaluators"] == [
        {"id": "carbon", "agent": "antigravity", "model": "carbon", "effort": "high", "percent": 100}
    ]
    assert migrated["decision"]["critical"]["evaluators"] == [
        {"id": "carbon", "agent": "antigravity", "model": "carbon", "effort": "high", "percent": 100}
    ]
    assert migrated["decision"]["bounded"]["verdicts"] == [
        {"id": "astra", "agent": "codex", "model": "astra", "effort": "high", "percent": 100}
    ]
    assert migrated["decision"]["architecture"]["verdicts"] == [
        {"id": "astra", "agent": "codex", "model": "astra", "effort": "xhigh", "percent": 100}
    ]
    assert migrated["decision"]["critical"]["verdicts"] == [
        {"id": "astra", "agent": "codex", "model": "astra", "effort": "max", "percent": 100}
    ]


@pytest.mark.parametrize(
    ("review_model", "review_effort", "bounded_eval", "arch_eval"),
    [
        ("neon", "xhigh", "auto", "off"),
        ("hydrogen", "high", "off", "neon"),
    ],
)
def test_migrate_review_and_evaluator_variants(
    review_model, review_effort, bounded_eval, arch_eval
):
    v1 = _v1_settings(
        review_model=review_model,
        review_effort=review_effort,
        bounded_evaluator=bounded_eval,
        architecture_evaluator=arch_eval,
        updated_at=None,
    )
    migrated = owner_settings.migrate(v1)
    assert owner_settings.validate(migrated) == []
    assert "updated_at" not in migrated

    expected_review = [
        {
            "id": review_model,
            "agent": "antigravity",
            "model": review_model,
            "effort": review_effort,
            "percent": 100,
        }
    ]
    for host in ("claude", "codex", "gemini"):
        assert migrated["review_mix"]["hosts"][host] == expected_review

    expected_eval = {
        "auto": [{"id": "auto", "agent": "auto", "percent": 100}],
        "off": [{"id": "off", "agent": "off", "percent": 100}],
        "neon": [{"id": "neon", "agent": "antigravity", "model": "neon", "effort": "xhigh", "percent": 100}],
        "carbon": [{"id": "carbon", "agent": "antigravity", "model": "carbon", "effort": "high", "percent": 100}],
    }
    assert migrated["decision"]["bounded"]["evaluators"] == expected_eval[bounded_eval]
    assert migrated["decision"]["architecture"]["evaluators"] == expected_eval[arch_eval]
    assert migrated["decision"]["critical"]["evaluators"] == expected_eval[arch_eval]


def test_load_missing_and_invalid(tmp_path):
    assert owner_settings.load(tmp_path) is None
    assert owner_settings.load(tmp_path, strict=True) is None

    settings_path = tmp_path / owner_settings.SETTINGS_FILE
    settings_path.parent.mkdir(parents=True, exist_ok=True)
    settings_path.write_text("{not valid json", encoding="utf-8")

    assert owner_settings.load(tmp_path) is None
    with pytest.raises(owner_settings.SettingsError):
        owner_settings.load(tmp_path, strict=True)

    bad_cfg = owner_settings.default_settings()
    bad_cfg["schema"] = 99
    settings_path.write_text(json.dumps(bad_cfg), encoding="utf-8")

    assert owner_settings.load(tmp_path) is None
    with pytest.raises(owner_settings.SettingsError) as exc_info:
        owner_settings.load(tmp_path, strict=True)
    assert any("schema must be 2" in e for e in exc_info.value.errors)

    bad_v1 = _v1_settings()
    bad_v1["review"]["effort"] = "low"
    settings_path.write_text(json.dumps(bad_v1), encoding="utf-8")
    assert owner_settings.load(tmp_path) is None
    with pytest.raises(owner_settings.SettingsError) as exc_info_v1:
        owner_settings.load(tmp_path, strict=True)
    assert any("review.effort" in e for e in exc_info_v1.value.errors)


def test_load_v1_migrates_in_memory_caches_and_leaves_file_untouched(tmp_path):
    settings_path = tmp_path / owner_settings.SETTINGS_FILE
    settings_path.parent.mkdir(parents=True, exist_ok=True)
    v1_bytes = (json.dumps(_v1_settings(), indent=2) + "\n").encode("utf-8")
    settings_path.write_bytes(v1_bytes)

    loaded = owner_settings.load(tmp_path)
    assert loaded is not None
    assert loaded["schema"] == 2
    assert owner_settings.validate(loaded) == []
    assert settings_path.read_bytes() == v1_bytes

    with mock.patch("owner_settings.json.loads", side_effect=AssertionError("should not re-parse")):
        cached = owner_settings.load(tmp_path)
    assert cached is loaded
    assert settings_path.read_bytes() == v1_bytes


def test_load_cache_returns_same_object_until_file_changes(tmp_path):
    cfg = owner_settings.default_settings()
    owner_settings.save(tmp_path, cfg, expected_revision=0)

    first = owner_settings.load(tmp_path)
    assert first is not None
    assert first["schema"] == 2

    with mock.patch("owner_settings.json.loads", side_effect=AssertionError("should not re-parse")):
        second = owner_settings.load(tmp_path)
    assert second is first

    settings_path = tmp_path / owner_settings.SETTINGS_FILE
    updated = copy.deepcopy(first)
    updated["review_mix"]["hosts"]["claude"][0]["model"] = "hydrogen"
    raw = json.dumps(updated, indent=2) + "\n   "
    settings_path.write_text(raw, encoding="utf-8")
    st = settings_path.stat()
    os.utime(settings_path, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))

    third = owner_settings.load(tmp_path)
    assert third is not None
    assert third is not first
    assert third["review_mix"]["hosts"]["claude"][0]["model"] == "hydrogen"


def test_save_validates_schema2_only_writes_schema2_conflict_history_and_lock(
    tmp_path, monkeypatch
):
    cfg = owner_settings.default_settings()

    monkeypatch.setenv("AGENT_BROKER_CHILD", "1")
    with pytest.raises(PermissionError):
        owner_settings.save(tmp_path, cfg, expected_revision=0)
    monkeypatch.delenv("AGENT_BROKER_CHILD", raising=False)

    with pytest.raises(owner_settings.SettingsError) as v1_exc:
        owner_settings.save(tmp_path, _v1_settings(), expected_revision=0)
    assert any("schema must be 2" in e for e in v1_exc.value.errors)

    bad = copy.deepcopy(cfg)
    bad["decision"]["bounded"]["verdicts"] = []
    with pytest.raises(owner_settings.SettingsError) as exc_info:
        owner_settings.save(tmp_path, bad, expected_revision=0)
    assert exc_info.value.errors

    with pytest.raises(owner_settings.SettingsConflict):
        owner_settings.save(tmp_path, cfg, expected_revision=1)

    saved1 = owner_settings.save(tmp_path, cfg, expected_revision=0)
    assert saved1["schema"] == 2
    assert saved1["revision"] == 1
    datetime.fromisoformat(saved1["updated_at"])

    with pytest.raises(owner_settings.SettingsConflict):
        owner_settings.save(tmp_path, cfg, expected_revision=0)

    cfg2 = copy.deepcopy(saved1)
    cfg2["review_mix"]["hosts"]["claude"][0]["model"] = "hydrogen"
    saved2 = owner_settings.save(tmp_path, cfg2, expected_revision=1)
    assert saved2["schema"] == 2
    assert saved2["revision"] == 2

    settings_path = tmp_path / owner_settings.SETTINGS_FILE
    disk_data = json.loads(settings_path.read_text(encoding="utf-8"))
    assert disk_data == saved2
    assert disk_data["schema"] == 2
    assert owner_settings.validate(disk_data) == []

    history_path = tmp_path / owner_settings.HISTORY_FILE
    lines = history_path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2
    h1 = json.loads(lines[0])
    h2 = json.loads(lines[1])
    assert h1["revision"] == 1
    assert h1["settings"] == saved1
    assert "time" in h1
    assert h2["revision"] == 2
    assert h2["settings"] == saved2


def test_save_clears_stale_lock(tmp_path):
    lock_path = tmp_path / owner_settings.LOCK_FILE
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    lock_path.write_text("999999", encoding="utf-8")
    stale_ts = time.time() - (owner_settings.LOCK_STALE_SECONDS + 5.0)
    os.utime(lock_path, (stale_ts, stale_ts))

    saved = owner_settings.save(tmp_path, owner_settings.default_settings(), expected_revision=0)
    assert saved["schema"] == 2
    assert saved["revision"] == 1
    assert not lock_path.exists()


def test_helpers_slot_role_lane_slots_decision_slots():
    assert owner_settings.slot_role({"agent": "antigravity", "model": "hydrogen", "role": "workhorse"}) == "workhorse"
    assert owner_settings.slot_role({"agent": "antigravity", "model": "flash", "role": "reader"}) == "reader"
    assert owner_settings.slot_role({"agent": "antigravity", "model": "neon"}) == ""
    assert owner_settings.slot_role({"agent": "native", "role": "reader"}) == "reader"
    assert owner_settings.slot_role({"agent": "native", "role": "workhorse"}) == "workhorse"
    assert owner_settings.slot_role({"agent": "codex", "model": "luna", "effort": "low"}) == "reader"
    assert owner_settings.slot_role({"agent": "codex", "model": "sol", "effort": "medium"}) == "workhorse"
    assert owner_settings.slot_role({"agent": "codex", "model": "astra", "effort": "high"}) == "workhorse"
    assert owner_settings.slot_role({"agent": "claude", "model": "haiku", "effort": "low"}) == "reader"
    assert owner_settings.slot_role({"agent": "claude", "model": "sonnet", "effort": "medium"}) == "workhorse"
    assert owner_settings.slot_role({"agent": "claude", "model": "opus", "effort": "high"}) == "workhorse"
    assert owner_settings.slot_role({"agent": "claude", "model": "fable", "effort": "high"}) == "workhorse"
    assert owner_settings.slot_role({"agent": "codex", "policy": "cheap_read"}) == "reader"
    assert owner_settings.slot_role({"agent": "codex", "policy": "balanced"}) == "workhorse"
    assert owner_settings.slot_role({"agent": "claude", "policy": "cheap_read"}) == "reader"
    assert owner_settings.slot_role({"agent": "claude", "policy": "balanced"}) == "workhorse"

    cfg = owner_settings.default_settings()
    assert owner_settings.lane_slots(cfg, "labour", "claude") == cfg["labour_mix"]["hosts"]["claude"]
    assert owner_settings.lane_slots(cfg, "labour", "gemini") == cfg["labour_mix"]["hosts"]["gemini"]
    assert owner_settings.lane_slots(cfg, "review", "codex") == cfg["review_mix"]["hosts"]["codex"]
    assert owner_settings.lane_slots(cfg, "unknown", "claude") == []
    assert owner_settings.lane_slots(cfg, "review", "unknown") == []
    assert owner_settings.lane_slots(None, "labour", "claude") == []

    assert owner_settings.decision_slots(cfg, "bounded", "evaluator") == cfg["decision"]["bounded"]["evaluators"]
    assert owner_settings.decision_slots(cfg, "architecture", "evaluator") == cfg["decision"]["architecture"]["evaluators"]
    assert owner_settings.decision_slots(cfg, "critical", "verdict") == cfg["decision"]["critical"]["verdicts"]
    assert owner_settings.decision_slots(cfg, "unknown", "evaluator") == []
    assert owner_settings.decision_slots(cfg, "bounded", "unknown") == []
    assert owner_settings.decision_slots(None, "bounded", "evaluator") == []


def test_widened_native_and_codex_models_and_slot_role():
    cfg = owner_settings.default_settings()
    cfg["labour_mix"]["hosts"]["claude"] = [
        {"id": "nat-rd", "agent": "native", "model": "reader", "percent": 20},
        {"id": "nat-wh", "agent": "native", "model": "workhorse", "percent": 20},
        {"id": "nat-opus", "agent": "native", "model": "opus", "percent": 20},
        {"id": "nat-fable", "agent": "native", "model": "fable", "percent": 20},
        {"id": "cx-astra", "agent": "codex", "model": "astra", "effort": "high", "percent": 10},
        {"id": "cx-gpt", "agent": "codex", "model": "GPT-5.4-Mini", "effort": "medium", "percent": 10},
    ]
    cfg["labour_mix"]["hosts"]["codex"] = [
        {"id": "nat-rd", "agent": "native", "model": "reader", "percent": 50},
        {"id": "nat-wh", "agent": "native", "model": "workhorse", "percent": 50},
    ]
    cfg["review_mix"]["hosts"]["claude"] = [
        {"id": "rev-rd", "agent": "native", "role": "reader", "percent": 25},
        {"id": "rev-opus", "agent": "native", "model": "opus", "percent": 25},
        {"id": "rev-fable", "agent": "native", "model": "fable", "percent": 25},
        {"id": "rev-gpt", "agent": "codex", "model": "gpt-6.2-sol", "effort": "high", "percent": 25},
    ]
    cfg["review_mix"]["hosts"]["codex"] = [
        {"id": "rev-rd", "agent": "native", "model": "reader", "percent": 50},
        {"id": "rev-wh", "agent": "native", "model": "workhorse", "percent": 50},
    ]
    cfg["decision"]["bounded"]["evaluators"] = [
        {"id": "ev-luna", "agent": "codex", "model": "luna", "percent": 25},
        {"id": "ev-astra", "agent": "codex", "model": "astra", "percent": 25},
        {"id": "ev-gpt", "agent": "codex", "model": "gpt-5.4-nano", "percent": 50},
    ]
    cfg["decision"]["bounded"]["verdicts"] = [
        {"id": "ver-luna", "agent": "codex", "model": "luna", "effort": "low", "percent": 50},
        {"id": "ver-gpt", "agent": "codex", "model": "GPT-6.2-Astra", "effort": "high", "percent": 50},
    ]
    assert owner_settings.validate(cfg) == []

    # slot_role checks (AC2)
    assert owner_settings.slot_role({"agent": "native", "model": "opus"}) == "workhorse"
    assert owner_settings.slot_role({"agent": "native", "model": "fable"}) == "workhorse"
    assert owner_settings.slot_role({"agent": "native", "model": "workhorse"}) == "workhorse"
    assert owner_settings.slot_role({"agent": "native", "model": "reader"}) == "reader"
    assert owner_settings.slot_role({"agent": "codex", "model": "luna"}) == "reader"
    assert owner_settings.slot_role({"agent": "codex", "model": "gpt-6-luna"}) == "reader"
    assert owner_settings.slot_role({"agent": "codex", "model": "gpt-5.4-mini"}) == "reader"
    assert owner_settings.slot_role({"agent": "codex", "model": "GPT-5.4-Mini"}) == "reader"
    assert owner_settings.slot_role({"agent": "codex", "model": "gpt-5-nano"}) == "reader"
    assert owner_settings.slot_role({"agent": "codex", "model": "gpt-6.2-sol"}) == "workhorse"
    assert owner_settings.slot_role({"agent": "codex", "model": "gpt-5.4"}) == "workhorse"


def test_same_vendor_slots_accepted_for_codex_and_claude_only():
    cfg = owner_settings.default_settings()
    cfg["labour_mix"]["hosts"]["codex"] = [
        {"id": "cx-luna", "agent": "codex", "model": "luna", "effort": "low", "percent": 25},
        {"id": "cx-sol", "agent": "codex", "model": "sol", "effort": "medium", "percent": 25},
        {"id": "cx-astra", "agent": "codex", "model": "astra", "effort": "high", "percent": 25},
        {"id": "cx-gpt", "agent": "codex", "model": "gpt-6.2-astra", "effort": "xhigh", "percent": 25},
    ]
    cfg["labour_mix"]["hosts"]["claude"] = [
        {"id": "cl-haiku", "agent": "claude", "model": "haiku", "effort": "low", "percent": 25},
        {"id": "cl-sonnet", "agent": "claude", "model": "sonnet", "effort": "medium", "percent": 25},
        {"id": "cl-opus", "agent": "claude", "model": "opus", "effort": "high", "percent": 25},
        {"id": "cl-fable", "agent": "claude", "model": "fable", "effort": "max", "percent": 25},
    ]
    cfg["review_mix"]["hosts"]["codex"] = [
        {"id": "rev-astra", "agent": "codex", "model": "gpt-6.2-astra", "effort": "high", "percent": 50},
        {"id": "rev-gpt", "agent": "codex", "model": "gpt-5.4-mini", "effort": "minimal", "percent": 50},
    ]
    cfg["review_mix"]["hosts"]["claude"] = [
        {"id": "rev-opus", "agent": "claude", "model": "opus", "effort": "xhigh", "percent": 50},
        {"id": "rev-fable", "agent": "claude", "model": "fable", "effort": "max", "percent": 50},
    ]
    assert owner_settings.validate(cfg) == []

    # Same model rules still apply to same-vendor slots, and other host/agent restrictions stay strict.
    for lane in ("labour_mix", "review_mix"):
        bad_cx = copy.deepcopy(cfg)
        bad_cx[lane]["hosts"]["codex"] = [
            {"id": "bad-cx", "agent": "codex", "model": "o3", "effort": "high", "percent": 100}
        ]
        assert any("invalid codex model" in e for e in owner_settings.validate(bad_cx))

        bad_cl = copy.deepcopy(cfg)
        bad_cl[lane]["hosts"]["claude"] = [
            {"id": "bad-cl", "agent": "claude", "model": "gpt-5.4", "effort": "high", "percent": 100}
        ]
        assert any("invalid claude model" in e for e in owner_settings.validate(bad_cl))

        bad_gem_nat = copy.deepcopy(cfg)
        bad_gem_nat[lane]["hosts"]["gemini"] = [
            {"id": "bad-gn", "agent": "native", "role": "workhorse", "percent": 100}
        ]
        assert any("native slots are not allowed for gemini" in e for e in owner_settings.validate(bad_gem_nat))

        bad_cx_nat = copy.deepcopy(cfg)
        bad_cx_nat[lane]["hosts"]["codex"] = [
            {"id": "bad-cn", "agent": "native", "model": "opus", "percent": 100}
        ]
        assert any("invalid native model" in e for e in owner_settings.validate(bad_cx_nat))

    # Schema 1 still rejects agent == host (unchanged).
    v1_same = _v1_settings()
    v1_same["labour_mix"]["hosts"]["codex"] = [
        {"id": "cx-self", "agent": "codex", "policy": "balanced", "percent": 100}
    ]
    assert any("must not name the host's own vendor" in e for e in owner_settings.validate_v1(v1_same))


def test_effort_superset_and_null_absent_across_all_slots():
    ag_efforts = ("low", "medium", "high", "xhigh", "max", None)
    cx_efforts = ("minimal", "low", "medium", "high", "xhigh", "max", None)
    cl_efforts = ("low", "medium", "high", "xhigh", "max", None)

    for eff in ag_efforts:
        cfg = owner_settings.default_settings()
        lab_slot = {"id": "ag", "agent": "antigravity", "model": "hydrogen", "role": "workhorse", "percent": 100}
        rev_slot = {"id": "ag-r", "agent": "antigravity", "model": "neon", "percent": 100}
        ev_slot = {"id": "ag-e", "agent": "antigravity", "model": "carbon", "percent": 100}
        if eff is not None:
            lab_slot["effort"] = eff
            rev_slot["effort"] = eff
            ev_slot["effort"] = eff
        else:
            # Verify both explicit null and absent key are accepted.
            cfg["labour_mix"]["hosts"]["codex"] = [{**lab_slot, "effort": None}]
            cfg["review_mix"]["hosts"]["codex"] = [{**rev_slot, "effort": None}]
            cfg["decision"]["architecture"]["evaluators"] = [{**ev_slot, "effort": None}]
        cfg["labour_mix"]["hosts"]["claude"] = [lab_slot]
        cfg["review_mix"]["hosts"]["claude"] = [rev_slot]
        cfg["decision"]["bounded"]["evaluators"] = [ev_slot]
        assert owner_settings.validate(cfg) == [], f"failed for antigravity effort={eff!r}"

    for eff in cx_efforts:
        cfg = owner_settings.default_settings()
        lab_slot = {"id": "cx", "agent": "codex", "model": "gpt-6.2-astra", "percent": 100}
        rev_slot = {"id": "cx-r", "agent": "codex", "model": "sol", "percent": 100}
        ev_slot = {"id": "cx-e", "agent": "codex", "model": "gpt-5.4", "percent": 100}
        ver_slot = {"id": "cx-v", "agent": "codex", "model": "astra", "percent": 100}
        if eff is not None:
            lab_slot["effort"] = eff
            rev_slot["effort"] = eff
            ev_slot["effort"] = eff
            ver_slot["effort"] = eff
        else:
            cfg["labour_mix"]["hosts"]["codex"] = [{**lab_slot, "effort": None}]
            cfg["review_mix"]["hosts"]["codex"] = [{**rev_slot, "effort": None}]
            cfg["decision"]["architecture"]["evaluators"] = [{**ev_slot, "effort": None}]
            cfg["decision"]["architecture"]["verdicts"] = [{**ver_slot, "effort": None}]
        cfg["labour_mix"]["hosts"]["claude"] = [lab_slot]
        cfg["review_mix"]["hosts"]["claude"] = [rev_slot]
        cfg["decision"]["bounded"]["evaluators"] = [ev_slot]
        cfg["decision"]["bounded"]["verdicts"] = [ver_slot]
        assert owner_settings.validate(cfg) == [], f"failed for codex effort={eff!r}"

    for eff in cl_efforts:
        cfg = owner_settings.default_settings()
        lab_slot = {"id": "cl", "agent": "claude", "model": "sonnet", "percent": 100}
        rev_slot = {"id": "cl-r", "agent": "claude", "model": "opus", "percent": 100}
        ev_slot = {"id": "cl-e", "agent": "claude", "model": "opus", "percent": 100}
        ver_slot = {"id": "cl-v", "agent": "claude", "model": "fable", "percent": 100}
        if eff is not None:
            lab_slot["effort"] = eff
            rev_slot["effort"] = eff
            ev_slot["effort"] = eff
            ver_slot["effort"] = eff
        else:
            cfg["labour_mix"]["hosts"]["codex"] = [{**lab_slot, "effort": None}]
            cfg["review_mix"]["hosts"]["codex"] = [{**rev_slot, "effort": None}]
            cfg["decision"]["architecture"]["evaluators"] = [{**ev_slot, "effort": None}]
            cfg["decision"]["architecture"]["verdicts"] = [{**ver_slot, "effort": None}]
        cfg["labour_mix"]["hosts"]["claude"] = [lab_slot]
        cfg["review_mix"]["hosts"]["claude"] = [rev_slot]
        cfg["decision"]["bounded"]["evaluators"] = [ev_slot]
        cfg["decision"]["bounded"]["verdicts"] = [ver_slot]
        assert owner_settings.validate(cfg) == [], f"failed for claude effort={eff!r}"

    # Native / auto / off slots also accept null or absent effort.
    cfg_null = owner_settings.default_settings()
    cfg_null["labour_mix"]["hosts"]["claude"] = [
        {"id": "nat-null", "agent": "native", "role": "workhorse", "effort": None, "percent": 100}
    ]
    cfg_null["review_mix"]["hosts"]["codex"] = [
        {"id": "nat-abs", "agent": "native", "role": "workhorse", "percent": 100}
    ]
    cfg_null["decision"]["bounded"]["evaluators"] = [
        {"id": "auto-null", "agent": "auto", "effort": None, "percent": 50},
        {"id": "off-null", "agent": "off", "effort": None, "percent": 50},
    ]
    assert owner_settings.validate(cfg_null) == []

    # Reject out-of-superset efforts on each vendor across all four lanes.
    for bad_ag in ("minimal", "none", "ultra", ""):
        for section, path in (
            ("labour_mix", ["labour_mix", "hosts", "gemini", 0]),
            ("review_mix", ["review_mix", "hosts", "gemini", 0]),
            ("evaluator", ["decision", "bounded", "evaluators", 0]),
        ):
            bad_cfg = owner_settings.default_settings()
            slot = (
                {"id": "ag-ev", "agent": "antigravity", "model": "neon", "effort": bad_ag, "percent": 100}
                if section == "evaluator"
                else {"id": "ag", "agent": "antigravity", "model": "hydrogen", "effort": bad_ag, "role": "workhorse", "percent": 100}
            )
            cur = bad_cfg
            for k in path[:-1]:
                cur = cur[k]
            cur[path[-1]] = slot
            assert owner_settings.validate(bad_cfg), f"expected error for antigravity {section} effort={bad_ag!r}"

    for bad_cl in ("minimal", "none", "ultra", ""):
        for kind, path, model in (
            ("labour", ["labour_mix", "hosts", "claude", 0], "sonnet"),
            ("review", ["review_mix", "hosts", "claude", 0], "opus"),
            ("evaluator", ["decision", "bounded", "evaluators", 0], "opus"),
            ("verdict", ["decision", "bounded", "verdicts", 0], "opus"),
        ):
            bad_cfg = owner_settings.default_settings()
            cur = bad_cfg
            for k in path[:-1]:
                cur = cur[k]
            cur[path[-1]] = {"id": "cl", "agent": "claude", "model": model, "effort": bad_cl, "percent": 100}
            assert owner_settings.validate(bad_cfg), f"expected error for claude {kind} effort={bad_cl!r}"

    for bad_cx in ("none", "ultra", ""):
        for kind, path in (
            ("labour", ["labour_mix", "hosts", "codex", 0]),
            ("review", ["review_mix", "hosts", "codex", 0]),
            ("evaluator", ["decision", "bounded", "evaluators", 0]),
            ("verdict", ["decision", "bounded", "verdicts", 0]),
        ):
            bad_cfg = owner_settings.default_settings()
            cur = bad_cfg
            for k in path[:-1]:
                cur = cur[k]
            cur[path[-1]] = {"id": "cx", "agent": "codex", "model": "sol", "effort": bad_cx, "percent": 100}
            assert owner_settings.validate(bad_cfg), f"expected error for codex {kind} effort={bad_cx!r}"


def test_native_opus_review_slot_with_workhorse_role_validates():
    cfg = owner_settings.default_settings()
    cfg["review_mix"]["hosts"]["claude"] = [
        {"id": "native-opus", "agent": "native", "model": "opus", "role": "workhorse", "percent": 100}
    ]
    assert owner_settings.validate(cfg) == []
    cfg["review_mix"]["hosts"]["claude"][0]["role"] = "opus"
    assert owner_settings.validate(cfg)


def test_native_effort_per_host_vendor():
    for host, good, bad in (
        ("claude", "max", "minimal"),
        ("codex", "minimal", "ultra"),
    ):
        for eff in (None, good):
            cfg = owner_settings.default_settings()
            cfg["labour_mix"]["hosts"][host] = [
                {"id": "n", "agent": "native", "role": "workhorse", "effort": eff, "percent": 100}
            ]
            assert owner_settings.validate(cfg) == [], (host, eff)
        cfg = owner_settings.default_settings()
        cfg["labour_mix"]["hosts"][host] = [
            {"id": "n", "agent": "native", "role": "workhorse", "effort": bad, "percent": 100}
        ]
        errors = owner_settings.validate(cfg)
        assert any("native" in e and "effort" in e for e in errors), (host, errors)


def test_fable_ask_accepted_and_round_trips(tmp_path):
    cfg = owner_settings.default_settings()
    cfg["decision"]["fable"] = "ask"
    assert owner_settings.validate(cfg) == []
    owner_settings.save(tmp_path, cfg, 0)
    owner_settings.clear_cache()
    assert owner_settings.load(tmp_path)["decision"]["fable"] == "ask"
    cfg["decision"]["fable"] = "always"
    assert owner_settings.validate(cfg)


def test_ask_all_modes_validation_helpers_and_round_trip(tmp_path):
    # Saved settings without mode keys load and save unchanged.
    plain = owner_settings.default_settings()
    saved_plain = owner_settings.save(tmp_path, plain, expected_revision=0)
    assert "modes" not in saved_plain["review_mix"]
    for comp in owner_settings.VALID_COMPLEXITIES:
        assert "evaluator_mode" not in saved_plain["decision"][comp]
    owner_settings.clear_cache()
    loaded_plain = owner_settings.load(tmp_path)
    assert loaded_plain is not None
    assert "modes" not in loaded_plain["review_mix"]
    for comp in owner_settings.VALID_COMPLEXITIES:
        assert "evaluator_mode" not in loaded_plain["decision"][comp]

    # Helpers default to 'split' and never raise on missing/invalid inputs.
    for bad_settings in (
        None,
        "bad",
        [],
        {},
        {"review_mix": None, "decision": None},
        {"review_mix": {"modes": None}, "decision": {"bounded": None}},
        {"review_mix": {"modes": []}, "decision": {"bounded": {"evaluator_mode": None}}},
        {"review_mix": {"modes": {"claude": True}}, "decision": {"bounded": {"evaluator_mode": 123}}},
        {"review_mix": {"modes": {"claude": "ALL"}}, "decision": {"bounded": {"evaluator_mode": "other"}}},
    ):
        assert owner_settings.review_mode(bad_settings, "claude") == "split"
        assert owner_settings.decision_evaluator_mode(bad_settings, "bounded") == "split"
    assert owner_settings.review_mode(plain, "unknown") == "split"
    assert owner_settings.review_mode(plain, None) == "split"  # type: ignore[arg-type]
    assert owner_settings.review_mode(plain, ["bad"]) == "split"  # type: ignore[arg-type]
    assert owner_settings.decision_evaluator_mode(plain, "unknown") == "split"
    assert owner_settings.decision_evaluator_mode(plain, None) == "split"  # type: ignore[arg-type]
    assert owner_settings.decision_evaluator_mode(plain, ["bad"]) == "split"  # type: ignore[arg-type]

    # Accept valid modes on review_mix.modes and decision.<complexity>.evaluator_mode, plus round-trip.
    cfg = copy.deepcopy(saved_plain)
    cfg["review_mix"]["modes"] = {"claude": "all", "codex": "split"}
    cfg["review_mix"]["hosts"]["claude"] = [
        {"id": "neon", "agent": "antigravity", "model": "neon", "effort": "xhigh", "percent": 60},
        {"id": "hydrogen", "agent": "antigravity", "model": "hydrogen", "effort": "high", "percent": 25},
        {"id": "codex-sol", "agent": "codex", "model": "sol", "effort": "medium", "percent": 75},
    ]
    cfg["decision"]["bounded"]["evaluator_mode"] = "all"
    cfg["decision"]["bounded"]["evaluators"] = [
        {"id": "neon", "agent": "antigravity", "model": "neon", "effort": "xhigh", "percent": 40},
        {"id": "carbon", "agent": "antigravity", "model": "carbon", "effort": "high", "percent": 30},
    ]
    cfg["decision"]["architecture"]["evaluator_mode"] = "split"
    assert owner_settings.validate(cfg) == []
    assert owner_settings.review_mode(cfg, "claude") == "all"
    assert owner_settings.review_mode(cfg, "codex") == "split"
    assert owner_settings.review_mode(cfg, "gemini") == "split"
    assert owner_settings.decision_evaluator_mode(cfg, "bounded") == "all"
    assert owner_settings.decision_evaluator_mode(cfg, "architecture") == "split"
    assert owner_settings.decision_evaluator_mode(cfg, "critical") == "split"

    saved_all = owner_settings.save(tmp_path, cfg, expected_revision=1)
    owner_settings.clear_cache()
    reloaded = owner_settings.load(tmp_path)
    assert reloaded == saved_all
    assert reloaded["review_mix"]["modes"] == {"claude": "all", "codex": "split"}
    assert [s["percent"] for s in reloaded["review_mix"]["hosts"]["claude"]] == [60, 25, 75]
    assert reloaded["decision"]["bounded"]["evaluator_mode"] == "all"
    assert [s["percent"] for s in reloaded["decision"]["bounded"]["evaluators"]] == [40, 30]

    # Omitted percents in 'all' mode also validate cleanly; verdict still requires 100.
    cfg_no_pct = owner_settings.default_settings()
    cfg_no_pct["review_mix"]["modes"] = {"gemini": "all"}
    cfg_no_pct["review_mix"]["hosts"]["gemini"] = [
        {"id": "neon", "agent": "antigravity", "model": "neon", "effort": "xhigh"},
        {"id": "hydrogen", "agent": "antigravity", "model": "hydrogen", "effort": "high"},
    ]
    assert owner_settings.validate(cfg_no_pct) == []

    # Reject bad mode values and unknown mode hosts.
    for bad_modes in ("all", None, [], {"grok": "all"}, {"claude": "both"}, {"codex": None}, {"gemini": True}):
        bad = owner_settings.default_settings()
        bad["review_mix"]["modes"] = bad_modes
        assert owner_settings.validate(bad), f"expected error for modes={bad_modes!r}"

    for comp in owner_settings.VALID_COMPLEXITIES:
        for bad_val in ("both", "", None, True, 123, []):
            bad = owner_settings.default_settings()
            bad["decision"][comp]["evaluator_mode"] = bad_val
            errors = owner_settings.validate(bad)
            assert any("evaluator_mode" in e for e in errors), (comp, bad_val, errors)


def test_ask_all_slot_count_distinct_models_and_percent_rules():
    # Sum != 100 is rejected in split mode (implicit and explicit) but accepted in 'all' mode.
    rev_split = owner_settings.default_settings()
    rev_split["review_mix"]["hosts"]["claude"] = [
        {"id": "neon", "agent": "antigravity", "model": "neon", "effort": "xhigh", "percent": 40},
        {"id": "hydro", "agent": "antigravity", "model": "hydrogen", "effort": "high", "percent": 40},
    ]
    assert any("must be 100" in e for e in owner_settings.validate(rev_split))
    rev_split["review_mix"]["modes"] = {"claude": "split"}
    assert any("must be 100" in e for e in owner_settings.validate(rev_split))
    rev_split["review_mix"]["modes"] = {"claude": "all"}
    assert owner_settings.validate(rev_split) == []

    ev_split = owner_settings.default_settings()
    ev_split["decision"]["critical"]["evaluators"] = [
        {"id": "neon", "agent": "antigravity", "model": "neon", "effort": "xhigh", "percent": 30},
        {"id": "carbon", "agent": "antigravity", "model": "carbon", "effort": "high", "percent": 30},
    ]
    assert any("must be 100" in e for e in owner_settings.validate(ev_split))
    ev_split["decision"]["critical"]["evaluator_mode"] = "split"
    assert any("must be 100" in e for e in owner_settings.validate(ev_split))
    ev_split["decision"]["critical"]["evaluator_mode"] = "all"
    assert owner_settings.validate(ev_split) == []

    # Verdicts remain untouched: sum != 100 is rejected even when evaluator_mode is 'all'.
    ev_split["decision"]["critical"]["verdicts"][0]["percent"] = 90
    assert any("must be 100" in e for e in owner_settings.validate(ev_split))

    # Empty list rejected in 'all' mode.
    empty_rev = owner_settings.default_settings()
    empty_rev["review_mix"]["modes"] = {"claude": "all"}
    empty_rev["review_mix"]["hosts"]["claude"] = []
    assert any("must not be empty" in e for e in owner_settings.validate(empty_rev))

    empty_ev = owner_settings.default_settings()
    empty_ev["decision"]["bounded"]["evaluator_mode"] = "all"
    empty_ev["decision"]["bounded"]["evaluators"] = []
    assert any("must not be empty" in e for e in owner_settings.validate(empty_ev))

    # More than 3 slots rejected with 'Ask all allows at most 3 models'.
    four_rev = owner_settings.default_settings()
    four_rev["review_mix"]["modes"] = {"claude": "all"}
    four_rev["review_mix"]["hosts"]["claude"] = [
        {"id": "neon", "agent": "antigravity", "model": "neon", "effort": "xhigh", "percent": 25},
        {"id": "hydro", "agent": "antigravity", "model": "hydrogen", "effort": "high", "percent": 25},
        {"id": "sol", "agent": "codex", "model": "sol", "effort": "high", "percent": 25},
        {"id": "nat", "agent": "native", "role": "workhorse", "percent": 25},
    ]
    assert any("Ask all allows at most 3 models" in e for e in owner_settings.validate(four_rev))

    four_ev = owner_settings.default_settings()
    four_ev["decision"]["architecture"]["evaluator_mode"] = "all"
    four_ev["decision"]["architecture"]["evaluators"] = [
        {"id": "neon", "agent": "antigravity", "model": "neon", "effort": "xhigh", "percent": 25},
        {"id": "carbon", "agent": "antigravity", "model": "carbon", "effort": "high", "percent": 25},
        {"id": "sol", "agent": "codex", "model": "sol", "effort": "high", "percent": 25},
        {"id": "opus", "agent": "claude", "model": "opus", "effort": "high", "percent": 25},
    ]
    assert any("Ask all allows at most 3 models" in e for e in owner_settings.validate(four_ev))

    # Same agent+model twice rejected with 'Ask all lists each model once'.
    dup_rev = owner_settings.default_settings()
    dup_rev["review_mix"]["modes"] = {"claude": "all"}
    dup_rev["review_mix"]["hosts"]["claude"] = [
        {"id": "neon-1", "agent": "antigravity", "model": "neon", "effort": "high", "percent": 50},
        {"id": "neon-2", "agent": "antigravity", "model": "neon", "effort": "xhigh", "percent": 50},
    ]
    assert any("Ask all lists each model once" in e for e in owner_settings.validate(dup_rev))

    dup_native = owner_settings.default_settings()
    dup_native["review_mix"]["modes"] = {"claude": "all"}
    dup_native["review_mix"]["hosts"]["claude"] = [
        {"id": "nat-1", "agent": "native", "role": "workhorse", "percent": 50},
        {"id": "nat-2", "agent": "native", "model": "workhorse", "percent": 50},
    ]
    assert any("Ask all lists each model once" in e for e in owner_settings.validate(dup_native))

    dup_ev = owner_settings.default_settings()
    dup_ev["decision"]["bounded"]["evaluator_mode"] = "all"
    dup_ev["decision"]["bounded"]["evaluators"] = [
        {"id": "sol-1", "agent": "codex", "model": "sol", "effort": "medium", "percent": 50},
        {"id": "sol-2", "agent": "codex", "model": "sol", "effort": "high", "percent": 50},
    ]
    assert any("Ask all lists each model once" in e for e in owner_settings.validate(dup_ev))

    dup_auto = owner_settings.default_settings()
    dup_auto["decision"]["bounded"]["evaluator_mode"] = "all"
    dup_auto["decision"]["bounded"]["evaluators"] = [
        {"id": "auto-1", "agent": "auto", "percent": 50},
        {"id": "auto-2", "agent": "auto", "percent": 50},
    ]
    assert any("Ask all lists each model once" in e for e in owner_settings.validate(dup_auto))


def test_pinned_over_accepted_invalid_and_forbidden(tmp_path):
    cfg = owner_settings.default_settings()
    cfg["labour_mix"]["hosts"]["claude"] = [
        {
            "id": "cx-terra",
            "agent": "codex",
            "model": "gpt-6.1-terra",
            "pinned_over": "gpt-6.0-terra",
            "effort": "high",
            "percent": 50,
        },
        {
            "id": "ag-hydro",
            "agent": "antigravity",
            "model": "Gemini 4 Hydrogen (High)",
            "pinned_over": "gemini-3-hydrogen",
            "effort": "high",
            "role": "workhorse",
            "percent": 50,
        },
    ]
    cfg["labour_mix"]["hosts"]["codex"] = [
        {
            "id": "cl-sonnet",
            "agent": "claude",
            "model": "claude-sonnet-5-5",
            "pinned_over": "claude-sonnet-5-4",
            "effort": "medium",
            "percent": 100,
        },
    ]
    cfg["review_mix"]["hosts"]["claude"] = [
        {
            "id": "rev-cx",
            "agent": "codex",
            "model": "gpt-6.2-sol",
            "pinned_over": "gpt-6.1-sol",
            "effort": "high",
            "percent": 50,
        },
        {
            "id": "rev-cl",
            "agent": "claude",
            "model": "claude-opus-5-5",
            "pinned_over": "claude-opus-5-4",
            "effort": "xhigh",
            "percent": 50,
        },
    ]
    cfg["review_mix"]["hosts"]["codex"] = [
        {
            "id": "rev-ag",
            "agent": "antigravity",
            "model": "Gemini 4 Neon (XHigh)",
            "pinned_over": "gemini-3-neon",
            "effort": "xhigh",
            "percent": 100,
        },
    ]
    cfg["decision"]["bounded"]["evaluators"] = [
        {
            "id": "ev-ag",
            "agent": "antigravity",
            "model": "gemini-4-carbon",
            "pinned_over": "gemini-3-carbon",
            "effort": "high",
            "percent": 34,
        },
        {
            "id": "ev-cx",
            "agent": "codex",
            "model": "gpt-6.2-astra",
            "pinned_over": "gpt-6.1-astra",
            "effort": "high",
            "percent": 33,
        },
        {
            "id": "ev-cl",
            "agent": "claude",
            "model": "claude-opus-5-5",
            "pinned_over": "claude-opus-5-4",
            "effort": "high",
            "percent": 33,
        },
    ]
    cfg["decision"]["bounded"]["verdicts"] = [
        {
            "id": "ver-cx",
            "agent": "codex",
            "model": "gpt-6.2-astra",
            "pinned_over": "gpt-6.1-astra",
            "effort": "high",
            "percent": 50,
        },
        {
            "id": "ver-cl",
            "agent": "claude",
            "model": "claude-opus-5-5",
            "pinned_over": "claude-opus-5-4",
            "effort": "high",
            "percent": 50,
        },
    ]
    assert owner_settings.validate(cfg) == []

    saved = owner_settings.save(tmp_path, cfg, expected_revision=0)
    owner_settings.clear_cache()
    reloaded = owner_settings.load(tmp_path)
    assert reloaded == saved
    assert reloaded["labour_mix"]["hosts"]["claude"][0]["pinned_over"] == "gpt-6.0-terra"

    for bad_pinned in (None, 123, True, "", "bad$model", "a" * 81):
        for path, slot in (
            (
                ["labour_mix", "hosts", "claude"],
                {"id": "cx", "agent": "codex", "model": "sol", "pinned_over": bad_pinned, "percent": 100},
            ),
            (
                ["labour_mix", "hosts", "gemini"],
                {
                    "id": "ag",
                    "agent": "antigravity",
                    "model": "hydrogen",
                    "role": "workhorse",
                    "pinned_over": bad_pinned,
                    "percent": 100,
                },
            ),
            (
                ["review_mix", "hosts", "codex"],
                {"id": "cl", "agent": "claude", "model": "opus", "pinned_over": bad_pinned, "percent": 100},
            ),
            (
                ["decision", "bounded", "evaluators"],
                {"id": "ev", "agent": "antigravity", "model": "neon", "pinned_over": bad_pinned, "percent": 100},
            ),
            (
                ["decision", "bounded", "verdicts"],
                {"id": "vd", "agent": "codex", "model": "astra", "pinned_over": bad_pinned, "percent": 100},
            ),
        ):
            bad = copy.deepcopy(owner_settings.default_settings())
            _set(bad, path, [slot])
            errors = owner_settings.validate(bad)
            assert any("invalid pinned_over" in e for e in errors), (path, bad_pinned, errors)

    for path, slot, expected in (
        (
            ["labour_mix", "hosts", "claude"],
            {"id": "nat", "agent": "native", "role": "workhorse", "pinned_over": "opus", "percent": 100},
            "pinned_over is not allowed for native",
        ),
        (
            ["review_mix", "hosts", "codex"],
            {"id": "nat", "agent": "native", "role": "workhorse", "pinned_over": "gpt-6.2-sol", "percent": 100},
            "pinned_over is not allowed for native",
        ),
        (
            ["decision", "bounded", "evaluators"],
            {"id": "auto", "agent": "auto", "pinned_over": "neon", "percent": 100},
            "pinned_over is not allowed for auto",
        ),
        (
            ["decision", "bounded", "evaluators"],
            {"id": "off", "agent": "off", "pinned_over": None, "percent": 100},
            "pinned_over is not allowed for off",
        ),
    ):
        bad = copy.deepcopy(owner_settings.default_settings())
        _set(bad, path, [slot])
        errors = owner_settings.validate(bad)
        assert any(expected in e for e in errors), (slot, errors)


def test_claude_exact_versions_and_slot_role():
    for valid_ver in (
        "claude-haiku-4-5",
        "claude-haiku-4-20250514",
        "claude-sonnet-5-5",
        "claude-sonnet-4-6-20260501",
        "claude-opus-5",
        "claude-opus-5-5",
        "claude-opus-12-34-20261129",
        "claude-fable-5-2",
    ):
        assert owner_settings.CLAUDE_VERSION_RE.fullmatch(valid_ver), valid_ver

    for invalid_ver in (
        "haiku",
        "Claude-Opus-5-5",
        "claude-Opus-5-5",
        "claude-opus",
        "claude-opus-5.5",
        "claude-opus-100-5",
        "claude-opus-5-100",
        "claude-opus-5-5-2026112",
        "claude-opus-5-5-202611299",
        "claude-opus-5-5-extra",
        "claude-unknown-5-5",
    ):
        assert owner_settings.CLAUDE_VERSION_RE.fullmatch(invalid_ver) is None, invalid_ver

    cfg = owner_settings.default_settings()
    cfg["labour_mix"]["hosts"]["codex"] = [
        {"id": "cl-h", "agent": "claude", "model": "claude-haiku-4-5", "effort": "low", "percent": 25},
        {"id": "cl-s", "agent": "claude", "model": "claude-sonnet-5-5", "effort": "medium", "percent": 25},
        {"id": "cl-o", "agent": "claude", "model": "claude-opus-5-5-20261129", "effort": "high", "percent": 25},
        {"id": "cl-f", "agent": "claude", "model": "claude-fable-5-2", "effort": "xhigh", "percent": 25},
    ]
    cfg["review_mix"]["hosts"]["codex"] = [
        {"id": "rev-h", "agent": "claude", "model": "claude-haiku-4-5-20251001", "effort": "low", "percent": 25},
        {"id": "rev-s", "agent": "claude", "model": "claude-sonnet-5-5", "effort": "high", "percent": 25},
        {"id": "rev-o", "agent": "claude", "model": "claude-opus-5-5", "effort": "xhigh", "percent": 25},
        {"id": "rev-f", "agent": "claude", "model": "claude-fable-5-2", "effort": "max", "percent": 25},
    ]
    cfg["decision"]["bounded"]["evaluators"] = [
        {"id": "ev-s", "agent": "claude", "model": "claude-sonnet-5-5", "effort": "high", "percent": 50},
        {"id": "ev-o", "agent": "claude", "model": "claude-opus-5-5", "effort": "xhigh", "percent": 50},
    ]
    cfg["decision"]["bounded"]["verdicts"] = [
        {"id": "vd-o", "agent": "claude", "model": "claude-opus-5-5", "effort": "high", "percent": 50},
        {"id": "vd-f", "agent": "claude", "model": "claude-fable-5-2", "effort": "xhigh", "percent": 50},
    ]
    assert owner_settings.validate(cfg) == []

    # Family restrictions remain enforced on exact versions; native remains alias-only.
    for path, model, expected in (
        (["labour_mix", "hosts", "codex"], "Claude-Opus-5-5", "invalid claude model"),
        (["review_mix", "hosts", "codex"], "claude-unknown-5-5", "invalid claude model"),
        (["decision", "bounded", "evaluators"], "claude-haiku-4-5", "invalid claude evaluator model"),
        (["decision", "bounded", "evaluators"], "claude-fable-5-2", "invalid claude evaluator model"),
        (["decision", "bounded", "verdicts"], "claude-sonnet-5-5", "invalid claude verdict model"),
        (["decision", "bounded", "verdicts"], "claude-haiku-4-5", "invalid claude verdict model"),
    ):
        bad = copy.deepcopy(owner_settings.default_settings())
        _set(bad, path, [{"id": "cl", "agent": "claude", "model": model, "effort": "high", "percent": 100}])
        errors = owner_settings.validate(bad)
        assert any(expected in e for e in errors), (path, model, errors)

    for lane in ("labour_mix", "review_mix"):
        bad_nat = copy.deepcopy(owner_settings.default_settings())
        _set(bad_nat, [lane, "hosts", "claude"], [{"id": "nat", "agent": "native", "model": "claude-opus-5-5", "percent": 100}])
        assert any("invalid native model" in e for e in owner_settings.validate(bad_nat))

    assert owner_settings.slot_role({"agent": "claude", "model": "haiku"}) == "reader"
    assert owner_settings.slot_role({"agent": "claude", "model": "claude-haiku-4-5"}) == "reader"
    assert owner_settings.slot_role({"agent": "claude", "model": "claude-haiku-4-5-20251001"}) == "reader"
    assert owner_settings.slot_role({"agent": "claude", "model": "claude-haiku-5"}) == "reader"
    assert owner_settings.slot_role({"agent": "claude", "model": "claude-sonnet-5-5"}) == "workhorse"
    assert owner_settings.slot_role({"agent": "claude", "model": "claude-opus-5-5"}) == "workhorse"
    assert owner_settings.slot_role({"agent": "claude", "model": "claude-fable-5-2"}) == "workhorse"
    assert owner_settings.slot_role({"agent": "codex", "model": "terra"}) == "workhorse"
    assert owner_settings.slot_role({"agent": "codex", "model": "gpt-6.1-terra"}) == "workhorse"
    assert owner_settings.slot_role({"agent": "codex", "model": "gpt-6-luna"}) == "reader"


def test_antigravity_evaluator_exact_versions():
    for valid in (
        "neon",
        "carbon",
        "gemini-4-neon",
        "gemini-4-carbon",
        "gemini-4.5-neon",
        "gemini-4.5.1-carbon",
    ):
        cfg = owner_settings.default_settings()
        cfg["decision"]["bounded"]["evaluators"] = [
            {"id": "ag-ev", "agent": "antigravity", "model": valid, "effort": "high", "percent": 100}
        ]
        assert owner_settings.validate(cfg) == [], valid

    for invalid in (
        "hydrogen",
        "gemini-4-hydrogen",
        "gemini-4-astra",
        "gemini-4-neon-xhigh",
        "gemini-4-neon (XHigh)",
        "Gemini-4-Carbon",
        "gemini-neon",
        "gemini-.4-neon",
        "gemini-4.-neon",
        "gemini-4..5-neon",
    ):
        cfg = owner_settings.default_settings()
        cfg["decision"]["bounded"]["evaluators"] = [
            {"id": "ag-ev", "agent": "antigravity", "model": invalid, "effort": "high", "percent": 100}
        ]
        errors = owner_settings.validate(cfg)
        assert any("invalid antigravity evaluator model" in e for e in errors), (invalid, errors)

    # Labour and review antigravity rules remain unchanged.
    cfg_lab = owner_settings.default_settings()
    cfg_lab["labour_mix"]["hosts"]["gemini"] = [
        {"id": "ag", "agent": "antigravity", "model": "gemini-4-neon", "effort": "high", "role": "workhorse", "percent": 100}
    ]
    assert any("not allowed" in e for e in owner_settings.validate(cfg_lab))

    cfg_rev = owner_settings.default_settings()
    cfg_rev["review_mix"]["hosts"]["gemini"] = [
        {"id": "ag", "agent": "antigravity", "model": "gemini-4-carbon", "effort": "high", "percent": 100}
    ]
    assert any("not allowed" in e for e in owner_settings.validate(cfg_rev))


def test_codex_family_words_reserved_set_and_exact_gpt_versions():
    assert owner_settings.validate(owner_settings.default_settings()) == []

    cfg = owner_settings.default_settings()
    cfg["labour_mix"]["hosts"]["claude"] = [
        {"id": "cx-terra-id", "agent": "codex", "model": "gpt-6.1-terra", "effort": "high", "percent": 50},
        {"id": "cx-terra-fam", "agent": "codex", "model": "terra", "effort": "high", "percent": 50},
    ]
    cfg["review_mix"]["hosts"]["claude"] = [
        {"id": "cx-sol-id", "agent": "codex", "model": "gpt-6.2-sol", "effort": "high", "percent": 50},
        {"id": "cx-future", "agent": "codex", "model": "aurora", "effort": "high", "percent": 50},
    ]
    cfg["decision"]["bounded"]["evaluators"] = [
        {"id": "ev-astra", "agent": "codex", "model": "gpt-6.2-astra", "effort": "high", "percent": 50},
        {"id": "ev-terra", "agent": "codex", "model": "terra", "effort": "high", "percent": 50},
    ]
    cfg["decision"]["bounded"]["verdicts"] = [
        {"id": "vd-astra", "agent": "codex", "model": "gpt-6.2-astra", "effort": "high", "percent": 50},
        {"id": "vd-terra", "agent": "codex", "model": "terra", "effort": "high", "percent": 50},
    ]
    assert owner_settings.validate(cfg) == []

    for valid_word in ("terra", "aurora", "abc", "a" * 30):
        assert owner_settings._is_valid_codex_model(valid_word), valid_word

    reserved_words = (
        "auto",
        "off",
        "native",
        "reader",
        "workhorse",
        "newest",
        "latest",
        "claude",
        "codex",
        "gpt",
        "gemini",
        "antigravity",
        "opus",
        "sonnet",
        "haiku",
        "fable",
        "neon",
        "carbon",
        "hydrogen",
        "argon",
        "flash",
        "pro",
        "bad",
        "unknown",
        "bogus",
        "invalid",
        "none",
    )
    for invalid_word in reserved_words + ("o3", "o4-mini", "ab", "a" * 31, "Terra", "terra-1", "terra_1"):
        assert not owner_settings._is_valid_codex_model(invalid_word), invalid_word
        bad = owner_settings.default_settings()
        bad["labour_mix"]["hosts"]["claude"] = [
            {"id": "cx", "agent": "codex", "model": invalid_word, "effort": "high", "percent": 100}
        ]
        assert any("invalid codex model" in e for e in owner_settings.validate(bad)), invalid_word
