"""project_map_index.py

Rebuildable SQLite projection of the append-only project-map event log.
Stdlib-only plus ``project_map_events`` / ``project_notes``; never imports
``agent_broker_mcp``.
"""

from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import sqlite3
import tempfile
import time
from typing import Any, Iterable

import project_map_events as pme

SCHEMA_VERSION = 1
BUSY_TIMEOUT_MS = 10000

TRUST_RANK: dict[str, int] = {
    "pending": 1,
    "machine": 2,
    "verified": 3,
}

CORRECTION_ALLOWED_FIELDS: frozenset[str] = frozenset({"label", "status", "area", "summary"})

_GEN_FILENAME_RE = re.compile(r"^gen-(\d{6,})\.sqlite$")
_UNSET = object()


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _strongest_trust(current: str | None, incoming: str | None) -> str:
    cur = current if current in TRUST_RANK else "pending"
    inc = incoming if incoming in TRUST_RANK else "pending"
    return inc if TRUST_RANK[inc] >= TRUST_RANK[cur] else cur


def _normalize_path(path: str) -> str:
    p = path.strip().replace("\\", "/")
    while p.startswith("./"):
        p = p[2:]
    return p


def _map_dir(project: str, home: str | Path | None = None) -> Path:
    return pme._resolve_project_dir(project, home) / "map"


def _current_file(map_dir: Path) -> Path:
    return map_dir / "CURRENT"


def _gen_filename(gen: int) -> str:
    return f"gen-{gen:06d}.sqlite"


def _parse_gen_number(filename: str) -> int | None:
    m = _GEN_FILENAME_RE.fullmatch(filename.strip())
    if not m:
        return None
    return int(m.group(1))


def _replace_with_retry(source: Path, target: Path) -> None:
    delays = (0.0, 0.02, 0.05, 0.1, 0.2)
    for idx, delay in enumerate(delays):
        if delay:
            time.sleep(delay)
        try:
            os.replace(str(source), str(target))
            return
        except PermissionError:
            if idx == len(delays) - 1:
                raise


def _atomic_write_text(path: Path, content: str, encoding: str = "utf-8") -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp = Path(tmp_name)
    try:
        try:
            with os.fdopen(fd, "w", encoding=encoding) as f:
                f.write(content)
                f.flush()
                os.fsync(f.fileno())
        except BaseException:
            try:
                os.close(fd)
            except OSError:
                pass
            raise
        _replace_with_retry(tmp, path)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


