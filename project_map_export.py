"""project_map_export.py

Export Switchboard's project-map SQLite projection to a self-contained JSON
graph or single-file 3D HTML viewer. Stdlib-only plus ``project_map_index``.
"""

from __future__ import annotations

import argparse
from collections import Counter
from contextlib import closing, nullcontext
from datetime import datetime, timezone
import hashlib
import html
import ipaddress
import json
import math
from pathlib import Path
import re
import sqlite3
import sys
from typing import Any, Iterable

import project_map_events as pme
import project_map_index as pmi

OVER_SIZE_WARN_BYTES = 15 * 1024 * 1024

_AGGREGATABLE_KINDS: frozenset[str] = frozenset({"file", "sym", "test"})
_ATTEMPT_FAILURE_STATUSES = frozenset({"failed", "refused", "rejected", "error"})

_RE_WIN_ABS = re.compile(r"(?<![A-Za-z0-9_])[A-Za-z]:(?:/(?!\/)|\\)[^\s'\"`<>|;,\)\]]*")
_RE_UNC_PATH = re.compile(r"(?:^|(?<=[\s'\"`(=,:]))\\\\[^\s'\"`<>|;,\)\]]+")
_RE_USERS_SEG = re.compile(
    r"(?<![A-Za-z0-9_.-])(?:\\Users\\|/Users/)[^/\\\s'\"`<>|;,\)\]]+(?:[/\\][^\s'\"`<>|;,\)\]]*)*"
)
_RE_UNIX_ABS = re.compile(
    r"(?:^|(?<=[\s'\"`(=,:]))(?:/(?:Users|home)/[^/\s'\"`<>|;,\)\]]+(?:/[^\s'\"`<>|;,\)\]]*)*"
    r"|/(?:etc|var|tmp|opt|usr|root|private|mnt|Volumes)(?:/[^\s'\"`<>|;,\)\]]*)+)"
)
_RE_IPV4 = re.compile(
    r"\b(?:(?:25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)\.){3}(?:25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)\b"
)
_RE_IPV6_CAND = re.compile(
    r"(?<![A-Za-z0-9_:])(?:[0-9a-fA-F]{0,4}:){2,7}[0-9a-fA-F]{0,4}(?:%[A-Za-z0-9_.-]+)?(?![A-Za-z0-9_:])"
)
_RE_EMAIL = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
_RE_SHA_TOKEN = re.compile(r"(?<![0-9a-fA-F])[0-9a-fA-F]{8,}")
_RE_HEX_RUN = re.compile(r"(?<![A-Za-z0-9])[0-9a-fA-F]{32,}(?![A-Za-z0-9])")
_RE_B64_RUN = re.compile(r"(?<![A-Za-z0-9+/=_-])[A-Za-z0-9+/=_-]{32,}(?![A-Za-z0-9+/=_-])")
_RE_FILE_EXTENSION = re.compile(r"\.[A-Za-z0-9]{1,6}$")
_RE_PLACEHOLDER_TOKEN = re.compile(
    r"/\*__THREE__\*/|/\*__FORCEGRAPH__\*/|__MAP_DATA__|__ATLAS_GENERATION__|<title>Project Map</title>"
)

_EMPTY_DETAIL_KEYS: tuple[str, ...] = (
    "model",
    "effort",
    "lane",
    "branch",
    "commit",
    "summary",
    "risks",
    "stage_kind",
    "path",
    "verdict",
    "release_id",
    "deploy_target",
)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _replace_ipv6(text: str) -> str:
    def _repl(match: re.Match[str]) -> str:
        raw = match.group(0)
        cand = raw.split("%", 1)[0]
        if cand == "::" or cand.count(":") < 2:
            return raw
        if not any(c in "0123456789abcdefABCDEF" for c in cand):
            return raw
        try:
            ipaddress.IPv6Address(cand)
            return "[ip]"
        except ValueError:
            return raw

    return _RE_IPV6_CAND.sub(_repl, text)


