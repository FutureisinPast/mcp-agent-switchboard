"""project_atlas_memory.py

Generate the written Atlas memory summary (ATLAS.md) and compact agent brief
from one consistent SQLite projection snapshot. Stdlib-only plus existing
project_map / project_atlas modules; never imports ``agent_broker_mcp``.
"""

from __future__ import annotations

from collections import Counter
from contextlib import closing
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
from typing import Any, Iterable

from project_atlas_registry import registry_path
import project_map_events as pme
import project_map_index as pmi
import project_notes
import project_resolver


_RE_WIN_ABS = re.compile(r"(?<![A-Za-z0-9_])[A-Za-z]:(?:/(?!\/)|\\)[^\s'\"`<>|;,\)\]]*")
_RE_UNC_PATH = re.compile(r"(?:^|(?<=[\s'\"`(=,:]))\\\\[^\s'\"`<>|;,\)\]]+")
_RE_USERS_SEG = re.compile(
    r"(?<![A-Za-z0-9_.-])(?:\\Users\\|/Users/)[^/\\\s'\"`<>|;,\)\]]+(?:[/\\][^\s'\"`<>|;,\)\]]*)*"
)
_RE_UNIX_ABS = re.compile(
    r"(?:^|(?<=[\s'\"`(=,:]))(?:/(?:Users|home)/[^/\s'\"`<>|;,\)\]]+(?:/[^\s'\"`<>|;,\)\]]*)*"
    r"|/(?:etc|var|tmp|opt|usr|root|private|mnt|Volumes)(?:/[^\s'\"`<>|;,\)\]]*)+)"
)
_RE_EMAIL = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
_RE_IPV4 = re.compile(
    r"\b(?:(?:25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)\.){3}(?:25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)\b"
)
_RE_HEX_SECRET = re.compile(r"(?<![A-Za-z0-9:/_-])[0-9a-fA-F]{32,}(?![A-Za-z0-9_-])")

_CLOSED_ISSUE_STATUSES = frozenset({"closed", "done", "resolved", "dropped", "completed"})
_HOLD_ISSUE_STATUSES = frozenset({"on_hold", "hold", "held", "blocked", "deferred"})
_PENDING_ATTEMPT_STATUSES = frozenset({"running", "pending", "queued"})

ALLOWED_ITEM_FIELDS: frozenset[str] = frozenset(
    {
        "id",
        "kind",
        "claim_kind",
        "state",
        "workflow_state",
        "verification_state",
        "trust",
        "verdict",
        "pending",
        "is_current",
        "date",
        "first_ts",
        "last_ts",
        "title",
        "summary",
        "reason",
        "evidence",
        "model",
        "effort",
        "lane",
        "area",
        "anchor",
        "supersedes",
        "superseded_by",
        "via",
        "event_ids",
    }
)
_CAPPED_TEXT_FIELDS: frozenset[str] = frozenset({"title", "summary", "reason", "evidence", "anchor"})
_MAX_FIELD_LEN = 200


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def collect_known_commits(
    nodes: Iterable[dict[str, Any]],
    edges: Iterable[dict[str, Any]] = (),
) -> set[str]:
    """Collect commit SHAs so redaction keeps valid commit identifiers intact."""
    shas: set[str] = set()
    for node in nodes:
        nid = str(node.get("id") or "")
        if nid.startswith("commit:"):
            sha = nid[len("commit:") :].strip()
            if sha:
                shas.add(sha)
        data = node.get("data")
        if isinstance(data, dict):
            for key in ("sha", "result_commit", "base_commit", "parent_sha"):
                val = data.get(key)
                if isinstance(val, str) and val.strip():
                    shas.add(val.strip())
    for edge in edges:
        for ep in (edge.get("src"), edge.get("dst")):
            if isinstance(ep, str) and ep.startswith("commit:"):
                sha = ep[len("commit:") :].strip()
                if sha:
                    shas.add(sha)
    return shas


def redact_text(
    text: str,
    redact_terms: Iterable[str] = (),
    *,
    known_commits: Iterable[str] = (),
) -> str:
    """Apply existing project_map redaction plus local-path and PII scrubbing."""
    if not text:
        return ""
    terms = [t for t in redact_terms if isinstance(t, str) and t]
    known = set(known_commits)

    out, _ = pme._redact_string(text, terms)
    out = _RE_WIN_ABS.sub("<local>", out)
    out = _RE_UNC_PATH.sub("<local>", out)
    out = _RE_USERS_SEG.sub("<local>", out)
    out = _RE_UNIX_ABS.sub("<local>", out)
    out = _RE_EMAIL.sub("[email]", out)
    out = _RE_IPV4.sub("[ip]", out)

    def _hex_repl(match: re.Match[str]) -> str:
        tok = match.group(0)
        return tok if tok in known else pme.REDACTION_REPLACEMENT

    out = _RE_HEX_SECRET.sub(_hex_repl, out)
    return out


def redact_value(
    value: Any,
    redact_terms: Iterable[str] = (),
    *,
    known_commits: Iterable[str] = (),
) -> Any:
    """Recursively apply redaction to strings inside nested JSON-like values."""
    if isinstance(value, str):
        return redact_text(value, redact_terms, known_commits=known_commits)
    if isinstance(value, list):
        return [redact_value(v, redact_terms, known_commits=known_commits) for v in value]
    if isinstance(value, dict):
        return {
            str(k): redact_value(v, redact_terms, known_commits=known_commits)
            for k, v in value.items()
        }
    return value


def cap_text(
    value: Any,
    max_len: int = _MAX_FIELD_LEN,
    *,
    redact_terms: Iterable[str] = (),
    known_commits: Iterable[str] = (),
) -> str:
    """Collapse whitespace, redact secrets/paths, and cap length at ``max_len``."""
    if value is None:
        return ""
    collapsed = " ".join(str(value).split())
    if not collapsed:
        return ""
    cleaned = redact_text(collapsed, redact_terms, known_commits=known_commits)
    if len(cleaned) <= max_len:
        return cleaned
    if max_len <= 3:
        return cleaned[:max_len]
    return cleaned[: max_len - 3].rstrip() + "..."


def format_anchor_text(anchor: Any) -> str:
    """Render a compact single-line anchor string without raw file contents."""
    if isinstance(anchor, dict):
        path = str(anchor.get("path") or "").strip()
        heading = str(anchor.get("heading") or "").strip()
        row = anchor.get("row")
        parts = [path] if path else []
        if heading:
            parts.append(heading)
        if row is not None and not isinstance(row, bool):
            parts.append(f"row:{row}")
        if not parts:
            return ""
        return parts[0] if len(parts) == 1 else f"{parts[0]}#{'/'.join(parts[1:])}"
    if isinstance(anchor, str):
        return anchor.strip()
    return ""


def allowlist_item(
    raw: dict[str, Any],
    *,
    redact_terms: Iterable[str] = (),
    known_commits: Iterable[str] = (),
) -> dict[str, Any]:
    """Filter an item to ``ALLOWED_ITEM_FIELDS``, cap text at 200 chars, and redact."""
    out: dict[str, Any] = {}
    for key in sorted(raw.keys()):
        if key not in ALLOWED_ITEM_FIELDS:
            continue
        val = raw[key]
        if val is None:
            continue
        if key in _CAPPED_TEXT_FIELDS:
            text_val = format_anchor_text(val) if key == "anchor" and isinstance(val, dict) else val
            capped = cap_text(
                text_val,
                _MAX_FIELD_LEN,
                redact_terms=redact_terms,
                known_commits=known_commits,
            )
            if capped:
                out[key] = capped
        elif key == "event_ids":
            seen_ids: list[str] = []
            for eid in val if isinstance(val, (list, tuple)) else ():
                if isinstance(eid, str) and eid.strip():
                    clean_eid = redact_text(eid.strip(), redact_terms, known_commits=known_commits)
                    if clean_eid not in seen_ids:
                        seen_ids.append(clean_eid)
            out[key] = seen_ids[:10]
        elif isinstance(val, bool):
            out[key] = val
        elif isinstance(val, str):
            clean_str = redact_text(val.strip(), redact_terms, known_commits=known_commits)
            if clean_str:
                out[key] = clean_str[:_MAX_FIELD_LEN]
        else:
            out[key] = redact_value(val, redact_terms, known_commits=known_commits)
    return out


def extract_node_summary(node: dict[str, Any], claim_map: dict[str, dict[str, Any]] | None = None) -> str:
    """Extract a short summary string from a projected node without raw payloads."""
    nid = str(node.get("id") or "")
    kind = str(node.get("kind") or "")
    data = node.get("data") if isinstance(node.get("data"), dict) else {}

    if kind == "claim" and claim_map and nid in claim_map:
        clm = claim_map[nid]
        parts = [
            clm.get("evidence"),
            clm.get("reason"),
            clm.get("subject"),
        ]
        for p in parts:
            if isinstance(p, str) and p.strip() and p.strip() != (node.get("label") or "").strip():
                return p.strip()
        return str(clm.get("reason") or clm.get("subject") or "")

    for key in (
        "summary",
        "rationale",
        "reason",
        "evidence",
        "goal",
        "description",
        "text",
        "message",
        "error",
        "resolution",
        "subject",
    ):
        val = data.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()

    if kind == "file" and isinstance(data.get("change"), str):
        return f"change: {data['change']}"
    if kind == "data" and data.get("file_count") is not None:
        return f"{data.get('file_count')} files, {data.get('total_bytes', 0)} bytes"
    return ""


def _resolve_registry_file(home: Path) -> Path:
    return registry_path(
        home / "code-graph" if not os.environ.get("AGENT_BROKER_CODE_GRAPH_HOME") else None
    )