class _FileLock:
    """Minimal cross-process advisory lock via O_CREAT | O_EXCL."""

    def __init__(
        self,
        path: Path,
        timeout: float = 15.0,
        poll_interval: float = 0.02,
        stale_seconds: float = 120.0,
    ) -> None:
        self.path = Path(path)
        self.timeout = timeout
        self.poll_interval = poll_interval
        self.stale_seconds = stale_seconds
        self._fd: int | None = None
        self._owned = False

    def _remove_if_stale(self) -> None:
        try:
            age = time.time() - self.path.stat().st_mtime
        except OSError:
            return
        if age <= self.stale_seconds:
            return
        try:
            self.path.unlink()
        except OSError:
            pass

    def acquire(self) -> bool:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        deadline = time.monotonic() + self.timeout
        while True:
            try:
                self._fd = os.open(str(self.path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                os.write(self._fd, str(os.getpid()).encode("utf-8"))
                self._owned = True
                return True
            except FileExistsError:
                self._remove_if_stale()
                if time.monotonic() >= deadline:
                    return False
                time.sleep(self.poll_interval)

    def release(self) -> None:
        if self._fd is not None:
            try:
                os.close(self._fd)
            except OSError:
                pass
            self._fd = None
        if self._owned:
            try:
                self.path.unlink()
            except OSError:
                pass
            self._owned = False

    def __enter__(self) -> "_FileLock":
        if not self.acquire():
            raise TimeoutError(f"Timed out waiting for lock: {self.path}")
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.release()


def _fts5_available() -> bool:
    conn = sqlite3.connect(":memory:")
    try:
        conn.execute("CREATE VIRTUAL TABLE _fts_probe USING fts5(x)")
        return True
    except sqlite3.OperationalError:
        return False
    finally:
        conn.close()


def _configure_connection(conn: sqlite3.Connection) -> None:
    conn.row_factory = sqlite3.Row
    conn.execute(f"PRAGMA busy_timeout = {BUSY_TIMEOUT_MS}")
    conn.execute("PRAGMA foreign_keys = ON")
    deadline = time.monotonic() + (BUSY_TIMEOUT_MS / 1000.0)
    while True:
        try:
            conn.execute("PRAGMA journal_mode = WAL")
            break
        except sqlite3.OperationalError as exc:
            msg = str(exc).lower()
            if ("locked" in msg or "busy" in msg) and time.monotonic() < deadline:
                time.sleep(0.02)
                continue
            raise


def _open_db(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(
        str(path),
        timeout=BUSY_TIMEOUT_MS / 1000.0,
        isolation_level=None,
    )
    try:
        _configure_connection(conn)
    except BaseException:
        conn.close()
        raise
    return conn


_SCHEMA_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS meta (
        key TEXT PRIMARY KEY,
        value TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS segments (
        name TEXT PRIMARY KEY,
        offset INTEGER NOT NULL DEFAULT 0,
        events INTEGER NOT NULL DEFAULT 0,
        corrupt INTEGER NOT NULL DEFAULT 0,
        torn_tail INTEGER NOT NULL DEFAULT 0
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS events (
        id TEXT PRIMARY KEY,
        ts TEXT NOT NULL,
        type TEXT NOT NULL,
        trust TEXT NOT NULL,
        segment TEXT NOT NULL,
        offset INTEGER NOT NULL,
        issue TEXT,
        attempt TEXT,
        area TEXT,
        package TEXT,
        commit_sha TEXT,
        json TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS nodes (
        id TEXT PRIMARY KEY,
        kind TEXT NOT NULL,
        label TEXT,
        area TEXT,
        status TEXT,
        trust TEXT NOT NULL,
        first_ts TEXT NOT NULL,
        last_ts TEXT NOT NULL,
        data TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS edges (
        src TEXT NOT NULL,
        dst TEXT NOT NULL,
        kind TEXT NOT NULL,
        trust TEXT NOT NULL,
        event_id TEXT NOT NULL,
        ts TEXT NOT NULL,
        PRIMARY KEY(src, dst, kind)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS node_events (
        event_id TEXT NOT NULL,
        node_id TEXT NOT NULL,
        PRIMARY KEY(event_id, node_id),
        FOREIGN KEY(event_id) REFERENCES events(id),
        FOREIGN KEY(node_id) REFERENCES nodes(id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS corrupt (
        segment TEXT NOT NULL,
        offset INTEGER NOT NULL,
        reason TEXT NOT NULL,
        PRIMARY KEY(segment, offset)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS corrections (
        event_id TEXT PRIMARY KEY,
        target_event TEXT NOT NULL,
        reason TEXT,
        fields TEXT NOT NULL,
        FOREIGN KEY(event_id) REFERENCES events(id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS skipped (
        event_id TEXT PRIMARY KEY,
        reason TEXT NOT NULL,
        FOREIGN KEY(event_id) REFERENCES events(id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS claims (
        id TEXT PRIMARY KEY,
        node_id TEXT NOT NULL,
        chain_id TEXT NOT NULL,
        kind TEXT NOT NULL,
        subject TEXT NOT NULL,
        workflow_state TEXT NOT NULL,
        verification_state TEXT NOT NULL,
        actor TEXT NOT NULL,
        time TEXT NOT NULL,
        source_revision TEXT NOT NULL,
        anchor_path TEXT NOT NULL,
        anchor_heading TEXT,
        anchor_row TEXT,
        anchor_json TEXT NOT NULL,
        reason TEXT NOT NULL,
        supersedes TEXT,
        superseded_by TEXT,
        evidence TEXT,
        area TEXT,
        event_id TEXT NOT NULL,
        is_current INTEGER NOT NULL DEFAULT 1,
        FOREIGN KEY(event_id) REFERENCES events(id),
        FOREIGN KEY(node_id) REFERENCES nodes(id)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_events_ts ON events(ts DESC)",
    "CREATE INDEX IF NOT EXISTS idx_events_issue ON events(issue, ts DESC)",
    "CREATE INDEX IF NOT EXISTS idx_events_area ON events(area, ts DESC)",
    "CREATE INDEX IF NOT EXISTS idx_edges_dst ON edges(dst)",
    "CREATE INDEX IF NOT EXISTS idx_nodes_kind ON nodes(kind)",
    "CREATE INDEX IF NOT EXISTS idx_node_events_node ON node_events(node_id)",
    "CREATE INDEX IF NOT EXISTS idx_claims_chain ON claims(chain_id, time ASC)",
    "CREATE INDEX IF NOT EXISTS idx_claims_current ON claims(is_current, kind)",
    "CREATE INDEX IF NOT EXISTS idx_claims_supersedes ON claims(supersedes)",
)


_EDGE_EVENTS_TABLE_SQL = """
    CREATE TABLE IF NOT EXISTS edge_events (
        src TEXT NOT NULL,
        dst TEXT NOT NULL,
        kind TEXT NOT NULL,
        event_id TEXT NOT NULL,
        PRIMARY KEY(src, dst, kind, event_id)
    )
"""


def _ensure_claims_schema(conn: sqlite3.Connection) -> None:
    conn.execute(_SCHEMA_STATEMENTS[9])
    for stmt in _SCHEMA_STATEMENTS[-3:]:
        conn.execute(stmt)


def _ensure_edge_events_schema(conn: sqlite3.Connection) -> None:
    existed = (
        conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'edge_events'"
        ).fetchone()
        is not None
    )
    conn.execute(_EDGE_EVENTS_TABLE_SQL)
    if not existed:
        conn.execute(
            """
            INSERT OR IGNORE INTO edge_events(src, dst, kind, event_id)
            SELECT src, dst, kind, event_id
              FROM edges
             WHERE event_id IS NOT NULL AND event_id != ''
            """
        )


def _init_schema(conn: sqlite3.Connection, generation: int, fts_enabled: bool) -> None:
    for stmt in _SCHEMA_STATEMENTS:
        conn.execute(stmt)
    conn.execute(_EDGE_EVENTS_TABLE_SQL)
    if fts_enabled:
        conn.execute(
            "CREATE VIRTUAL TABLE IF NOT EXISTS nodes_fts USING fts5(id UNINDEXED, label, text)"
        )

    now_iso = _utc_now_iso()
    defaults = [
        ("schema_version", str(SCHEMA_VERSION)),
        ("generation", str(generation)),
        ("created_at", now_iso),
        ("last_catch_up_at", ""),
        ("fts", "on" if fts_enabled else "off"),
    ]
    conn.executemany("INSERT OR IGNORE INTO meta(key, value) VALUES (?, ?)", defaults)


def _read_current_generation(map_dir: Path) -> tuple[Path, int] | None:
    cur_file = _current_file(map_dir)
    if not cur_file.is_file():
        return None
    try:
        text = cur_file.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    if not text:
        return None
    first_line = text.splitlines()[0].strip()
    gen = _parse_gen_number(first_line)
    if gen is None:
        return None
    db_path = map_dir / first_line
    if not db_path.is_file():
        return None
    return db_path, gen


def _highest_existing_generation(map_dir: Path) -> int:
    if not map_dir.is_dir():
        return 0
    highest = 0
    for entry in map_dir.iterdir():
        if entry.is_file():
            gen = _parse_gen_number(entry.name)
            if gen is not None and gen > highest:
                highest = gen
    return highest


def _ensure_active_db(project: str, home: str | Path | None = None) -> tuple[Path, int]:
    map_dir = _map_dir(project, home)
    current = _read_current_generation(map_dir)
    if current is not None:
        return current

    map_dir.mkdir(parents=True, exist_ok=True)
    with _FileLock(map_dir / ".init.lock"):
        current = _read_current_generation(map_dir)
        if current is not None:
            return current
        gen = max(1, _highest_existing_generation(map_dir) + 1) if _highest_existing_generation(map_dir) else 1
        filename = _gen_filename(gen)
        db_path = map_dir / filename
        fts_enabled = _fts5_available()
        conn = _open_db(db_path)
        try:
            conn.execute("BEGIN IMMEDIATE")
            _init_schema(conn, generation=gen, fts_enabled=fts_enabled)
            conn.execute("COMMIT")
        except BaseException:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
        finally:
            conn.close()
        _atomic_write_text(_current_file(map_dir), filename + "\n", encoding="utf-8")
        return db_path, gen


def _get_meta_dict(conn: sqlite3.Connection) -> dict[str, str]:
    rows = conn.execute("SELECT key, value FROM meta").fetchall()
    return {str(r["key"]): ("" if r["value"] is None else str(r["value"])) for r in rows}


def _has_fts_table(conn: sqlite3.Connection) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'nodes_fts'"
    ).fetchone()
    return row is not None


def _collect_strings(value: Any, parts: list[str]) -> None:
    if isinstance(value, str):
        if value:
            parts.append(value)
    elif isinstance(value, list):
        for item in value:
            _collect_strings(item, parts)
    elif isinstance(value, dict):
        for v in value.values():
            _collect_strings(v, parts)


def _extract_searchable_text(data: dict[str, Any]) -> str:
    parts: list[str] = []
    _collect_strings(data, parts)
    return " ".join(parts)


def _sync_fts_node(
    conn: sqlite3.Connection,
    node_id: str,
    label: str | None,
    data_dict: dict[str, Any],
    fts_enabled: bool,
) -> None:
    if not fts_enabled:
        return
    conn.execute("DELETE FROM nodes_fts WHERE id = ?", (node_id,))
    conn.execute(
        "INSERT INTO nodes_fts(id, label, text) VALUES (?, ?, ?)",
        (node_id, label or "", _extract_searchable_text(data_dict)),
    )


def _upsert_node(
    conn: sqlite3.Connection,
    node_id: str,
    kind: str,
    ts: str,
    trust: str,
    *,
    label: Any = _UNSET,
    area: Any = _UNSET,
    status: Any = _UNSET,
    data_updates: dict[str, Any] | None = None,
    fts_enabled: bool = True,
) -> None:
    existing = conn.execute(
        "SELECT kind, label, area, status, trust, first_ts, last_ts, data FROM nodes WHERE id = ?",
        (node_id,),
    ).fetchone()

    if existing is not None:
        merged_trust = _strongest_trust(existing["trust"], trust)
        first_ts = min(existing["first_ts"], ts) if existing["first_ts"] else ts
        last_ts = max(existing["last_ts"], ts) if existing["last_ts"] else ts
        new_label = label if label is not _UNSET else existing["label"]
        new_area = area if area is not _UNSET else existing["area"]
        new_status = status if status is not _UNSET else existing["status"]
        try:
            merged_data = json.loads(existing["data"]) if existing["data"] else {}
            if not isinstance(merged_data, dict):
                merged_data = {}
        except json.JSONDecodeError:
            merged_data = {}
        if data_updates:
            merged_data.update(data_updates)
        conn.execute(
            """
            UPDATE nodes
               SET kind = ?, label = ?, area = ?, status = ?, trust = ?,
                   first_ts = ?, last_ts = ?, data = ?
             WHERE id = ?
            """,
            (
                kind,
                new_label,
                new_area,
                new_status,
                merged_trust,
                first_ts,
                last_ts,
                json.dumps(merged_data, ensure_ascii=False, separators=(",", ":")),
                node_id,
            ),
        )
    else:
        new_label = None if label is _UNSET else label
        new_area = None if area is _UNSET else area
        new_status = None if status is _UNSET else status
        merged_data = dict(data_updates) if data_updates else {}
        norm_trust = trust if trust in TRUST_RANK else "pending"
        conn.execute(
            """
            INSERT INTO nodes(id, kind, label, area, status, trust, first_ts, last_ts, data)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                node_id,
                kind,
                new_label,
                new_area,
                new_status,
                norm_trust,
                ts,
                ts,
                json.dumps(merged_data, ensure_ascii=False, separators=(",", ":")),
            ),
        )

    _sync_fts_node(conn, node_id, new_label, merged_data, fts_enabled)


def _ensure_stub_node(
    conn: sqlite3.Connection,
    node_id: str,
    kind: str,
    ts: str,
    fts_enabled: bool,
    label: str | None = None,
    area: str | None = None,
) -> None:
    existing = conn.execute("SELECT 1 FROM nodes WHERE id = ?", (node_id,)).fetchone()
    if existing is not None:
        return
    resolved_label = label if label is not None else node_id.split(":", 1)[-1]
    _upsert_node(
        conn,
        node_id,
        kind,
        ts,
        "pending",
        label=resolved_label,
        area=area if area is not None else _UNSET,
        fts_enabled=fts_enabled,
    )


def _upsert_edge(
    conn: sqlite3.Connection,
    src: str,
    dst: str,
    kind: str,
    trust: str,
    event_id: str,
    ts: str,
) -> None:
    norm_trust = trust if trust in TRUST_RANK else "pending"
    existing = conn.execute(
        "SELECT trust, event_id, ts FROM edges WHERE src = ? AND dst = ? AND kind = ?",
        (src, dst, kind),
    ).fetchone()
    if existing is not None:
        cur_trust = existing["trust"] if existing["trust"] in TRUST_RANK else "pending"
        if TRUST_RANK[norm_trust] >= TRUST_RANK[cur_trust]:
            conn.execute(
                """
                UPDATE edges SET trust = ?, event_id = ?, ts = ?
                 WHERE src = ? AND dst = ? AND kind = ?
                """,
                (norm_trust, event_id, ts, src, dst, kind),
            )
    else:
        conn.execute(
            """
            INSERT INTO edges(src, dst, kind, trust, event_id, ts)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (src, dst, kind, norm_trust, event_id, ts),
        )
    if event_id:
        conn.execute(
            "INSERT OR IGNORE INTO edge_events(src, dst, kind, event_id) VALUES (?, ?, ?, ?)",
            (src, dst, kind, event_id),
        )


def _record_node_event(conn: sqlite3.Connection, event_id: str, node_id: str) -> None:
    conn.execute(
        "INSERT OR IGNORE INTO node_events(event_id, node_id) VALUES (?, ?)",
        (event_id, node_id),
    )


def _mark_skipped(conn: sqlite3.Connection, event_id: str, reason: str) -> None:
    conn.execute(
        "INSERT OR IGNORE INTO skipped(event_id, reason) VALUES (?, ?)",
        (event_id, reason),
    )


def _resolve_anchor(payload: dict[str, Any]) -> tuple[str, str, str] | None:
    """Return ``(node_id, kind, label)`` for an anchor payload or None if incomplete."""
    ak = payload.get("anchor_kind")
    ak_norm = str(ak).strip() if isinstance(ak, str) and ak.strip() else ""

    path = payload.get("path")
    qualname = payload.get("qualname")
    test_id = payload.get("test_id")
    endpoint = payload.get("endpoint")
    check_name = payload.get("check_name")

    if ak_norm in ("sym", "symbol") or (not ak_norm and path and qualname):
        if not isinstance(path, str) or not path.strip() or not isinstance(qualname, str) or not qualname.strip():
            return None
        norm_path = _normalize_path(path)
        q = qualname.strip()
        return (f"sym:{norm_path}::{q}", "sym", f"{norm_path}::{q}")

    if ak_norm == "file" or (not ak_norm and path):
        if not isinstance(path, str) or not path.strip():
            return None
        norm_path = _normalize_path(path)
        return (f"file:{norm_path}", "file", norm_path)

    if ak_norm == "test" or (not ak_norm and test_id):
        if not isinstance(test_id, str) or not test_id.strip():
            return None
        tid = test_id.strip()
        return (f"test:{tid}", "test", tid)

    if ak_norm == "endpoint" or (not ak_norm and endpoint):
        if not isinstance(endpoint, str) or not endpoint.strip():
            return None
        ep = endpoint.strip()
        return (f"endpoint:{ep}", "endpoint", ep)

    if ak_norm == "check" or (not ak_norm and check_name):
        if not isinstance(check_name, str) or not check_name.strip():
            return None
        cn = check_name.strip()
        return (f"check:{cn}", "check", cn)

    return None


def _parse_changed_symbol(item: Any) -> tuple[str, str] | None:
    if isinstance(item, dict):
        p = item.get("path")
        q = item.get("qualname")
        if isinstance(p, str) and p.strip() and isinstance(q, str) and q.strip():
            np = _normalize_path(p)
            qs = q.strip()
            return (f"sym:{np}::{qs}", f"{np}::{qs}")
        return None
    if isinstance(item, str) and item.strip():
        s = item.strip()
        if s.startswith("sym:"):
            s = s[4:]
        if "::" in s:
            p, q = s.split("::", 1)
            np = _normalize_path(p)
            qs = q.strip()
            return (f"sym:{np}::{qs}", f"{np}::{qs}")
        np = _normalize_path(s)
        return (f"sym:{np}", np)
    return None


def _extract_event_columns(ev: dict[str, Any]) -> tuple[str | None, str | None, str | None, str | None, str | None]:
    refs = ev.get("refs") or {}
    payload = ev.get("payload") or {}
    ev_type = ev["type"]

    issue = refs.get("issue")
    if not issue and ev_type == "issue.opened":
        issue = ev["id"]

    attempt = refs.get("attempt")
    package = refs.get("package")

    area = refs.get("area")
    if not area:
        if ev_type == "area.declared":
            area = payload.get("name")
        else:
            area = payload.get("area")

    commit_sha = refs.get("commit")
    if not commit_sha:
        if ev_type == "commit.recorded":
            commit_sha = payload.get("sha")
        elif ev_type == "attempt.finished":
            commit_sha = payload.get("result_commit")

    return (
        str(issue) if issue else None,
        str(attempt) if attempt else None,
        str(area) if area else None,
        str(package) if package else None,
        str(commit_sha) if commit_sha else None,
    )


def _apply_correction(
    conn: sqlite3.Connection,
    ev_id: str,
    refs: dict[str, Any],
    payload: dict[str, Any],
    fts_enabled: bool,
) -> None:
    target_event = refs.get("target_event")
    if not isinstance(target_event, str) or not target_event.strip():
        _mark_skipped(conn, ev_id, "missing_target_event")
        return

    reason = payload.get("reason")
    raw_fields = payload.get("fields")
    fields_dict = raw_fields if isinstance(raw_fields, dict) else {}

    conn.execute(
        """
        INSERT OR IGNORE INTO corrections(event_id, target_event, reason, fields)
        VALUES (?, ?, ?, ?)
        """,
        (
            ev_id,
            target_event,
            str(reason) if reason is not None else None,
            json.dumps(fields_dict, ensure_ascii=False, separators=(",", ":")),
        ),
    )

    allowed_updates = {k: v for k, v in fields_dict.items() if k in CORRECTION_ALLOWED_FIELDS}
    if not allowed_updates:
        return

    target_rows = conn.execute(
        "SELECT node_id FROM node_events WHERE event_id = ?",
        (target_event,),
    ).fetchall()

    for row in target_rows:
        node_id = row["node_id"]
        node_row = conn.execute(
            "SELECT kind, label, area, status, data FROM nodes WHERE id = ?",
            (node_id,),
        ).fetchone()
        if node_row is None:
            continue
        if node_row["kind"] == "claim":
            continue

        new_label = node_row["label"]
        new_area = node_row["area"]
        new_status = node_row["status"]
        try:
            data_dict = json.loads(node_row["data"]) if node_row["data"] else {}
            if not isinstance(data_dict, dict):
                data_dict = {}
        except json.JSONDecodeError:
            data_dict = {}

        if "label" in allowed_updates:
            new_label = allowed_updates["label"]
        if "status" in allowed_updates:
            new_status = allowed_updates["status"]
        if "area" in allowed_updates:
            new_area = allowed_updates["area"]
        if "summary" in allowed_updates:
            data_dict["summary"] = allowed_updates["summary"]

        conn.execute(
            "UPDATE nodes SET label = ?, area = ?, status = ?, data = ? WHERE id = ?",
            (
                new_label,
                new_area,
                new_status,
                json.dumps(data_dict, ensure_ascii=False, separators=(",", ":")),
                node_id,
            ),
        )
        _sync_fts_node(conn, node_id, new_label, data_dict, fts_enabled)


def _project_event(conn: sqlite3.Connection, ev: dict[str, Any], fts_enabled: bool) -> None:
    ev_id = ev["id"]
    ev_ts = ev["ts"]
    ev_type = ev["type"]
    ev_trust = ev["trust"]
    refs = ev.get("refs") or {}
    payload = ev.get("payload") or {}

    if ev_type == "area.declared":
        name = payload.get("name") or refs.get("area")
        if not isinstance(name, str) or not name.strip():
            _mark_skipped(conn, ev_id, "missing_area_name")
            return
        name = name.strip()
        node_id = f"area:{name}"
        _upsert_node(
            conn,
            node_id,
            "area",
            ev_ts,
            ev_trust,
            label=name,
            area=name,
            data_updates=dict(payload),
            fts_enabled=fts_enabled,
        )
        _record_node_event(conn, ev_id, node_id)
        return

    if ev_type == "issue.opened":
        issue_id = refs.get("issue") or ev_id
        node_id = f"issue:{issue_id}"
        area = payload.get("area") or refs.get("area")
        status = payload.get("status") or "open"
        label = payload.get("title") or str(issue_id)
        _upsert_node(
            conn,
            node_id,
            "issue",
            ev_ts,
            ev_trust,
            label=label,
            area=area if area is not None else _UNSET,
            status=status,
            data_updates=dict(payload),
            fts_enabled=fts_enabled,
        )
        _record_node_event(conn, ev_id, node_id)
        if isinstance(area, str) and area.strip():
            area_clean = area.strip()
            area_node = f"area:{area_clean}"
            _ensure_stub_node(conn, area_node, "area", ev_ts, fts_enabled, label=area_clean, area=area_clean)
            _upsert_edge(conn, node_id, area_node, "in_area", ev_trust, ev_id, ev_ts)
        return

    if ev_type == "issue.updated":
        issue_id = refs.get("issue")
        if not isinstance(issue_id, str) or not issue_id.strip():
            _mark_skipped(conn, ev_id, "missing_refs_issue")
            return
        issue_id = issue_id.strip()
        node_id = f"issue:{issue_id}"
        area = payload.get("area") if "area" in payload else refs.get("area")
        _upsert_node(
            conn,
            node_id,
            "issue",
            ev_ts,
            ev_trust,
            label=payload["title"] if "title" in payload else _UNSET,
            area=area if ("area" in payload or "area" in refs) else _UNSET,
            status=payload["status"] if "status" in payload else _UNSET,
            data_updates=dict(payload),
            fts_enabled=fts_enabled,
        )
        _record_node_event(conn, ev_id, node_id)
        if isinstance(area, str) and area.strip():
            area_clean = area.strip()
            area_node = f"area:{area_clean}"
            _ensure_stub_node(conn, area_node, "area", ev_ts, fts_enabled, label=area_clean, area=area_clean)
            _upsert_edge(conn, node_id, area_node, "in_area", ev_trust, ev_id, ev_ts)
        return

    if ev_type == "issue.closed":
        issue_id = refs.get("issue")
        if not isinstance(issue_id, str) or not issue_id.strip():
            _mark_skipped(conn, ev_id, "missing_refs_issue")
            return
        issue_id = issue_id.strip()
        node_id = f"issue:{issue_id}"
        area = payload.get("area") if "area" in payload else refs.get("area")
        _upsert_node(
            conn,
            node_id,
            "issue",
            ev_ts,
            ev_trust,
            label=payload["title"] if "title" in payload else _UNSET,
            area=area if ("area" in payload or "area" in refs) else _UNSET,
            status="closed",
            data_updates=dict(payload),
            fts_enabled=fts_enabled,
        )
        _record_node_event(conn, ev_id, node_id)
        return

    if ev_type in ("anchor.proposed", "anchor.verified"):
        resolved = _resolve_anchor(payload)
        if resolved is None:
            _mark_skipped(conn, ev_id, "missing_anchor_id")
            return
        anchor_id, anchor_kind, anchor_label = resolved
        is_verified = ev_type == "anchor.verified"
        node_trust = _strongest_trust(ev_trust, "verified") if is_verified else ev_trust
        edge_trust = "verified" if is_verified else "pending"
        _upsert_node(
            conn,
            anchor_id,
            anchor_kind,
            ev_ts,
            node_trust,
            label=anchor_label,
            area=refs.get("area") if "area" in refs else _UNSET,
            data_updates=dict(payload),
            fts_enabled=fts_enabled,
        )
        _record_node_event(conn, ev_id, anchor_id)

        ref_issue = refs.get("issue")
        if isinstance(ref_issue, str) and ref_issue.strip():
            src_issue = f"issue:{ref_issue.strip()}"
            _ensure_stub_node(conn, src_issue, "issue", ev_ts, fts_enabled, label=ref_issue.strip())
            _upsert_edge(conn, src_issue, anchor_id, "touches", edge_trust, ev_id, ev_ts)

        ref_attempt = refs.get("attempt") or refs.get("package")
        if isinstance(ref_attempt, str) and ref_attempt.strip():
            src_attempt = f"attempt:{ref_attempt.strip()}"
            _ensure_stub_node(conn, src_attempt, "attempt", ev_ts, fts_enabled, label=ref_attempt.strip())
            _upsert_edge(conn, src_attempt, anchor_id, "touches", edge_trust, ev_id, ev_ts)
        return

    if ev_type == "attempt.started":
        att_id = refs.get("attempt") or refs.get("package")
        if not isinstance(att_id, str) or not att_id.strip():
            _mark_skipped(conn, ev_id, "missing_attempt_id")
            return
        att_id = att_id.strip()
        node_id = f"attempt:{att_id}"
        label = payload.get("work_package_id") or payload.get("goal") or att_id
        _upsert_node(
            conn,
            node_id,
            "attempt",
            ev_ts,
            ev_trust,
            label=label,
            area=refs.get("area") if "area" in refs else _UNSET,
            status="running",
            data_updates=dict(payload),
            fts_enabled=fts_enabled,
        )
        _record_node_event(conn, ev_id, node_id)

        ref_issue = refs.get("issue")
        if isinstance(ref_issue, str) and ref_issue.strip():
            issue_node = f"issue:{ref_issue.strip()}"
            _ensure_stub_node(conn, issue_node, "issue", ev_ts, fts_enabled, label=ref_issue.strip())
            _upsert_edge(conn, node_id, issue_node, "for", ev_trust, ev_id, ev_ts)

        branch = payload.get("branch") or refs.get("branch")
        if isinstance(branch, str) and branch.strip():
            b_clean = branch.strip()
            b_node = f"branch:{b_clean}"
            _ensure_stub_node(conn, b_node, "branch", ev_ts, fts_enabled, label=b_clean)
            _upsert_edge(conn, node_id, b_node, "on_branch", ev_trust, ev_id, ev_ts)

        allowed_files = payload.get("allowed_files")
        if isinstance(allowed_files, list):
            for f in allowed_files:
                if isinstance(f, str) and f.strip():
                    nf = _normalize_path(f)
                    f_node = f"file:{nf}"
                    _ensure_stub_node(conn, f_node, "file", ev_ts, fts_enabled, label=nf)
                    _upsert_edge(conn, node_id, f_node, "allowed", ev_trust, ev_id, ev_ts)
        return

    if ev_type == "attempt.finished":
        att_id = refs.get("attempt") or refs.get("package")
        if not isinstance(att_id, str) or not att_id.strip():
            _mark_skipped(conn, ev_id, "missing_attempt_id")
            return
        att_id = att_id.strip()
        node_id = f"attempt:{att_id}"
        status = payload.get("status") or "finished"
        _upsert_node(
            conn,
            node_id,
            "attempt",
            ev_ts,
            ev_trust,
            status=status,
            area=refs.get("area") if "area" in refs else _UNSET,
            data_updates=dict(payload),
            fts_enabled=fts_enabled,
        )
        _record_node_event(conn, ev_id, node_id)

        ref_issue = refs.get("issue")
        if isinstance(ref_issue, str) and ref_issue.strip():
            issue_node = f"issue:{ref_issue.strip()}"
            _ensure_stub_node(conn, issue_node, "issue", ev_ts, fts_enabled, label=ref_issue.strip())
            _upsert_edge(conn, node_id, issue_node, "for", ev_trust, ev_id, ev_ts)

        commit_sha = payload.get("result_commit") or refs.get("commit")
        if isinstance(commit_sha, str) and commit_sha.strip():
            sha = commit_sha.strip()
            c_node = f"commit:{sha}"
            _ensure_stub_node(conn, c_node, "commit", ev_ts, fts_enabled, label=sha[:12])
            _upsert_edge(conn, node_id, c_node, "produced", ev_trust, ev_id, ev_ts)

        changed_files = payload.get("changed_files")
        if isinstance(changed_files, list):
            for f in changed_files:
                if isinstance(f, str) and f.strip():
                    nf = _normalize_path(f)
                    f_node = f"file:{nf}"
                    _ensure_stub_node(conn, f_node, "file", ev_ts, fts_enabled, label=nf)
                    _upsert_edge(conn, node_id, f_node, "changed", ev_trust, ev_id, ev_ts)

        changed_symbols = payload.get("changed_symbols")
        if isinstance(changed_symbols, list):
            for sym in changed_symbols:
                parsed_sym = _parse_changed_symbol(sym)
                if parsed_sym is not None:
                    sym_id, sym_label = parsed_sym
                    _ensure_stub_node(conn, sym_id, "sym", ev_ts, fts_enabled, label=sym_label)
                    _upsert_edge(conn, node_id, sym_id, "changed", ev_trust, ev_id, ev_ts)

        regressions = payload.get("regressions")
        if isinstance(regressions, list):
            for reg in regressions:
                if not isinstance(reg, str) or not reg.strip():
                    continue
                r_str = reg.strip()
                if r_str.startswith("issue:"):
                    target_id = r_str
                    target_kind = "issue"
                    target_label = r_str[len("issue:") :]
                elif r_str.startswith("test:"):
                    target_id = r_str
                    target_kind = "test"
                    target_label = r_str[len("test:") :]
                else:
                    target_id = f"test:{r_str}"
                    target_kind = "test"
                    target_label = r_str
                _ensure_stub_node(conn, target_id, target_kind, ev_ts, fts_enabled, label=target_label)
                _upsert_edge(conn, node_id, target_id, "regressed", ev_trust, ev_id, ev_ts)
        return

    if ev_type == "commit.recorded":
        sha = payload.get("sha") or refs.get("commit")
        if not isinstance(sha, str) or not sha.strip():
            _mark_skipped(conn, ev_id, "missing_commit_sha")
            return
        sha = sha.strip()
        node_id = f"commit:{sha}"
        msg = payload.get("message")
        if isinstance(msg, str) and msg.strip():
            first_line = msg.splitlines()[0][:80]
        else:
            first_line = sha[:12]
        _upsert_node(
            conn,
            node_id,
            "commit",
            ev_ts,
            ev_trust,
            label=first_line,
            area=refs.get("area") if "area" in refs else _UNSET,
            data_updates=dict(payload),
            fts_enabled=fts_enabled,
        )
        _record_node_event(conn, ev_id, node_id)

        branch = payload.get("branch") or refs.get("branch")
        if isinstance(branch, str) and branch.strip():
            b_clean = branch.strip()
            b_node = f"branch:{b_clean}"
            _ensure_stub_node(conn, b_node, "branch", ev_ts, fts_enabled, label=b_clean)
            _upsert_edge(conn, node_id, b_node, "on_branch", ev_trust, ev_id, ev_ts)

        files = payload.get("files")
        if isinstance(files, list):
            for f in files:
                if isinstance(f, str) and f.strip():
                    nf = _normalize_path(f)
                    f_node = f"file:{nf}"
                    _ensure_stub_node(conn, f_node, "file", ev_ts, fts_enabled, label=nf)
                    _upsert_edge(conn, node_id, f_node, "changed", ev_trust, ev_id, ev_ts)

        ref_attempt = refs.get("attempt")
        if isinstance(ref_attempt, str) and ref_attempt.strip():
            att_node = f"attempt:{ref_attempt.strip()}"
            _ensure_stub_node(conn, att_node, "attempt", ev_ts, fts_enabled, label=ref_attempt.strip())
            _upsert_edge(conn, att_node, node_id, "produced", ev_trust, ev_id, ev_ts)
        return

    if ev_type == "deploy.recorded":
        rel_id = payload.get("release_id")
        if not isinstance(rel_id, str) or not rel_id.strip():
            _mark_skipped(conn, ev_id, "missing_release_id")
            return
        rel_id = rel_id.strip()
        node_id = f"deploy:{rel_id}"
        label = payload.get("target") or rel_id
        _upsert_node(
            conn,
            node_id,
            "deploy",
            ev_ts,
            ev_trust,
            label=label,
            area=refs.get("area") if "area" in refs else _UNSET,
            status=payload.get("status") if "status" in payload else _UNSET,
            data_updates=dict(payload),
            fts_enabled=fts_enabled,
        )
        _record_node_event(conn, ev_id, node_id)

        ref_commit = refs.get("commit")
        if isinstance(ref_commit, str) and ref_commit.strip():
            c_clean = ref_commit.strip()
            c_node = f"commit:{c_clean}"
            _ensure_stub_node(conn, c_node, "commit", ev_ts, fts_enabled, label=c_clean[:12])
            _upsert_edge(conn, node_id, c_node, "deploys", ev_trust, ev_id, ev_ts)

        ref_area = refs.get("area")
        if isinstance(ref_area, str) and ref_area.strip():
            a_clean = ref_area.strip()
            a_node = f"area:{a_clean}"
            _ensure_stub_node(conn, a_node, "area", ev_ts, fts_enabled, label=a_clean, area=a_clean)
            _upsert_edge(conn, node_id, a_node, "in_area", ev_trust, ev_id, ev_ts)
        return

    if ev_type == "decision.recorded":
        dec_id = refs.get("decision") or refs.get("package")
        if not isinstance(dec_id, str) or not dec_id.strip():
            _mark_skipped(conn, ev_id, "missing_decision_id")
            return
        dec_id = dec_id.strip()
        node_id = f"decision:{dec_id}"
        label = payload.get("summary") or payload.get("verdict") or dec_id
        _upsert_node(
            conn,
            node_id,
            "decision",
            ev_ts,
            ev_trust,
            label=label,
            area=refs.get("area") if "area" in refs else _UNSET,
            status=payload.get("verdict") if "verdict" in payload else _UNSET,
            data_updates=dict(payload),
            fts_enabled=fts_enabled,
        )
        _record_node_event(conn, ev_id, node_id)

        ref_issue = refs.get("issue")
        if isinstance(ref_issue, str) and ref_issue.strip():
            i_clean = ref_issue.strip()
            i_node = f"issue:{i_clean}"
            _ensure_stub_node(conn, i_node, "issue", ev_ts, fts_enabled, label=i_clean)
            _upsert_edge(conn, node_id, i_node, "about", ev_trust, ev_id, ev_ts)

        ref_attempt = refs.get("attempt")
        if isinstance(ref_attempt, str) and ref_attempt.strip():
            a_clean = ref_attempt.strip()
            a_node = f"attempt:{a_clean}"
            _ensure_stub_node(conn, a_node, "attempt", ev_ts, fts_enabled, label=a_clean)
            _upsert_edge(conn, node_id, a_node, "about", ev_trust, ev_id, ev_ts)
        return

    if ev_type == "handoff.stage":
        raw_path = payload.get("path")
        raw_anchor = payload.get("anchor")
        if not isinstance(raw_path, str) or not raw_path.strip():
            _mark_skipped(conn, ev_id, "missing_handoff_path")
            return
        norm_path = _normalize_path(raw_path)
        anchor_str = raw_anchor.strip() if isinstance(raw_anchor, str) else ""
        node_id = f"handoff:{norm_path}#{anchor_str}"
        label = payload.get("summary") or f"{norm_path}#{anchor_str}"
        _upsert_node(
            conn,
            node_id,
            "handoff",
            ev_ts,
            ev_trust,
            label=label,
            area=refs.get("area") if "area" in refs else _UNSET,
            status=payload.get("status") if "status" in payload else _UNSET,
            data_updates=dict(payload),
            fts_enabled=fts_enabled,
        )
        _record_node_event(conn, ev_id, node_id)

        for ref_key, target_kind in (
            ("issue", "issue"),
            ("attempt", "attempt"),
            ("commit", "commit"),
            ("deploy", "deploy"),
        ):
            ref_val = refs.get(ref_key)
            if isinstance(ref_val, str) and ref_val.strip():
                v = ref_val.strip()
                t_node = f"{target_kind}:{v}"
                _ensure_stub_node(
                    conn,
                    t_node,
                    target_kind,
                    ev_ts,
                    fts_enabled,
                    label=v[:12] if target_kind == "commit" else v,
                )
                _upsert_edge(conn, node_id, t_node, "records", ev_trust, ev_id, ev_ts)
        return

    if ev_type == "note.linked":
        note_id = payload.get("note_id") or refs.get("note")
        if not isinstance(note_id, str) or not note_id.strip():
            _mark_skipped(conn, ev_id, "missing_note_id")
            return
        note_id = note_id.strip()
        node_id = f"note:{note_id}"
        label = payload.get("summary") or note_id
        _upsert_node(
            conn,
            node_id,
            "note",
            ev_ts,
            ev_trust,
            label=label,
            area=refs.get("area") if "area" in refs else _UNSET,
            status=payload.get("status") if "status" in payload else _UNSET,
            data_updates=dict(payload),
            fts_enabled=fts_enabled,
        )
        _record_node_event(conn, ev_id, node_id)

        for ref_key, target_kind in (("issue", "issue"), ("attempt", "attempt")):
            ref_val = refs.get(ref_key)
            if isinstance(ref_val, str) and ref_val.strip():
                v = ref_val.strip()
                t_node = f"{target_kind}:{v}"
                _ensure_stub_node(conn, t_node, target_kind, ev_ts, fts_enabled, label=v)
                _upsert_edge(conn, node_id, t_node, "about", ev_trust, ev_id, ev_ts)
        return

    if ev_type in {"folder.file", "manifest.summary"}:
        item_id = payload.get("item_id")
        area = refs.get("area")
        if not isinstance(item_id, str) or not re.fullmatch(r"[0-9a-f]{64}", item_id):
            _mark_skipped(conn, ev_id, "invalid_atlas_item_id")
            return
        data = dict(payload)
        if ev_type == "folder.file":
            kind, node_id = "file", f"atlas-file:{item_id}"
            label = payload.get("path")
            status = "deleted" if payload.get("change") == "deleted" else "present"
            # The viewer groups file paths. Include the source namespace so
            # identically named files in separate workstreams do not collapse.
            data["relative_path"] = label
            data["path"] = f"{payload.get('workstream')}/{payload.get('source')}/{label}"
        else:
            kind, node_id = "data", f"data:atlas:{item_id}"
            label = payload.get("source")
            status = "present"
            data["summary"] = f"{payload.get('file_count')} files, {payload.get('total_bytes')} bytes"
        _upsert_node(conn, node_id, kind, ev_ts, ev_trust, label=label, area=area, status=status,
                     data_updates=data, fts_enabled=fts_enabled)
        _record_node_event(conn, ev_id, node_id)
        if isinstance(area, str) and area.strip():
            area_node = f"area:{area}"
            _ensure_stub_node(conn, area_node, "area", ev_ts, fts_enabled, label=area, area=area)
            conn.execute("DELETE FROM edges WHERE src = ? AND kind = 'in_area' AND dst <> ?", (node_id, area_node))
            conn.execute("DELETE FROM edge_events WHERE src = ? AND kind = 'in_area' AND dst <> ?", (node_id, area_node))
            _upsert_edge(conn, node_id, area_node, "in_area", ev_trust, ev_id, ev_ts)
        return

    if ev_type == "capture.gap":
        node_id = f"gap:{ev_id}"
        label = payload.get("reason") or payload.get("source") or ev_id
        _upsert_node(
            conn,
            node_id,
            "gap",
            ev_ts,
            ev_trust,
            label=label,
            area=refs.get("area") if "area" in refs else _UNSET,
            data_updates=dict(payload),
            fts_enabled=fts_enabled,
        )
        _record_node_event(conn, ev_id, node_id)
        return

    if ev_type == "correction":
        _apply_correction(conn, ev_id, refs, payload, fts_enabled)
        return

    if ev_type == "claim.recorded":
        _project_claim_recorded(conn, ev, fts_enabled)
        return

    if ev_type == "claim.superseded":
        _project_claim_superseded(conn, ev, fts_enabled)
        return

    _mark_skipped(conn, ev_id, f"unknown_event_type:{ev_type}")


def _ingest_segments_in_tx(
    conn: sqlite3.Connection,
    project: str,
    home: str | Path | None,
    *,
    from_zero: bool = False,
) -> dict[str, Any]:
    _ensure_claims_schema(conn)
    _ensure_edge_events_schema(conn)
    segments = pme.list_segments(project, home=home)
    fts_enabled = _has_fts_table(conn)

    stored_offsets: dict[str, int] = {}
    if not from_zero:
        for row in conn.execute("SELECT name, offset FROM segments").fetchall():
            stored_offsets[str(row["name"])] = int(row["offset"])

    new_events = 0
    duplicates = 0
    new_corrupt = 0
    unique_valid_ids: set[str] = set()

    for seg_path in segments:
        seg_name = seg_path.name
        start_offset = 0 if from_zero else stored_offsets.get(seg_name, 0)
        current_offset = start_offset
        seg_new_events = 0
        seg_new_corrupt = 0

        for item, end_offset in pme.iter_events(seg_path, start_offset=start_offset):
            line_start = current_offset
            current_offset = end_offset

            if "_corrupt" in item:
                cur = conn.execute(
                    "INSERT OR IGNORE INTO corrupt(segment, offset, reason) VALUES (?, ?, ?)",
                    (seg_name, int(item.get("offset", line_start)), str(item.get("reason", "corrupt"))),
                )
                if cur.rowcount == 1:
                    new_corrupt += 1
                    seg_new_corrupt += 1
                continue

            ev = pme.upcast(item)
            ev_id = ev["id"]
            unique_valid_ids.add(ev_id)
            issue_col, attempt_col, area_col, package_col, commit_col = _extract_event_columns(ev)
            ev_json = json.dumps(ev, ensure_ascii=False, separators=(",", ":"))
            cur = conn.execute(
                """
                INSERT OR IGNORE INTO events(
                    id, ts, type, trust, segment, offset,
                    issue, attempt, area, package, commit_sha, json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    ev_id,
                    ev["ts"],
                    ev["type"],
                    ev["trust"],
                    seg_name,
                    line_start,
                    issue_col,
                    attempt_col,
                    area_col,
                    package_col,
                    commit_col,
                    ev_json,
                ),
            )
            if cur.rowcount == 0:
                duplicates += 1
                continue

            new_events += 1
            seg_new_events += 1
            _project_event(conn, ev, fts_enabled)

        try:
            file_size = seg_path.stat().st_size
        except OSError:
            file_size = current_offset
        torn_tail = 1 if file_size > current_offset else 0

        conn.execute(
            """
            INSERT INTO segments(name, offset, events, corrupt, torn_tail)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(name) DO UPDATE SET
                offset = excluded.offset,
                events = segments.events + excluded.events,
                corrupt = segments.corrupt + excluded.corrupt,
                torn_tail = excluded.torn_tail
            """,
            (seg_name, current_offset, seg_new_events, seg_new_corrupt, torn_tail),
        )

    # Read the attempt's own area from its events so an inherited area can follow
    # edits to the linked issue, including issues opened after the attempt.
    conn.execute(
        """
        WITH attempt_areas AS (
            SELECT attempt.id, COALESCE(
                (
                    SELECT NULLIF(TRIM(area), '') FROM (
                        SELECT json_extract(e.json, '$.refs.area') AS area, e.rowid AS event_order
                        FROM node_events AS ne JOIN events AS e ON e.id = ne.event_id
                        WHERE ne.node_id = attempt.id
                          AND e.type IN ('attempt.started', 'attempt.finished')
                          AND json_type(e.json, '$.refs.area') IS NOT NULL
                        UNION ALL
                        SELECT json_extract(c.fields, '$.area'), e.rowid
                        FROM node_events AS ne
                        JOIN corrections AS c ON c.target_event = ne.event_id
                        JOIN events AS e ON e.id = c.event_id
                        WHERE ne.node_id = attempt.id AND json_type(c.fields, '$.area') IS NOT NULL
                    )
                    ORDER BY event_order DESC LIMIT 1
                ),
                (
                    SELECT TRIM(issue.area)
                    FROM node_events AS ne JOIN events AS e ON e.id = ne.event_id
                    JOIN nodes AS issue ON issue.id = 'issue:' || TRIM(e.issue)
                    WHERE ne.node_id = attempt.id
                      AND e.type IN ('attempt.started', 'attempt.finished')
                      AND TRIM(issue.area) <> ''
                    ORDER BY e.rowid DESC LIMIT 1
                ),
                '_unassigned'
            ) AS area
            FROM nodes AS attempt WHERE attempt.kind = 'attempt'
        )
        UPDATE nodes SET area = attempt_areas.area
        FROM attempt_areas WHERE nodes.id = attempt_areas.id AND nodes.area IS NOT attempt_areas.area
        """
    )
    unassigned = conn.execute(
        """
        SELECT MIN(first_ts) FROM nodes
        WHERE kind = 'attempt' AND area = '_unassigned' AND NOT EXISTS (
            SELECT 1 FROM nodes
            WHERE id = 'area:_unassigned' AND label = 'Unassigned' AND area = '_unassigned'
        )
        """
    ).fetchone()[0]
    if unassigned is not None:
        _upsert_node(
            conn, "area:_unassigned", "area", unassigned, "pending",
            label="Unassigned", area="_unassigned", fts_enabled=fts_enabled,
        )

    torn_tails = int(
        conn.execute("SELECT COUNT(*) FROM segments WHERE torn_tail != 0").fetchone()[0]
    )
    conn.execute(
        "INSERT OR REPLACE INTO meta(key, value) VALUES ('last_catch_up_at', ?)",
        (_utc_now_iso(),),
    )

    return {
        "segments": len(segments),
        "new_events": new_events,
        "duplicates": duplicates,
        "corrupt": new_corrupt,
        "torn_tails": torn_tails,
        "unique_valid_ids": unique_valid_ids,
    }


def _begin_immediate_with_retry(conn: sqlite3.Connection) -> None:
    deadline = time.monotonic() + (BUSY_TIMEOUT_MS / 1000.0)
    while True:
        try:
            conn.execute("BEGIN IMMEDIATE")
            return
        except sqlite3.OperationalError as exc:
            msg = str(exc).lower()
            if ("locked" in msg or "busy" in msg) and time.monotonic() < deadline:
                time.sleep(0.02)
                continue
            raise


def catch_up(project: str, home: str | Path | None = None) -> dict[str, Any]:
    """Incrementally project new events from segments into the active SQLite generation."""
    t0 = time.monotonic()
    map_dir = _map_dir(project, home)

    while True:
        db_path, _ = _ensure_active_db(project, home)
        conn = _open_db(db_path)
        try:
            _begin_immediate_with_retry(conn)
            latest = _read_current_generation(map_dir)
            if latest is not None and latest[0] != db_path:
                conn.execute("ROLLBACK")
                continue

            stats = _ingest_segments_in_tx(conn, project, home, from_zero=False)
            conn.execute("COMMIT")
            elapsed_ms = round((time.monotonic() - t0) * 1000.0, 2)
            return {
                "segments": stats["segments"],
                "new_events": stats["new_events"],
                "duplicates": stats["duplicates"],
                "corrupt": stats["corrupt"],
                "torn_tails": stats["torn_tails"],
                "elapsed_ms": elapsed_ms,
            }
        except BaseException:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
        finally:
            conn.close()


def _cleanup_old_generations(map_dir: Path, keep_from_gen: int) -> None:
    """Keep the active and immediate previous generation; delete older ones best-effort."""
    if not map_dir.is_dir():
        return
    for entry in map_dir.iterdir():
        if not entry.is_file():
            continue
        gen = _parse_gen_number(entry.name)
        if gen is None or gen >= keep_from_gen:
            continue
        try:
            entry.unlink()
        except PermissionError:
            continue
        except OSError:
            continue
        for suffix in ("-wal", "-shm"):
            sidecar = map_dir / f"{entry.name}{suffix}"
            if sidecar.exists():
                try:
                    sidecar.unlink()
                except OSError:
                    pass


def rebuild(project: str, home: str | Path | None = None) -> dict[str, Any]:
    """Rebuild a fresh SQLite generation from offset 0, validate, and swap CURRENT."""
    t0 = time.monotonic()
    map_dir = _map_dir(project, home)
    map_dir.mkdir(parents=True, exist_ok=True)

    with _FileLock(map_dir / ".init.lock"):
        current = _read_current_generation(map_dir)
        cur_gen = current[1] if current is not None else 0
        next_gen = max(cur_gen, _highest_existing_generation(map_dir)) + 1

        final_name = _gen_filename(next_gen)
        final_path = map_dir / final_name
        building_path = map_dir / f"{final_name}.building"

        for candidate in (
            building_path,
            map_dir / f"{final_name}.building-wal",
            map_dir / f"{final_name}.building-shm",
        ):
            if candidate.exists():
                try:
                    candidate.unlink()
                except OSError:
                    pass

        fts_enabled = _fts5_available()
        conn = _open_db(building_path)
        try:
            _begin_immediate_with_retry(conn)
            _init_schema(conn, generation=next_gen, fts_enabled=fts_enabled)
            stats = _ingest_segments_in_tx(conn, project, home, from_zero=True)
            conn.execute("COMMIT")

            integrity_rows = conn.execute("PRAGMA integrity_check").fetchall()
            if not integrity_rows or [tuple(r) for r in integrity_rows] != [("ok",)]:
                raise RuntimeError(f"Rebuild integrity_check failed: {integrity_rows!r}")

            db_event_count = int(conn.execute("SELECT COUNT(*) FROM events").fetchone()[0])
            expected_count = len(stats["unique_valid_ids"])
            if db_event_count != expected_count:
                raise RuntimeError(
                    f"Rebuild event count mismatch: db={db_event_count} expected={expected_count}"
                )
        except BaseException:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            conn.close()
            for candidate in (
                building_path,
                map_dir / f"{final_name}.building-wal",
                map_dir / f"{final_name}.building-shm",
            ):
                if candidate.exists():
                    try:
                        candidate.unlink()
                    except OSError:
                        pass
            raise
        finally:
            try:
                conn.close()
            except sqlite3.Error:
                pass

        _replace_with_retry(building_path, final_path)
        _atomic_write_text(_current_file(map_dir), final_name + "\n", encoding="utf-8")

        if cur_gen > 0:
            _cleanup_old_generations(map_dir, keep_from_gen=cur_gen)

    elapsed_ms = round((time.monotonic() - t0) * 1000.0, 2)
    return {
        "generation": next_gen,
        "db_path": str(final_path),
        "segments": stats["segments"],
        "events": stats["new_events"],
        "duplicates": stats["duplicates"],
        "corrupt": stats["corrupt"],
        "torn_tails": stats["torn_tails"],
        "elapsed_ms": elapsed_ms,
    }


def open_projection(
    project: str,
    home: str | Path | None = None,
    catch_up: bool = True,
) -> sqlite3.Connection:
    """Open a WAL connection to the active generation (running catch_up first by default)."""
    if catch_up:
        globals()["catch_up"](project, home=home)
    db_path, _ = _ensure_active_db(project, home)
    return _open_db(db_path)


def _row_to_node_dict(row: sqlite3.Row) -> dict[str, Any]:
    try:
        data_obj = json.loads(row["data"]) if row["data"] else {}
        if not isinstance(data_obj, dict):
            data_obj = {}
    except json.JSONDecodeError:
        data_obj = {}
    return {
        "id": row["id"],
        "kind": row["kind"],
        "label": row["label"],
        "area": row["area"],
        "status": row["status"],
        "trust": row["trust"],
        "first_ts": row["first_ts"],
        "last_ts": row["last_ts"],
        "data": data_obj,
    }


def _row_to_edge_dict(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "src": row["src"],
        "dst": row["dst"],
        "kind": row["kind"],
        "trust": row["trust"],
        "event_id": row["event_id"],
        "ts": row["ts"],
    }


def edge_event_ids(conn: sqlite3.Connection) -> dict[tuple[str, str, str], list[str]]:
    """Return supporting event IDs per ``(src, dst, kind)`` edge from projection provenance."""
    has_table = (
        conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'edge_events'"
        ).fetchone()
        is not None
    )
    result: dict[tuple[str, str, str], list[str]] = {}
    if has_table:
        rows = conn.execute(
            """
            SELECT ee.src, ee.dst, ee.kind, ee.event_id
              FROM edge_events ee
              LEFT JOIN events e ON e.id = ee.event_id
             ORDER BY COALESCE(e.ts, ''), COALESCE(e.rowid, ee.rowid), ee.rowid
            """
        ).fetchall()
        for r in rows:
            ev_id = str(r["event_id"])
            if ev_id:
                result.setdefault((str(r["src"]), str(r["dst"]), str(r["kind"])), []).append(ev_id)
    for r in conn.execute("SELECT src, dst, kind, event_id FROM edges").fetchall():
        ev_id = str(r["event_id"])
        if ev_id:
            key = (str(r["src"]), str(r["dst"]), str(r["kind"]))
            lst = result.setdefault(key, [])
            if ev_id not in lst:
                lst.append(ev_id)
    return result


def _extract_claim_anchor(raw_anchor: Any) -> tuple[str, str | None, str | None, dict[str, Any]]:
    if isinstance(raw_anchor, dict):
        raw_path = raw_anchor.get("path")
        norm_path = _normalize_path(raw_path) if isinstance(raw_path, str) and raw_path.strip() else ""
        heading = raw_anchor.get("heading")
        clean_heading = heading.strip() if isinstance(heading, str) and heading.strip() else None
        row_val = raw_anchor.get("row")
        clean_row: str | None = None
        if isinstance(row_val, int) and not isinstance(row_val, bool):
            clean_row = str(row_val)
        elif isinstance(row_val, str) and row_val.strip():
            clean_row = row_val.strip()
        anchor_obj: dict[str, Any] = {}
        if norm_path:
            anchor_obj["path"] = norm_path
        if clean_heading is not None:
            anchor_obj["heading"] = clean_heading
        if row_val is not None and not isinstance(row_val, bool):
            anchor_obj["row"] = row_val
        return norm_path, clean_heading, clean_row, anchor_obj
    if isinstance(raw_anchor, str) and raw_anchor.strip():
        s = raw_anchor.strip()
        if "#" in s:
            p_part, h_part = s.split("#", 1)
            norm_path = _normalize_path(p_part)
            clean_heading = h_part.strip() or None
            obj: dict[str, Any] = {"path": norm_path}
            if clean_heading:
                obj["heading"] = clean_heading
            return norm_path, clean_heading, None, obj
        norm_path = _normalize_path(s)
        return norm_path, None, None, {"path": norm_path}
    return "", None, None, {}


def _mark_claim_node_superseded(
    conn: sqlite3.Connection,
    claim_id: str,
    superseded_by: str | None,
    reason: str | None,
    ts: str,
    actor: str | None,
    fts_enabled: bool,
) -> None:
    node_id = f"claim:{claim_id}"
    row = conn.execute(
        "SELECT label, data FROM nodes WHERE id = ?", (node_id,)
    ).fetchone()
    if row is None:
        return
    try:
        data_dict = json.loads(row["data"]) if row["data"] else {}
        if not isinstance(data_dict, dict):
            data_dict = {}
    except json.JSONDecodeError:
        data_dict = {}
    data_dict["verification_state"] = "superseded"
    data_dict["is_current"] = False
    if superseded_by:
        data_dict["superseded_by"] = superseded_by
    if reason is not None:
        data_dict["superseded_reason"] = reason
    if ts:
        data_dict["superseded_ts"] = ts
    if actor:
        data_dict["superseded_by_actor"] = actor
    conn.execute(
        "UPDATE nodes SET data = ? WHERE id = ?",
        (json.dumps(data_dict, ensure_ascii=False, separators=(",", ":")), node_id),
    )
    _sync_fts_node(conn, node_id, row["label"], data_dict, fts_enabled)


def _project_claim_recorded(conn: sqlite3.Connection, ev: dict[str, Any], fts_enabled: bool) -> None:
    ev_id = ev["id"]
    ev_ts = ev["ts"]
    ev_trust = ev["trust"]
    ev_actor = ev.get("actor") or {}
    refs = ev.get("refs") or {}
    payload = ev.get("payload") or {}

    raw_id = payload.get("id") or refs.get("claim")
    if not isinstance(raw_id, str) or not raw_id.strip():
        _mark_skipped(conn, ev_id, "missing_claim_id")
        return
    claim_id = raw_id.strip()
    node_id = f"claim:{claim_id}"

    kind = str(payload.get("kind") or "wanted").strip()
    subject = str(payload.get("subject") or claim_id).strip()
    workflow_state = str(payload.get("workflow_state") or "proposed").strip()
    verification_state = str(payload.get("verification_state") or "pending").strip()
    actor_val = payload.get("actor") or ev_actor.get("author") or ev_actor.get("lane") or ev_actor.get("host") or "unknown"
    actor_str = str(actor_val).strip()
    claim_time = str(payload.get("time") or ev_ts).strip()
    source_revision = str(payload.get("source_revision") or "").strip()
    reason = str(payload.get("reason") or "")
    evidence = payload.get("evidence")
    evidence_str = str(evidence) if isinstance(evidence, str) and evidence.strip() else None

    raw_sup = payload.get("supersedes")
    supersedes = raw_sup.strip() if isinstance(raw_sup, str) and raw_sup.strip() else None

    anchor_path, anchor_heading, anchor_row, anchor_obj = _extract_claim_anchor(payload.get("anchor"))
    area = refs.get("area") if isinstance(refs.get("area"), str) and refs["area"].strip() else None

    chain_id = claim_id
    if supersedes is not None:
        prev_row = conn.execute(
            "SELECT chain_id, verification_state FROM claims WHERE id = ?",
            (supersedes,),
        ).fetchone()
        chain_id = str(prev_row["chain_id"]) if prev_row is not None else supersedes
        conn.execute(
            """
            UPDATE claims
               SET is_current = 0,
                   superseded_by = CASE WHEN id = ? THEN COALESCE(superseded_by, ?) ELSE superseded_by END,
                   verification_state = CASE WHEN id = ? THEN 'superseded' ELSE verification_state END
             WHERE chain_id = ? OR id = ?
            """,
            (supersedes, claim_id, supersedes, chain_id, supersedes),
        )
        old_chain_rows = conn.execute(
            "SELECT id FROM claims WHERE chain_id = ? OR id = ?",
            (chain_id, supersedes),
        ).fetchall()
        for old_r in old_chain_rows:
            _mark_claim_node_superseded(
                conn,
                str(old_r["id"]),
                claim_id if str(old_r["id"]) == supersedes else None,
                reason if str(old_r["id"]) == supersedes else None,
                claim_time,
                actor_str,
                fts_enabled,
            )

    # Handle out-of-order segments where a successor or claim.superseded was already ingested.
    succ_row = conn.execute(
        "SELECT id, chain_id FROM claims WHERE supersedes = ?",
        (claim_id,),
    ).fetchone()
    sup_ev_row = conn.execute(
        """
        SELECT json FROM events
         WHERE type = 'claim.superseded'
           AND json_extract(json, '$.payload.claim_id') = ?
         ORDER BY rowid DESC LIMIT 1
        """,
        (claim_id,),
    ).fetchone()

    superseded_by: str | None = None
    is_current = 1
    if succ_row is not None:
        is_current = 0
        superseded_by = str(succ_row["id"])
        chain_id = str(succ_row["chain_id"])
        verification_state = "superseded"
    elif sup_ev_row is not None:
        is_current = 0
        verification_state = "superseded"
        try:
            sup_payload = json.loads(sup_ev_row["json"]).get("payload") or {}
            if isinstance(sup_payload.get("superseded_by"), str):
                superseded_by = sup_payload["superseded_by"]
        except json.JSONDecodeError:
            pass
    elif verification_state == "superseded":
        is_current = 0

    if verification_state == "verified":
        node_trust = _strongest_trust(ev_trust, "verified")
        edge_trust = "verified"
    elif verification_state == "pending":
        node_trust = "pending"
        edge_trust = "pending"
    else:
        node_trust = ev_trust if ev_trust in TRUST_RANK else "pending"
        edge_trust = node_trust

    node_data = dict(payload)
    node_data["verification_state"] = verification_state
    node_data["chain_id"] = chain_id
    node_data["is_current"] = bool(is_current)
    if superseded_by is not None:
        node_data["superseded_by"] = superseded_by

    _upsert_node(
        conn,
        node_id,
        "claim",
        ev_ts,
        node_trust,
        label=subject,
        area=area if area is not None else _UNSET,
        status=workflow_state,
        data_updates=node_data,
        fts_enabled=fts_enabled,
    )
    _record_node_event(conn, ev_id, node_id)

    conn.execute(
        """
        INSERT OR REPLACE INTO claims(
            id, node_id, chain_id, kind, subject, workflow_state, verification_state,
            actor, time, source_revision, anchor_path, anchor_heading, anchor_row,
            anchor_json, reason, supersedes, superseded_by, evidence, area, event_id, is_current
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            claim_id,
            node_id,
            chain_id,
            kind,
            subject,
            workflow_state,
            verification_state,
            actor_str,
            claim_time,
            source_revision,
            anchor_path,
            anchor_heading,
            anchor_row,
            json.dumps(anchor_obj, ensure_ascii=False, separators=(",", ":")),
            reason,
            supersedes,
            superseded_by,
            evidence_str,
            area,
            ev_id,
            is_current,
        ),
    )

    if anchor_path:
        f_node = f"file:{anchor_path}"
        _ensure_stub_node(conn, f_node, "file", ev_ts, fts_enabled, label=anchor_path, area=area)
        _upsert_edge(conn, node_id, f_node, "anchored_at", edge_trust, ev_id, ev_ts)

    handoff_ref = refs.get("handoff")
    if isinstance(handoff_ref, str) and handoff_ref.strip():
        h_clean = handoff_ref.strip()
        h_node = f"handoff:{h_clean}"
        _ensure_stub_node(conn, h_node, "handoff", ev_ts, fts_enabled, label=h_clean, area=area)
        _upsert_edge(conn, node_id, h_node, "anchored_at", edge_trust, ev_id, ev_ts)

    if area is not None:
        a_node = f"area:{area}"
        _ensure_stub_node(conn, a_node, "area", ev_ts, fts_enabled, label=area, area=area)
        _upsert_edge(conn, node_id, a_node, "in_area", edge_trust, ev_id, ev_ts)

    issue_ref = refs.get("issue")
    if isinstance(issue_ref, str) and issue_ref.strip():
        i_clean = issue_ref.strip()
        i_node = f"issue:{i_clean}"
        _ensure_stub_node(conn, i_node, "issue", ev_ts, fts_enabled, label=i_clean, area=area)
        _upsert_edge(conn, node_id, i_node, "about", edge_trust, ev_id, ev_ts)

    commit_ref = refs.get("commit")
    if isinstance(commit_ref, str) and commit_ref.strip():
        c_clean = commit_ref.strip()
        c_node = f"commit:{c_clean}"
        _ensure_stub_node(conn, c_node, "commit", ev_ts, fts_enabled, label=c_clean[:12])
        _upsert_edge(conn, node_id, c_node, "cites", edge_trust, ev_id, ev_ts)

    if supersedes is not None:
        s_node = f"claim:{supersedes}"
        _ensure_stub_node(conn, s_node, "claim", ev_ts, fts_enabled, label=supersedes)
        _upsert_edge(conn, node_id, s_node, "supersedes", edge_trust, ev_id, ev_ts)


def _project_claim_superseded(conn: sqlite3.Connection, ev: dict[str, Any], fts_enabled: bool) -> None:
    ev_id = ev["id"]
    ev_ts = ev["ts"]
    ev_trust = ev["trust"]
    refs = ev.get("refs") or {}
    payload = ev.get("payload") or {}

    raw_target = payload.get("claim_id") or payload.get("id") or refs.get("claim")
    if not isinstance(raw_target, str) or not raw_target.strip():
        _mark_skipped(conn, ev_id, "missing_claim_id")
        return
    target_id = raw_target.strip()
    sup_by_raw = payload.get("superseded_by")
    sup_by = sup_by_raw.strip() if isinstance(sup_by_raw, str) and sup_by_raw.strip() else None
    reason = payload.get("reason")
    actor_val = payload.get("actor") or (ev.get("actor") or {}).get("author")
    actor_str = str(actor_val).strip() if isinstance(actor_val, str) and actor_val.strip() else None
    sup_time = str(payload.get("time") or ev_ts)

    conn.execute(
        """
        UPDATE claims
           SET verification_state = 'superseded',
               superseded_by = COALESCE(?, superseded_by),
               is_current = 0
         WHERE id = ?
        """,
        (sup_by, target_id),
    )
    _mark_claim_node_superseded(
        conn,
        target_id,
        sup_by,
        str(reason) if reason is not None else None,
        sup_time,
        actor_str,
        fts_enabled,
    )
    _record_node_event(conn, ev_id, f"claim:{target_id}")

    if sup_by is not None:
        new_node = f"claim:{sup_by}"
        old_node = f"claim:{target_id}"
        _ensure_stub_node(conn, new_node, "claim", ev_ts, fts_enabled, label=sup_by)
        _ensure_stub_node(conn, old_node, "claim", ev_ts, fts_enabled, label=target_id)
        _upsert_edge(conn, new_node, old_node, "supersedes", ev_trust, ev_id, ev_ts)


def get_node(
    project: str,
    node_id: str,
    edge_limit: int = 50,
    home: str | Path | None = None,
    catch_up: bool = True,
) -> dict[str, Any] | None:
    """Return a plain dict for ``node_id`` including bounded incident edges, or None."""
    conn = open_projection(project, home=home, catch_up=catch_up)
    try:
        row = conn.execute(
            "SELECT id, kind, label, area, status, trust, first_ts, last_ts, data FROM nodes WHERE id = ?",
            (node_id,),
        ).fetchone()
        if row is None:
            return None
        node_dict = _row_to_node_dict(row)
        lim = max(0, int(edge_limit))
        edge_rows = conn.execute(
            """
            SELECT src, dst, kind, trust, event_id, ts
              FROM edges
             WHERE src = ? OR dst = ?
             ORDER BY ts DESC, rowid DESC
             LIMIT ?
            """,
            (node_id, node_id, lim),
        ).fetchall()
        node_dict["edges"] = [_row_to_edge_dict(r) for r in edge_rows]
        return node_dict
    finally:
        conn.close()


def neighbors(
    project: str,
    node_id: str,
    kinds: Iterable[str] | str | None = None,
    limit: int = 50,
    home: str | Path | None = None,
    catch_up: bool = True,
) -> list[dict[str, Any]]:
    """Return bounded list of neighbor records connected to ``node_id``."""
    conn = open_projection(project, home=home, catch_up=catch_up)
    try:
        lim = max(0, int(limit))
        if lim == 0:
            return []

        kind_list: list[str] | None = None
        if kinds is not None:
            if isinstance(kinds, str):
                kind_list = [kinds]
            else:
                kind_list = [str(k) for k in kinds]
            if not kind_list:
                return []

        params: list[Any] = [node_id, node_id]
        kind_clause = ""
        if kind_list is not None:
            placeholders = ",".join("?" for _ in kind_list)
            kind_clause = f" AND kind IN ({placeholders})"
            params.extend(kind_list)
        params.append(lim)

        edge_rows = conn.execute(
            f"""
            SELECT src, dst, kind, trust, event_id, ts
              FROM edges
             WHERE (src = ? OR dst = ?){kind_clause}
             ORDER BY ts DESC, rowid DESC
             LIMIT ?
            """,
            params,
        ).fetchall()

        other_ids = list(
            {
                r["dst"] if r["src"] == node_id else r["src"]
                for r in edge_rows
            }
        )
        nodes_by_id: dict[str, dict[str, Any]] = {}
        if other_ids:
            placeholders = ",".join("?" for _ in other_ids)
            node_rows = conn.execute(
                f"SELECT id, kind, label, area, status, trust, first_ts, last_ts, data FROM nodes WHERE id IN ({placeholders})",
                other_ids,
            ).fetchall()
            nodes_by_id = {nr["id"]: _row_to_node_dict(nr) for nr in node_rows}

        result: list[dict[str, Any]] = []
        for er in edge_rows:
            direction = "out" if er["src"] == node_id else "in"
            other_id = er["dst"] if direction == "out" else er["src"]
            other_node = nodes_by_id.get(other_id)
            result.append(
                {
                    "id": other_id,
                    "direction": direction,
                    "edge_kind": er["kind"],
                    "edge_trust": er["trust"],
                    "event_id": er["event_id"],
                    "ts": er["ts"],
                    "edge": _row_to_edge_dict(er),
                    "node": other_node,
                }
            )
        return result
    finally:
        conn.close()


def timeline(
    project: str,
    issue: str | None = None,
    area: str | None = None,
    limit: int = 50,
    home: str | Path | None = None,
    catch_up: bool = True,
) -> list[dict[str, Any]]:
    """Return events newest-first, optionally filtered by issue and/or area."""
    conn = open_projection(project, home=home, catch_up=catch_up)
    try:
        lim = max(0, int(limit))
        if lim == 0:
            return []

        clauses: list[str] = []
        params: list[Any] = []

        if issue is not None:
            issue_val = issue[6:] if issue.startswith("issue:") else issue
            clauses.append("(issue = ? OR issue = ?)")
            params.extend([issue_val, issue])

        if area is not None:
            area_val = area[5:] if area.startswith("area:") else area
            clauses.append("(area = ? OR area = ?)")
            params.extend([area_val, area])

        where_sql = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        params.append(lim)

        rows = conn.execute(
            f"""
            SELECT id, ts, type, trust, segment, offset, issue, attempt, area, package, commit_sha, json
              FROM events
              {where_sql}
             ORDER BY ts DESC, rowid DESC
             LIMIT ?
            """,
            params,
        ).fetchall()

        results: list[dict[str, Any]] = []
        for r in rows:
            try:
                ev_obj = json.loads(r["json"]) if r["json"] else {}
                if not isinstance(ev_obj, dict):
                    ev_obj = {}
            except json.JSONDecodeError:
                ev_obj = {}
            results.append(
                {
                    "id": r["id"],
                    "ts": r["ts"],
                    "type": r["type"],
                    "trust": r["trust"],
                    "segment": r["segment"],
                    "offset": r["offset"],
                    "issue": r["issue"],
                    "attempt": r["attempt"],
                    "area": r["area"],
                    "package": r["package"],
                    "commit_sha": r["commit_sha"],
                    "actor": ev_obj.get("actor", {}),
                    "refs": ev_obj.get("refs", {}),
                    "causes": ev_obj.get("causes", []),
                    "payload": ev_obj.get("payload", {}),
                }
            )
        return results
    finally:
        conn.close()


def _build_fts_query(text: str) -> str:
    tokens = [tok for tok in text.strip().split() if tok]
    if not tokens:
        return ""
    quoted = []
    for tok in tokens:
        escaped = tok.replace('"', '""')
        quoted.append(f'"{escaped}"*')
    return " ".join(quoted)


def _escape_like(text: str) -> str:
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def search(
    project: str,
    text: str,
    limit: int = 20,
    home: str | Path | None = None,
    catch_up: bool = True,
) -> list[dict[str, Any]]:
    """Search nodes by label/text using FTS5 when enabled, or LIKE fallback otherwise."""
    conn = open_projection(project, home=home, catch_up=catch_up)
    try:
        lim = max(0, int(limit))
        query = (text or "").strip()
        if lim == 0 or not query:
            return []

        meta = _get_meta_dict(conn)
        use_fts = meta.get("fts") == "on" and _has_fts_table(conn)

        if use_fts:
            fts_query = _build_fts_query(query)
            if fts_query:
                try:
                    rows = conn.execute(
                        """
                        SELECT n.id, n.kind, n.label, n.area, n.status, n.trust,
                               n.first_ts, n.last_ts, n.data
                          FROM nodes_fts f
                          JOIN nodes n ON n.id = f.id
                         WHERE nodes_fts MATCH ?
                         ORDER BY bm25(nodes_fts), n.last_ts DESC
                         LIMIT ?
                        """,
                        (fts_query, lim),
                    ).fetchall()
                    return [_row_to_node_dict(r) for r in rows]
                except sqlite3.OperationalError:
                    pass

        like_pat = f"%{_escape_like(query)}%"
        rows = conn.execute(
            """
            SELECT id, kind, label, area, status, trust, first_ts, last_ts, data
              FROM nodes
             WHERE label LIKE ? ESCAPE '\\' OR data LIKE ? ESCAPE '\\'
             ORDER BY last_ts DESC, rowid DESC
             LIMIT ?
            """,
            (like_pat, like_pat, lim),
        ).fetchall()
        return [_row_to_node_dict(r) for r in rows]
    finally:
        conn.close()


def health(
    project: str,
    home: str | Path | None = None,
    catch_up: bool = True,
) -> dict[str, Any]:
    """Return projection health metrics including node kind counts, segments, errors, generation."""
    conn = open_projection(project, home=home, catch_up=catch_up)
    try:
        meta = _get_meta_dict(conn)
        kind_rows = conn.execute(
            "SELECT kind, COUNT(*) AS cnt FROM nodes GROUP BY kind ORDER BY kind"
        ).fetchall()
        nodes_by_kind = {str(r["kind"]): int(r["cnt"]) for r in kind_rows}

        total_nodes = sum(nodes_by_kind.values())
        total_edges = int(conn.execute("SELECT COUNT(*) FROM edges").fetchone()[0])
        total_events = int(conn.execute("SELECT COUNT(*) FROM events").fetchone()[0])
        segments_count = int(conn.execute("SELECT COUNT(*) FROM segments").fetchone()[0])
        corrupt_count = int(conn.execute("SELECT COUNT(*) FROM corrupt").fetchone()[0])
        torn_tails = int(
            conn.execute("SELECT COUNT(*) FROM segments WHERE torn_tail != 0").fetchone()[0]
        )
        skipped_count = int(conn.execute("SELECT COUNT(*) FROM skipped").fetchone()[0])

        gen_str = meta.get("generation", "0")
        generation = int(gen_str) if gen_str.isdigit() else 0
        last_catch_up = meta.get("last_catch_up_at") or None

        return {
            "project": project,
            "generation": generation,
            "schema_version": int(meta.get("schema_version", str(SCHEMA_VERSION))),
            "fts": meta.get("fts", "off"),
            "last_catch_up_at": last_catch_up,
            "nodes": total_nodes,
            "nodes_by_kind": nodes_by_kind,
            "edges": total_edges,
            "events": total_events,
            "segments": segments_count,
            "corrupt": corrupt_count,
            "torn_tails": torn_tails,
            "skipped": skipped_count,
        }
    finally:
        conn.close()


def _row_to_claim_dict(row: sqlite3.Row) -> dict[str, Any]:
    try:
        anchor_obj = json.loads(row["anchor_json"]) if row["anchor_json"] else {}
        if not isinstance(anchor_obj, dict):
            anchor_obj = {}
    except json.JSONDecodeError:
        anchor_obj = {}
    item: dict[str, Any] = {
        "id": row["id"],
        "node_id": row["node_id"],
        "chain_id": row["chain_id"],
        "kind": row["kind"],
        "subject": row["subject"],
        "workflow_state": row["workflow_state"],
        "verification_state": row["verification_state"],
        "actor": row["actor"],
        "time": row["time"],
        "source_revision": row["source_revision"],
        "anchor": anchor_obj,
        "reason": row["reason"],
        "supersedes": row["supersedes"],
        "superseded_by": row["superseded_by"],
        "evidence": row["evidence"],
        "area": row["area"],
        "event_id": row["event_id"],
        "is_current": bool(row["is_current"]),
    }
    return item


def get_claim(
    project: str,
    claim_id: str,
    *,
    home: str | Path | None = None,
    catch_up: bool = True,
) -> dict[str, Any] | None:
    """Return a projected claim record by id (with optional ``claim:`` prefix), or None."""
    clean_id = claim_id[6:] if isinstance(claim_id, str) and claim_id.startswith("claim:") else claim_id
    if not isinstance(clean_id, str) or not clean_id.strip():
        return None
    conn = open_projection(project, home=home, catch_up=catch_up)
    try:
        _ensure_claims_schema(conn)
        row = conn.execute(
            """
            SELECT c.*, e.json AS event_json
              FROM claims c
              JOIN events e ON e.id = c.event_id
             WHERE c.id = ?
            """,
            (clean_id.strip(),),
        ).fetchone()
        if row is None:
            return None
        out = _row_to_claim_dict(row)
        try:
            ev_obj = json.loads(row["event_json"]) if row["event_json"] else {}
            out["event_refs"] = ev_obj.get("refs") if isinstance(ev_obj.get("refs"), dict) else {}
        except json.JSONDecodeError:
            out["event_refs"] = {}
        return out
    finally:
        conn.close()


def list_claims(
    project: str,
    *,
    current_only: bool = False,
    chain_id: str | None = None,
    kind: str | None = None,
    workflow_state: str | None = None,
    verification_state: str | None = None,
    area: str | None = None,
    anchor_path: str | None = None,
    home: str | Path | None = None,
    catch_up: bool = True,
) -> list[dict[str, Any]]:
    """Query projected claims, optionally filtered to current chain heads or attributes."""
    conn = open_projection(project, home=home, catch_up=catch_up)
    try:
        _ensure_claims_schema(conn)
        clauses: list[str] = []
        params: list[Any] = []
        if current_only:
            clauses.append("is_current = 1 AND verification_state <> 'superseded'")
        if chain_id is not None:
            clauses.append("chain_id = ?")
            params.append(chain_id)
        if kind is not None:
            clauses.append("kind = ?")
            params.append(kind)
        if workflow_state is not None:
            clauses.append("workflow_state = ?")
            params.append(workflow_state)
        if verification_state is not None:
            clauses.append("verification_state = ?")
            params.append(verification_state)
        if area is not None:
            clauses.append("area = ?")
            params.append(area)
        if anchor_path is not None:
            clauses.append("anchor_path = ?")
            params.append(_normalize_path(anchor_path))

        where_sql = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        rows = conn.execute(
            f"SELECT * FROM claims{where_sql} ORDER BY time ASC, rowid ASC",
            params,
        ).fetchall()
        return [_row_to_claim_dict(r) for r in rows]
    finally:
        conn.close()


def current_claims(
    project: str,
    *,
    kind: str | None = None,
    workflow_state: str | None = None,
    verification_state: str | None = None,
    area: str | None = None,
    anchor_path: str | None = None,
    home: str | Path | None = None,
    catch_up: bool = True,
) -> list[dict[str, Any]]:
    """Return the latest non-superseded claim for each claim chain."""
    return list_claims(
        project,
        current_only=True,
        kind=kind,
        workflow_state=workflow_state,
        verification_state=verification_state,
        area=area,
        anchor_path=anchor_path,
        home=home,
        catch_up=catch_up,
    )


def claim_chain(
    project: str,
    claim_id: str,
    *,
    home: str | Path | None = None,
    catch_up: bool = True,
) -> dict[str, Any] | None:
    """Return full chronological history and current head for the chain containing ``claim_id``."""
    clean_id = claim_id[6:] if isinstance(claim_id, str) and claim_id.startswith("claim:") else claim_id
    if not isinstance(clean_id, str) or not clean_id.strip():
        return None
    conn = open_projection(project, home=home, catch_up=catch_up)
    try:
        _ensure_claims_schema(conn)
        seed = conn.execute(
            "SELECT chain_id FROM claims WHERE id = ?",
            (clean_id.strip(),),
        ).fetchone()
        if seed is None:
            return None
        cid = str(seed["chain_id"])
        rows = conn.execute(
            "SELECT * FROM claims WHERE chain_id = ? ORDER BY rowid ASC",
            (cid,),
        ).fetchall()
        history = [_row_to_claim_dict(r) for r in rows]
        current = next((item for item in reversed(history) if item["is_current"]), history[-1] if history else None)
        return {
            "chain_id": cid,
            "current": current,
            "history": history,
        }
    finally:
        conn.close()


def _has_table(conn: sqlite3.Connection, table_name: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
        (table_name,),
    ).fetchone()
    return row is not None


def _node_event_ids_map(conn: sqlite3.Connection) -> dict[str, list[str]]:
    result: dict[str, list[str]] = {}
    if not _has_table(conn, "node_events"):
        return result
    rows = conn.execute(
        """
        SELECT ne.node_id, ne.event_id
          FROM node_events ne
          LEFT JOIN events e ON e.id = ne.event_id
         ORDER BY COALESCE(e.ts, ''), COALESCE(e.rowid, ne.rowid), ne.rowid
        """
    ).fetchall()
    for r in rows:
        nid = str(r["node_id"])
        eid = str(r["event_id"])
        if eid:
            lst = result.setdefault(nid, [])
            if eid not in lst:
                lst.append(eid)
    return result


def snapshot_state(conn: sqlite3.Connection) -> dict[str, Any]:
    """Read a consistent projection snapshot from an open connection."""
    meta = _get_meta_dict(conn)
    db_generation = meta.get("generation", "0")
    ev_rev_row = conn.execute("SELECT COALESCE(MAX(rowid), 0) AS rev, MAX(ts) AS max_ts FROM events").fetchone()
    event_revision = int(ev_rev_row["rev"]) if ev_rev_row is not None else 0
    latest_event_ts = str(ev_rev_row["max_ts"]) if ev_rev_row is not None and ev_rev_row["max_ts"] else None

    node_rows = conn.execute(
        "SELECT id, kind, label, area, status, trust, first_ts, last_ts, data FROM nodes ORDER BY last_ts DESC, id ASC"
    ).fetchall()
    nodes = [_row_to_node_dict(r) for r in node_rows]

    edge_rows = conn.execute(
        "SELECT src, dst, kind, trust, event_id, ts FROM edges ORDER BY ts DESC, rowid DESC"
    ).fetchall()
    edges = [_row_to_edge_dict(r) for r in edge_rows]

    edge_events = edge_event_ids(conn)
    node_events = _node_event_ids_map(conn)

    claims_list: list[dict[str, Any]] = []
    if _has_table(conn, "claims"):
        claim_rows = conn.execute(
            "SELECT * FROM claims ORDER BY time DESC, rowid DESC"
        ).fetchall()
        claims_list = [_row_to_claim_dict(r) for r in claim_rows]

    attempt_actors: dict[str, dict[str, str]] = {}
    attempt_event_rows = conn.execute(
        """
        SELECT COALESCE(NULLIF(TRIM(attempt), ''), NULLIF(TRIM(package), '')) AS attempt_id,
               issue, package, json_extract(json, '$.actor') AS actor_json
          FROM events
         WHERE type IN ('attempt.started', 'attempt.finished')
         ORDER BY ts ASC, rowid ASC
        """
    ).fetchall()
    for row in attempt_event_rows:
        att_id = row["attempt_id"]
        if not att_id:
            continue
        nid = f"attempt:{att_id}"
        info = attempt_actors.setdefault(nid, {})
        if row["issue"] and str(row["issue"]).strip():
            info.setdefault("issue", str(row["issue"]).strip())
        if row["package"] and str(row["package"]).strip():
            info.setdefault("package", str(row["package"]).strip())
        raw_actor = row["actor_json"]
        if isinstance(raw_actor, str) and raw_actor:
            try:
                actor_obj = json.loads(raw_actor)
            except json.JSONDecodeError:
                actor_obj = None
            if isinstance(actor_obj, dict):
                for key in ("lane", "model", "effort"):
                    val = actor_obj.get(key)
                    if isinstance(val, str) and val.strip():
                        info[key] = val.strip()

    decision_actors: dict[str, dict[str, str]] = {}
    dec_event_rows = conn.execute(
        """
        SELECT id, issue, attempt, package,
               json_extract(json, '$.actor') AS actor_json,
               json_extract(json, '$.refs') AS refs_json
          FROM events
         WHERE type = 'decision.recorded'
         ORDER BY ts ASC, rowid ASC
        """
    ).fetchall()
    for row in dec_event_rows:
        refs_obj: dict[str, Any] = {}
        if isinstance(row["refs_json"], str) and row["refs_json"]:
            try:
                parsed_refs = json.loads(row["refs_json"])
                if isinstance(parsed_refs, dict):
                    refs_obj = parsed_refs
            except json.JSONDecodeError:
                pass
        dec_id = refs_obj.get("decision") or refs_obj.get("package") or row["package"]
        if not isinstance(dec_id, str) or not dec_id.strip():
            continue
        nid = f"decision:{dec_id.strip()}"
        info = decision_actors.setdefault(nid, {})
        for ref_key, col_val in (("issue", row["issue"]), ("attempt", row["attempt"]), ("package", row["package"])):
            val = refs_obj.get(ref_key) or col_val
            if isinstance(val, str) and val.strip():
                info.setdefault(ref_key, val.strip())
        raw_actor = row["actor_json"]
        if isinstance(raw_actor, str) and raw_actor:
            try:
                actor_obj = json.loads(raw_actor)
            except json.JSONDecodeError:
                actor_obj = None
            if isinstance(actor_obj, dict):
                for key in ("model", "effort", "lane"):
                    val = actor_obj.get(key)
                    if isinstance(val, str) and val.strip():
                        info[key] = val.strip()

    return {
        "meta": meta,
        "db_generation": db_generation,
        "event_revision": event_revision,
        "latest_event_ts": latest_event_ts,
        "nodes": nodes,
        "edges": edges,
        "edge_events": edge_events,
        "node_events": node_events,
        "claims": claims_list,
        "attempt_actors": attempt_actors,
        "decision_actors": decision_actors,
    }


def search_with_events(
    project: str,
    text: str,
    limit: int = 20,
    home: str | Path | None = None,
    catch_up: bool = True,
) -> list[dict[str, Any]]:
    """Search nodes via FTS5 (or LIKE fallback) and attach supporting event IDs."""
    conn = open_projection(project, home=home, catch_up=catch_up)
    try:
        lim = max(0, int(limit))
        query = (text or "").strip()
        if lim == 0 or not query:
            return []

        meta = _get_meta_dict(conn)
        use_fts = meta.get("fts") == "on" and _has_fts_table(conn)
        matched_rows: list[sqlite3.Row] | None = None

        if use_fts:
            fts_query = _build_fts_query(query)
            if fts_query:
                try:
                    matched_rows = conn.execute(
                        """
                        SELECT n.id, n.kind, n.label, n.area, n.status, n.trust,
                               n.first_ts, n.last_ts, n.data
                          FROM nodes_fts f
                          JOIN nodes n ON n.id = f.id
                         WHERE nodes_fts MATCH ?
                         ORDER BY bm25(nodes_fts, 2.0, 1.0), n.last_ts DESC
                         LIMIT ?
                        """,
                        (fts_query, lim),
                    ).fetchall()
                except sqlite3.OperationalError:
                    matched_rows = None

        if matched_rows is None:
            like_pat = f"%{_escape_like(query)}%"
            matched_rows = conn.execute(
                """
                SELECT id, kind, label, area, status, trust, first_ts, last_ts, data
                  FROM nodes
                 WHERE label LIKE ? ESCAPE '\\' OR data LIKE ? ESCAPE '\\'
                 ORDER BY last_ts DESC, rowid DESC
                 LIMIT ?
                """,
                (like_pat, like_pat, lim),
            ).fetchall()

        nodes = [_row_to_node_dict(r) for r in matched_rows]
        if not nodes:
            return []

        node_ids = [n["id"] for n in nodes]
        ev_by_node: dict[str, list[str]] = {}
        if _has_table(conn, "node_events"):
            placeholders = ",".join("?" for _ in node_ids)
            ev_rows = conn.execute(
                f"""
                SELECT ne.node_id, ne.event_id
                  FROM node_events ne
                  LEFT JOIN events e ON e.id = ne.event_id
                 WHERE ne.node_id IN ({placeholders})
                 ORDER BY COALESCE(e.ts, ''), COALESCE(e.rowid, ne.rowid), ne.rowid
                """,
                node_ids,
            ).fetchall()
            for r in ev_rows:
                nid = str(r["node_id"])
                eid = str(r["event_id"])
                if eid:
                    lst = ev_by_node.setdefault(nid, [])
                    if eid not in lst:
                        lst.append(eid)

        for n in nodes:
            n["event_ids"] = ev_by_node.get(n["id"], [])
        return nodes
    finally:
        conn.close()
