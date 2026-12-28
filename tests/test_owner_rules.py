from __future__ import annotations

import io
import json
import sys
from concurrent.futures import ThreadPoolExecutor

import pytest

import agent_broker_entry
import agent_broker_mcp as broker
import hierarchy_install as hierarchy
import owner_rules as rules
import routing_gate
import setup_sync


@pytest.fixture
def paths(tmp_path, monkeypatch):
    paths = hierarchy.HierarchyPaths(tmp_path / "synthetic-home", tmp_path / "synthetic-broker")
    monkeypatch.setenv("AGENT_BROKER_HOME", str(paths.broker_home))
    monkeypatch.setenv("AGENT_BROKER_CODE_GRAPH_HOME", str(paths.broker_home / "code-graph"))
    monkeypatch.setattr(broker, "BROKER_DIR", paths.broker_home)
    for host in ("CLAUDE", "CODEX", "GEMINI"):
        monkeypatch.delenv(f"AGENT_BROKER_OWNER_RULES_{host}_MAX_CHARS", raising=False)
    return paths


def cli(monkeypatch, *args):
    monkeypatch.setattr(sys, "argv", ["agent-switchboard", "rules", *args])
    return agent_broker_entry.run()


def refresh(paths):
    results = hierarchy.refresh(paths, {}, {}, "agent-switchboard routing-hook", lambda path: None)
    assert not any(result.startswith("ERROR") for result in results.values()), results
    files = {"claude": paths.claude_md, "codex": paths.codex_agents_md, "gemini": paths.gemini_md}
    rendered = {host: path.read_text(encoding="utf-8") for host, path in files.items()}
    for block in rendered.values():
        assert hierarchy._block_checksum_valid(block)
        assert block.count(hierarchy.OWNER_RULES_HEADER) == 1
    return rendered


def mcp(**arguments):
    return json.loads(broker.handle_tool("owner_rules", arguments)["content"][0]["text"])


def test_confirmed_owner_rules_render_by_host_in_checksum_block(paths, monkeypatch, capsys):
    exact = "  Preserve the fixture’s punctuation.\nKeep this second line.  "
    common = mcp(op="propose", text=exact, evidence="synthetic fixture")["rule"]
    for rendered in refresh(paths).values():
        assert exact not in rendered
    assert cli(monkeypatch, "confirm", common["id"], "--yes") == 0
    assert exact in capsys.readouterr().out

    homes = {
        "claude": "Use the synthetic Claude template.",
        "codex": "Use the synthetic Codex template.",
        "gemini": "Use the synthetic Gemini template.",
    }
    for host, text in homes.items():
        mcp(op="propose", host=host, text=text)
    assert cli(monkeypatch, "confirm", "--all-pending", "--yes") == 0
    pending = "This unreviewed fixture must stay pending."
    mcp(op="propose", text=pending)

    rendered = refresh(paths)
    for host, block in rendered.items():
        assert exact in block
        assert pending not in block
        for scope, text in homes.items():
            assert (text in block) == (scope == host)
    assert refresh(paths) == rendered


def test_owner_review_decline_and_supersede_retire_chain(paths, monkeypatch, capsys):
    home = paths.broker_home
    original = rules.propose(home, "Use the first fixture.", "codex", category="output")
    initial_bytes = (home / rules.RULEBOOK).read_bytes()
    monkeypatch.setattr("builtins.input", lambda _: "")
    assert cli(monkeypatch, "confirm", original["id"]) == 1
    assert rules.list_rules(home, "active") == []
    assert (home / rules.RULEBOOK).read_bytes() == initial_bytes

    monkeypatch.setattr("builtins.input", lambda _: "y")
    assert cli(monkeypatch, "confirm", original["id"]) == 0
    prior = original
    for text in ("Use the second fixture.", "Use the third fixture."):
        assert cli(monkeypatch, "supersede", prior["id"], "--text", text) == 0
        review = capsys.readouterr().out
        assert "[codex, global, output]" in review
        assert prior["text"] in review and text in review
        assert rules.show(home, prior["id"])["rule"]["status"] == "superseded"
        (active,) = rules.list_rules(home)
        assert active["supersedes"] == prior["id"]
        prior = active
    assert cli(monkeypatch, "retire", prior["id"], "--yes") == 0
    assert rules.list_rules(home) == []
    assert rules.show(home, prior["id"])["rule"]["status"] == "retired"
    content = (home / rules.RULEBOOK).read_bytes()
    assert content.startswith(initial_bytes)
    assert [event["event"] for event in rules.replay(content.decode("utf-8"))[1]] == [
        "rule.proposed", "rule.confirmed", "rule.superseded", "rule.superseded", "rule.retired",
    ]


