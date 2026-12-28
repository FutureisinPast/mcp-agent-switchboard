"""Tests for model_releases."""

from __future__ import annotations

import copy
import json
import threading
from datetime import datetime, timezone

import pytest

import model_releases as mr
from owner_settings import default_settings


def _slot_settings(slot: dict, *, path: str = "labour") -> dict:
    s = default_settings()
    if path == "labour":
        s["labour_mix"]["hosts"]["claude"] = [slot]
    elif path == "review":
        s["review_mix"]["hosts"]["codex"] = [slot]
    elif path == "verdict":
        s["decision"]["bounded"]["verdicts"] = [slot]
    elif path == "evaluator":
        s["decision"]["architecture"]["evaluators"] = [slot]
    return s


def test_parse_codex() -> None:
    assert mr.parse("codex", "gpt-6.3-astra") == mr.Release(
        "codex", "astra", (6, 3), "gpt-6.3-astra"
    )
    assert mr.parse("CODEX", "  GPT-5.4-Mini ") == mr.Release(
        "codex", "mini", (5, 4), "gpt-5.4-mini"
    )
    assert mr.parse("codex", "gpt-5.3-codex-mini") == mr.Release(
        "codex", "codex-mini", (5, 3), "gpt-5.3-codex-mini"
    )
    assert mr.parse("codex", "gpt-5.5") == mr.Release(
        "codex", "gpt", (5, 5), "gpt-5.5"
    )

    r60 = mr.parse("codex", "gpt-6.0-astra")
    r6 = mr.parse("codex", "gpt-6-astra")
    assert r60 is not None and r6 is not None
    assert r60.version == (6,) == r6.version
    assert r60.model_id == "gpt-6.0-astra"
    assert mr.parse("codex", "gpt-5.0.2-sol").version == (5, 0, 2)  # type: ignore[union-attr]

    for bad in ("gpt-reserve", "codex-auto-review", "astra", "gpt-5-2026", ""):
        assert mr.parse("codex", bad) is None


def test_parse_claude() -> None:
    assert mr.parse("claude", "claude-opus-5-5") == mr.Release(
        "claude", "opus", (5, 5), "claude-opus-5-5"
    )
    assert mr.parse("claude", "claude-sonnet-5") == mr.Release(
        "claude", "sonnet", (5,), "claude-sonnet-5"
    )
    assert mr.parse("claude", "claude-haiku-4-5-20251001") == mr.Release(
        "claude", "haiku", (4, 5), "claude-haiku-4-5-20251001"
    )
    assert mr.parse("Claude", "  CLAUDE-OPUS-5-5[1M] ") == mr.Release(
        "claude", "opus", (5, 5), "claude-opus-5-5"
    )
    assert mr.parse("claude", "claude-haiku-4-5-20251001[1m]") == mr.Release(
        "claude", "haiku", (4, 5), "claude-haiku-4-5-20251001"
    )
    assert mr.parse("claude", "claude-opus-5-20251001") == mr.Release(
        "claude", "opus", (5,), "claude-opus-5-20251001"
    )
    assert mr.parse("claude", "claude-opus-5-0") == mr.Release(
        "claude", "opus", (5,), "claude-opus-5-0"
    )

    for bad in ("opus", "claude-3-5-sonnet-20241022", "claude-opus-100", "claude-opus-5-5-123"):
        assert mr.parse("claude", bad) is None