def load_project_metadata(
    project: str,
    *,
    home: Path | None = None,
    jobs: Iterable[Any] = (),
) -> dict[str, Any]:
    """Load display name, workstreams, members, and safe source descriptors."""
    resolved_home = pme._resolve_home(home)
    reg_file = _resolve_registry_file(resolved_home)
    registry = project_resolver.load_registry(reg_file)
    entry = registry.get(project)
    atlas_block = entry.atlas if entry is not None and isinstance(entry.atlas, dict) else None

    display_name = project
    members: list[str] = []
    workstreams: list[dict[str, Any]] = []
    sources_info: list[dict[str, str]] = []

    if atlas_block:
        raw_disp = atlas_block.get("display_name")
        if isinstance(raw_disp, str) and raw_disp.strip():
            display_name = raw_disp.strip()
        raw_members = atlas_block.get("members")
        if isinstance(raw_members, list):
            members = [str(m).strip() for m in raw_members if isinstance(m, str) and m.strip()]
        for ws in atlas_block.get("workstreams") or []:
            if isinstance(ws, dict) and ws.get("id"):
                ws_id = str(ws["id"]).strip()
                ws_label = str(ws.get("label") or ws_id).strip()
                ws_areas = [
                    str(a).strip()
                    for a in (ws.get("areas") or [])
                    if isinstance(a, str) and a.strip()
                ]
                workstreams.append({"id": ws_id, "label": ws_label, "areas": ws_areas})
    elif entry is not None and isinstance(entry.label, str) and entry.label.strip():
        display_name = entry.label.strip()

    seen_sources: set[tuple[str, str]] = set()
    for job in jobs:
        job_id = str(getattr(job, "id", "") or "").strip()
        importer_kind = str(getattr(job, "importer", "") or "").strip()
        if not job_id and not importer_kind:
            continue
        key = (job_id or importer_kind, importer_kind or job_id)
        if key in seen_sources:
            continue
        seen_sources.add(key)
        cfg = getattr(job, "config", {}) or {}
        entry_info: dict[str, str] = {"id": key[0], "kind": key[1]}
        if isinstance(cfg, dict):
            if isinstance(cfg.get("workstream"), str) and cfg["workstream"].strip():
                entry_info["workstream"] = cfg["workstream"].strip()
            if isinstance(cfg.get("area"), str) and cfg["area"].strip():
                entry_info["area"] = cfg["area"].strip()
        sources_info.append(entry_info)

    if not sources_info and atlas_block:
        for src in atlas_block.get("sources") or []:
            if isinstance(src, dict):
                sid = str(src.get("id") or src.get("kind") or "").strip()
                skind = str(src.get("kind") or "").strip()
                if sid or skind:
                    item: dict[str, str] = {"id": sid or skind, "kind": skind or "source"}
                    if isinstance(src.get("workstream"), str) and src["workstream"].strip():
                        item["workstream"] = src["workstream"].strip()
                    if isinstance(src.get("area"), str) and src["area"].strip():
                        item["area"] = src["area"].strip()
                    sources_info.append(item)

    if not sources_info:
        cfg_path = pme._resolve_project_dir(project, home) / "map_config.json"
        if cfg_path.is_file():
            try:
                map_cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                map_cfg = {}
            if isinstance(map_cfg, dict):
                if map_cfg.get("areas"):
                    sources_info.append({"id": "areas", "kind": "areas"})
                if map_cfg.get("git"):
                    sources_info.append({"id": "git", "kind": "git"})
                if map_cfg.get("handoff_globs"):
                    sources_info.append({"id": "handoffs", "kind": "handoffs"})
                sb = map_cfg.get("switchboard")
                if isinstance(sb, dict):
                    if sb.get("state_db"):
                        sources_info.append({"id": "switchboard", "kind": "switchboard"})
                    if sb.get("quarantine_dir"):
                        sources_info.append({"id": "quarantine", "kind": "quarantine"})
                    if sb.get("notes_projects"):
                        sources_info.append({"id": "notes", "kind": "notes"})

    notes_projects = [project, *members]
    for job in jobs:
        cfg = getattr(job, "config", {}) or {}
        if getattr(job, "importer", None) == "notes" and isinstance(cfg, dict):
            sb = cfg.get("switchboard") or {}
            for np in sb.get("notes_projects") or []:
                if isinstance(np, str) and np.strip() and np.strip() not in notes_projects:
                    notes_projects.append(np.strip())

    return {
        "display_name": display_name,
        "members": members,
        "workstreams": workstreams,
        "sources": sources_info,
        "notes_projects": list(dict.fromkeys(notes_projects)),
    }


def _read_notes_map(project: str, home: Path | None = None) -> dict[str, dict[str, Any]]:
    raw = project_notes.read_note_log(project, home=home)
    if raw is None:
        return {}
    notes_by_id: dict[str, dict[str, Any]] = {}
    for event in project_notes.iter_note_records(raw):
        etype = event.get("type")
        if etype == "note":
            nid = event.get("id")
            if not isinstance(nid, str) or not nid:
                continue
            note_data = {
                "id": nid,
                "project": event.get("project", project),
                "kind": event.get("kind"),
                "text": event.get("text"),
                "applies_when": event.get("applies_when"),
                "evidence": event.get("evidence"),
                "supersedes": event.get("supersedes"),
                "author": event.get("author"),
                "created_at": event.get("created_at"),
                "status": event.get("status", "pending"),
            }
            origin = project_notes.note_origin(event.get("origin_id"))
            if origin is not None:
                note_data["origin_id"] = origin
            notes_by_id[nid] = note_data
        elif etype == "status":
            nid = event.get("id")
            new_status = event.get("status")
            if isinstance(nid, str) and nid in notes_by_id and isinstance(new_status, str):
                notes_by_id[nid]["status"] = new_status
    return notes_by_id


def notes_revision(project: str, *, home: Path | None = None) -> str | None:
    """Return a deterministic SHA256 digest over the project's note logs, or None."""
    resolved_home = pme._resolve_home(home)
    meta = load_project_metadata(project, home=resolved_home)
    digest = hashlib.sha256()
    found = False
    for pid in meta["notes_projects"]:
        try:
            raw = project_notes.read_note_log(pid, home=resolved_home)
        except (OSError, ValueError):
            continue
        if raw is not None:
            found = True
            digest.update(pid.encode("utf-8") + b"\x00" + raw + b"\x00")
    return digest.hexdigest() if found else None


def load_verified_pitfalls(
    project: str,
    *,
    home: Path | None = None,
    notes_projects: Iterable[str] = (),
    redact_terms: Iterable[str] = (),
    known_commits: Iterable[str] = (),
) -> tuple[list[dict[str, Any]], int]:
    """Load verified pitfall/failed notes from project_notes without relying on env."""
    projects = list(dict.fromkeys([project, *(p for p in notes_projects if p)]))
    all_notes: list[dict[str, Any]] = []
    seen_origins: set[str] = set()
    for pid in projects:
        try:
            note_map = _read_notes_map(pid, home=home)
        except (OSError, ValueError):
            continue
        for note in note_map.values():
            dedupe_key = note.get("origin_id") or note["id"]
            if dedupe_key in seen_origins:
                continue
            seen_origins.add(dedupe_key)
            all_notes.append(note)

    verified = [
        n
        for n in all_notes
        if n.get("status") == "verified" and n.get("kind") in ("failed", "pitfall")
    ]
    verified.sort(key=lambda n: n.get("created_at") or "", reverse=True)
    verified.sort(
        key=lambda n: (
            0 if n.get("author") == "owner" else 1,
            0 if n.get("kind") == "failed" else 1,
        )
    )
    pending_count = sum(1 for n in all_notes if n.get("status") == "pending")

    out: list[dict[str, Any]] = []
    for n in verified:
        out.append(
            {
                "id": redact_text(str(n["id"]), redact_terms, known_commits=known_commits),
                "kind": str(n.get("kind") or "pitfall"),
                "text": cap_text(n.get("text"), 200, redact_terms=redact_terms, known_commits=known_commits),
                "applies_when": cap_text(n.get("applies_when"), 120, redact_terms=redact_terms, known_commits=known_commits),
                "evidence": cap_text(n.get("evidence"), 120, redact_terms=redact_terms, known_commits=known_commits),
                "author": cap_text(n.get("author"), 40, redact_terms=redact_terms, known_commits=known_commits),
                "created_at": str(n.get("created_at") or ""),
            }
        )
    return out, pending_count