def _looks_like_base64_secret(candidate: str) -> bool:
    if candidate in ("[redacted]", "[REDACTED]", "[email]", "[ip]", "<local>"):
        return False
    if "://" in candidate:
        return False
    if ("/" in candidate or "\\" in candidate) and not any(c in "+=" for c in candidate):
        return False
    if _RE_FILE_EXTENSION.search(candidate):
        return False
    if "_" in candidate and candidate.islower() and not any(c in "+/=" for c in candidate):
        return False
    has_lower = any(c.islower() for c in candidate)
    has_upper = any(c.isupper() for c in candidate)
    has_digit = any(c.isdigit() for c in candidate)
    has_sym = any(c in "+/=" for c in candidate)
    classes = int(has_lower) + int(has_upper) + int(has_digit) + int(has_sym)
    if _RE_HEX_RUN.fullmatch(candidate):
        return True
    return classes >= 3 or (classes >= 2 and (has_digit or has_sym))


class _GraphSanitizer:
    def __init__(
        self,
        mode: str,
        known_commits: set[str],
        demo_aliases: dict[str, str] | None,
        hide_terms: Iterable[str] | None,
    ) -> None:
        self.demo = mode == "demo"
        self.known_commits = known_commits
        self.aliases: list[tuple[str, str]] = []
        self.hide_patterns: tuple[re.Pattern[str], ...] = ()
        if self.demo:
            items = sorted(
                ((str(k), str(v)) for k, v in (demo_aliases or {}).items() if k),
                key=lambda kv: len(kv[0]),
                reverse=True,
            )
            terms = {term for term in (hide_terms or ()) if isinstance(term, str) and term}
            alias_names: set[str] = set()
            for prefix, replacement in items:
                normalized = prefix.replace("\\", "/")
                variants = {prefix, normalized, prefix.replace("/", "\\")}
                self.aliases.extend((var, replacement) for var in sorted(variants, key=len, reverse=True))
                # A private folder name can also appear on its own in prose.
                parent, _, name = normalized.rstrip("/").rpartition("/")
                if parent and len(name.split()) > 1:
                    alias_names.add(name)
            self.hide_patterns = tuple(
                re.compile(re.escape(term), re.IGNORECASE) for term in sorted(terms, key=len, reverse=True)
            ) + tuple(
                re.compile(r"(?<!\w)" + r"\s+".join(map(re.escape, name.split())) + r"(?!\w)", re.IGNORECASE)
                for name in sorted(alias_names, key=len, reverse=True)
            )

    def _shorten_commit(self, match: re.Match[str]) -> str:
        token = match.group(0)
        return token[:7] if token in self.known_commits else token

    def _hex_repl(self, match: re.Match[str]) -> str:
        token = match.group(0)
        if token in self.known_commits:
            return token[:7] if self.demo else token
        return "[redacted]"

    def _b64_repl(self, match: re.Match[str]) -> str:
        token = match.group(0)
        if token in self.known_commits:
            return token[:7] if self.demo else token
        if _looks_like_base64_secret(token):
            return "[redacted]"
        return token

    def text(self, text: str, *, apply_hide_terms: bool = True) -> str:
        if not text:
            return text

        out = text
        for prefix, replacement in self.aliases:
            out = out.replace(prefix, replacement)
        if self.demo and self.known_commits:
            # Match whole hex runs once, keeping the original case-sensitive SHA lookup.
            out = _RE_SHA_TOKEN.sub(self._shorten_commit, out)

        out = _RE_WIN_ABS.sub("<local>", out)
        out = _RE_UNC_PATH.sub("<local>", out)
        out = _RE_USERS_SEG.sub("<local>", out)
        out = _RE_UNIX_ABS.sub("<local>", out)

        out, _ = pme._redact_string(out, [])
        out = out.replace(pme.REDACTION_REPLACEMENT, "[redacted]")

        out = _RE_EMAIL.sub("[email]", out)
        out = _RE_IPV4.sub("[ip]", out)
        out = _replace_ipv6(out)
        out = _RE_HEX_RUN.sub(self._hex_repl, out)
        out = _RE_B64_RUN.sub(self._b64_repl, out)

        if apply_hide_terms:
            for pattern in self.hide_patterns:
                out = pattern.sub("", out)
        return out

    def value(self, value: Any) -> Any:
        if isinstance(value, str):
            return self.text(value)
        if isinstance(value, list):
            return [self.value(item) for item in value]
        if isinstance(value, dict):
            return {k: self.value(v) for k, v in value.items()}
        return value