def test_parse_antigravity_and_effort_suffixes() -> None:
    for effort in ("minimal", "low", "medium", "high", "xhigh", "max"):
        assert mr.parse("antigravity", f"gemini-4-hydrogen-{effort}") == mr.Release(
            "antigravity", "hydrogen", (4,), "gemini-4-hydrogen"
        )
    assert mr.parse("antigravity", "gemini-4.0-hydrogen-xhigh") == mr.Release(
        "antigravity", "hydrogen", (4,), "gemini-4.0-hydrogen"
    )
    assert mr.parse("antigravity", "gemini-3.5-neon") == mr.Release(
        "antigravity", "neon", (3, 5), "gemini-3.5-neon"
    )
    assert mr.parse("antigravity", "claude-sonnet-4-5") == mr.Release(
        "antigravity", "claude-sonnet", (4, 5), "claude-sonnet-4-5"
    )
    assert mr.parse("antigravity", "claude-sonnet-4-5-thinking") == mr.Release(
        "antigravity", "claude-sonnet-thinking", (4, 5), "claude-sonnet-4-5-thinking"
    )

    for bad in (
        "hydrogen",
        "gemini-4-hydrogen-bogus",
        "claude-sonnet-4",
        "claude-opus-5-5[1m]",
        "gpt-6.3-astra",
    ):
        assert mr.parse("antigravity", bad) is None

    assert mr.parse("unknown", "gpt-6.3-astra") is None
    assert mr.parse("codex", None) is None  # type: ignore[arg-type]


def test_is_family_word() -> None:
    assert mr.is_family_word("codex", "astra") is True
    assert mr.is_family_word("claude", "  Opus ") is True
    assert mr.is_family_word("antigravity", "hydrogen") is True
    assert mr.is_family_word("codex", "gpt") is True
    assert mr.is_family_word("codex", "v2") is True

    for non_family in (
        "gpt-6.3-astra",
        "gpt-reserve",
        "claude-sonnet-thinking",
        "two words",
        "123",
        "",
    ):
        assert mr.is_family_word("codex", non_family) is False
    assert mr.is_family_word("codex", None) is False  # type: ignore[arg-type]


def test_load_releases_missing_corrupt_and_home_none(tmp_path, monkeypatch) -> None:
    assert mr.RELEASES_FILE == "model-releases.json"
    assert mr.load_releases(tmp_path) == {"schema": 1, "vendors": {}}

    store_file = tmp_path / mr.RELEASES_FILE
    store_file.write_text("{bad json", encoding="utf-8")
    assert mr.load_releases(tmp_path) == {"schema": 1, "vendors": {}}

    for wrong in (
        [],
        {"schema": 2, "vendors": {}},
        {"schema": True, "vendors": {}},
        {"schema": 1, "vendors": []},
        {"schema": 1, "vendors": {"codex": "bad"}},
    ):
        store_file.write_text(json.dumps(wrong), encoding="utf-8")
        assert mr.load_releases(tmp_path) == {"schema": 1, "vendors": {}}

    store_file.unlink()
    store_file.mkdir()
    assert mr.load_releases(tmp_path) == {"schema": 1, "vendors": {}}

    home_two = tmp_path / "home2"
    home_two.mkdir()
    monkeypatch.setenv("AGENT_BROKER_HOME", str(home_two))
    expected = {"schema": 1, "vendors": {"codex": {"astra": {"newest": "gpt-6.3-astra"}}}}
    (home_two / mr.RELEASES_FILE).write_text(json.dumps(expected), encoding="utf-8")
    assert mr.load_releases(None) == expected