def _collect_memory_sections(
    project: str,
    snap: dict[str, Any],
    meta: dict[str, Any],
    *,
    home: Path | None = None,
    redact_terms: Iterable[str] = (),
) -> dict[str, Any]:
    nodes = snap["nodes"]
    edges = snap["edges"]
    node_events = snap["node_events"]
    claims = snap["claims"]
    attempt_actors = snap["attempt_actors"]
    decision_actors = snap["decision_actors"]
    known_commits = collect_known_commits(nodes, edges)

    nodes_by_id = {n["id"]: n for n in nodes}
    current_claims = [
        c for c in claims if c.get("is_current") and c.get("verification_state") != "superseded"
    ]

    # Areas & workstream statistics
    area_counts: dict[str, Counter[str]] = {}
    declared_areas: set[str] = set()
    for ws in meta["workstreams"]:
        for area_name in ws["areas"]:
            declared_areas.add(area_name)
    for n in nodes:
        if n["kind"] == "area":
            a_name = str(n.get("area") or n.get("label") or n["id"].split(":", 1)[-1]).strip()
            if a_name and a_name != "_unassigned":
                declared_areas.add(a_name)
        else:
            a_name = str(n.get("area") or "_unassigned").strip() or "_unassigned"
            bucket = area_counts.setdefault(a_name, Counter())
            bucket["total"] += 1
            if n["kind"] == "issue":
                status = str(n.get("status") or "open").strip().lower()
                if status not in _CLOSED_ISSUE_STATUSES:
                    bucket["open_issues"] += 1
            elif n["kind"] == "attempt":
                bucket["attempts"] += 1
            elif n["kind"] == "claim":
                bucket["claims"] += 1
            elif n["kind"] in ("file", "data", "commit"):
                bucket["artifacts"] += 1

    for a_name in declared_areas:
        area_counts.setdefault(a_name, Counter())

    # Verified pitfalls from project_notes
    verified_pitfalls, pending_notes_count = load_verified_pitfalls(
        project,
        home=home,
        notes_projects=meta["notes_projects"],
        redact_terms=redact_terms,
        known_commits=known_commits,
    )

    # Open issues & ideas (+ proposed/active wanted/discussed claims)
    open_items: list[dict[str, Any]] = []
    for n in nodes:
        if n["kind"] != "issue":
            continue
        status = str(n.get("status") or "open").strip().lower()
        if status in _CLOSED_ISSUE_STATUSES or status in _HOLD_ISSUE_STATUSES:
            continue
        data = n.get("data") or {}
        subkind = str(data.get("kind") or "issue").strip().lower()
        is_pending = n.get("trust") == "pending" or status == "pending"
        ev_ids = node_events.get(n["id"], [])
        open_items.append(
            {
                "id": n["id"],
                "kind": subkind,
                "title": cap_text(n.get("label") or n["id"], 200, redact_terms=redact_terms, known_commits=known_commits),
                "summary": cap_text(extract_node_summary(n), 200, redact_terms=redact_terms, known_commits=known_commits),
                "area": redact_text(str(n.get("area") or "_unassigned"), redact_terms, known_commits=known_commits),
                "state": status,
                "trust": n["trust"],
                "pending": is_pending,
                "date": n.get("last_ts") or n.get("first_ts") or "",
                "event_ids": ev_ids[:5],
            }
        )

    for c in current_claims:
        if c["kind"] in ("wanted", "discussed") and c["workflow_state"] in ("proposed", "active"):
            is_pending = c["verification_state"] == "pending"
            open_items.append(
                {
                    "id": c["node_id"],
                    "kind": c["kind"],
                    "title": cap_text(c["subject"], 200, redact_terms=redact_terms, known_commits=known_commits),
                    "summary": cap_text(c.get("reason"), 200, redact_terms=redact_terms, known_commits=known_commits),
                    "area": redact_text(str(c.get("area") or "_unassigned"), redact_terms, known_commits=known_commits),
                    "state": c["workflow_state"],
                    "verification_state": c["verification_state"],
                    "trust": "verified" if c["verification_state"] == "verified" else "pending",
                    "pending": is_pending,
                    "date": c["time"],
                    "event_ids": [c["event_id"]] if c.get("event_id") else [],
                }
            )
    open_items.sort(key=lambda item: (item["date"], item["id"]), reverse=True)

    # Items on hold with reasons
    holds: list[dict[str, Any]] = []
    for c in current_claims:
        if c["kind"] == "hold" or c["workflow_state"] == "on_hold":
            is_pending = c["verification_state"] == "pending"
            holds.append(
                {
                    "id": c["node_id"],
                    "kind": "hold",
                    "title": cap_text(c["subject"], 200, redact_terms=redact_terms, known_commits=known_commits),
                    "reason": cap_text(c.get("reason") or c["subject"], 200, redact_terms=redact_terms, known_commits=known_commits),
                    "area": redact_text(str(c.get("area") or "_unassigned"), redact_terms, known_commits=known_commits),
                    "state": c["workflow_state"],
                    "verification_state": c["verification_state"],
                    "trust": "verified" if c["verification_state"] == "verified" else "pending",
                    "pending": is_pending,
                    "date": c["time"],
                    "event_ids": [c["event_id"]] if c.get("event_id") else [],
                }
            )
    for n in nodes:
        if n["kind"] == "issue" and str(n.get("status") or "").strip().lower() in _HOLD_ISSUE_STATUSES:
            data = n.get("data") or {}
            reason = data.get("reason") or data.get("resolution") or data.get("text") or n.get("label")
            is_pending = n.get("trust") == "pending"
            holds.append(
                {
                    "id": n["id"],
                    "kind": "hold",
                    "title": cap_text(n.get("label") or n["id"], 200, redact_terms=redact_terms, known_commits=known_commits),
                    "reason": cap_text(reason, 200, redact_terms=redact_terms, known_commits=known_commits),
                    "area": redact_text(str(n.get("area") or "_unassigned"), redact_terms, known_commits=known_commits),
                    "state": str(n.get("status") or "on_hold"),
                    "trust": n["trust"],
                    "pending": is_pending,
                    "date": n.get("last_ts") or "",
                    "event_ids": node_events.get(n["id"], [])[:5],
                }
            )
    holds.sort(key=lambda item: (item["date"], item["id"]), reverse=True)

    # Recent decisions with model and verdict
    decisions: list[dict[str, Any]] = []
    for n in nodes:
        if n["kind"] != "decision":
            continue
        data = n.get("data") or {}
        act = decision_actors.get(n["id"], {})
        model = data.get("final_model") or data.get("evaluator_model") or data.get("model") or act.get("model") or "unknown"
        verdict = data.get("verdict") or n.get("status") or "recorded"
        effort = data.get("effort") or data.get("complexity") or act.get("effort") or ""
        title = data.get("title") or n.get("label") or n["id"]
        summary = data.get("summary") or data.get("rationale") or data.get("proposed_choice") or ""
        is_pending = n.get("trust") == "pending" or str(verdict).strip().lower() in ("pending", "running")
        decisions.append(
            {
                "id": n["id"],
                "kind": "decision",
                "title": cap_text(title, 200, redact_terms=redact_terms, known_commits=known_commits),
                "summary": cap_text(summary, 200, redact_terms=redact_terms, known_commits=known_commits),
                "model": cap_text(model, 80, redact_terms=redact_terms, known_commits=known_commits),
                "effort": cap_text(effort, 40, redact_terms=redact_terms, known_commits=known_commits),
                "verdict": cap_text(verdict, 80, redact_terms=redact_terms, known_commits=known_commits),
                "area": redact_text(str(n.get("area") or "_unassigned"), redact_terms, known_commits=known_commits),
                "trust": n["trust"],
                "pending": is_pending,
                "date": n.get("last_ts") or "",
                "event_ids": node_events.get(n["id"], [])[:5],
            }
        )
    for c in current_claims:
        if c["kind"] != "decision":
            continue
        is_pending = c["verification_state"] == "pending"
        decisions.append(
            {
                "id": c["node_id"],
                "kind": "decision",
                "title": cap_text(c["subject"], 200, redact_terms=redact_terms, known_commits=known_commits),
                "summary": cap_text(c.get("reason"), 200, redact_terms=redact_terms, known_commits=known_commits),
                "model": cap_text(c.get("actor") or "unknown", 80, redact_terms=redact_terms, known_commits=known_commits),
                "effort": "",
                "verdict": c["workflow_state"],
                "verification_state": c["verification_state"],
                "area": redact_text(str(c.get("area") or "_unassigned"), redact_terms, known_commits=known_commits),
                "trust": "verified" if c["verification_state"] == "verified" else "pending",
                "pending": is_pending,
                "date": c["time"],
                "event_ids": [c["event_id"]] if c.get("event_id") else [],
            }
        )
    decisions.sort(key=lambda item: (item["date"], item["id"]), reverse=True)

    # Regressions and improvements with evidence
    regressions: list[dict[str, Any]] = []
    improvements: list[dict[str, Any]] = []
    for c in current_claims:
        if c["kind"] not in ("regression", "improvement"):
            continue
        is_pending = c["verification_state"] == "pending"
        ev_text = c.get("evidence") or c.get("reason") or ""
        entry = {
            "id": c["node_id"],
            "kind": c["kind"],
            "title": cap_text(c["subject"], 200, redact_terms=redact_terms, known_commits=known_commits),
            "evidence": cap_text(ev_text, 200, redact_terms=redact_terms, known_commits=known_commits),
            "state": c["workflow_state"],
            "verification_state": c["verification_state"],
            "area": redact_text(str(c.get("area") or "_unassigned"), redact_terms, known_commits=known_commits),
            "trust": "verified" if c["verification_state"] == "verified" else "pending",
            "pending": is_pending,
            "date": c["time"],
            "event_ids": [c["event_id"]] if c.get("event_id") else [],
        }
        if c["kind"] == "regression":
            regressions.append(entry)
        else:
            improvements.append(entry)

    for n in nodes:
        if n["kind"] != "attempt":
            continue
        data = n.get("data") or {}
        reg_list = data.get("regressions")
        if isinstance(reg_list, list) and reg_list:
            ev_ids = node_events.get(n["id"], [])
            reg_str = ", ".join(str(x) for x in reg_list[:5])
            regressions.append(
                {
                    "id": n["id"],
                    "kind": "regression",
                    "title": cap_text(n.get("label") or n["id"], 200, redact_terms=redact_terms, known_commits=known_commits),
                    "evidence": cap_text(f"regressed: {reg_str}", 200, redact_terms=redact_terms, known_commits=known_commits),
                    "state": str(n.get("status") or "finished"),
                    "area": redact_text(str(n.get("area") or "_unassigned"), redact_terms, known_commits=known_commits),
                    "trust": n["trust"],
                    "pending": n.get("trust") == "pending",
                    "date": n.get("last_ts") or "",
                    "event_ids": ev_ids[:5],
                }
            )
    regressions.sort(key=lambda item: (item["date"], item["id"]), reverse=True)
    improvements.sort(key=lambda item: (item["date"], item["id"]), reverse=True)

    # Recent attempts summarised by lane, model, effort, status
    attempts: list[dict[str, Any]] = []
    attempt_groups: Counter[tuple[str, str, str, str]] = Counter()
    attempt_group_pending: Counter[tuple[str, str, str, str]] = Counter()
    for n in nodes:
        if n["kind"] != "attempt":
            continue
        data = n.get("data") or {}
        act = attempt_actors.get(n["id"], {})
        lane = str(data.get("lane") or act.get("lane") or "unknown").strip() or "unknown"
        model = str(data.get("model") or act.get("model") or "unknown").strip() or "unknown"
        effort = str(data.get("effort") or act.get("effort") or "unspecified").strip() or "unspecified"
        status = str(n.get("status") or "unknown").strip() or "unknown"
        is_pending = n.get("trust") == "pending" or status.lower() in _PENDING_ATTEMPT_STATUSES
        key = (
            cap_text(lane, 40, redact_terms=redact_terms, known_commits=known_commits),
            cap_text(model, 60, redact_terms=redact_terms, known_commits=known_commits),
            cap_text(effort, 30, redact_terms=redact_terms, known_commits=known_commits),
            cap_text(status, 30, redact_terms=redact_terms, known_commits=known_commits),
        )
        attempt_groups[key] += 1
        if is_pending:
            attempt_group_pending[key] += 1
        attempts.append(
            {
                "id": n["id"],
                "kind": "attempt",
                "title": cap_text(n.get("label") or n["id"], 200, redact_terms=redact_terms, known_commits=known_commits),
                "summary": cap_text(data.get("summary") or data.get("goal") or data.get("error") or "", 200, redact_terms=redact_terms, known_commits=known_commits),
                "lane": key[0],
                "model": key[1],
                "effort": key[2],
                "state": key[3],
                "area": redact_text(str(n.get("area") or "_unassigned"), redact_terms, known_commits=known_commits),
                "trust": n["trust"],
                "pending": is_pending,
                "date": n.get("last_ts") or "",
                "event_ids": node_events.get(n["id"], [])[:5],
            }
        )
    attempts.sort(key=lambda item: (item["date"], item["id"]), reverse=True)

    # Claim/decision state counts for Mermaid state flow
    workflow_counts = Counter(c["workflow_state"] for c in current_claims)
    verification_counts = Counter(c["verification_state"] for c in claims)
    decision_node_count = sum(1 for n in nodes if n["kind"] == "decision")
    pending_decision_count = sum(1 for d in decisions if d["pending"])
    verified_decision_count = sum(1 for d in decisions if not d["pending"])

    return {
        "known_commits": known_commits,
        "nodes_by_id": nodes_by_id,
        "area_counts": area_counts,
        "verified_pitfalls": verified_pitfalls,
        "pending_notes_count": pending_notes_count,
        "open_items": open_items,
        "holds": holds,
        "decisions": decisions,
        "regressions": regressions,
        "improvements": improvements,
        "attempts": attempts,
        "attempt_groups": attempt_groups,
        "attempt_group_pending": attempt_group_pending,
        "workflow_counts": workflow_counts,
        "verification_counts": verification_counts,
        "decision_node_count": decision_node_count,
        "pending_decision_count": pending_decision_count,
        "verified_decision_count": verified_decision_count,
    }