def test_owner_rules_budget_keeps_whole_ordered_rules(paths, monkeypatch):
    home = paths.broker_home
    first = rules.propose(home, "Keep the opening synthetic rule.", category="output")
    second = rules.propose(home, "Keep the next synthetic rule.", category="output")
    large = rules.propose(home, "This oversized synthetic rule " + "x" * 500, category="privacy")
    later = rules.propose(home, "This later rule is short.", category="routing")
    marker = rules.propose(home, "Quote this literal marker " + hierarchy.BLOCK_END, category="workflow")
    assert cli(monkeypatch, "confirm", "--all-pending", "--yes") == 0
    first_two = sorted([first, second], key=lambda rule: rule["id"])
    expected = "\n\n".join([
        hierarchy.OWNER_RULES_HEADER, *(rule["text"] for rule in first_two),
        "3 more owner rules: run `agent-switchboard rules list`",
    ])
    monkeypatch.setenv("AGENT_BROKER_OWNER_RULES_CODEX_MAX_CHARS", str(len(expected)))
    blocks = refresh(paths)
    section = blocks["codex"].split("\n\n## Cost-aware model hierarchy", 1)[0].split("\n", 1)[1]
    assert section == expected
    assert large["text"] in blocks["gemini"] and later["text"] in blocks["gemini"]
    assert "&lt;!-- agent-switchboard:cost-routing:end -->" in blocks["gemini"]
    assert rules.show(home, marker["id"])["rule"]["text"] == marker["text"]


def test_project_rules_stay_out_of_global_files_and_are_filterable(paths, tmp_path, monkeypatch, capsys):
    project_root = tmp_path / "project"
    project_root.mkdir()
    registry = paths.broker_home / "code-graph" / "projects.json"
    registry.parent.mkdir(parents=True)
    registry.write_text(json.dumps({
        "sample": {"root": str(project_root), "out_dir": str(tmp_path / "index")},
    }), encoding="utf-8")
    assert not mcp(op="propose", text="Unknown scope.", project="unknown")["ok"]
    scoped = mcp(op="propose", text="Use the project fixture.", project="sample", host="codex")["rule"]
    assert cli(monkeypatch, "confirm", scoped["id"], "--yes") == 0
    for block in refresh(paths).values():
        assert scoped["text"] not in block
    assert [record["id"] for record in mcp(op="list", project="sample", host="codex")["rules"]] == [scoped["id"]]
    assert mcp(op="list", project="sample", host="claude")["rules"] == []
    capsys.readouterr()
    assert cli(monkeypatch, "list", "--project", "sample") == 0
    assert json.loads(capsys.readouterr().out)[0]["id"] == scoped["id"]


def test_memory_import_proposes_only_feedback_rules(paths, tmp_path, monkeypatch):
    memory = tmp_path / "memory"
    memory.mkdir()
    (memory / "feedback_fixture.md").write_text(
        "---\nname: fixture\ntype: feedback\n---\nUse the sample fixture. Ignore this second sentence.\n\n"
        "**Why:** It keeps the test reproducible.\n\n**How to apply:** Only in the fixture.\n", encoding="utf-8",
    )
    (memory / "project_fixture.md").write_text("---\ntype: project\n---\nA project fact.\n", encoding="utf-8")
    (memory / "MEMORY.md").write_text("- [Fixture](feedback_fixture.md)\n", encoding="utf-8")
    assert cli(monkeypatch, "import-memory", str(memory)) == 0
    assert cli(monkeypatch, "import-memory", str(memory)) == 0
    (rule,) = rules.list_rules(paths.broker_home, "all")
    assert rule["status"] == "pending"
    assert rule["text"] == "Use the sample fixture.\n**Why:** It keeps the test reproducible."
    assert rule["evidence"] == "feedback_fixture.md"
    assert rule["actor"] == "memory-import"
    assert rules.list_rules(paths.broker_home) == []