def _extract_anchor_path(node_id: str, kind: str, data: dict[str, Any]) -> str:
    raw = ""
    if kind == "file":
        raw = node_id[len("file:") :] if node_id.startswith("file:") else str(data.get("path") or node_id)
    elif kind == "sym":
        body = node_id[len("sym:") :] if node_id.startswith("sym:") else str(data.get("path") or node_id)
        raw = body.split("::", 1)[0]
    elif kind == "test":
        body = node_id[len("test:") :] if node_id.startswith("test:") else str(data.get("test_id") or node_id)
        raw = body.split("::", 1)[0]
    return raw


def _component_id_for_anchor(
    node_id: str,
    kind: str,
    data: dict[str, Any],
    *,
    component_depth: int,
    sanitizer: _GraphSanitizer,
) -> str:
    raw = _extract_anchor_path(node_id, kind, data)
    raw = sanitizer.text(raw, apply_hide_terms=False)
    norm = raw.strip().replace("\\", "/")
    while norm.startswith("./"):
        norm = norm[2:]
    norm = norm.strip("/")
    if not norm:
        return "component:root"
    segments = [seg for seg in norm.split("/") if seg and seg != "."]
    if not segments:
        return "component:root"
    prefix = "/".join(segments[:component_depth])
    return f"component:{prefix}"


def _basename_only(path_str: Any) -> str | None:
    if not isinstance(path_str, str) or not path_str.strip():
        return None
    norm = path_str.strip().replace("\\", "/").rstrip("/")
    if not norm:
        return None
    return norm.split("/")[-1]


def _extract_details(
    node_id: str,
    kind: str,
    data: dict[str, Any],
    fallback_branch: str | None = None,
) -> dict[str, Any]:
    model = data.get("model") or data.get("final_model") or data.get("evaluator_model")
    effort = data.get("effort") or data.get("complexity")
    lane = data.get("lane") or data.get("to_lane") or data.get("from_lane")
    branch = data.get("branch") or fallback_branch

    raw_commit = data.get("result_commit") or data.get("sha")
    if not raw_commit and kind == "commit" and node_id.startswith("commit:"):
        raw_commit = node_id[len("commit:") :]
    commit = str(raw_commit).strip()[:7] if isinstance(raw_commit, str) and raw_commit.strip() else None

    raw_summary = (
        data.get("summary")
        or data.get("rationale")
        or data.get("goal")
        or data.get("description")
        or data.get("text")
        or data.get("message")
        or data.get("error")
    )
    summary: str | None = None
    if isinstance(raw_summary, str) and raw_summary.strip():
        s = raw_summary.strip()
        summary = s[:300]

    raw_risks = data.get("risks")
    risks: list[str] = []
    if isinstance(raw_risks, list):
        risks = [str(r) for r in raw_risks if r is not None and str(r).strip()][:5]
    elif isinstance(raw_risks, str) and raw_risks.strip():
        risks = [raw_risks.strip()]

    stage_kind = data.get("stage_kind") if isinstance(data.get("stage_kind"), str) else None
    path_name = _basename_only(data.get("path"))
    verdict = data.get("verdict") or data.get("resolution")
    release_id = data.get("release_id")
    deploy_target = data.get("deploy_target") or data.get("target")

    def _opt_str(v: Any) -> str | None:
        return str(v) if isinstance(v, str) and v.strip() else None

    return {
        "model": _opt_str(model),
        "effort": _opt_str(effort),
        "lane": _opt_str(lane),
        "branch": _opt_str(branch),
        "commit": commit,
        "summary": summary,
        "risks": risks,
        "stage_kind": _opt_str(stage_kind),
        "path": path_name,
        "verdict": _opt_str(verdict),
        "release_id": _opt_str(release_id),
        "deploy_target": _opt_str(deploy_target),
    }


def _empty_details() -> dict[str, Any]:
    out: dict[str, Any] = {k: None for k in _EMPTY_DETAIL_KEYS}
    out["risks"] = []
    return out