def _mermaid_label(text: str, max_len: int = 72) -> str:
    cleaned = " ".join(str(text or "").split())
    cleaned = cleaned.replace('"', "'").replace("<", "").replace(">", "").replace("[", "(").replace("]", ")")
    if len(cleaned) > max_len:
        cleaned = cleaned[: max_len - 3].rstrip() + "..."
    return cleaned or "unnamed"


def _render_area_mermaid(
    display_name: str,
    meta: dict[str, Any],
    area_counts: dict[str, Counter[str]],
    *,
    redact_terms: Iterable[str],
    known_commits: Iterable[str],
) -> list[str]:
    lines = ["```mermaid", "flowchart LR"]
    total_items = sum(c["total"] for c in area_counts.values())
    root_label = _mermaid_label(
        f"{redact_text(display_name, redact_terms, known_commits=known_commits)} ({len(area_counts)} areas, {total_items} items)"
    )
    lines.append(f'  P["{root_label}"]')

    assigned_areas: set[str] = set()
    area_idx = 0
    ws_idx = 0
    max_areas_shown = 20
    shown_areas = 0
    omitted_areas = 0

    def _area_line(parent_id: str, area_name: str) -> None:
        nonlocal area_idx, shown_areas, omitted_areas
        if shown_areas >= max_areas_shown:
            omitted_areas += 1
            return
        cnt = area_counts.get(area_name, Counter())
        clean_name = redact_text(area_name, redact_terms, known_commits=known_commits)
        label = _mermaid_label(
            f"{clean_name} | open:{cnt['open_issues']} att:{cnt['attempts']} clm:{cnt['claims']} art:{cnt['artifacts']}"
        )
        aid = f"AREA_{area_idx}"
        area_idx += 1
        shown_areas += 1
        lines.append(f'  {aid}["{label}"]')
        lines.append(f"  {parent_id} --> {aid}")

    for ws in meta["workstreams"]:
        ws_id_node = f"WS_{ws_idx}"
        ws_idx += 1
        ws_areas = ws["areas"]
        ws_total = sum(area_counts.get(a, Counter())["total"] for a in ws_areas)
        ws_label = _mermaid_label(
            f"WS: {redact_text(ws['label'], redact_terms, known_commits=known_commits)} ({len(ws_areas)} areas, {ws_total} items)"
        )
        lines.append(f'  {ws_id_node}["{ws_label}"]')
        lines.append(f"  P --> {ws_id_node}")
        for area_name in ws_areas:
            assigned_areas.add(area_name)
            _area_line(ws_id_node, area_name)

    remaining = sorted(
        (a for a in area_counts if a not in assigned_areas),
        key=lambda a: (-area_counts[a]["total"], a),
    )
    for area_name in remaining:
        _area_line("P", area_name)

    if omitted_areas > 0:
        lines.append(f'  AREA_MORE["... and {omitted_areas} more areas"]')
        lines.append("  P --> AREA_MORE")
    elif not meta["workstreams"] and not area_counts:
        lines.append('  EMPTY["No areas declared yet"]')
        lines.append("  P --> EMPTY")

    lines.append("```")
    return lines


def _render_state_mermaid(sections: dict[str, Any]) -> list[str]:
    wf = sections["workflow_counts"]
    ver = sections["verification_counts"]
    p_dec = sections["pending_decision_count"]
    v_dec = sections["verified_decision_count"]
    return [
        "```mermaid",
        "flowchart LR",
        f'  proposed["proposed ({wf["proposed"]})"] --> active["active ({wf["active"]})"]',
        f'  proposed --> on_hold["on_hold ({wf["on_hold"]})"]',
        f'  active --> done["done ({wf["done"]})"]',
        "  active --> on_hold",
        "  on_hold --> active",
        f'  active --> dropped["dropped ({wf["dropped"]})"]',
        f'  pending["pending ({ver["pending"]} claims, {p_dec} decisions)"] -->|verify| verified["verified ({ver["verified"]} claims, {v_dec} decisions)"]',
        f'  pending -->|dispute| disputed["disputed ({ver["disputed"]})"]',
        f'  pending -->|supersede| superseded["superseded ({ver["superseded"]})"]',
        "  verified -->|supersede| superseded",
        "```",
    ]


