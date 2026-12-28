"""Tests for the project_map MCP tool inputSchema and tool list consistency."""

from __future__ import annotations

import copy
import json
import sys
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import agent_broker_mcp as broker  # noqa: E402
import project_map  # noqa: E402

_VALID_JSON_TYPES = {"string", "integer", "number", "boolean", "array", "object", "null"}


def _assert_valid_json_schema_node(node: Any, path: str = "$") -> None:
    assert isinstance(node, dict), f"{path} must be a schema object"
    json.dumps(node, allow_nan=False)

    if "type" in node:
        raw_type = node["type"]
        if isinstance(raw_type, str):
            assert raw_type in _VALID_JSON_TYPES, f"{path}.type invalid: {raw_type!r}"
        elif isinstance(raw_type, list):
            assert raw_type, f"{path}.type list must be non-empty"
            for item in raw_type:
                assert isinstance(item, str) and item in _VALID_JSON_TYPES, f"{path}.type invalid item: {item!r}"
        else:
            raise AssertionError(f"{path}.type must be str or list, got {type(raw_type).__name__}")

    if "enum" in node:
        assert isinstance(node["enum"], list) and node["enum"], f"{path}.enum must be a non-empty list"

    if "minimum" in node and "maximum" in node:
        assert node["minimum"] <= node["maximum"], f"{path} minimum > maximum"
    if "minLength" in node and "maxLength" in node:
        assert node["minLength"] <= node["maxLength"], f"{path} minLength > maxLength"
    if "minItems" in node and "maxItems" in node:
        assert node["minItems"] <= node["maxItems"], f"{path} minItems > maxItems"

    if "properties" in node:
        assert isinstance(node["properties"], dict), f"{path}.properties must be a dict"
        for prop_name, prop_schema in node["properties"].items():
            assert isinstance(prop_name, str) and prop_name
            _assert_valid_json_schema_node(prop_schema, f"{path}.properties.{prop_name}")

    if "required" in node:
        assert isinstance(node["required"], list), f"{path}.required must be a list"
        assert all(isinstance(r, str) and r for r in node["required"]), f"{path}.required must contain non-empty strings"

    if "items" in node and isinstance(node["items"], dict):
        _assert_valid_json_schema_node(node["items"], f"{path}.items")

    if "anyOf" in node:
        assert isinstance(node["anyOf"], list) and node["anyOf"], f"{path}.anyOf must be a non-empty list"
        for idx, branch in enumerate(node["anyOf"]):
            _assert_valid_json_schema_node(branch, f"{path}.anyOf[{idx}]")