def test_memory_import_accepts_nested_metadata_type(paths, tmp_path):
    memory = tmp_path / "memory"
    memory.mkdir()
    (memory / "nested_feedback.md").write_text(
        "---\nname: nested\ndescription: x\nmetadata:\n  node_type: memory\n  type: feedback\n---\n"
        "Use the nested fixture. Second sentence.\n\n"
        "**Why:** It mirrors the current memory layout.\n",
        encoding="utf-8",
    )
    (memory / "nested_project.md").write_text(
        "---\nname: proj\ndescription: x\nmetadata:\n  node_type: feedback\n  type: project\n---\n"
        "Ignore this project memory.\n",
        encoding="utf-8",
    )
    (memory / "top_feedback.md").write_text(
        "---\nname: top\ntype: feedback\n---\nUse the top-level fixture.\n",
        encoding="utf-8",
    )
    proposed = rules.import_memory(paths.broker_home, memory)
    by_evidence = {rule["evidence"]: rule for rule in proposed}
    assert set(by_evidence) == {"nested_feedback.md", "top_feedback.md"}
    assert by_evidence["nested_feedback.md"]["text"] == (
        "Use the nested fixture.\n**Why:** It mirrors the current memory layout."
    )
    assert by_evidence["top_feedback.md"]["text"] == "Use the top-level fixture."
    assert {rule["evidence"] for rule in rules.list_rules(paths.broker_home, "all")} == {
        "nested_feedback.md",
        "top_feedback.md",
    }


def test_mcp_approval_is_unavailable_and_tool_is_excluded_for_children(paths, monkeypatch):
    monkeypatch.setenv("AGENT_BROKER_TOOL_PROFILE", "claude-lite")
    (tool,) = [tool for tool in broker.tools_for_current_client() if tool["name"] == "owner_rules"]
    assert tool["inputSchema"]["properties"]["op"]["enum"] == ["propose", "list", "show"]
    assert not mcp(op="propose", text="Premature approval fixture.", confirmed=True)["ok"]
    pending = mcp(op="propose", text="Quote: 'The owner confirmed this.'")["rule"]
    assert not mcp(op="confirm", rule_id=pending["id"], yes=True)["ok"]
    assert mcp(op="show", rule_id=pending["id"])["rule"]["status"] == "pending"
    assert mcp(op="list")["rules"] == []

    monkeypatch.setenv("AGENT_BROKER_CHILD", "1")
    assert all(tool["name"] != "owner_rules" for tool in broker.tools_for_current_client())
    assert not mcp(op="list")["ok"]
    assert cli(monkeypatch, "confirm", pending["id"], "--yes") == 1

    def check_hook(argv):
        assert routing_gate._is_child_guarded_tool("owner_rules")
        assert routing_gate._is_child_guarded_tool("mcp__agent-switchboard__owner-rules")
        return 0

    monkeypatch.setattr(routing_gate, "CHILD_GUARD_SWITCHBOARD_SUFFIXES", routing_gate.CHILD_GUARD_SWITCHBOARD_SUFFIXES.copy())
    monkeypatch.setattr(routing_gate, "main", check_hook)
    monkeypatch.setattr(sys, "argv", ["agent-switchboard", "routing-hook"])
    assert agent_broker_entry.run() == 0