def _collect_known_commits(
    raw_nodes: list[dict[str, Any]],
    raw_edges: list[dict[str, Any]],
) -> set[str]:
    shas: set[str] = set()
    for n in raw_nodes:
        nid = n["id"]
        if nid.startswith("commit:"):
            sha = nid[len("commit:") :].strip()
            if _RE_SHA_TOKEN.fullmatch(sha):
                shas.add(sha)
        data = n["data"]
        for key in ("sha", "result_commit", "base_commit", "parent_sha"):
            val = data.get(key)
            if isinstance(val, str):
                s = val.strip()
                if _RE_SHA_TOKEN.fullmatch(s):
                    shas.add(s)
    for e in raw_edges:
        for ep in (e["src"], e["dst"]):
            if ep.startswith("commit:"):
                sha = ep[len("commit:") :].strip()
                if _RE_SHA_TOKEN.fullmatch(sha):
                    shas.add(sha)
    return shas


def _truncate_nodes(
    nodes: list[dict[str, Any]],
    links: list[dict[str, Any]],
    max_nodes: int,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], bool]:
    if len(nodes) <= max_nodes:
        return nodes, links, False

    def _drop_rank(node: dict[str, Any]) -> tuple[int, int, str, str]:
        kind = node["kind"]
        if kind in ("commit", "component"):
            tier = 0
        elif kind != "area":
            tier = 1
        else:
            tier = 2
        return (tier, int(node.get("degree", 0)), str(node.get("last_ts") or ""), str(node["id"]))

    ordered_to_drop = sorted(nodes, key=_drop_rank)
    drop_count = len(nodes) - max_nodes
    dropped_ids = {n["id"] for n in ordered_to_drop[:drop_count]}
    kept_nodes = [n for n in nodes if n["id"] not in dropped_ids]

    kept_links = []
    deg_counts: Counter[str] = Counter()
    for link in links:
        src, dst = link["source"], link["target"]
        if src not in dropped_ids and dst not in dropped_ids:
            kept_links.append(link)
            deg_counts[src] += 1
            deg_counts[dst] += 1
    for n in kept_nodes:
        n["degree"] = deg_counts.get(n["id"], 0)

    return kept_nodes, kept_links, True


def _roll_up_attempts(
    nodes: dict[str, dict[str, Any]],
    node_remap: dict[str, str],
    issue_linked: set[str],
    actor_lanes: dict[str, str],
) -> int:
    groups: dict[tuple[str, str, str], list[dict[str, Any]]] = {}
    for node_id, node in nodes.items():
        if node["kind"] != "attempt" or node_id in issue_linked:
            continue
        status = str(node["status"] or "").strip().lower()
        if status in _ATTEMPT_FAILURE_STATUSES:
            lane = node["details"]["lane"] or actor_lanes.get(node_id) or ""
            key = (node["area"], lane, status)
            groups.setdefault(key, []).append(node)

    removed = 0
    for key, members in groups.items():
        area, lane, status = key
        digest = hashlib.sha256(json.dumps(key).encode("utf-8")).hexdigest()[:16]
        rollup_id = f"attempt-rollup:{digest}"
        trust = members[0]["trust"]
        for member in members:
            node_id = member["id"]
            node_remap[node_id] = rollup_id
            del nodes[node_id]
            trust = pmi._strongest_trust(trust, member["trust"])

        details = _empty_details()
        details.update({
            "lane": lane or None,
            "count": len(members),
            "attempt_ids": [member["id"] for member in members[:20]],
            "models": sorted({m["details"]["model"] for m in members if m["details"]["model"]}),
            "branches": sorted({m["details"]["branch"] for m in members if m["details"]["branch"]}),
        })
        nodes[rollup_id] = {
            "id": rollup_id,
            "kind": "attempt",
            "label": f"{len(members)} {status} · {lane or 'unknown lane'}",
            "area": area,
            "status": status,
            "trust": trust,
            "ts": min(m["ts"] for m in members),
            "last_ts": max(m["last_ts"] for m in members),
            "degree": 0,
            "details": details,
        }
        removed += len(members) - 1
    return removed


