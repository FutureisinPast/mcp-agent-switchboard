"""Tests for labour_mix smooth weighted round robin and weekly usage tracking."""

from __future__ import annotations

import sqlite3
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

import pytest

import labour_mix
import owner_settings


def _default_claude_slots():
    return owner_settings.default_settings()["labour_mix"]["hosts"]["claude"]


def test_lazy_creation_and_schema(tmp_path):
    db_path = tmp_path / labour_mix.DB_FILE
    assert not db_path.exists()
    assert labour_mix.shares(tmp_path, "claude") == {}
    assert labour_mix.weekly_usage(tmp_path, "neon") == 0
    assert not db_path.exists()

    slots = _default_claude_slots()
    res = labour_mix.assign(tmp_path, "claude", slots, 1, "wp-0", "sess-1")
    assert db_path.exists()
    assert res["reused"] is False
    assert len(res["assignment_id"]) == 32

    conn = sqlite3.connect(str(db_path))
    try:
        tables = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
    finally:
        conn.close()
    assert {"credits", "assignments", "expensive_calls"}.issubset(tables)


def test_100_assignments_70_10_20_smooth_and_no_consecutive_native(tmp_path):
    slots = _default_claude_slots()
    results = [
        labour_mix.assign(tmp_path, "claude", slots, 1, f"wp-{i}", "sess-1")
        for i in range(100)
    ]

    counts = Counter(r["slot_id"] for r in results)
    assert counts == {
        "hydrogen": 70,
        "native-workhorse": 10,
        "native-reader": 20,
    }
    assert all(not r["reused"] for r in results)

    for prev, curr in zip(results, results[1:]):
        assert not (prev["agent"] == "native" and curr["agent"] == "native")


def test_reuse_by_work_package_id_leaves_credits_unchanged(tmp_path):
    slots = _default_claude_slots()
    first = labour_mix.assign(tmp_path, "claude", slots, 1, "wp-reuse", "sess-1")
    assert first["reused"] is False

    again = labour_mix.assign(tmp_path, "claude", slots, 1, "wp-reuse", "sess-1")
    assert again == {**first, "reused": True}

    diff_session = labour_mix.assign(tmp_path, "claude", slots, 1, "wp-reuse", "sess-2")
    assert diff_session["reused"] is False
    assert diff_session["assignment_id"] != first["assignment_id"]

    # Continue 98 more new assignments (total 100 unique assignments with wp-reuse and sess-2)
    rest = [
        labour_mix.assign(tmp_path, "claude", slots, 1, f"wp-rest-{i}", "sess-1")
        for i in range(98)
    ]
    # Reusing wp-reuse a third time still leaves the 100-item cycle exact
    again2 = labour_mix.assign(tmp_path, "claude", slots, 1, "wp-reuse", "sess-1")
    assert again2["reused"] is True

    all_non_reused = [first, diff_session, *rest]
    counts = Counter(r["slot_id"] for r in all_non_reused)
    assert counts == {"hydrogen": 70, "native-workhorse": 10, "native-reader": 20}


def test_revision_change_resets_credits(tmp_path):
    slots = _default_claude_slots()
    first = labour_mix.assign(tmp_path, "claude", slots, 1, "wp-rev1", "sess-1")
    assert first["slot_id"] == "hydrogen"

    rev2_results = [
        labour_mix.assign(tmp_path, "claude", slots, 2, f"wp-rev2-{i}", "sess-1")
        for i in range(10)
    ]
    assert Counter(r["slot_id"] for r in rev2_results) == {
        "hydrogen": 7,
        "native-workhorse": 1,
        "native-reader": 2,
    }


def test_eligible_roles_workhorse_only_normalized_split(tmp_path):
    slots = _default_claude_slots()
    results = [
        labour_mix.assign(
            tmp_path,
            "claude",
            slots,
            1,
            f"wp-wh-{i}",
            "sess-1",
            eligible_roles={"workhorse"},
        )
        for i in range(80)
    ]
    counts = Counter(r["slot_id"] for r in results)
    assert counts == {"hydrogen": 70, "native-workhorse": 10}