def test_record_live_monotonic_and_noop_rules(tmp_path, monkeypatch) -> None:
    # Empty or unparseable list changes nothing and creates no file.
    assert mr.record_live(tmp_path, "codex", []) == {"schema": 1, "vendors": {}}
    assert mr.record_live(tmp_path, "codex", ["astra", "gpt-reserve"]) == {
        "schema": 1,
        "vendors": {},
    }
    assert not (tmp_path / mr.RELEASES_FILE).exists()

    fixed_now = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)
    res = mr.record_live(
        tmp_path,
        "codex",
        ["gpt-6.1-astra", "gpt-6.3-astra", "gpt-6.2-astra", "gpt-6.2-sol"],
        source="cli",
        now=fixed_now,
    )
    assert res["vendors"]["codex"]["astra"] == {
        "newest": "gpt-6.3-astra",
        "seen_at": fixed_now.isoformat(),
        "source": "cli",
    }
    assert res["vendors"]["codex"]["sol"]["newest"] == "gpt-6.2-sol"
    assert mr.load_releases(tmp_path) == res
    assert not (tmp_path / ".model-releases.lock").exists()

    # Stale older or equal list must never lower stored newest or rewrite file.
    write_calls = 0
    real_write = mr.atomic_write_text

    def counting_write(path, content, encoding="utf-8"):
        nonlocal write_calls
        write_calls += 1
        return real_write(path, content, encoding=encoding)

    monkeypatch.setattr(mr, "atomic_write_text", counting_write)
    res2 = mr.record_live(
        tmp_path,
        "codex",
        ["gpt-6.0-astra", "gpt-6.3-astra"],
        source="stale",
        now="2026-12-02T00:00:00+00:00",
    )
    assert write_calls == 0
    assert res2["vendors"]["codex"]["astra"]["newest"] == "gpt-6.3-astra"
    assert res2["vendors"]["codex"]["astra"]["source"] == "cli"

    # Verify FileLock is called with .model-releases.lock in home when advancing
    seen_locks: list[str] = []
    real_lock = mr.FileLock

    def tracking_lock(path, *args, **kwargs):
        seen_locks.append(str(path))
        return real_lock(path, *args, **kwargs)

    monkeypatch.setattr(mr, "FileLock", tracking_lock)
    mr.record_live(tmp_path, "codex", ["gpt-6.4-astra"], source="cli2", now=1700000000)
    assert seen_locks == [str(tmp_path / ".model-releases.lock")]