def build_graph(
    project: str,
    home: str | Path | None = None,
    mode: str = "local",
    component_depth: int = 3,
    max_nodes: int = 4000,
    demo_aliases: dict[str, str] | None = None,
    hide_terms: Iterable[str] | None = None,
    *,
    connection: sqlite3.Connection | None = None,
    include_cap_counts: bool = False,
    outstanding_sources: Iterable[str] | None = None,
) -> dict[str, Any]:
    """Build a graph from one snapshot, optionally supplied by the caller."""
    if mode not in ("local", "demo"):
        raise ValueError(f"mode must be 'local' or 'demo', got {mode!r}")
    if component_depth < 1:
        raise ValueError("component_depth must be >= 1")
    if max_nodes < 0:
        raise ValueError("max_nodes must be >= 0")

    if connection is None:
        snapshot = closing(pmi.open_projection(project, home=home))
    else:
        snapshot = nullcontext(connection)
    with snapshot as conn:
        if connection is None:
            conn.execute("BEGIN")
        node_rows = conn.execute(
            "SELECT id, kind, label, area, status, trust, first_ts, last_ts, data FROM nodes ORDER BY first_ts, id"
        ).fetchall()
        edge_rows = conn.execute(
            "SELECT src, dst, kind, trust, event_id, ts FROM edges ORDER BY ts, src, dst, kind"
        ).fetchall()
        # Older projections can omit an issue reference on a finish or the
        # actor lane of a finish-only attempt. Read those from the event index.
        attempt_refs = conn.execute(
            """
            SELECT COALESCE(NULLIF(TRIM(attempt), ''), NULLIF(TRIM(package), '')) AS attempt_id,
                   issue, json_extract(json, '$.actor.lane') AS lane
            FROM events
            WHERE type IN ('attempt.started', 'attempt.finished')
            ORDER BY ts, id
            """
        ).fetchall()

    raw_nodes: list[dict[str, Any]] = [pmi._row_to_node_dict(r) for r in node_rows]
    raw_edges: list[dict[str, Any]] = [pmi._row_to_edge_dict(r) for r in edge_rows]
    known_commits = _collect_known_commits(raw_nodes, raw_edges)
    sanitizer = _GraphSanitizer(mode, known_commits, demo_aliases, hide_terms)

    branch_by_node: dict[str, str] = {}
    issue_linked: set[str] = set()
    actor_lanes: dict[str, str] = {}
    for ref in attempt_refs:
        if ref["attempt_id"]:
            node_id = f"attempt:{ref['attempt_id']}"
            if ref["issue"] and ref["issue"].strip():
                issue_linked.add(node_id)
            if isinstance(ref["lane"], str) and ref["lane"].strip():
                actor_lanes.setdefault(node_id, ref["lane"].strip())
    for e in raw_edges:
        if e["kind"] == "on_branch" and e["dst"].startswith("branch:"):
            branch_by_node.setdefault(e["src"], e["dst"][len("branch:") :])
        if e["dst"].startswith("issue:"):
            issue_linked.add(e["src"])
        if e["src"].startswith("issue:"):
            issue_linked.add(e["dst"])

    node_remap: dict[str, str] = {}
    component_buckets: dict[str, list[dict[str, Any]]] = {}
    exported_nodes_by_id: dict[str, dict[str, Any]] = {}

    for rn in raw_nodes:
        nid = rn["id"]
        kind = rn["kind"]
        if kind in _AGGREGATABLE_KINDS:
            comp_id = _component_id_for_anchor(
                nid,
                kind,
                rn["data"],
                component_depth=component_depth,
                sanitizer=sanitizer,
            )
            node_remap[nid] = comp_id
            component_buckets.setdefault(comp_id, []).append(rn)
        else:
            node_remap[nid] = nid
            details = _extract_details(nid, kind, rn["data"], fallback_branch=branch_by_node.get(nid))
            label = rn["label"] or nid.split(":", 1)[-1]
            if mode == "demo" and kind == "commit" and nid.startswith("commit:"):
                full_sha = nid[len("commit:") :].strip()
                if full_sha and full_sha.startswith(label) and len(label) > 7:
                    label = full_sha[:7]
            if mode == "demo" and kind == "note":
                date_part = (rn["first_ts"] or "")[:10]
                label = f"note ({date_part})" if date_part else "note"
                details = _empty_details()
            exported_nodes_by_id[nid] = {
                "id": nid,
                "kind": kind,
                "label": label,
                "area": rn["area"],
                "status": rn["status"],
                "trust": rn["trust"],
                "ts": rn["first_ts"],
                "last_ts": rn["last_ts"],
                "degree": 0,
                "details": details,
            }

    for comp_id, members in component_buckets.items():
        prefix = comp_id[len("component:") :]
        area_counts = Counter(m["area"] for m in members if m.get("area"))
        comp_area = sorted(area_counts.items(), key=lambda kv: (-kv[1], kv[0]))[0][0] if area_counts else None
        trust = "pending"
        first_ts_vals = [m["first_ts"] for m in members if m.get("first_ts")]
        last_ts_vals = [m["last_ts"] for m in members if m.get("last_ts")]
        for m in members:
            trust = pmi._strongest_trust(trust, m.get("trust"))
        details = _empty_details()
        details["path"] = _basename_only(prefix)
        details["summary"] = f"{len(members)} member(s)"
        exported_nodes_by_id[comp_id] = {
            "id": comp_id,
            "kind": "component",
            "label": prefix,
            "area": comp_area,
            "status": None,
            "trust": trust,
            "ts": min(first_ts_vals) if first_ts_vals else "",
            "last_ts": max(last_ts_vals) if last_ts_vals else "",
            "degree": 0,
            "details": details,
        }

    rollup_removed = _roll_up_attempts(exported_nodes_by_id, node_remap, issue_linked, actor_lanes)

    # Re-point edges and merge duplicates
    merged_links: dict[tuple[str, str, str], dict[str, Any]] = {}
    for e in raw_edges:
        src = node_remap.get(e["src"], e["src"])
        dst = node_remap.get(e["dst"], e["dst"])
        if src == dst:
            continue
        if src not in exported_nodes_by_id or dst not in exported_nodes_by_id:
            continue
        key = (src, dst, e["kind"])
        existing = merged_links.get(key)
        if existing is None:
            merged_links[key] = {
                "source": src,
                "target": dst,
                "kind": e["kind"],
                "trust": e["trust"],
                "weight": 1,
            }
        else:
            existing["weight"] += 1
            existing["trust"] = pmi._strongest_trust(existing["trust"], e["trust"])

    nodes_list = list(exported_nodes_by_id.values())
    links_list = list(merged_links.values())

    # Apply string sanitization (local scrubs abs paths & secrets; demo scrubs everything)
    sanitized_nodes: list[dict[str, Any]] = []
    id_remap_after_sanitize: dict[str, str] = {}
    seen_ids: dict[str, dict[str, Any]] = {}

    for node in nodes_list:
        s_node = sanitizer.value(node)
        old_id = node["id"]
        new_id = s_node["id"]
        id_remap_after_sanitize[old_id] = new_id
        if new_id not in seen_ids:
            seen_ids[new_id] = s_node
            sanitized_nodes.append(s_node)
        else:
            # Merge if sanitization collapsed two IDs (e.g. truncated commit SHA collision)
            existing = seen_ids[new_id]
            existing["trust"] = pmi._strongest_trust(existing["trust"], s_node["trust"])
            if s_node["ts"] and (not existing["ts"] or s_node["ts"] < existing["ts"]):
                existing["ts"] = s_node["ts"]
            if s_node["last_ts"] and (not existing["last_ts"] or s_node["last_ts"] > existing["last_ts"]):
                existing["last_ts"] = s_node["last_ts"]

    sanitized_links_map: dict[tuple[str, str, str], dict[str, Any]] = {}
    deg_counts: Counter[str] = Counter()
    for link in links_list:
        src = id_remap_after_sanitize[link["source"]]
        dst = id_remap_after_sanitize[link["target"]]
        if src == dst:
            continue
        kind = sanitizer.text(link["kind"])
        trust = sanitizer.value(link["trust"])
        key = (src, dst, kind)
        existing = sanitized_links_map.get(key)
        if existing is None:
            sanitized_links_map[key] = {
                "source": src,
                "target": dst,
                "kind": kind,
                "trust": trust,
                "weight": link["weight"],
            }
            deg_counts[src] += 1
            deg_counts[dst] += 1
        else:
            existing["weight"] += link["weight"]
            existing["trust"] = pmi._strongest_trust(existing["trust"], trust)

    sanitized_links = list(sanitized_links_map.values())

    # Vote from assigned direct neighbours only. Parallel edges count once,
    # and inferred areas do not feed back into other votes.
    assigned_areas = {
        n["id"]: n["area"] or (n["label"] if n["kind"] == "area" else None)
        for n in sanitized_nodes
    }
    area_votes: dict[str, Counter[str]] = {}
    voting_pairs: set[tuple[str, str]] = set()
    for link in sanitized_links:
        src, dst = link["source"], link["target"]
        src_area, dst_area = assigned_areas[src], assigned_areas[dst]
        if "_unassigned" in (src_area, dst_area):
            continue
        if bool(src_area) == bool(dst_area):
            continue
        node_id, neighbour_id, area = (dst, src, src_area) if src_area else (src, dst, dst_area)
        if area and (node_id, neighbour_id) not in voting_pairs:
            voting_pairs.add((node_id, neighbour_id))
            area_votes.setdefault(node_id, Counter())[area] += 1

    for n in sanitized_nodes:
        n["degree"] = deg_counts.get(n["id"], 0)
        votes = area_votes.get(n["id"])
        if votes:
            n["area"] = min(votes, key=lambda area: (-votes[area], area))

    final_nodes, final_links, truncated = _truncate_nodes(sanitized_nodes, sanitized_links, max_nodes)

    counts_by_kind = dict(sorted(Counter(n["kind"] for n in final_nodes).items()))
    ts_all = [n["ts"] for n in final_nodes if n.get("ts")]
    last_ts_all = [n["last_ts"] for n in final_nodes if n.get("last_ts")]
    all_times = ts_all + last_ts_all
    time_range = {
        "min": min(all_times) if all_times else None,
        "max": max(all_times) if all_times else None,
    }

    area_node_counts: Counter[str] = Counter()
    area_names: set[str] = set()
    for n in final_nodes:
        if n["kind"] == "area":
            name = n.get("area") or n.get("label") or n["id"].split(":", 1)[-1]
            if name:
                area_names.add(name)
        elif n.get("area"):
            area_names.add(n["area"])
            area_node_counts[n["area"]] += 1

    areas_list = [
        {
            "name": name,
            "id": f"area:{name}",
            "count": area_node_counts.get(name, 0),
        }
        for name in sorted(area_names)
    ]

    proj_out = sanitizer.text(project)

    meta = {
        "project": proj_out,
        "generated_at": _utc_now_iso(),
        "counts": counts_by_kind,
        "time_range": time_range,
        "mode": mode,
        "truncated": truncated,
        "attempt_rollup_removed": rollup_removed,
    }
    if include_cap_counts and truncated:
        meta.update(visible_nodes=len(final_nodes), total_nodes=len(sanitized_nodes))
    if outstanding_sources:
        cleaned_outstanding = [
            clean
            for item in dict.fromkeys(
                str(src).strip() for src in outstanding_sources if isinstance(src, str) and src.strip()
            )
            for clean in (sanitizer.text(item),)
            if clean
        ]
        if cleaned_outstanding:
            meta["outstanding_sources"] = cleaned_outstanding

    return {
        "meta": meta,
        "areas": areas_list,
        "nodes": final_nodes,
        "links": final_links,
    }