@pytest.mark.parametrize("profile", ["full", "lite", "public"])
def test_project_map_schema_covers_all_ops_and_properties(profile: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(broker, "current_tool_profile", lambda: profile)
    response = broker.handle_message({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    tools = response["result"]["tools"]
    tool = next(t for t in tools if t["name"] == "project_map")
    schema = tool["inputSchema"]

    assert schema["type"] == "object"
    assert isinstance(schema["properties"], dict)
    assert schema["required"] == ["op"]

    op_schema = schema["properties"]["op"]
    assert op_schema["type"] == "string"
    assert op_schema["enum"] == list(project_map.OPS_SCHEMA)
    assert set(op_schema["enum"]) == set(project_map.OPS_SCHEMA)
    for atlas_op in ("intake", "brief", "search", "why"):
        assert atlas_op in op_schema["enum"]
        assert atlas_op in tool["description"]

    expected_prop_names = {
        prop_name
        for op_spec in project_map.OPS_SCHEMA.values()
        for prop_name in op_spec["parameters"]["properties"]
    }
    assert expected_prop_names <= set(schema["properties"].keys())
    for must_have in ("query", "claim_id", "issue_id", "kind", "limit", "anchor", "workstream", "cwd", "max_chars"):
        assert must_have in schema["properties"]

    assert schema["properties"]["query"] == {"type": "string"}
    assert schema["properties"]["claim_id"] == {"type": "string"}
    assert schema["properties"]["issue_id"] == {"type": "string"}
    assert schema["properties"]["kind"] == {"type": "string"}
    assert schema["properties"]["limit"] == {"type": "integer", "minimum": 0}
    assert schema["properties"]["max_chars"] == {"type": "integer", "minimum": 500, "maximum": 12000}

    # Existing legacy properties remain unchanged.
    for op_name in (
        "declare_area",
        "open_issue",
        "record",
        "verify_anchor",
        "relate",
        "timeline",
        "health",
        "import_history",
        "export",
    ):
        for prop_name, prop_schema in project_map.OPS_SCHEMA[op_name]["parameters"]["properties"].items():
            assert prop_name in schema["properties"]
            assert schema["properties"][prop_name] == prop_schema


def test_project_map_listed_in_claude_lite_and_public_and_compact_desc() -> None:
    assert "project_map" in broker.CLAUDE_LITE_TOOL_NAMES
    assert "project_map" in broker.PUBLIC_TOOL_NAMES
    compact_desc = broker.COMPACT_TOOL_DESCRIPTIONS.get("project_map", "")
    for atlas_op in ("intake", "brief", "search", "why"):
        assert atlas_op in compact_desc
    assert len(compact_desc) <= 180


def test_project_map_input_schema_is_valid_json_schema() -> None:
    tool = next(t for t in broker.TOOLS if t["name"] == "project_map")
    _assert_valid_json_schema_node(tool["inputSchema"], "project_map.inputSchema")
    for other in broker.TOOLS:
        _assert_valid_json_schema_node(other["inputSchema"], f"{other['name']}.inputSchema")


def test_project_map_schema_builder_resolves_conflicting_types_to_most_permissive() -> None:
    # Order-independent bound widening even when narrower brief max_chars comes last.
    reordered = copy.deepcopy(dict(project_map.OPS_SCHEMA))
    brief_spec = reordered.pop("brief")
    reordered["brief"] = brief_spec
    reordered_schema = broker._build_project_map_input_schema(reordered)
    assert reordered_schema["properties"]["max_chars"] == {
        "type": "integer",
        "minimum": 500,
        "maximum": 12000,
    }

    synthetic_ops = {
        "op_a": {
            "parameters": {
                "type": "object",
                "properties": {
                    "actor": {"type": "string"},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 50},
                    "kind": {"type": "string", "enum": ["issue", "idea"]},
                    "tags": {"type": "array", "items": {"type": "string"}},
                    "target": {"type": "string", "enum": ["a", "b"]},
                },
            }
        },
        "op_b": {
            "parameters": {
                "type": "object",
                "properties": {
                    "actor": {"type": "object"},
                    "limit": {"type": "number", "minimum": 0, "maximum": 20},
                    "kind": {"type": "string"},
                    "tags": {"type": "array", "items": {"type": "object"}},
                    "target": {"type": "object"},
                },
            }
        },
    }
    merged = broker._build_project_map_input_schema(synthetic_ops)
    _assert_valid_json_schema_node(merged, "synthetic.inputSchema")
    props = merged["properties"]
    assert props["op"] == {"type": "string", "enum": ["op_a", "op_b"]}
    assert props["actor"] == {"type": ["string", "object"]}
    assert props["limit"] == {"type": "number", "minimum": 0, "maximum": 50}
    assert props["kind"] == {"type": "string"}
    assert props["tags"] == {"type": "array", "items": {"type": ["string", "object"]}}
    assert props["target"] == {
        "anyOf": [
            {"type": "string", "enum": ["a", "b"]},
            {"type": "object"},
        ]
    }


def test_other_tools_schemas_unchanged(monkeypatch: pytest.MonkeyPatch) -> None:
    expected_representative = {
        "register_project": {
            "type": "object",
            "properties": {
                "name": {"type": "string"},
                "root_path": {"type": "string"},
            },
            "required": ["name", "root_path"],
        },
        "get_request_ledger": {
            "type": "object",
            "properties": {
                "project": {"type": "string"},
                "topic": {"type": "string"},
            },
        },
        "request_status": {
            "type": "object",
            "properties": {
                "request_id": {"type": "string"},
                "wait_seconds": {
                    "type": "integer",
                    "minimum": 0,
                    "maximum": 180,
                    "description": "Long-poll up to this many seconds (bounded to the MCP window) for a terminal state before returning. 0/omitted = return immediately.",
                },
            },
            "required": ["request_id"],
        },
        "code_graph": {
            "type": "object",
            "properties": {
                "op": {
                    "type": "string",
                    "enum": [
                        "locate",
                        "expand",
                        "path",
                        "stats",
                        "refresh",
                        "health",
                        "find_text",
                        "context_for",
                        "resolve",
                    ],
                    "description": "Operation to perform.",
                },
                "project": {"type": "string", "description": "Project name or root path."},
                "query": {"type": "string", "description": "Search query for locator."},
                "node_id": {"type": "string", "description": "Graph node id to expand."},
                "symbol": {"type": "string", "description": "Symbol name to locate or expand."},
                "file": {"type": "string", "description": "Relative file path."},
                "source": {"type": "string", "description": "Source symbol/file for path search."},
                "target": {"type": "string", "description": "Target symbol/file for path search."},
                "limit": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 20,
                    "description": "Max results to return (1-20).",
                },
                "max_hops": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 8,
                    "description": "Max hops for path traversal (1-8).",
                },
                "max_chars": {
                    "type": "integer",
                    "minimum": 500,
                    "maximum": 6000,
                    "description": "Max characters in response (500-6000, default 1500).",
                },
                "force": {
                    "type": "boolean",
                    "description": "Force refresh even if not stale.",
                },
                "text": {
                    "type": "string",
                    "minLength": 3,
                    "maxLength": 200,
                    "description": "Exact substring search over indexed string literals such as error messages.",
                },
                "files": {
                    "type": "array",
                    "items": {"type": "string"},
                    "minItems": 1,
                    "maxItems": 5,
                    "description": "Files whose read_context suggestions are wanted (1-5 repo-relative path strings).",
                },
            },
            "required": ["op"],
        },
        "project_brief": {
            "type": "object",
            "properties": {
                "op": {
                    "type": "string",
                    "enum": ["get", "add", "review", "pending"],
                    "description": "Operation to perform (get, add, review, pending).",
                },
                "project": {
                    "type": "string",
                    "description": "Project ID, alias, or path (optional; inferred from cwd if omitted).",
                },
                "kind": {
                    "type": "string",
                    "enum": ["decision", "failed", "worked", "pitfall", "progress"],
                    "description": "Lesson kind for add.",
                },
                "text": {
                    "type": "string",
                    "description": "Lesson text for add (up to 400 chars).",
                },
                "applies_when": {
                    "type": "string",
                    "description": "When this lesson applies (up to 200 chars).",
                },
                "evidence": {
                    "type": "string",
                    "description": "Evidence supporting this lesson (up to 200 chars).",
                },
                "supersedes": {
                    "type": "string",
                    "description": "Existing note_id superseded by this note.",
                },
                "note_id": {
                    "type": "string",
                    "description": "Note ID to review.",
                },
                "status": {
                    "type": "string",
                    "enum": ["pending", "verified", "disputed", "superseded", "expired"],
                    "description": "New status for review.",
                },
                "reason": {
                    "type": "string",
                    "description": "Reason for review status change.",
                },
                "author": {
                    "type": "string",
                    "description": "Author or reviewer identifier (up to 60 chars).",
                },
                "max_chars": {
                    "type": "integer",
                    "minimum": 500,
                    "maximum": 6000,
                    "default": 4000,
                    "description": "Maximum characters for get brief output.",
                },
            },
            "required": ["op"],
        },
    }

    tools_by_name = {t["name"]: t for t in broker.TOOLS}
    for name, expected_schema in expected_representative.items():
        assert json.dumps(tools_by_name[name]["inputSchema"], sort_keys=True) == json.dumps(
            expected_schema, sort_keys=True
        )
        assert "query" in tools_by_name["project_map"]["inputSchema"]["properties"]

    # Ensure every non-project_map tool in TOOLS has identical inputSchema across all client profiles.
    for profile in ("full", "lite", "public"):
        monkeypatch.setattr(broker, "current_tool_profile", lambda p=profile: p)
        listed = broker.handle_message({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})["result"]["tools"]
        for entry in listed:
            if entry["name"] == "project_map":
                continue
            assert json.dumps(entry["inputSchema"], sort_keys=True) == json.dumps(
                tools_by_name[entry["name"]]["inputSchema"], sort_keys=True
            )