def test_record_live_oserror_does_not_raise(tmp_path, monkeypatch) -> None:
    mr.record_live(tmp_path, "claude", ["claude-opus-5-6"], source="seed", now="t0")

    def fail_write(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(mr, "atomic_write_text", fail_write)
    merged = mr.record_live(tmp_path, "codex", ["gpt-6.3-astra"], source="live", now="t1")
    assert merged["vendors"]["claude"]["opus"]["newest"] == "claude-opus-5-6"
    assert merged["vendors"]["codex"]["astra"]["newest"] == "gpt-6.3-astra"

    # Unwritable home (a regular file instead of a directory) also returns in-memory result.
    bad_home = tmp_path / "file_home"
    bad_home.write_text("occupied", encoding="utf-8")
    merged2 = mr.record_live(bad_home, "codex", ["gpt-6.3-astra"], source="live", now="t2")
    assert merged2["vendors"]["codex"]["astra"]["newest"] == "gpt-6.3-astra"


def test_record_live_concurrent_threads_keep_highest(tmp_path) -> None:
    for i in range(5):
        home = tmp_path / f"run_{i}"
        barrier = threading.Barrier(2)
        results: list[dict] = []

        def worker(ids: list[str]) -> None:
            barrier.wait()
            results.append(mr.record_live(home, "codex", ids, source="thread"))

        t_low = threading.Thread(target=worker, args=(["gpt-6.1-astra"],))
        t_high = threading.Thread(target=worker, args=(["gpt-6.3-astra"],))
        t_low.start()
        t_high.start()
        t_low.join()
        t_high.join()

        assert len(results) == 2
        stored = mr.load_releases(home)
        assert mr.head(stored, "codex", "astra") == mr.Release(
            "codex", "astra", (6, 3), "gpt-6.3-astra"
        )


def test_head_handles_garbage() -> None:
    releases = {
        "schema": 1,
        "vendors": {
            "codex": {
                "astra": {"newest": "gpt-6.3-astra"},
                "sol": {"newest": "gpt-6.3-astra"},  # wrong family under sol
                "luna": {"newest": "garbage"},
                "mini": "not-a-dict",
            }
        },
    }
    assert mr.head(releases, "codex", "astra") == mr.Release(
        "codex", "astra", (6, 3), "gpt-6.3-astra"
    )
    assert mr.head(releases, "codex", "sol") is None
    assert mr.head(releases, "codex", "luna") is None
    assert mr.head(releases, "codex", "mini") is None
    assert mr.head(releases, "codex", "missing") is None
    assert mr.head(None, "codex", "astra") is None


def test_resolve_and_full_claude_opus_story(tmp_path) -> None:
    # Unparseable & family words
    releases = mr.load_releases(tmp_path)
    assert mr.resolve("claude", "opus", None, releases) == mr.Resolution(
        "opus", floating=True, expired=False
    )
    assert mr.resolve("codex", "gpt-reserve", None, releases) == mr.Resolution(
        "gpt-reserve", floating=False, expired=False
    )

    # Missing head keeps the pin
    assert mr.resolve("claude", "claude-opus-5-5", None, releases) == mr.Resolution(
        "claude-opus-5-5", floating=False, expired=False
    )

    # Full owner story for claude opus:
    # 1) floating -> 5.6 released -> still floating
    releases = mr.record_live(tmp_path, "claude", ["claude-opus-5-6"])
    assert mr.resolve("claude", "opus", None, releases) == mr.Resolution(
        "opus", floating=True, expired=False
    )

    # 2) owner pins 5.5 (stamped over 5.6) -> pin holds
    old = _slot_settings({"id": "opus", "agent": "claude", "model": "opus"})
    new_55 = _slot_settings({"id": "opus", "agent": "claude", "model": "claude-opus-5-5"})
    saved_55 = mr.stamp_pins(new_55, old, releases)
    pin_slot = saved_55["labour_mix"]["hosts"]["claude"][0]  # type: ignore[index]
    assert pin_slot["pinned_over"] == "claude-opus-5-6"
    assert mr.resolve("claude", pin_slot["model"], pin_slot["pinned_over"], releases) == (
        mr.Resolution("claude-opus-5-5", floating=False, expired=False)
    )

    # 3) 5.7 released -> pin expires back to newest ('opus')
    releases = mr.record_live(tmp_path, "claude", ["claude-opus-5-7"])
    assert mr.resolve("claude", pin_slot["model"], pin_slot["pinned_over"], releases) == (
        mr.Resolution("opus", floating=True, expired=True)
    )
    eff = mr.effective_settings(saved_55, releases)
    eff_slot = eff["labour_mix"]["hosts"]["claude"][0]  # type: ignore[index]
    assert eff_slot["model"] == "opus"
    assert "pinned_over" not in eff_slot

    # 4) owner pins 5.6 (stamped over 5.7) -> pin holds
    new_56 = _slot_settings({"id": "opus", "agent": "claude", "model": "claude-opus-5-6"})
    saved_56 = mr.stamp_pins(new_56, saved_55, releases)
    pin_slot_56 = saved_56["labour_mix"]["hosts"]["claude"][0]  # type: ignore[index]
    assert pin_slot_56["pinned_over"] == "claude-opus-5-7"
    assert mr.resolve("claude", pin_slot_56["model"], pin_slot_56["pinned_over"], releases) == (
        mr.Resolution("claude-opus-5-6", floating=False, expired=False)
    )


def test_different_family_release_never_expires_other_pins(tmp_path) -> None:
    releases = mr.record_live(
        tmp_path, "codex", ["gpt-6.3-astra", "gpt-6.2-sol", "gpt-6.2-terra"]
    )
    assert mr.resolve("codex", "gpt-6.2-sol", "gpt-6.2-sol", releases) == mr.Resolution(
        "gpt-6.2-sol", floating=False, expired=False
    )
    assert mr.resolve("codex", "gpt-6.2-terra", "gpt-6.2-terra", releases) == mr.Resolution(
        "gpt-6.2-terra", floating=False, expired=False
    )
    # Different-family pinned_over is ignored; baseline stays own version
    assert mr.resolve("codex", "gpt-6.2-astra", "gpt-6.9-sol", releases) == mr.Resolution(
        "astra", floating=True, expired=True
    )


def test_expired_multi_word_family_moves_to_newest_exact_id(tmp_path) -> None:
    releases = mr.record_live(tmp_path, "antigravity", ["claude-opus-5-6-thinking"])
    assert mr.resolve(
        "antigravity", "claude-opus-4-6-thinking", None, releases
    ) == mr.Resolution("claude-opus-5-6-thinking", floating=False, expired=True)


def test_iter_slots_and_effective_settings_no_mutation(tmp_path) -> None:
    malformed = {
        "labour_mix": {"hosts": {"claude": ["bad", {"id": "a", "agent": "native"}], "codex": "bad"}},
        "review_mix": "bad",
        "decision": {
            "bounded": {"evaluators": [{"id": "auto", "agent": "auto"}], "verdicts": [{"id": "v", "agent": "codex", "model": "astra"}]},
            "architecture": "bad",
        },
    }
    found = list(mr.iter_slots(malformed))
    assert [(p, s["id"]) for p, s in found] == [
        (("labour_mix", "claude"), "a"),
        (("decision", "bounded", "evaluators"), "auto"),
        (("decision", "bounded", "verdicts"), "v"),
    ]
    assert list(mr.iter_slots(None)) == []

    assert mr.effective_settings(None, None) is None

    releases = mr.record_live(tmp_path, "codex", ["gpt-6.3-astra", "gpt-6.2-sol"])
    settings = default_settings()
    settings["labour_mix"]["hosts"]["claude"].append(
        {
            "id": "expired-astra",
            "agent": "codex",
            "model": "gpt-6.2-astra",
            "pinned_over": "gpt-6.2-astra",
            "percent": 0,
        }
    )
    settings["decision"]["bounded"]["verdicts"] = [
        {
            "id": "active-sol",
            "agent": "codex",
            "model": "gpt-6.2-sol",
            "pinned_over": "gpt-6.2-sol",
            "percent": 100,
        }
    ]
    snapshot = copy.deepcopy(settings)
    eff = mr.effective_settings(settings, releases)
    assert settings == snapshot  # input not mutated
    assert eff is not None
    expired_slot = eff["labour_mix"]["hosts"]["claude"][-1]
    assert expired_slot["model"] == "astra"
    assert "pinned_over" not in expired_slot
    active_slot = eff["decision"]["bounded"]["verdicts"][0]
    assert active_slot["model"] == "gpt-6.2-sol"
    assert active_slot["pinned_over"] == "gpt-6.2-sol"


def test_repin_after_expiry_and_unrelated_save_baseline(tmp_path) -> None:
    assert mr.stamp_pins(None, None, None) is None

    # First pin 6.2 when 6.2 is newest -> pinned_over = 6.2
    rel_62 = mr.record_live(tmp_path, "codex", ["gpt-6.2-astra"])
    old_saved = mr.stamp_pins(
        _slot_settings(
            {
                "id": "astra",
                "agent": "codex",
                "model": "gpt-6.2-astra",
                "pinned_over": "gpt-9.9-astra",  # client-sent pinned_over ignored
            },
            path="verdict",
        ),
        None,
        rel_62,
    )
    assert old_saved is not None
    assert old_saved["decision"]["bounded"]["verdicts"][0]["pinned_over"] == "gpt-6.2-astra"

    # Unrelated save while pin is active (suppose 6.2 was pinned over 6.3 when 6.3 was head)
    rel_63 = mr.record_live(tmp_path, "codex", ["gpt-6.3-astra"])
    active_over_63 = _slot_settings(
        {
            "id": "astra",
            "agent": "codex",
            "model": "gpt-6.2-astra",
            "pinned_over": "gpt-6.3-astra",
        },
        path="verdict",
    )
    unrelated_new = copy.deepcopy(active_over_63)
    unrelated_new["labour_mix"]["hosts"]["claude"][0]["percent"] = 80
    unrelated_new["labour_mix"]["hosts"]["claude"][2]["percent"] = 10
    unrelated_new["decision"]["bounded"]["verdicts"][0]["pinned_over"] = "gpt-6.2-astra"
    old_snap = copy.deepcopy(active_over_63)
    new_snap = copy.deepcopy(unrelated_new)

    kept = mr.stamp_pins(unrelated_new, active_over_63, rel_63)
    assert active_over_63 == old_snap
    assert unrelated_new == new_snap
    assert kept is not None
    assert kept["decision"]["bounded"]["verdicts"][0]["pinned_over"] == "gpt-6.3-astra"

    # Also verify unrelated save keeps baseline when releases head is missing
    kept_missing_head = mr.stamp_pins(unrelated_new, active_over_63, {"schema": 1, "vendors": {}})
    assert (
        kept_missing_head["decision"]["bounded"]["verdicts"][0]["pinned_over"] == "gpt-6.3-astra"
    )

    # Now 6.4 is released so the 6.2-over-6.3 pin is EXPIRED.
    # Re-pinning 6.2 must stamp current newest (6.4), not the earlier 6.3 baseline.
    rel_64 = mr.record_live(tmp_path, "codex", ["gpt-6.4-astra"])
    repin_req = _slot_settings(
        {"id": "astra", "agent": "codex", "model": "GPT-6.2-ASTRA"},
        path="verdict",
    )
    repinned = mr.stamp_pins(repin_req, active_over_63, rel_64)
    assert repinned is not None
    repinned_slot = repinned["decision"]["bounded"]["verdicts"][0]
    assert repinned_slot["pinned_over"] == "gpt-6.4-astra"
    assert mr.resolve("codex", repinned_slot["model"], repinned_slot["pinned_over"], rel_64) == (
        mr.Resolution("GPT-6.2-ASTRA", floating=False, expired=False)
    )

    # Family word or unparseable model removes any client-sent pinned_over; native/auto/off ignored
    cleanup_req = default_settings()
    cleanup_req["decision"]["bounded"]["verdicts"] = [
        {"id": "astra", "agent": "codex", "model": "astra", "pinned_over": "gpt-6.4-astra"}
    ]
    cleanup_req["labour_mix"]["hosts"]["claude"][1]["pinned_over"] = "keep-native"
    cleaned = mr.stamp_pins(cleanup_req, None, rel_64)
    assert cleaned is not None
    assert "pinned_over" not in cleaned["decision"]["bounded"]["verdicts"][0]
    assert cleaned["labour_mix"]["hosts"]["claude"][1]["pinned_over"] == "keep-native"

    # Active old slot without pinned_over keeps its own model id
    no_pin_old = _slot_settings(
        {"id": "astra", "agent": "codex", "model": "gpt-6.4-astra"}, path="verdict"
    )
    kept_own = mr.stamp_pins(no_pin_old, no_pin_old, rel_64)
    assert kept_own["decision"]["bounded"]["verdicts"][0]["pinned_over"] == "gpt-6.4-astra"

    # Chosen version newer than stored head stamps chosen model id (without effort/[1m])
    ag_pin = _slot_settings(
        {"id": "h", "agent": "antigravity", "model": "gemini-5-hydrogen-xhigh"},
        path="review",
    )
    ag_stamped = mr.stamp_pins(ag_pin, None, rel_64)
    assert ag_stamped["review_mix"]["hosts"]["codex"][0]["pinned_over"] == "gemini-5-hydrogen"

    # Slot id mismatch does not inherit old baseline
    diff_id = _slot_settings(
        {"id": "astra-2", "agent": "codex", "model": "gpt-6.2-astra"}, path="verdict"
    )
    mismatch_stamped = mr.stamp_pins(diff_id, active_over_63, rel_64)
    assert mismatch_stamped["decision"]["bounded"]["verdicts"][0]["pinned_over"] == "gpt-6.4-astra"