def _escape_json_for_html(data: Any) -> str:
    raw = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    return (
        raw.replace("&", "\\u0026")
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )


def _wrap_three_for_viewer(three_js: str) -> str:
    """Wrap Three.js r159 UMD so it registers on window.THREE_VIEWER without leaving window.THREE set."""
    return (
        "(function () {\n"
        "  var __hadThree = Object.prototype.hasOwnProperty.call(window, 'THREE');\n"
        "  var __prevThree = window.THREE;\n"
        "  try {\n"
        "    delete window.THREE;\n"
        "  } catch (_e) {\n"
        "    window.THREE = undefined;\n"
        "  }\n"
        "  try {\n"
        f"{three_js}\n"
        "  } finally {\n"
        "    window.THREE_VIEWER = window.THREE;\n"
        "    if (__hadThree) {\n"
        "      window.THREE = __prevThree;\n"
        "    } else {\n"
        "      try {\n"
        "        delete window.THREE;\n"
        "      } catch (_e) {\n"
        "        window.THREE = undefined;\n"
        "      }\n"
        "    }\n"
        "  }\n"
        "})();"
    )


def write_viewer(
    project: str,
    out_path: str | Path,
    mode: str = "local",
    title: str | None = None,
    vendor_dir: str | Path | None = None,
    *,
    atlas_generation: dict[str, Any] | None = None,
    **build_kwargs: Any,
) -> dict[str, Any]:
    """Render a self-contained single-file HTML 3D viewer for ``project``."""
    base_dir = Path(__file__).resolve().parent / "project_map_viewer"
    template_path = base_dir / "viewer_template.html"
    if not template_path.is_file():
        raise FileNotFoundError(f"Viewer template not found: {template_path}")

    resolved_vendor = Path(vendor_dir) if vendor_dir is not None else (base_dir / "vendor")
    three_path = resolved_vendor / "three-0.159.0.min.js"
    fg_path = resolved_vendor / "3d-force-graph-1.80.2.min.js"
    if not three_path.is_file():
        raise FileNotFoundError(f"Vendored Three.js not found: {three_path}")
    if not fg_path.is_file():
        raise FileNotFoundError(f"Vendored 3d-force-graph not found: {fg_path}")

    if atlas_generation is not None and "outstanding_sources" not in build_kwargs:
        raw_outstanding = atlas_generation.get("outstanding_sources")
        if raw_outstanding:
            build_kwargs["outstanding_sources"] = raw_outstanding
    graph = build_graph(project, mode=mode, include_cap_counts=True, **build_kwargs)
    if atlas_generation is not None:
        graph["meta"]["atlas_revision"] = atlas_generation["revision"][:12]
    template_html = template_path.read_text(encoding="utf-8")
    three_js = three_path.read_text(encoding="utf-8")
    fg_js = fg_path.read_text(encoding="utf-8")
    escaped_json = _escape_json_for_html(graph)

    resolved_title = title if title is not None else f"Project Map — {graph['meta']['project']}"
    safe_title_tag = f"<title>{html.escape(resolved_title)}</title>"

    replacements = {
        "/*__THREE__*/": _wrap_three_for_viewer(three_js),
        "/*__FORCEGRAPH__*/": fg_js,
        "__MAP_DATA__": escaped_json,
        "__ATLAS_GENERATION__": (
            '<script id="atlas-generation" type="application/json">'
            + _escape_json_for_html(atlas_generation) + "</script>" if atlas_generation is not None else ""
        ),
        "<title>Project Map</title>": safe_title_tag,
    }
    rendered = _RE_PLACEHOLDER_TOKEN.sub(lambda m: replacements[m.group(0)], template_html)

    dest = Path(out_path)
    dest.parent.mkdir(parents=True, exist_ok=True)
    encoded = rendered.encode("utf-8")
    dest.write_bytes(encoded)
    size_bytes = len(encoded)

    result: dict[str, Any] = {
        "path": str(dest),
        "bytes": size_bytes,
        "nodes": len(graph["nodes"]),
        "links": len(graph["links"]),
    }
    if size_bytes > OVER_SIZE_WARN_BYTES:
        mb = size_bytes / (1024 * 1024)
        result["warning"] = f"Output file exceeds 15 MB ({mb:.2f} MB / {size_bytes} bytes)"
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="project_map_export",
        description="Export Switchboard project map to a single-file 3D HTML viewer.",
    )
    parser.add_argument("--project", required=True, help="Project identifier.")
    parser.add_argument("--out", required=True, help="Destination HTML file path.")
    parser.add_argument("--mode", choices=("local", "demo"), default="local", help="Sanitization mode.")
    parser.add_argument("--title", default=None, help="Optional page title.")
    parser.add_argument("--home", default=None, help="Override AGENT_BROKER_HOME directory.")
    args = parser.parse_args(argv)

    result = write_viewer(
        project=args.project,
        out_path=args.out,
        mode=args.mode,
        title=args.title,
        home=args.home,
    )
    print(
        f"Wrote {result['path']} ({result['bytes']} bytes, {result['nodes']} nodes, {result['links']} links)"
    )
    if result.get("warning"):
        print(f"WARNING: {result['warning']}", file=sys.stderr)
        print(f"WARNING: {result['warning']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