def render_atlas_markdown(
    project: str,
    conn: sqlite3.Connection,
    *,
    display_name: str | None = None,
    generation: dict[str, Any] | None = None,
    jobs: Iterable[Any] = (),
    config: dict[str, Any] | None = None,
    home: Path | None = None,
    as_of_time: str | None = None,
    outstanding_sources: Iterable[str] | None = None,
) -> str:
    """Render ATLAS.md from the open projection snapshot ``conn``."""
    resolved_home = pme._resolve_home(home)
    redact_terms = pme._load_redact_terms_for_home(home)
    snap = pmi.snapshot_state(conn)
    meta = load_project_metadata(project, home=resolved_home, jobs=jobs)
    resolved_display = display_name or meta["display_name"] or project
    sections = _collect_memory_sections(
        project,
        snap,
        meta,
        home=resolved_home,
        redact_terms=redact_terms,
    )
    known = sections["known_commits"]
    now_iso = as_of_time or _utc_now_iso()

    full_rev = str((generation or {}).get("revision") or "").strip()
    short_rev = full_rev[:12] if full_rev else f"gen-{snap['db_generation']}:ev-{snap['event_revision']}"
    clean_display = redact_text(resolved_display, redact_terms, known_commits=known)
    clean_project = redact_text(project, redact_terms, known_commits=known)

    lines: list[str] = [
        f"# {clean_display} — Project Atlas",
        "",
        "## Project Card",
        f"- **Display Name**: {clean_display} (`{clean_project}`)",
        f"- **As-of Revision**: `{short_rev}` (db generation `{snap['db_generation']}`, events `{snap['event_revision']}`)",
        f"- **As-of Time**: `{now_iso}`"
        + (f" (latest event: `{snap['latest_event_ts']}`)" if snap.get("latest_event_ts") else ""),
    ]
    raw_outstanding = (
        outstanding_sources
        if outstanding_sources is not None
        else (generation or {}).get("outstanding_sources")
    )
    clean_outstanding = [
        clean
        for item in dict.fromkeys(
            str(src).strip() for src in (raw_outstanding or ()) if isinstance(src, str) and src.strip()
        )
        for clean in (redact_text(item, redact_terms, known_commits=known),)
        if clean
    ]
    if clean_outstanding:
        lines.append(f"- **Outstanding sources**: {', '.join(clean_outstanding)}")

    if meta["workstreams"]:
        ws_strs = [
            f"{redact_text(ws['label'], redact_terms, known_commits=known)} "
            f"[{', '.join(redact_text(a, redact_terms, known_commits=known) for a in ws['areas']) or 'none'}]"
            for ws in meta["workstreams"]
        ]
        lines.append(f"- **Workstreams**: {'; '.join(ws_strs)}")
    else:
        lines.append("- **Workstreams**: none declared")

    sorted_areas = sorted(sections["area_counts"].keys())
    if sorted_areas:
        area_preview = [
            f"{redact_text(a, redact_terms, known_commits=known)} ({sections['area_counts'][a]['total']})"
            for a in sorted_areas[:25]
        ]
        suffix = f" (+{len(sorted_areas) - 25} more)" if len(sorted_areas) > 25 else ""
        lines.append(f"- **Areas ({len(sorted_areas)})**: {', '.join(area_preview)}{suffix}")
    else:
        lines.append("- **Areas**: none")

    if meta["sources"]:
        src_strs = [
            f"{redact_text(s['id'], redact_terms, known_commits=known)} ({redact_text(s['kind'], redact_terms, known_commits=known)})"
            for s in meta["sources"]
        ]
        lines.append(f"- **Sources**: {', '.join(src_strs)}")
    else:
        lines.append("- **Sources**: none")

    lines.extend(["", "## Area & Workstream Map"])
    lines.extend(
        _render_area_mermaid(
            resolved_display,
            meta,
            sections["area_counts"],
            redact_terms=redact_terms,
            known_commits=known,
        )
    )

    lines.extend(["", "## Claim & Decision State Flow"])
    lines.extend(_render_state_mermaid(sections))

    lines.extend(["", "## Open Issues and Ideas"])
    if sections["open_items"]:
        for item in sections["open_items"][:25]:
            pend = " [pending]" if item["pending"] else ""
            ev = f", ev: `{item['event_ids'][0]}`" if item["event_ids"] else ""
            lines.append(
                f"- [{item['kind']}]{pend} {item['title']} "
                f"(`{item['id']}`, area: `{item['area']}`, state: `{item['state']}`{ev})"
            )
        if len(sections["open_items"]) > 25:
            lines.append(f"- ... ({len(sections['open_items']) - 25} more omitted)")
    else:
        lines.append("None recorded.")

    lines.extend(["", "## Items on Hold"])
    if sections["holds"]:
        for item in sections["holds"][:25]:
            pend = " [pending]" if item["pending"] else ""
            ev = f", ev: `{item['event_ids'][0]}`" if item["event_ids"] else ""
            lines.append(
                f"- [{item['state']}]{pend} {item['title']} — Reason: {item['reason']} "
                f"(`{item['id']}`, area: `{item['area']}`{ev})"
            )
        if len(sections["holds"]) > 25:
            lines.append(f"- ... ({len(sections['holds']) - 25} more omitted)")
    else:
        lines.append("None recorded.")

    lines.extend(["", "## Recent Decisions"])
    if sections["decisions"]:
        for item in sections["decisions"][:25]:
            pend = " [pending]" if item["pending"] else ""
            ev = f", ev: `{item['event_ids'][0]}`" if item["event_ids"] else ""
            eff = f", effort: `{item['effort']}`" if item.get("effort") else ""
            lines.append(
                f"- [{item['verdict']}]{pend} {item['title']} | model: `{item['model']}`{eff} "
                f"(`{item['id']}`{ev})"
            )
        if len(sections["decisions"]) > 25:
            lines.append(f"- ... ({len(sections['decisions']) - 25} more omitted)")
    else:
        lines.append("None recorded.")

    lines.extend(["", "## Regressions and Improvements"])
    reg_imp = [*sections["regressions"][:15], *sections["improvements"][:15]]
    if reg_imp:
        for item in reg_imp:
            pend = " [pending]" if item["pending"] else ""
            ev = f", ev: `{item['event_ids'][0]}`" if item["event_ids"] else ""
            ev_txt = item["evidence"] or "no evidence cited"
            lines.append(
                f"- [{item['kind']}]{pend} {item['title']} | evidence: {ev_txt} "
                f"(`{item['id']}`, state: `{item['state']}`{ev})"
            )
    else:
        lines.append("None recorded.")

    lines.extend(["", "## Current Verified Pitfalls"])
    if sections["verified_pitfalls"]:
        for pit in sections["verified_pitfalls"][:20]:
            extra: list[str] = []
            if pit["applies_when"]:
                extra.append(f"when: {pit['applies_when']}")
            if pit["evidence"]:
                extra.append(f"evidence: {pit['evidence']}")
            extra_str = f" ({'; '.join(extra)})" if extra else ""
            lines.append(f"- [`{pit['id']}`] ({pit['kind']}) {pit['text']}{extra_str}")
    else:
        lines.append("None recorded.")
    if sections["pending_notes_count"] > 0:
        lines.append(
            f"- Note: {sections['pending_notes_count']} pending project_brief note(s) awaiting review (not shown as verified)."
        )

    lines.extend(["", "## Recent Attempts"])
    if sections["attempt_groups"]:
        lines.append("### Summary by Lane, Model, Effort, and Status")
        for (lane, model, effort, status), cnt in sorted(
            sections["attempt_groups"].items(), key=lambda kv: (-kv[1], kv[0])
        ):
            pend_cnt = sections["attempt_group_pending"][(lane, model, effort, status)]
            pend_suffix = f" ({pend_cnt} pending)" if pend_cnt else ""
            lines.append(
                f"- lane: `{lane}` | model: `{model}` | effort: `{effort}` | status: `{status}`: {cnt}{pend_suffix}"
            )
        lines.append("")
        lines.append("### Latest Attempts")
        for item in sections["attempts"][:15]:
            pend = " [pending]" if item["pending"] else ""
            ev = f", ev: `{item['event_ids'][0]}`" if item["event_ids"] else ""
            desc = f" — {item['summary']}" if item.get("summary") else ""
            lines.append(
                f"- [{item['state']}]{pend} `{item['id']}` (`{item['lane']}` / `{item['model']}` / `{item['effort']}`): "
                f"{item['title']}{desc}{ev}"
            )
    else:
        lines.append("None recorded.")

    lines.extend(
        [
            "",
            "## How to Look Deeper",
            f"- `brief`: `project_map(op=\"brief\", project=\"{clean_project}\", max_chars=2000)` — compact current summary with as-of revision, pending labels, and evidence IDs.",
            f"- `search`: `project_map(op=\"search\", project=\"{clean_project}\", query=\"...\", limit=20)` — FTS over node titles and summaries.",
            f"- `why`: `project_map(op=\"why\", project=\"{clean_project}\", issue_id=\"...\" | anchor=\"...\" | claim_id=\"...\")` — chain of decisions, attempts, and claims with event IDs.",
            f"- `relate`: `project_map(op=\"relate\", project=\"{clean_project}\", issue_id=\"...\")` — direct, layered, and cross-area relationships.",
            "",
        ]
    )
    return "\n".join(lines)


def _has_existing_store(project: str, home: str | Path | None) -> bool:
    return bool(pme.list_segments(project, home=home)) or (
        pmi._read_current_generation(pmi._map_dir(project, home)) is not None
    )


def _published_atlas_revision(
    project: str,
    display_name: str,
    db_generation: str,
    event_revision: int,
    home: Path,
) -> str | None:
    atlas_dir = pme._resolve_project_dir(project, home=home) / "atlas"
    if not atlas_dir.is_dir():
        return None
    candidates = [atlas_dir / f"{display_name} Project.html"]
    candidates.extend(sorted(atlas_dir.glob("* Project.html")))
    for page in candidates:
        if not page.is_file():
            continue
        try:
            with page.open("rb") as stream:
                head = stream.read(64 * 1024)
            marker = re.search(rb'<script id="atlas-generation" type="application/json">(.*?)</script>', head)
            if not marker:
                continue
            gen = json.loads(marker.group(1))
            if (
                isinstance(gen, dict)
                and str(gen.get("db_generation")) == str(db_generation)
                and int(gen.get("event_revision", -1)) == int(event_revision)
                and isinstance(gen.get("revision"), str)
            ):
                return gen["revision"][:12]
        except (OSError, ValueError, TypeError):
            continue
    return None


_BRIEF_LINE_MAX = 140
_BRIEF_SECTIONS: tuple[tuple[str, str, int], ...] = (
    ("open_issues_and_ideas", "Open Issues & Ideas", 5),
    ("on_hold", "On Hold", 5),
    ("recent_decisions", "Recent Decisions", 5),
    ("regressions_and_improvements", "Regressions & Improvements", 3),
    ("verified_pitfalls", "Verified Pitfalls", 5),
)
_BRIEF_COMPACT_TITLES: dict[str, str] = {
    "open_issues_and_ideas": "Open/Ideas",
    "on_hold": "On Hold",
    "recent_decisions": "Decisions",
    "regressions_and_improvements": "Reg/Imp",
    "verified_pitfalls": "Pitfalls",
}