def test_cross_vendor_policy_role_and_no_eligible_raises(tmp_path):
    slots = [
        {"id": "codex-read", "agent": "codex", "policy": "cheap_read", "percent": 30},
        {"id": "hydrogen", "agent": "antigravity", "model": "hydrogen", "effort": "high", "role": "workhorse", "percent": 70},
    ]
    res = labour_mix.assign(
        tmp_path,
        "claude",
        slots,
        1,
        "wp-cv-1",
        "sess-1",
        eligible_roles={"reader"},
    )
    assert res["slot_id"] == "codex-read"
    assert res["agent"] == "codex"
    assert res["role"] == "reader"

    with pytest.raises(ValueError):
        labour_mix.assign(tmp_path, "claude", [], 1, "wp-empty", "sess-1")

    with pytest.raises(ValueError):
        labour_mix.assign(
            tmp_path,
            "claude",
            [{"id": "zero", "agent": "native", "role": "reader", "percent": 0}],
            1,
            "wp-zero",
            "sess-1",
        )


def test_shares_window_filtering(tmp_path):
    slots = _default_claude_slots()
    for i in range(5):
        labour_mix.assign(tmp_path, "claude", slots, 1, f"wp-s-{i}", "sess-1")

    # Age two rows to 10 days ago
    db_path = tmp_path / labour_mix.DB_FILE
    old_ts = (datetime.now(timezone.utc) - timedelta(days=10)).isoformat()
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute(
            "UPDATE assignments SET created_at = ? WHERE work_package_id IN ('wp-s-0', 'wp-s-1')",
            (old_ts,),
        )
        conn.commit()
    finally:
        conn.close()

    recent = labour_mix.shares(tmp_path, "claude", days=7)
    assert sum(recent.values()) == 3
    all_window = labour_mix.shares(tmp_path, "claude", days=30)
    assert sum(all_window.values()) == 5


def test_concurrent_two_threads_50_assigns_each(tmp_path):
    slots = _default_claude_slots()

    def worker(thread_idx: int):
        return [
            labour_mix.assign(
                tmp_path,
                "claude",
                slots,
                1,
                f"wp-t{thread_idx}-{i}",
                f"sess-{thread_idx}",
            )
            for i in range(50)
        ]

    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(worker, 1)
        f2 = pool.submit(worker, 2)
        all_results = f1.result() + f2.result()

    ids = {r["assignment_id"] for r in all_results}
    assert len(ids) == 100
    counts = labour_mix.shares(tmp_path, "claude")
    assert sum(counts.values()) == 100
    assert counts == {"hydrogen": 70, "native-workhorse": 10, "native-reader": 20}


def test_expensive_counter_per_week(tmp_path):
    assert labour_mix.weekly_usage(tmp_path, "neon") == 0

    iso = datetime.now(timezone.utc).isocalendar()
    cur_week = f"{iso.year:04d}-W{iso.week:02d}"

    assert labour_mix.record_expensive_call(tmp_path, "neon") == 1
    assert labour_mix.record_expensive_call(tmp_path, "neon") == 2
    assert labour_mix.record_expensive_call(tmp_path, "carbon") == 1

    assert labour_mix.weekly_usage(tmp_path, "neon") == 2
    assert labour_mix.weekly_usage(tmp_path, "neon", week=cur_week) == 2
    assert labour_mix.weekly_usage(tmp_path, "carbon") == 1
    assert labour_mix.weekly_usage(tmp_path, "neon", week="1999-W01") == 0


def test_reserve_expensive_call_cap_and_none_cap(tmp_path):
    assert labour_mix.reserve_expensive_call(tmp_path, "neon", 0) is False
    assert labour_mix.weekly_usage(tmp_path, "neon") == 0

    assert labour_mix.reserve_expensive_call(tmp_path, "neon", 2) is True
    assert labour_mix.weekly_usage(tmp_path, "neon") == 1
    assert labour_mix.reserve_expensive_call(tmp_path, "neon", 2) is True
    assert labour_mix.weekly_usage(tmp_path, "neon") == 2
    assert labour_mix.reserve_expensive_call(tmp_path, "neon", 2) is False
    assert labour_mix.weekly_usage(tmp_path, "neon") == 2

    # None cap always reserves and increments.
    assert labour_mix.reserve_expensive_call(tmp_path, "neon", None) is True
    assert labour_mix.weekly_usage(tmp_path, "neon") == 3
    assert labour_mix.reserve_expensive_call(tmp_path, "carbon", None) is True
    assert labour_mix.weekly_usage(tmp_path, "carbon") == 1


def test_reserve_expensive_call_concurrent_threads_respect_cap(tmp_path):
    with ThreadPoolExecutor(max_workers=6) as pool:
        outcomes = list(
            pool.map(
                lambda _i: labour_mix.reserve_expensive_call(tmp_path, "neon", 2),
                range(6),
            )
        )
    assert outcomes.count(True) == 2
    assert outcomes.count(False) == 4
    assert labour_mix.weekly_usage(tmp_path, "neon") == 2
