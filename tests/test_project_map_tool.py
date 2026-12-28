"""Exercise the project map through the MCP tool interface."""

import json
from pathlib import Path

import pytest

import agent_broker_mcp as broker
import project_map


def _call(**arguments):
    response = broker.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "project_map", "arguments": arguments},
        }
    )
    result = response["result"]
    assert not result.get("isError"), result
    return json.loads(result["content"][0]["text"])


@pytest.mark.parametrize("profile", ["full", "lite", "public"])
def test_project_map_is_listed_with_ops_schema(profile, monkeypatch):
    monkeypatch.setattr(broker, "current_tool_profile", lambda: profile)
    response = broker.handle_message({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    tool = next(tool for tool in response["result"]["tools"] if tool["name"] == "project_map")
    schema = tool["inputSchema"]
    expected_properties = {}
    for operation in project_map.OPS_SCHEMA.values():
        expected_properties.update(operation["parameters"]["properties"])

    assert schema["type"] == "object"
    assert "op" in schema["required"]
    op_schema = schema["properties"]["op"]
    assert op_schema["type"] == "string"
    assert set(op_schema["enum"]) == set(project_map.OPS_SCHEMA)
    assert {key: value for key, value in schema["properties"].items() if key != "op"} == expected_properties


def test_project_map_tool_lifecycle(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("AGENT_BROKER_HOME", str(tmp_path))
    project = "sample-project"
    declared = _call(op="declare_area", project=project, name="core", path_globs=["src/*.py"])
    assert declared["ok"], declared

    opened = _call(
        op="open_issue",
        project=project,
        title="Check router",
        area="core",
        anchors=[{"anchor_kind": "file", "path": "src/router.py"}],
    )
    assert opened["ok"], opened
    issue_id = opened["issue_id"]
    assert opened["relate"]["issue_id"] == issue_id

    history = _call(op="timeline", project=project, issue=issue_id)
    assert history["ok"], history
    assert history["issue"] == issue_id
    assert [event["type"] for event in history["events"]] == ["anchor.proposed", "issue.opened"]

    health = _call(op="health", project=project)
    assert health["ok"], health
    assert health["project"] == project
    assert health["events"] == 3
    assert health["nodes_by_kind"]["issue"] == 1


def test_project_map_tool_bad_op():
    result = _call(op="nonexistent")
    assert result["ok"] is False
    assert result["code"] == "bad_op"


def test_project_map_tool_defaults_budget_and_catches_errors(monkeypatch):
    def failing_dispatch(op, **kwargs):
        assert op == "health"
        assert kwargs == {"project": "sample-project", "max_chars": 4000}
        raise RuntimeError("test dispatch failure")

    monkeypatch.setattr(project_map, "dispatch", failing_dispatch)
    result = _call(op="health", project="sample-project")
    assert result == {"ok": False, "error": "test dispatch failure", "code": "io_error"}