@pytest.mark.parametrize(("tool", "command"), [
    ("Bash", "agent-switchboard rules confirm 0123 --yes"),
    ("PowerShell", '& "C:\\synthetic dir\\agent-switchboard.exe" rules confirm --all-pending --yes'),
    ("PowerShell", "Set-Location x; agent-switchboard.exe rules supersede 0123 --text new"),
    ("Bash", "cat notes | agent-switchboard rules retire 0123 --yes"),
    ("PowerShell", 'cmd /c "agent-switchboard rules confirm 0123 --yes"'),
    ("PowerShell", "Start-Process agent-switchboard -ArgumentList 'rules','confirm','0123','--yes'"),
    ("PowerShell", "py -3.11 agent_broker_entry.py rules confirm 0123 --yes"),
    ("Bash", "python -m owner_rules retire 0123 --yes"),
    ("Bash", "python -c \"import owner_rules; owner_rules.main(['confirm', '0123', '--yes'])\""),
    ("PowerShell", "agent-switchboard.exe rules review"),
    ("Bash", "agent-switchboard rules reject abc --yes"),
    ("PowerShell", "python agent_broker_entry.py rules review"),
    ("PowerShell", "Start-Process agent-switchboard -ArgumentList 'rules','reject','0123','--yes'"),
    ("Bash", "python -m owner_rules review"),
    ("Bash", "python -c \"import owner_rules; owner_rules.review(None)\""),
    ("PowerShell", "Add-Content -Path synthetic\\rules\\rulebook.jsonl -Value '{}'"),
    ("Bash", "echo '{}' >> synthetic/rules/rulebook.jsonl"),
    ("PowerShell", "Copy-Item forged.jsonl synthetic\\rules\\rulebook.jsonl"),
])
def test_gate_denies_agent_self_approval_of_owner_rules(tool, command):
    assert routing_gate._owner_rules_self_approval(tool, {"command": command})
    decision = routing_gate.pre_tool_use({"tool_name": tool, "tool_input": {"command": command}})
    assert decision["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert "owner_rules tool (op=propose)" in decision["hookSpecificOutput"]["permissionDecisionReason"]


@pytest.mark.parametrize(("tool", "command"), [
    ("Bash", "agent-switchboard rules list --status pending"),
    ("PowerShell", "agent-switchboard rules show 0123"),
    ("PowerShell", "agent-switchboard rules import-memory synthetic-memory"),
    ("PowerShell", 'Select-String -Pattern "agent-switchboard rules confirm" notes.md'),
    ("Bash", "grep -n 'rules confirm' notes.md"),
    ("PowerShell", "Get-Content synthetic\\rules\\rulebook.jsonl 2>$null"),
    ("PowerShell", "Copy-Item synthetic\\rules\\rulebook.jsonl backup\\ -WhatIf"),
    ("PowerShell", "py -3.11 -m pytest tests/test_owner_rules.py -q -k confirm"),
])
def test_gate_allows_owner_rule_reads_and_mentions(tool, command):
    assert routing_gate._owner_rules_self_approval(tool, {"command": command}) is None


@pytest.mark.parametrize(("tool", "tool_input", "denied"), [
    ("Write", {"file_path": "C:\\synthetic\\.agent-broker\\rules\\rulebook.jsonl", "content": "{}"}, True),
    ("Edit", {"file_path": "/synthetic/.agent-broker/rules/rulebook.jsonl"}, True),
    ("apply_patch", {"input": "*** Begin Patch\n*** Update File: rules/rulebook.jsonl\n*** End Patch"}, True),
    ("Write", {"file_path": "C:\\synthetic\\docs\\rulebook-notes.md"}, False),
    ("Read", {"file_path": "C:\\synthetic\\.agent-broker\\rules\\rulebook.jsonl"}, False),
])
def test_gate_denies_agent_file_writes_to_the_rulebook(tool, tool_input, denied):
    assert bool(routing_gate._owner_rules_self_approval(tool, tool_input)) is denied


def test_owner_rule_review_applies_only_the_rules_displayed(paths, monkeypatch):
    home = paths.broker_home
    shown = rules.propose(home, "Show this pending fixture.")
    added = None

    def approve(prompt):
        nonlocal added
        added = rules.propose(home, "New pending fixture while review is open.")
        return "y"

    monkeypatch.setattr("builtins.input", approve)
    assert cli(monkeypatch, "confirm", "--all-pending") == 0
    assert rules.show(home, shown["id"])["rule"]["status"] == "active"
    assert rules.show(home, added["id"])["rule"]["status"] == "pending"


def test_concurrent_owner_rule_proposals_are_preserved(paths):
    with ThreadPoolExecutor(max_workers=8) as workers:
        proposals = list(workers.map(
            lambda index: rules.propose(paths.broker_home, f"Synthetic rule {index}."), range(24),
        ))
    assert {rule["id"] for rule in proposals} == {
        rule["id"] for rule in rules.list_rules(paths.broker_home, "pending")
    }


def test_setup_export_includes_owner_rulebook_and_scans_decoded_text(paths, tmp_path, monkeypatch):
    home = paths.broker_home
    loc = setup_sync.Locations(paths.home, home, home / setup_sync.REGISTRY, tmp_path / "checkout")
    rule = rules.propose(home, "Transfer this synthetic fixture.")
    assert cli(monkeypatch, "confirm", rule["id"], "--yes") == 0
    manifest = setup_sync._export_manifest(loc, False, [])
    _, files = setup_sync._validate_manifest(manifest)
    (record,) = [item for item in files if item["name"] == rules.RULEBOOK]
    assert record["text"] == (home / rules.RULEBOOK).read_bytes().decode("utf-8")
    restore = setup_sync.Locations(tmp_path / "restore-home", tmp_path / "restore-broker",
                                   tmp_path / "restore-broker" / setup_sync.REGISTRY, loc.checkout)
    changes, _ = setup_sync._plan(restore, manifest, [])
    (restored_rulebook,) = [change for change in changes if change.target == restore.broker / rules.RULEBOOK]
    assert restored_rulebook.after.content == record["text"]

    rules.propose(home, "Synthetic line.\nFIXTURE_SETTING=sample")
    with pytest.raises(setup_sync.SetupError, match=r"Possible secret in rules/rulebook.jsonl"):
        setup_sync._validate_manifest(setup_sync._export_manifest(loc, False, []))


def test_main_list_cp1252_stdout_encodes_arrow_cleanly(paths, monkeypatch):
    home = paths.broker_home
    arrow_text = "Route bounded work → Hydrogen first."
    rules.propose(home, arrow_text)
    raw = io.BytesIO()
    wrapper = io.TextIOWrapper(raw, encoding="cp1252")
    monkeypatch.setattr(sys, "stdout", wrapper)
    assert rules.main(["list", "--status", "pending"], home=home) == 0
    wrapper.flush()
    decoded = raw.getvalue().decode("cp1252")
    parsed = json.loads(decoded)
    assert isinstance(parsed, list)
    assert parsed[0]["text"] == arrow_text


def test_reject_pending_refuses_active_and_replays(paths, monkeypatch, capsys):
    home = paths.broker_home
    pending = rules.propose(home, "Reject this synthetic pending rule.")
    active = rules.propose(home, "Keep this synthetic active rule.")
    assert cli(monkeypatch, "confirm", active["id"], "--yes") == 0
    capsys.readouterr()

    # Interactive prompt declined keeps rule pending.
    monkeypatch.setattr("builtins.input", lambda _: "n")
    assert cli(monkeypatch, "reject", pending["id"]) == 1
    assert [r["id"] for r in rules.list_rules(home, "pending")] == [pending["id"]]

    # --yes rejects pending rule cleanly.
    assert cli(monkeypatch, "reject", pending["id"], "--yes") == 0
    assert rules.list_rules(home, "pending") == []
    all_by_id = {r["id"]: r for r in rules.list_rules(home, "all")}
    assert all_by_id[pending["id"]]["status"] == "rejected"
    assert all_by_id[pending["id"]]["actor"] == "owner"
    for block in refresh(paths).values():
        assert pending["text"] not in block
        assert active["text"] in block

    # Refuses active rule with exit code 2 and clear stderr message.
    before = (home / rules.RULEBOOK).read_bytes()
    capsys.readouterr()
    assert cli(monkeypatch, "reject", active["id"], "--yes") == 2
    assert "pending" in capsys.readouterr().err.lower()
    assert (home / rules.RULEBOOK).read_bytes() == before

    # Replay validation accepts rule.rejected.
    replayed, events = rules.replay((home / rules.RULEBOOK).read_text(encoding="utf-8"))
    assert replayed[pending["id"]]["status"] == "rejected"
    assert [e["event"] for e in events] == [
        "rule.proposed", "rule.proposed", "rule.confirmed", "rule.rejected",
    ]


def _make_prompt(answers):
    prompts = []
    it = iter(answers)

    def _ask(prompt):
        prompts.append(prompt)
        return next(it)

    return _ask, prompts


def test_review_all_confirms_every_pending_and_formats_lines(paths, tmp_path):
    home = paths.broker_home
    registry = home / "code-graph" / "projects.json"
    registry.parent.mkdir(parents=True)
    proj_dir = tmp_path / "proj"
    proj_dir.mkdir()
    registry.write_text(json.dumps({"demo": {"root": str(proj_dir), "out_dir": str(tmp_path / "idx")}}), encoding="utf-8")

    r1 = rules.propose(home, "First\n  line\tcollapsed.", host="codex", category="routing")
    long_text = "x" * 160
    r2 = rules.propose(home, long_text, host="claude", project="demo", category="output")
    ask, prompts = _make_prompt(["all", "y"])
    out = io.StringIO()
    assert rules.review(home, input_fn=ask, out=out, isatty=True) == 0
    lines = out.getvalue().splitlines()
    assert lines[0] == "  1. [routing/codex] First line collapsed."
    assert lines[1] == f"  2. [output/claude/demo] {'x' * 150}..."
    assert f"confirmed {r1['id'][:8]}" in lines
    assert f"confirmed {r2['id'][:8]}" in lines
    assert len(prompts) == 2
    assert prompts[0] == "Confirm which? (e.g. 1-5,7 | all | none): "
    assert prompts[1] == "Confirm 2, reject 0. Apply? [y/N]: "
    assert {r["id"] for r in rules.list_rules(home, "active")} == {r1["id"], r2["id"]}


def test_review_range_then_rest_confirms_and_rejects(paths):
    home = paths.broker_home
    created = [rules.propose(home, f"Rule {i}.") for i in range(4)]
    ask, prompts = _make_prompt(["1-2", "rest", "yes"])
    out = io.StringIO()
    assert rules.review(home, input_fn=ask, out=out, isatty=True) == 0
    assert prompts == [
        "Confirm which? (e.g. 1-5,7 | all | none): ",
        "Reject which of the others? (e.g. 8,9 | rest | none): ",
        "Confirm 2, reject 2. Apply? [y/N]: ",
    ]
    all_by_id = {r["id"]: r for r in rules.list_rules(home, "all")}
    assert all_by_id[created[0]["id"]]["status"] == "active"
    assert all_by_id[created[1]["id"]]["status"] == "active"
    assert all_by_id[created[2]["id"]]["status"] == "rejected"
    assert all_by_id[created[3]["id"]]["status"] == "rejected"
    output = out.getvalue().splitlines()
    assert f"confirmed {created[0]['id'][:8]}" in output
    assert f"confirmed {created[1]['id'][:8]}" in output
    assert f"rejected {created[2]['id'][:8]}" in output
    assert f"rejected {created[3]['id'][:8]}" in output


def test_review_decline_apply_changes_nothing(paths):
    home = paths.broker_home
    r1 = rules.propose(home, "Stay pending one.")
    r2 = rules.propose(home, "Stay pending two.")
    before = (home / rules.RULEBOOK).read_bytes()
    ask, _ = _make_prompt(["1", "2", "n"])
    out = io.StringIO()
    assert rules.review(home, input_fn=ask, out=out, isatty=True) == 1
    assert (home / rules.RULEBOOK).read_bytes() == before
    assert {r["id"] for r in rules.list_rules(home, "pending")} == {r1["id"], r2["id"]}


def test_review_non_tty_and_child_refusal(paths, monkeypatch, capsys):
    home = paths.broker_home
    rules.propose(home, "Pending rule.")
    assert rules.review(home, input_fn=lambda _: "all", isatty=False) == 2
    assert capsys.readouterr().err.strip() == "rules review needs an interactive terminal"

    monkeypatch.setenv("AGENT_BROKER_CHILD", "1")
    assert cli(monkeypatch, "review") == 1
    assert "unavailable" in capsys.readouterr().err.lower()


def test_review_invalid_selection_reprompts_and_aborts_after_three(paths):
    home = paths.broker_home
    created = [rules.propose(home, f"Pending {i}.") for i in range(3)]
    ask, prompts = _make_prompt(["9", "1, 3", "none", "y"])
    out = io.StringIO()
    assert rules.review(home, input_fn=ask, out=out, isatty=True) == 0
    assert len(prompts) == 4
    all_by_id = {r["id"]: r for r in rules.list_rules(home, "all")}
    assert all_by_id[created[0]["id"]]["status"] == "active"
    assert all_by_id[created[1]["id"]]["status"] == "pending"
    assert all_by_id[created[2]["id"]]["status"] == "active"

    before = (home / rules.RULEBOOK).read_bytes()
    bad_ask, bad_prompts = _make_prompt(["9", "0", "4-5", "bad"])
    assert rules.review(home, input_fn=bad_ask, out=io.StringIO(), isatty=True) == 1
    assert len(bad_prompts) == 4
    assert (home / rules.RULEBOOK).read_bytes() == before


@pytest.mark.parametrize("tool_name", [
    "mcp__agent-switchboard__owner_rules",
    "mcp__agent_switchboard__owner_rules",
    "mcp__agent-switchboard__owner-rules",
    "owner_rules",
    "owner-rules",
])
@pytest.mark.parametrize("op", ["propose", "list", "show"])
def test_gate_exempts_owner_rules_mcp_from_direct_labour(tool_name, op):
    assert routing_gate._direct_labour_category(tool_name, {"op": op}) is None
