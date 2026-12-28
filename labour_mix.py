"""Smooth weighted round-robin labour assignment and weekly expensive-model tracking."""

from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable
from uuid import uuid4

from broker_layout import broker_home
from owner_settings import slot_role

DB_FILE = "settings/labour_mix.sqlite"
SQLITE_TIMEOUT_SECONDS = 10.0

_SCHEMA_STATEMENTS = (
    """
    CREATE TABLE IF NOT EXISTS credits (
        host TEXT NOT NULL,
        slot_id TEXT NOT NULL,
        credit REAL NOT NULL,
        revision INTEGER NOT NULL,
        PRIMARY KEY (host, slot_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS assignments (
        assignment_id TEXT PRIMARY KEY,
        host TEXT NOT NULL,
        session_key TEXT NOT NULL,
        work_package_id TEXT NOT NULL,
        slot_id TEXT NOT NULL,
        agent TEXT NOT NULL,
        role TEXT NOT NULL,
        revision INTEGER NOT NULL,
        created_at TEXT NOT NULL
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_assignments_reuse
        ON assignments(host, session_key, work_package_id)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_assignments_host_created
        ON assignments(host, created_at)
    """,
    """
    CREATE TABLE IF NOT EXISTS expensive_calls (
        model TEXT NOT NULL,
        week TEXT NOT NULL,
        count INTEGER NOT NULL,
        PRIMARY KEY (model, week)
    )
    """,
)


def _resolve_home(home: str | Path | None) -> Path:
    if home is None:
        return broker_home()
    return Path(home)


def _db_path(home: str | Path | None) -> Path:
    return _resolve_home(home) / DB_FILE


