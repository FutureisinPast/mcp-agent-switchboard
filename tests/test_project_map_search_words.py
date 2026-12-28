"""Word-based project_map search, unregistered-project guard, register_project note, brief cache."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

import agent_broker_mcp as broker
import project_map as pm
import project_map_index as pmi
import project_map_events as pme
import project_notes
import project_resolver

PROJECT = "synth-words"
TITLE_PHOTOS = "Photo archive, free, offline copy: official Quillstone (HF API)"


@pytest.fixture(autouse=True)
def _home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "search-words-home"
    home.mkdir()
    monkeypatch.setenv("AGENT_BROKER_HOME", str(home))
    monkeypatch.delenv("AGENT_BROKER_CODE_GRAPH_HOME", raising=False)
    monkeypatch.delenv("AGENT_BROKER_CODE_GRAPH_PROJECTS", raising=False)
    pme._WRITERS_CACHE.clear()
    project_resolver.clear_cache()
    return home


def _add(home: Path, title: str, text: str = "", project: str = PROJECT) -> None:
    out = pm.open_issue(project=project, title=title, text=text, home=home)
    assert out.get("issue_id"), out


def _titles(res: dict) -> list[str]:
    return [item["title"] for item in res["results"]]


def _seed(home: Path) -> None:
    _add(home, TITLE_PHOTOS)
    _add(home, "Cache refresh timing", "refresh the exporter cache nightly")
    _add(home, "Exporter notes", "history of the exporter")


def test_ac1_multi_word_queries_find_the_item(_home: Path):
    _seed(_home)
    for query in (
        "hugging face quillstone tradewind photo archive",
        "hugging face",
        "huggingface quillstone",
    ):
        res = pm.search(PROJECT, query, home=_home)
        assert TITLE_PHOTOS in _titles(res), (query, res)
        assert res["count"] >= 1
    assert pm.search(PROJECT, "quillstone", home=_home)["match"] == "phrase"


def test_ac2_single_word_and_phrase_unchanged(_home: Path):
    _seed(_home)
    single = pm.search(PROJECT, "quillstone", home=_home)
    assert _titles(single) == [TITLE_PHOTOS]
    assert single["match"] == "phrase"
    exact = pm.search(PROJECT, "exporter cache", home=_home)
    today = [n["label"] for n in pmi.search_with_events(PROJECT, "exporter cache", home=_home)]
    assert today == ["Cache refresh timing"]
    assert _titles(exact)[: len(today)] == today  # today's hits keep rank one
    assert exact["match"] == "phrase"
    assert set(single["results"][0]) <= set(
        __import__("project_atlas_memory").ALLOWED_ITEM_FIELDS
    )


def test_ac3_ranking_phrase_then_all_then_some_without_duplicates(_home: Path):
    _add(_home, "alpha beta gamma delta", "")  # phrase hit for "alpha beta"
    _add(_home, "beta only with delta", "alpha appears here too")  # all words, not adjacent phrase
    _add(_home, "alpha lonely", "")  # some words (1 of 2)
    res = pm.search(PROJECT, "alpha beta", home=_home)
    titles = _titles(res)
    assert len(titles) == len(set(titles))
    assert titles[0] == "alpha beta gamma delta"
    assert titles.index("beta only with delta") < titles.index("alpha lonely")
    assert res["match"] == "phrase"

    three = pm.search(PROJECT, "alpha beta zzzz", home=_home)
    assert "alpha lonely" not in _titles(three)  # one matched word of three is too few
    assert "beta only with delta" in _titles(three)  # two matched words are enough


def test_some_words_best_first_and_match_label(_home: Path):
    _add(_home, "one two", "")
    _add(_home, "one two three", "")
    _add(_home, "four", "")
    res = pm.search(PROJECT, "one two three four", home=_home)
    assert _titles(res) == ["one two three", "one two"]
    assert res["match"] == "some_words"
    allw = pm.search(PROJECT, "four one two three", home=_home)
    assert allw["count"] == 2


def test_stopwords_and_single_letters_are_ignored(_home: Path):
    _add(_home, "Exporter retry policy", "")
    res = pm.search(PROJECT, "the retry of a policy", home=_home)
    assert _titles(res) == ["Exporter retry policy"]
    assert res["match"] in {"phrase", "all_words"}


def test_ac4_no_match_has_hint(_home: Path):
    _seed(_home)
    res = pm.search(PROJECT, "nothing matches zzqq", home=_home)
    assert res["count"] == 0
    assert res["match"] == "none"
    assert res["hint"] == "no match; try one distinctive word"
    empty_home_res = pm.search("synth-empty", "anything here", home=_home)
    assert empty_home_res["count"] == 0
    assert empty_home_res["match"] == "none"
    assert "hint" in empty_home_res


def test_limit_caps_the_ranked_list(_home: Path):
    for i in range(4):
        _add(_home, f"alpha item {i}", "")
    for i in range(4):
        _add(_home, f"beta item {i}", "")
    res = pm.search(PROJECT, "alpha beta", limit=5, home=_home)
    assert res["count"] == 5
    assert len({item["id"] for item in res["results"]}) == 5


def test_common_two_letter_initials_do_not_match(_home: Path):
    _add(_home, "Notes of the day", "a list of things in the index")  # holds "of" and "in" only
    _add(_home, "Account setup as admin", "")  # holds "as" only
    res = pm.search(PROJECT, "order fill", home=_home)
    assert res["count"] == 0 and res["match"] == "none"
    res = pm.search(PROJECT, "index name", home=_home)
    assert res["match"] == "some_words"
    res = pm.search(PROJECT, "account setup", home=_home)
    assert _titles(res)[0] == "Account setup as admin"


def test_hugging_face_still_matches_hf_initials(_home: Path):
    _add(_home, "Photos via HF API", "")
    res = pm.search(PROJECT, "hugging face", home=_home)
    assert _titles(res) == ["Photos via HF API"]
    assert res["match"] == "all_words"


# ---- BUG 2: unregistered projects ---------------------------------------------------------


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
    return json.loads(result["content"][0]["text"])


def _write_registry(home: Path, tmp_path: Path, entries: dict) -> Path:
    reg_dir = home / "code-graph"
    reg_dir.mkdir(parents=True, exist_ok=True)
    path = reg_dir / "projects.json"
    payload = {}
    for pid, extra in entries.items():
        root = tmp_path / "roots" / pid
        root.mkdir(parents=True, exist_ok=True)
        payload[pid] = {"root": str(root), "out_dir": str(root / "out"), **extra}
    path.write_text(json.dumps(payload), encoding="utf-8")
    project_resolver.clear_cache()
    return path


@pytest.mark.parametrize("op", ["brief", "search", "why", "relate", "timeline", "health"])
def test_ac5_unregistered_read_ops_error(op: str, _home: Path, tmp_path: Path):
    _write_registry(_home, tmp_path, {"known-proj": {"aliases": ["kp"]}})
    args = {"op": op, "project": "no-such-proj", "query": "x", "issue_id": "i-1"}
    out = _call(**args)
    assert out["ok"] is False
    assert out["error"] == "unregistered"
    assert out["project"] == "no-such-proj"
    assert out["registered"] == ["known-proj"]
    assert out["hint"] == "use a registered project id"


def test_ac5_no_registry_file_keeps_old_behaviour(_home: Path):
    out = _call(op="search", project="no-such-proj", query="anything")
    assert out["ok"] is True
    assert out["count"] == 0


def test_ac5_unreadable_registry_keeps_old_behaviour(_home: Path):
    reg_dir = _home / "code-graph"
    reg_dir.mkdir(parents=True)
    (reg_dir / "projects.json").write_text("{not json", encoding="utf-8")
    out = _call(op="brief", project="no-such-proj")
    assert out["ok"] is True


def test_ac5_alias_resolves_to_canonical_id(_home: Path, tmp_path: Path):
    _write_registry(_home, tmp_path, {"known-proj": {"aliases": ["kp-alias"]}})
    _add(_home, "Alias target item", "", project="known-proj")
    out = _call(op="search", project="kp-alias", query="alias target")
    assert out["ok"] is True
    assert out["project"] == "known-proj"
    assert _titles(out) == ["Alias target item"]


def test_ac5_registered_but_empty_is_not_an_error(_home: Path, tmp_path: Path):
    _write_registry(_home, tmp_path, {"known-proj": {}})
    out = _call(op="search", project="known-proj", query="anything")
    assert out["ok"] is True
    assert out["count"] == 0
    assert out["match"] == "none"


def test_ac5_unregistered_name_with_stored_map_is_served(_home: Path, tmp_path: Path):
    _write_registry(_home, tmp_path, {"known-proj": {}})
    _add(_home, "Stored only item", "", project="stored-only")
    out = _call(op="search", project="stored-only", query="stored only")
    assert out["ok"] is True
    assert _titles(out) == ["Stored only item"]


def test_ac5_write_ops_for_unregistered_projects_unchanged(_home: Path, tmp_path: Path):
    _write_registry(_home, tmp_path, {"known-proj": {}})
    out = _call(op="declare_area", project="fresh-proj", name="core", path_globs=["src/*.py"])
    assert out["ok"] is True


# ---- BUG 3: register_project ---------------------------------------------------------------


def test_ac6_register_project_reports_brief_and_map(_home: Path, tmp_path: Path):
    known = _write_registry(_home, tmp_path, {"known-proj": {"aliases": ["kp-alias"]}})
    assert known.is_file()
    other_root = tmp_path / "elsewhere"
    other_root.mkdir()
    res = broker.register_project("fresh-name", str(other_root))
    assert res["status"] == "registered"
    assert res["brief_and_map"] is False
    assert res["note"].startswith("Saved for routing only.")
    assert "known-proj" in res["note"]

    by_alias = broker.register_project("kp-alias", str(other_root))
    assert by_alias["brief_and_map"] is True
    assert "note" not in by_alias

    inside = tmp_path / "roots" / "known-proj"
    by_root = broker.register_project("something-else", str(inside))
    assert by_root["brief_and_map"] is True


# ---- BUG 4: brief cache follows registry changes ----------------------------------------


def test_ac7_brief_cache_rebuilt_when_registry_entry_changes(_home: Path, tmp_path: Path):
    _write_registry(_home, tmp_path, {"known-proj": {}})
    first = broker.project_brief("get", project="known-proj")
    assert "Aliases: none" in first["brief"]
    assert "Start:" not in first["first_touch"]

    _write_registry(
        _home,
        tmp_path,
        {"known-proj": {"aliases": ["kp-alias"], "start_here": "read the newest handoff"}},
    )
    second = broker.project_brief("get", project="known-proj")
    assert "Aliases: kp-alias" in second["brief"]
    assert "read the newest handoff" in second["brief"]
    assert "Start: read the newest handoff." in second["first_touch"]
    assert project_notes.read_cached_first_touch("known-proj") == second["first_touch"]


def test_ac7_add_note_keeps_registry_fields_in_cache(_home: Path, tmp_path: Path):
    _write_registry(_home, tmp_path, {"known-proj": {"aliases": ["kp-alias"]}})
    project_notes.add_note("known-proj", "decision", "Use the shared exporter", author="owner")
    assert "Aliases: kp-alias" in project_notes.read_cached_full("known-proj")


def test_ac7_legacy_cache_without_signature_is_rebuilt_for_registered_projects(
    _home: Path, tmp_path: Path
):
    _write_registry(_home, tmp_path, {"known-proj": {"aliases": ["kp-alias"]}})
    pdir = _home / "projects" / "known-proj"
    pdir.mkdir(parents=True)
    (pdir / "brief.json").write_text(
        json.dumps({"first_touch": "old", "full": "# old\n- Aliases: none", "built_at": "x"}),
        encoding="utf-8",
    )
    assert project_notes.read_cached_full("known-proj") is None
    got = broker.project_brief("get", project="known-proj")
    assert "Aliases: kp-alias" in got["brief"]


def test_ac7_unregistered_cache_is_served_as_before(_home: Path):
    project_notes.write_cache("loose-proj", entry={"aliases": ["x-alias"]})
    assert "Aliases: x-alias" in project_notes.read_cached_full("loose-proj")


def test_ac7_overlong_start_here_gets_a_warning(_home: Path, tmp_path: Path):
    _write_registry(_home, tmp_path, {"known-proj": {"start_here": "s" * 200}})
    got = broker.project_brief("get", project="known-proj")
    assert "No start guide recorded." in got["brief"]
    assert "200 characters" in got["warning"]