def _json_len(obj: Any) -> int:
    return len(json.dumps(obj, ensure_ascii=True, allow_nan=False))


def _parse_iso_utc(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        dt = value
    elif isinstance(value, str):
        raw = value.strip()
        if not raw:
            return None
        if raw.endswith("Z"):
            raw = raw[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(raw)
        except ValueError:
            return None
    else:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _collect_brief_counts(
    snap: dict[str, Any],
    sections: dict[str, Any],
    now_dt: datetime,
) -> tuple[dict[str, Any], int]:
    """Compute header counts and total pending item count from one snapshot."""
    open_items = sections["open_items"]
    ideas_count = sum(1 for it in open_items if it.get("kind") == "idea")
    open_issues_count = sum(1 for it in open_items if it.get("kind") != "idea")
    on_hold_count = len(sections["holds"])
    pending_claims_count = sum(
        1
        for c in snap["claims"]
        if c.get("is_current")
        and c.get("verification_state") != "superseded"
        and c.get("verification_state") == "pending"
    )

    cutoff_30d = now_dt - timedelta(days=30)
    decisions_30d = 0
    for dec in sections["decisions"]:
        dt = _parse_iso_utc(dec.get("date"))
        if dt is not None and dt >= cutoff_30d:
            decisions_30d += 1

    cutoff_7d = now_dt - timedelta(days=7)
    att_7d_counts: Counter[tuple[str, str]] = Counter()
    for att in sections["attempts"]:
        dt = _parse_iso_utc(att.get("date"))
        if dt is not None and dt >= cutoff_7d:
            lane = str(att.get("lane") or "unknown").strip() or "unknown"
            status = str(att.get("state") or "unknown").strip() or "unknown"
            att_7d_counts[(lane, status)] += 1

    pending_ids: set[str] = set()
    for bucket in (
        sections["open_items"],
        sections["holds"],
        sections["decisions"],
        sections["regressions"],
        sections["improvements"],
        sections["attempts"],
    ):
        for it in bucket:
            if it.get("pending") and it.get("id"):
                pending_ids.add(str(it["id"]))

    counts = {
        "open_issues": open_issues_count,
        "ideas": ideas_count,
        "on_hold": on_hold_count,
        "pending_claims": pending_claims_count,
        "decisions_30d": decisions_30d,
        "attempts_7d": {
            "total": sum(att_7d_counts.values()),
            "by_lane_status": {
                f"{lane}/{status}": cnt
                for (lane, status), cnt in sorted(att_7d_counts.items())
            },
        },
    }
    return counts, len(pending_ids)


def _build_section_items(
    sections: dict[str, Any],
    *,
    redact_terms: Iterable[str],
    known_commits: Iterable[str],
    title_cap: int,
    detail_cap: int,
    include_event_ids: bool,
    include_details: bool = True,
) -> dict[str, list[dict[str, Any]]]:
    """Normalize and allowlist items for each of the five brief sections."""
    def _clean(raw: dict[str, Any]) -> dict[str, Any]:
        item = allowlist_item(raw, redact_terms=redact_terms, known_commits=known_commits)
        if not include_event_ids:
            item.pop("event_ids", None)
        return item

    open_list: list[dict[str, Any]] = []
    for it in sections["open_items"]:
        raw: dict[str, Any] = {
            "id": it["id"],
            "kind": it["kind"],
            "title": cap_text(it["title"], title_cap, redact_terms=redact_terms, known_commits=known_commits),
        }
        if it.get("pending"):
            raw["pending"] = True
        if it.get("event_ids"):
            raw["event_ids"] = it["event_ids"][:1]
        open_list.append(_clean(raw))

    hold_list: list[dict[str, Any]] = []
    for it in sections["holds"]:
        raw = {
            "id": it["id"],
            "kind": "hold",
            "title": cap_text(it["title"], title_cap, redact_terms=redact_terms, known_commits=known_commits),
        }
        if include_details and it.get("reason") and it["reason"] != it["title"]:
            raw["reason"] = cap_text(it["reason"], detail_cap, redact_terms=redact_terms, known_commits=known_commits)
        if it.get("pending"):
            raw["pending"] = True
        if it.get("event_ids"):
            raw["event_ids"] = it["event_ids"][:1]
        hold_list.append(_clean(raw))

    dec_list: list[dict[str, Any]] = []
    for it in sections["decisions"]:
        raw = {
            "id": it["id"],
            "kind": "decision",
            "title": cap_text(it["title"], title_cap, redact_terms=redact_terms, known_commits=known_commits),
        }
        if include_details:
            raw["model"] = cap_text(it.get("model") or "unknown", 18, redact_terms=redact_terms, known_commits=known_commits)
            raw["verdict"] = cap_text(it.get("verdict") or "recorded", 14, redact_terms=redact_terms, known_commits=known_commits)
        if it.get("pending"):
            raw["pending"] = True
        if it.get("event_ids"):
            raw["event_ids"] = it["event_ids"][:1]
        dec_list.append(_clean(raw))

    reg_imp_raw = [*sections["regressions"], *sections["improvements"]]
    reg_imp_raw.sort(
        key=lambda it: (
            str(it.get("date") or ""),
            1 if it.get("kind") == "regression" else 0,
            str(it.get("id") or ""),
        ),
        reverse=True,
    )
    reg_imp_list: list[dict[str, Any]] = []
    for it in reg_imp_raw:
        raw = {
            "id": it["id"],
            "kind": it["kind"],
            "title": cap_text(it["title"], title_cap, redact_terms=redact_terms, known_commits=known_commits),
        }
        if include_details and it.get("evidence"):
            raw["evidence"] = cap_text(
                it["evidence"], detail_cap, redact_terms=redact_terms, known_commits=known_commits
            )
        if it.get("pending"):
            raw["pending"] = True
        if it.get("event_ids"):
            raw["event_ids"] = it["event_ids"][:1]
        reg_imp_list.append(_clean(raw))

    pitfall_list: list[dict[str, Any]] = []
    for pit in sections["verified_pitfalls"]:
        raw = {
            "id": f"note:{pit['id']}",
            "kind": pit["kind"],
            "title": cap_text(pit["text"], title_cap, redact_terms=redact_terms, known_commits=known_commits),
        }
        if pit.get("id"):
            raw["event_ids"] = [pit["id"]]
        pitfall_list.append(_clean(raw))

    return {
        "open_issues_and_ideas": open_list,
        "on_hold": hold_list,
        "recent_decisions": dec_list,
        "regressions_and_improvements": reg_imp_list,
        "verified_pitfalls": pitfall_list,
    }


def _collect_section_detail_maps(
    sections: dict[str, Any],
    *,
    redact_terms: Iterable[str],
    known_commits: Iterable[str],
) -> dict[str, dict[str, Any]]:
    """Preserve concise display metadata for summary lines even when items JSON omits details."""
    details: dict[str, dict[str, Any]] = {}
    for it in sections["holds"]:
        details[str(it["id"])] = {
            "title": cap_text(it["title"], 90, redact_terms=redact_terms, known_commits=known_commits),
            "reason": cap_text(it["reason"], 70, redact_terms=redact_terms, known_commits=known_commits),
        }
    for it in sections["decisions"]:
        details[str(it["id"])] = {
            "title": cap_text(it["title"], 90, redact_terms=redact_terms, known_commits=known_commits),
            "model": cap_text(it.get("model") or "unknown", 24, redact_terms=redact_terms, known_commits=known_commits),
            "verdict": cap_text(it.get("verdict") or "recorded", 16, redact_terms=redact_terms, known_commits=known_commits),
        }
    for it in (*sections["regressions"], *sections["improvements"]):
        details[str(it["id"])] = {
            "title": cap_text(it["title"], 90, redact_terms=redact_terms, known_commits=known_commits),
            "evidence": cap_text(it.get("evidence"), 70, redact_terms=redact_terms, known_commits=known_commits),
        }
    for it in sections["open_items"]:
        details[str(it["id"])] = {
            "title": cap_text(it["title"], 120, redact_terms=redact_terms, known_commits=known_commits),
        }
    for pit in sections["verified_pitfalls"]:
        details[f"note:{pit['id']}"] = {
            "title": cap_text(pit["text"], 120, redact_terms=redact_terms, known_commits=known_commits),
        }
    return details


def _collect_section_event_ids(sections: dict[str, Any]) -> dict[str, list[str]]:
    """Map item id -> primary event_ids regardless of compact JSON item stripping."""
    out: dict[str, list[str]] = {}
    for bucket in (
        sections["open_items"],
        sections["holds"],
        sections["decisions"],
        sections["regressions"],
        sections["improvements"],
    ):
        for it in bucket:
            ev_ids = [str(e) for e in (it.get("event_ids") or ()) if isinstance(e, str) and e]
            if ev_ids:
                out[str(it["id"])] = ev_ids[:1]
    for pit in sections["verified_pitfalls"]:
        if pit.get("id"):
            out[f"note:{pit['id']}"] = [str(pit["id"])]
    return out


def _cap_plain(value: Any, max_len: int) -> str:
    if max_len <= 0:
        return ""
    collapsed = " ".join(str(value or "").split())
    if len(collapsed) <= max_len:
        return collapsed
    if max_len <= 3:
        return collapsed[:max_len]
    return collapsed[: max_len - 3].rstrip() + "..."


def _format_overview_line(
    section_key: str,
    item: dict[str, Any],
    *,
    max_len: int = _BRIEF_LINE_MAX,
) -> str:
    """Format one concise single-line item (<= 140 chars) preserving its ID."""
    nid = " ".join(str(item.get("id") or "").split())
    kind = " ".join(str(item.get("claim_kind") or item.get("kind") or "item").split())
    pend = " [pending]" if item.get("pending") else ""
    prefix = f"- [{kind}]{pend} {nid} "
    if len(prefix) >= max_len - 4:
        prefix = f"- {nid} "
    rem = max(0, max_len - len(prefix))

    title = " ".join(str(item.get("title") or nid).split())

    if section_key == "on_hold":
        reason = " ".join(str(item.get("reason") or "").split())
        if reason and reason != title and rem >= 24:
            sep = " | reason: "
            avail = rem - len(sep)
            t_len = min(len(title), max(10, avail // 2))
            r_len = max(8, avail - t_len)
            if len(reason) < r_len:
                t_len = min(len(title), avail - len(reason))
            body = f"{_cap_plain(title, t_len)}{sep}{_cap_plain(reason, r_len)}"
        else:
            body = _cap_plain(title or reason, rem)
    elif section_key == "recent_decisions":
        model_s = _cap_plain(item.get("model") or "unknown", 24)
        verdict_s = _cap_plain(item.get("verdict") or "recorded", 16)
        suffix = f" | model={model_s} verdict={verdict_s}"
        if rem - len(suffix) < 12:
            model_s = _cap_plain(model_s, 12)
            verdict_s = _cap_plain(verdict_s, 10)
            suffix = f" | model={model_s} verdict={verdict_s}"
        t_budget = rem - len(suffix)
        if t_budget >= 8:
            body = _cap_plain(title, t_budget) + suffix
        else:
            body = _cap_plain(title, rem)
    elif section_key == "regressions_and_improvements":
        ev = " ".join(str(item.get("evidence") or "").split())
        if ev and ev != title and rem >= 28:
            sep = " | "
            avail = rem - len(sep)
            t_len = min(len(title), max(12, (avail * 2) // 3))
            e_len = max(8, avail - t_len)
            if len(ev) < e_len:
                t_len = min(len(title), avail - len(ev))
            body = f"{_cap_plain(title, t_len)}{sep}{_cap_plain(ev, e_len)}"
        else:
            body = _cap_plain(title, rem)
    else:
        # open_issues_and_ideas and verified_pitfalls (title only)
        body = _cap_plain(title, rem)

    line = (prefix + body).rstrip()
    if len(line) > max_len:
        if len(prefix) < max_len:
            line = (prefix + _cap_plain(body, max_len - len(prefix))).rstrip()
        else:
            line = _cap_plain(line, max_len)
    return line


def _format_header_lines(
    clean_display: str,
    clean_project: str,
    as_of_revision: str,
    as_of_time: str,
    counts: dict[str, Any],
    *,
    compact: bool = False,
    omit_project_in_header: bool = False,
    include_compact_lanes: bool = True,
) -> list[str]:
    """Build brief header lines (each <= 140 chars) with metadata and kind counts."""
    att_info = counts["attempts_7d"]
    att_total = att_info["total"]
    by_ls = att_info["by_lane_status"]

    if compact:
        rev_part = f" {as_of_revision} {as_of_time}"
        disp_budget = max(10, _BRIEF_LINE_MAX - len(rev_part))
        line1 = f"{_cap_plain(clean_display, disp_budget)}{rev_part}"
        line2 = (
            f"open={counts['open_issues']} ideas={counts['ideas']} "
            f"hold={counts['on_hold']} pclaims={counts['pending_claims']} "
            f"dec30d={counts['decisions_30d']} att7d={att_total}"
        )
        if by_ls and include_compact_lanes:
            ls_preview = ", ".join(f"{k}:{v}" for k, v in list(by_ls.items())[:2])
            cand = f"{line2} ({ls_preview})"
            if len(cand) <= _BRIEF_LINE_MAX:
                line2 = cand
        return [_cap_plain(line1, _BRIEF_LINE_MAX), _cap_plain(line2, _BRIEF_LINE_MAX)]

    suffix = (
        f" as of {as_of_revision} [{as_of_time}]"
        if omit_project_in_header
        else f" ({clean_project}) as of {as_of_revision} [{as_of_time}]"
    )
    disp_budget = max(12, _BRIEF_LINE_MAX - len(suffix))
    line1 = _cap_plain(clean_display, disp_budget) + suffix
    if len(line1) > _BRIEF_LINE_MAX:
        line1 = _cap_plain(f"{clean_display} as of {as_of_revision} [{as_of_time}]", _BRIEF_LINE_MAX)

    line2_prefix = "" if omit_project_in_header else "Counts: "
    line2 = (
        f"{line2_prefix}open_issues={counts['open_issues']} ideas={counts['ideas']} "
        f"on_hold={counts['on_hold']} pending_claims={counts['pending_claims']} "
        f"decisions_30d={counts['decisions_30d']}"
    )
    lines = [line1, _cap_plain(line2, _BRIEF_LINE_MAX)]

    if not by_ls:
        lines.append("Attempts (7d): 0")
        return lines

    prefix = f"Attempts (7d, {att_total}): "
    cur = prefix
    first_chunk = True
    for key, val in by_ls.items():
        token = f"{key}={val}"
        sep = "" if first_chunk else ", "
        if len(cur) + len(sep) + len(token) <= _BRIEF_LINE_MAX:
            cur += sep + token
            first_chunk = False
        else:
            if not first_chunk:
                lines.append(cur)
            cur = f"Attempts (7d cont.): {token}"
            if len(cur) > _BRIEF_LINE_MAX:
                cur = _cap_plain(cur, _BRIEF_LINE_MAX)
            first_chunk = False
    if cur:
        lines.append(cur)
    return lines


def _shrink_caps_step(caps: list[int]) -> bool:
    """Decrement the highest cap (tie-breaking from the last section) to shrink evenly."""
    max_cap = max(caps) if caps else 0
    if max_cap <= 0:
        return False
    for idx in range(len(caps) - 1, -1, -1):
        if caps[idx] == max_cap:
            caps[idx] -= 1
            return True
    return False


def build_brief(
    project: str,
    max_chars: int = 2000,
    home: str | Path | None = None,
    now: str | datetime | None = None,
) -> dict[str, Any]:
    """Build a budgeted, allowlisted, redacted overview brief for ``project``."""
    pme.project_notes.validate_project_id(project)
    if max_chars is None:
        limit_chars = 2000
    elif isinstance(max_chars, bool) or not isinstance(max_chars, int):
        raise ValueError(f"max_chars must be an integer, got {type(max_chars).__name__}")
    else:
        limit_chars = min(6000, max(250, max_chars))

    now_dt = _parse_iso_utc(now) if now is not None else datetime.now(timezone.utc)
    if now_dt is None:
        now_dt = datetime.now(timezone.utc)

    resolved_home = pme._resolve_home(home)
    redact_terms = pme._load_redact_terms_for_home(home)
    meta = load_project_metadata(project, home=resolved_home)

    if _has_existing_store(project, home):
        with closing(pmi.open_projection(project, home=home, catch_up=True)) as conn:
            conn.execute("BEGIN")
            snap = pmi.snapshot_state(conn)
    else:
        snap = {
            "meta": {},
            "db_generation": "0",
            "event_revision": 0,
            "latest_event_ts": None,
            "nodes": [],
            "edges": [],
            "edge_events": {},
            "node_events": {},
            "claims": [],
            "attempt_actors": {},
            "decision_actors": {},
        }

    sections = _collect_memory_sections(
        project,
        snap,
        meta,
        home=resolved_home,
        redact_terms=redact_terms,
    )
    known = sections["known_commits"]
    atlas_rev = _published_atlas_revision(
        project,
        meta["display_name"],
        str(snap["db_generation"]),
        int(snap["event_revision"]),
        resolved_home,
    )
    as_of_revision = atlas_rev or f"gen-{snap['db_generation']}:ev-{snap['event_revision']}"
    as_of_time = snap.get("latest_event_ts") or _utc_now_iso()

    counts, pending_total = _collect_brief_counts(snap, sections, now_dt)

    compact_mode = limit_chars < 800
    tight_mode = limit_chars <= 1500
    medium_mode = limit_chars <= 2200
    section_items = _build_section_items(
        sections,
        redact_terms=redact_terms,
        known_commits=known,
        title_cap=14 if tight_mode else (20 if medium_mode else 28),
        detail_cap=16,
        include_event_ids=False,
        include_details=False,
    )
    detail_maps = _collect_section_detail_maps(
        sections,
        redact_terms=redact_terms,
        known_commits=known,
    )
    event_id_map = _collect_section_event_ids(sections)

    clean_display = cap_text(meta["display_name"], 60, redact_terms=redact_terms, known_commits=known)
    clean_project = redact_text(project, redact_terms, known_commits=known)

    # Reserve envelope headroom so dispatch({"ok": True, "op": "brief"}) also fits within limit_chars.
    target_budget = max(220, limit_chars - 32) if limit_chars >= 300 else limit_chars

    total_available = sum(len(section_items[key]) for key, _, _ in _BRIEF_SECTIONS)
    initial_caps = [min(len(section_items[key]), max_n) for key, _, max_n in _BRIEF_SECTIONS]

    def _assemble(
        caps: list[int],
        *,
        include_meta_dicts: bool,
        include_display: bool,
        compact_text: bool,
        short_omitted_note: bool = False,
        fallback_ev_ids: list[str] | None = None,
        line_max: int = _BRIEF_LINE_MAX,
        omit_project_in_header: bool = False,
        max_ev_ids: int | None = None,
        include_compact_lanes: bool = True,
    ) -> dict[str, Any]:
        summary_lines = _format_header_lines(
            clean_display,
            clean_project,
            as_of_revision,
            as_of_time,
            counts,
            compact=compact_text,
            omit_project_in_header=omit_project_in_header,
            include_compact_lanes=include_compact_lanes,
        )
        items_out: list[dict[str, Any]] = []
        ev_out: list[str] = []
        seen_ev: set[str] = set()
        sections_meta: dict[str, dict[str, int]] = {}
        omitted_total = 0

        compact_zero_sections = compact_text and sum(caps) == 0
        if compact_zero_sections:
            sec_parts: list[str] = []
            for sec_key, _, _ in _BRIEF_SECTIONS:
                pool = section_items[sec_key]
                omitted_sec = len(pool)
                omitted_total += omitted_sec
                sections_meta[sec_key] = {
                    "total": len(pool),
                    "shown": 0,
                    "omitted": omitted_sec,
                }
                sec_parts.append(f"{_BRIEF_COMPACT_TITLES[sec_key]}={omitted_sec}")
            sec_line = f"Sections (omitted): {', '.join(sec_parts)}"
            if len(sec_line) <= _BRIEF_LINE_MAX:
                summary_lines.append(sec_line)
            else:
                summary_lines.append(f"Sections (omitted): {', '.join(sec_parts[:3])}")
                summary_lines.append(", ".join(sec_parts[3:]))
        else:
            for idx, (sec_key, sec_title, _) in enumerate(_BRIEF_SECTIONS):
                pool = section_items[sec_key]
                take = max(0, min(len(pool), caps[idx]))
                omitted_sec = len(pool) - take
                omitted_total += omitted_sec
                sections_meta[sec_key] = {
                    "total": len(pool),
                    "shown": take,
                    "omitted": omitted_sec,
                }
                label = _BRIEF_COMPACT_TITLES[sec_key] if compact_text else f"## {sec_title}"
                summary_lines.append(f"{label} ({omitted_sec} omitted)")
                for item in pool[:take]:
                    items_out.append(item)
                    line_item = {**item, **detail_maps.get(str(item["id"]), {})}
                    summary_lines.append(_format_overview_line(sec_key, line_item, max_len=line_max))
                    for eid in event_id_map.get(str(item["id"]), ()):
                        if eid not in seen_ev and (max_ev_ids is None or len(ev_out) < max_ev_ids):
                            seen_ev.add(eid)
                            ev_out.append(eid)

        if not items_out and fallback_ev_ids:
            for eid in fallback_ev_ids:
                if eid not in seen_ev:
                    seen_ev.add(eid)
                    ev_out.append(eid)

        omitted_note = ""
        if omitted_total > 0:
            omitted_note = (
                f"{omitted_total} omitted"
                if short_omitted_note
                else f"{omitted_total} omitted; use search/why/relate."
            )

        payload: dict[str, Any] = {
            "project": clean_project,
            "as_of_revision": as_of_revision,
            "as_of_time": as_of_time,
            "pending_count": pending_total,
            "items": items_out,
            "evidence_ids": ev_out,
            "summary": "\n".join(summary_lines),
            "omitted": omitted_total,
        }
        if include_display:
            payload["display_name"] = clean_display
        if include_meta_dicts:
            payload["counts"] = counts
            payload["sections"] = sections_meta
        if omitted_total > 0:
            payload["omitted_note"] = omitted_note
            payload["truncated"] = True
        return payload

    def _fit_caps(
        *,
        include_meta_dicts: bool,
        include_display: bool,
        compact_text: bool,
        short_omitted: bool | None = None,
        line_max: int = _BRIEF_LINE_MAX,
        omit_project_in_header: bool = False,
        max_ev_ids: int | None = None,
    ) -> tuple[list[int], dict[str, Any]]:
        use_short_note = compact_text if short_omitted is None else short_omitted
        caps = list(initial_caps)
        trial = _assemble(
            caps,
            include_meta_dicts=include_meta_dicts,
            include_display=include_display,
            compact_text=compact_text,
            short_omitted_note=use_short_note,
            line_max=line_max,
            omit_project_in_header=omit_project_in_header,
            max_ev_ids=max_ev_ids,
            include_compact_lanes=limit_chars >= 600,
        )
        while _json_len(trial) > target_budget and _shrink_caps_step(caps):
            trial = _assemble(
                caps,
                include_meta_dicts=include_meta_dicts,
                include_display=include_display,
                compact_text=compact_text,
                short_omitted_note=use_short_note,
                line_max=line_max,
                omit_project_in_header=omit_project_in_header,
                max_ev_ids=max_ev_ids,
                include_compact_lanes=limit_chars >= 600,
            )
        return caps, trial

    chosen_meta = not compact_mode
    chosen_display = not compact_mode
    chosen_compact = compact_mode
    chosen_short_note = compact_mode
    chosen_line_max = 84 if tight_mode else (100 if medium_mode else _BRIEF_LINE_MAX)
    chosen_omit_proj_hdr = False
    chosen_max_ev: int | None = None
    caps, result = _fit_caps(
        include_meta_dicts=chosen_meta,
        include_display=chosen_display,
        compact_text=chosen_compact,
        short_omitted=chosen_short_note,
        line_max=chosen_line_max,
    )

    # If structured counts/sections dicts crowded out a non-empty section under a small budget
    # (e.g. max_chars=1500), prefer keeping items visible across all non-empty sections.
    if chosen_meta and any(
        caps[idx] == 0 and len(section_items[sec_key]) > 0
        for idx, (sec_key, _, _) in enumerate(_BRIEF_SECTIONS)
    ):
        alt_caps, alt_result = _fit_caps(
            include_meta_dicts=False,
            include_display=False,
            compact_text=False,
            short_omitted=True,
            line_max=76,
            omit_project_in_header=True,
            max_ev_ids=2,
        )
        non_empty_kept = sum(
            1 for idx, (sec_key, _, _) in enumerate(_BRIEF_SECTIONS)
            if caps[idx] > 0 and len(section_items[sec_key]) > 0
        )
        alt_non_empty_kept = sum(
            1 for idx, (sec_key, _, _) in enumerate(_BRIEF_SECTIONS)
            if alt_caps[idx] > 0 and len(section_items[sec_key]) > 0
        )
        if alt_non_empty_kept > non_empty_kept or (
            alt_non_empty_kept == non_empty_kept and sum(alt_caps) > sum(caps)
        ):
            caps, result = alt_caps, alt_result
            chosen_meta = False
            chosen_display = False
            chosen_short_note = True
            chosen_line_max = 76
            chosen_omit_proj_hdr = True
            chosen_max_ev = 2

    # Ensure at least one evidence_id when items exist but budget forced N=0.
    if not result["items"] and total_available > 0:
        fallback_candidates: list[str] = []
        for sec_key, _, _ in _BRIEF_SECTIONS:
            for item in section_items[sec_key][:2]:
                for eid in event_id_map.get(str(item["id"]), ()):
                    if eid not in fallback_candidates:
                        fallback_candidates.append(eid)
        kept_fallback: list[str] = []
        for eid in fallback_candidates[:5]:
            probe_ev = [*kept_fallback, eid]
            probe = _assemble(
                caps,
                include_meta_dicts=chosen_meta,
                include_display=chosen_display,
                compact_text=chosen_compact,
                short_omitted_note=chosen_short_note,
                fallback_ev_ids=probe_ev,
                line_max=chosen_line_max,
                omit_project_in_header=chosen_omit_proj_hdr,
                max_ev_ids=chosen_max_ev,
            )
            if _json_len(probe) <= target_budget:
                kept_fallback = probe_ev
                result = probe
            else:
                break
        if not kept_fallback and fallback_candidates:
            # Retry with compact text + short omitted note; preserve at least 1 evidence_id for clamp if tight.
            probe = _assemble(
                caps,
                include_meta_dicts=False,
                include_display=False,
                compact_text=True,
                short_omitted_note=True,
                fallback_ev_ids=fallback_candidates[:1],
                line_max=chosen_line_max,
                include_compact_lanes=limit_chars >= 600,
            )
            if _json_len(probe) > target_budget:
                probe = _assemble(
                    caps,
                    include_meta_dicts=False,
                    include_display=False,
                    compact_text=True,
                    short_omitted_note=True,
                    fallback_ev_ids=fallback_candidates[:1],
                    line_max=chosen_line_max,
                    include_compact_lanes=False,
                )
            chosen_meta = False
            chosen_display = False
            chosen_compact = True
            result = probe

    # Final safety clamp if even N=0 exceeded target_budget (e.g. very small max_chars).
    if _json_len(result) > target_budget:
        result.pop("display_name", None)
        result.pop("counts", None)
        result.pop("sections", None)
        if result.get("omitted", 0) > 0:
            result["omitted_note"] = f"{result['omitted']} omitted"
        while _json_len(result) > target_budget and len(result["evidence_ids"]) > 1:
            result["evidence_ids"].pop()
        if _json_len(result) > target_budget:
            orig_summary = result["summary"]
            omitted_count = int(result.get("omitted") or 0)
            suffix = f" ({omitted_count} omitted)" if omitted_count else ""
            room = max(12, len(orig_summary) - (_json_len(result) - target_budget) - len(suffix) - 3)
            while room >= 0:
                result["summary"] = orig_summary[:room].rstrip() + "..." + suffix
                if _json_len(result) <= target_budget or room == 0:
                    break
                room = max(0, room - max(1, _json_len(result) - target_budget))
        if result.get("omitted", 0) > 0:
            result["truncated"] = True

    return result