def _connect(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(
        str(db_path),
        timeout=SQLITE_TIMEOUT_SECONDS,
        isolation_level=None,
    )
    conn.row_factory = sqlite3.Row
    conn.execute(f"PRAGMA busy_timeout={int(SQLITE_TIMEOUT_SECONDS * 1000)}")
    try:
        conn.execute("PRAGMA journal_mode=WAL")
    except sqlite3.OperationalError:
        pass
    return conn


def _ensure_schema(conn: sqlite3.Connection) -> None:
    for stmt in _SCHEMA_STATEMENTS:
        conn.execute(stmt)


def _current_iso_week(now: datetime | None = None) -> str:
    dt = now or datetime.now(timezone.utc)
    iso = dt.astimezone(timezone.utc).isocalendar()
    return f"{iso.year:04d}-W{iso.week:02d}"


def assign(
    home: str | Path | None,
    host: str,
    slots: list[dict[str, Any]],
    revision: int,
    work_package_id: str,
    session_key: str,
    eligible_roles: Iterable[str] | None = None,
) -> dict[str, Any]:
    """Assign a work package to a slot via smooth weighted round robin."""
    roles_filter = set(eligible_roles) if eligible_roles is not None else None
    db_path = _db_path(home)
    if not db_path.exists():
        has_eligible = any(
            int(s.get("percent", 0)) > 0
            and (roles_filter is None or slot_role(s) in roles_filter)
            for s in slots
        )
        if not has_eligible:
            raise ValueError(f"no eligible slots for host '{host}'")

    conn = _connect(db_path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            _ensure_schema(conn)

            existing = conn.execute(
                """
                SELECT assignment_id, slot_id, agent, role, revision
                FROM assignments
                WHERE host = ? AND session_key = ? AND work_package_id = ?
                LIMIT 1
                """,
                (host, session_key, work_package_id),
            ).fetchone()
            if existing is not None:
                conn.execute("COMMIT")
                return {
                    "assignment_id": existing["assignment_id"],
                    "slot_id": existing["slot_id"],
                    "agent": existing["agent"],
                    "role": existing["role"],
                    "revision": existing["revision"],
                    "reused": True,
                }

            eligible: list[tuple[dict[str, Any], str, int]] = []
            for slot in slots:
                percent = int(slot.get("percent", 0))
                if percent <= 0:
                    continue
                role = slot_role(slot)
                if roles_filter is not None and role not in roles_filter:
                    continue
                eligible.append((slot, role, percent))

            if not eligible:
                raise ValueError(f"no eligible slots for host '{host}'")

            conn.execute(
                "DELETE FROM credits WHERE host = ? AND revision != ?",
                (host, revision),
            )

            stored_rows = conn.execute(
                "SELECT slot_id, credit FROM credits WHERE host = ?",
                (host,),
            ).fetchall()
            credit_map: dict[str, float] = {
                row["slot_id"]: float(row["credit"]) for row in stored_rows
            }

            eligible_total = sum(percent for _, _, percent in eligible)
            updated_credits: list[tuple[str, float]] = []
            winner_idx = 0
            winner_credit: float | None = None

            for idx, (slot, _role, percent) in enumerate(eligible):
                sid = str(slot["id"])
                new_credit = credit_map.get(sid, 0.0) + percent
                updated_credits.append((sid, new_credit))
                if winner_credit is None or new_credit > winner_credit:
                    winner_credit = new_credit
                    winner_idx = idx

            winner_slot, winner_role, _ = eligible[winner_idx]
            winner_sid = str(winner_slot["id"])
            updated_credits[winner_idx] = (
                winner_sid,
                updated_credits[winner_idx][1] - eligible_total,
            )

            for sid, credit_val in updated_credits:
                conn.execute(
                    """
                    INSERT INTO credits (host, slot_id, credit, revision)
                    VALUES (?, ?, ?, ?)
                    ON CONFLICT(host, slot_id) DO UPDATE SET
                        credit = excluded.credit,
                        revision = excluded.revision
                    """,
                    (host, sid, credit_val, revision),
                )

            assignment_id = uuid4().hex
            agent = str(winner_slot["agent"])
            created_at = datetime.now(timezone.utc).isoformat()
            conn.execute(
                """
                INSERT INTO assignments (
                    assignment_id, host, session_key, work_package_id,
                    slot_id, agent, role, revision, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    assignment_id,
                    host,
                    session_key,
                    work_package_id,
                    winner_sid,
                    agent,
                    winner_role,
                    revision,
                    created_at,
                ),
            )
            conn.execute("COMMIT")
            return {
                "assignment_id": assignment_id,
                "slot_id": winner_sid,
                "agent": agent,
                "role": winner_role,
                "revision": revision,
                "reused": False,
            }
        except BaseException:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
    finally:
        conn.close()


def shares(home: str | Path | None, host: str, days: float = 7) -> dict[str, int]:
    """Return {slot_id: count} of assignments for host within the last `days` days."""
    db_path = _db_path(home)
    if not db_path.exists():
        return {}

    cutoff = datetime.now(timezone.utc) - timedelta(days=days)
    conn = _connect(db_path)
    try:
        _ensure_schema(conn)
        rows = conn.execute(
            "SELECT slot_id, created_at FROM assignments WHERE host = ?",
            (host,),
        ).fetchall()
    finally:
        conn.close()

    counts: dict[str, int] = {}
    for row in rows:
        try:
            dt = datetime.fromisoformat(row["created_at"])
        except (TypeError, ValueError):
            continue
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        if dt >= cutoff:
            sid = str(row["slot_id"])
            counts[sid] = counts.get(sid, 0) + 1
    return counts


_EXPENSIVE_CALL_UPSERT_SQL = """
INSERT INTO expensive_calls (model, week, count)
VALUES (?, ?, 1)
ON CONFLICT(model, week) DO UPDATE SET count = count + 1
"""


def record_expensive_call(home: str | Path | None, model: str) -> int:
    """Increment the current UTC ISO week's call count for `model` and return it."""
    week = _current_iso_week()
    db_path = _db_path(home)
    conn = _connect(db_path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            _ensure_schema(conn)
            conn.execute(_EXPENSIVE_CALL_UPSERT_SQL, (model, week))
            row = conn.execute(
                "SELECT count FROM expensive_calls WHERE model = ? AND week = ?",
                (model, week),
            ).fetchone()
            conn.execute("COMMIT")
            return int(row["count"]) if row is not None else 1
        except BaseException:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
    finally:
        conn.close()


def reserve_expensive_call(
    home: str | Path | None,
    model: str,
    cap: int | None,
) -> bool:
    """Atomically increment this UTC ISO week's count for `model` iff under `cap`."""
    week = _current_iso_week()
    db_path = _db_path(home)
    conn = _connect(db_path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            _ensure_schema(conn)
            if cap is not None:
                row = conn.execute(
                    "SELECT count FROM expensive_calls WHERE model = ? AND week = ?",
                    (model, week),
                ).fetchone()
                current = int(row["count"]) if row is not None else 0
                if current >= int(cap):
                    conn.execute("COMMIT")
                    return False
            conn.execute(_EXPENSIVE_CALL_UPSERT_SQL, (model, week))
            conn.execute("COMMIT")
            return True
        except BaseException:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
    finally:
        conn.close()


def release_expensive_call(home: str | Path | None, model: str) -> None:
    """Return one reserved call for `model` this UTC ISO week; never goes below 0."""
    week = _current_iso_week()
    db_path = _db_path(home)
    conn = _connect(db_path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            _ensure_schema(conn)
            conn.execute(
                "UPDATE expensive_calls SET count = count - 1 "
                "WHERE model = ? AND week = ? AND count > 0",
                (model, week),
            )
            conn.execute("COMMIT")
        except BaseException:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
    finally:
        conn.close()


def weekly_usage(
    home: str | Path | None,
    model: str,
    week: str | None = None,
) -> int:
    """Return the recorded call count for `model` in `week` (current UTC ISO week if None)."""
    target_week = week if week is not None else _current_iso_week()
    db_path = _db_path(home)
    if not db_path.exists():
        return 0

    conn = _connect(db_path)
    try:
        _ensure_schema(conn)
        row = conn.execute(
            "SELECT count FROM expensive_calls WHERE model = ? AND week = ?",
            (model, target_week),
        ).fetchone()
        return int(row["count"]) if row is not None else 0
    finally:
        conn.close()
