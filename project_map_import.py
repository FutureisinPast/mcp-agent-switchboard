"""project_map_import.py

Backfill importers for Switchboard's project-map event log.
Never imports ``agent_broker_mcp`` or writes to any imported source.
"""

from __future__ import annotations

from contextlib import ExitStack
from copy import deepcopy
from datetime import datetime, timezone
import functools
import hashlib
import inspect
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import tempfile
import time
from typing import Any, Callable, Iterable, Mapping

import project_map_events as pme
import project_atlas_claims as claims
import project_atlas_sources as atlas
import project_notes
import project_resolver
from atomic_io import FileLock, atomic_write_text as _atomic_write_text
from project_atlas_registry import registry_path

# Keep the source project in the event writer's normal validation and redaction path.
pme.REFS_KEYS |= {"project"}
pme.PAYLOAD_FIELDS["note.linked"] |= {"review_reason"}

ALL_SOURCES: tuple[str, ...] = (
    "areas",
    "git",
    "handoffs",
    "switchboard",
    "quarantine",
    "notes",
)

_ALLOWED_CONFIG_KEYS: frozenset[str] = frozenset(
    {
        "areas",
        "exclude_globs",
        "topic_areas",
        "git",
        "handoff_globs",
        "switchboard",
        "demo_aliases",
        "hide_terms",
    }
)
_ALLOWED_GIT_KEYS: frozenset[str] = frozenset(
    {"repo", "branches", "since", "max_commits_per_branch"}
)
_ALLOWED_SWITCHBOARD_KEYS: frozenset[str] = frozenset(
    {"state_db", "quarantine_dir", "notes_projects", "match"}
)
_ALLOWED_MATCH_KEYS: frozenset[str] = frozenset(
    {"projects", "root_prefixes", "topics_regex"}
)
_ALLOWED_AREA_KEYS: frozenset[str] = frozenset(
    {
        "name",
        "path_globs",
        "branch",
        "worktree",
        "deploy_target",
        "description",
        "entrypoints",
        "tests",
        "tags",
    }
)

_ID_PART_CLEAN_RE = re.compile(r"[^A-Za-z0-9_.-]")
_HANDOFF_NAME_RE = re.compile(r"^HANDOFF_(.+?)_(\d{4}-\d{2}-\d{2})\.md$")
_H2_HEADING_RE = re.compile(r"^##\s+(.+?)\s*$")
_H3_HEADING_RE = re.compile(r"^###\s+(.+?)\s*$")
_BULLET_LINE_RE = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+(?:\[[ xX]\]\s+)?(.+?)\s*$")
_HEADING_PREFIX_NUM_RE = re.compile(
    r"^\s*(?:\d+(?:\.\d+)*[.)]?\s+|[A-Za-z][.)]\s+|\d{4}-\d{2}-\d{2}\s*[-:]?\s+)"
)
_HEADING_DATE_SUFFIX_RE = re.compile(r"\s*(?:\(\s*\d{4}-\d{2}-\d{2}\s*\)|\[\s*\d{4}-\d{2}-\d{2}\s*\]|\b\d{4}-\d{2}-\d{2})\s*$")

_CLAIM_HOLD_HEADING_RE = re.compile(
    r"^(?:(?:put\s+)?(?:on\s+hold|hold|held|deferred(?:\s+work)?|later\s+work)"
    r"(?:\s*(?:/|&|and)\s*(?:on\s+hold|hold|held|deferred(?:\s+work)?|later\s+work))*|items?\s+on\s+hold)$",
    re.IGNORECASE,
)
_CLAIM_DECISION_HEADING_RE = re.compile(
    r"^(?:(?:owner|key|architecture|design)\s+)?decisions?(?:\s+made)?$",
    re.IGNORECASE,
)
_CLAIM_WANTED_HEADING_RE = re.compile(
    r"^(?:owner(?:'s)?\s+requests?|user\s+requests?|what\s+was\s+wanted|wanted|plan|planned\s+work|goals?|requirements?"
    r"|owner\s+requests?\s*(?:/|&|and)\s*plan)$",
    re.IGNORECASE,
)
_CLAIM_PROCESS_HEADING_RE = re.compile(
    r"^(?:(?:standard\s+)?operating\s+rules?|process(?:es)?|documented\s+process(?:es)?|workflows?|runbooks?)"
    r"(?:\s*(?:/|&|and)\s*(?:operating\s+rules?|process(?:es)?|workflows?))*$",
    re.IGNORECASE,
)
_CLAIM_IMPROVEMENT_HEADING_RE = re.compile(
    r"^(?:fixed|fixes|improved(?:\s+results?)?|improvements?|what\s+improved|what\s+was\s+fixed)"
    r"(?:\s*(?:/|&|and)\s*(?:fixed|fixes|improved(?:\s+results?)?|improvements?))*$",
    re.IGNORECASE,
)
_CLAIM_REGRESSION_HEADING_RE = re.compile(
    r"^(?:(?:known\s+)?regressions?|what\s+caused\s+a\s+regression|what\s+broke)$",
    re.IGNORECASE,
)
_CLAIM_DISCUSSED_HEADING_RE = re.compile(
    r"^(?:discussed(?:\s+options)?|what\s+was\s+discussed|topics?\s+discussed)$",
    re.IGNORECASE,
)
_AMBIGUOUS_BULLET_RE = re.compile(
    r"(?i)\b(?:maybe|perhaps|possibly|might|unclear|unsure|undecided|not\s+sure|"
    r"to\s+be\s+decided|tbd|open\s+question|need(?:s)?\s+to\s+decide|needs?\s+decision|"
    r"whether\s+to|if\s+we\s+should|could\s+go\s+either\s+way|unconfirmed|guess|probably)\b"
)
_EITHER_OR_RE = re.compile(r"(?i)\beither\b[^.?!\n]+\bor\b")
_PLACEHOLDER_BULLET_RE = re.compile(
    r"^(?:tbd|todo|n/?a|none|unknown|pending|same as above|see above|etc\.?|\.{2,}|\?+)$",
    re.IGNORECASE,
)
_DATE_RE = re.compile(r"\b(\d{4}-\d{2}-\d{2})\b")
_COMMIT_REF_RE = re.compile(
    r"`([0-9a-fA-F]{7,40})`|(?i:\bcommit\b[:\s#`]*([0-9a-fA-F]{7,40})\b)"
)
_PACKAGE_ID_RE = re.compile(r"Package ID:\s*([A-Za-z0-9_.:-]+)")
_MODEL_EFFORT_RE = re.compile(r"\[(none|minimal|low|medium|high|xhigh|max|ultra|top)\]\s*$", re.IGNORECASE)
_PATH_TOKEN_RE = re.compile(
    r"[A-Za-z0-9_.-]+(?:[/\\][A-Za-z0-9_.-]+)+|[A-Za-z0-9_.-]+\.[A-Za-z0-9]{1,8}"
)
_DRIVE_PATH_RE = re.compile(r"(?<![A-Za-z0-9])[A-Za-z]:[\\/][^\s\"'<>|]*")
_UNC_PATH_RE = re.compile(r"\\\\[^\s\"'<>\\]+[\\/][^\s\"'<>]*")
_USERS_WIN_RE = re.compile(r"(?<![A-Za-z0-9])\\Users\\[^\s\"'<>|]*", re.IGNORECASE)
_POSIX_ABS_RE = re.compile(
    r"(?<![A-Za-z0-9_/:])/(?:Users|home|root|tmp|var|etc|opt|mnt|Volumes|private)"
    r"(?:/[^\s\"'<>]*|(?=[\s\"'<>,;.!?)]|$))"
)
_TRAILING_PUNCT = ".,;:!?)]}\"'"
_QUARANTINE_HEX_SUFFIX_RE = re.compile(r"-[0-9a-fA-F]{12}$")

_REQUEST_TABLES: tuple[tuple[str, str], ...] = (
    ("flash_requests", "flash"),
    ("codex_requests", "codex"),
    ("claude_requests", "claude"),
)


# ---------------------------------------------------------------------------
# Event IDs and sanitisation
# ---------------------------------------------------------------------------


def make_event_id(prefix: str, *parts: Any) -> str:
    """Build a deterministic event id guaranteed to satisfy ``EVENT_ID_REGEX``."""
    raw_prefix = "" if prefix is None else str(prefix)
    clean_prefix = _ID_PART_CLEAN_RE.sub("-", raw_prefix) or "ev"
    changed = clean_prefix != raw_prefix or not raw_prefix

    raw_parts = ["" if p is None else str(p) for p in parts]
    clean_parts: list[str] = []
    for raw_p in raw_parts:
        clean_p = _ID_PART_CLEAN_RE.sub("-", raw_p)
        if clean_p != raw_p:
            changed = True
        clean_parts.append(clean_p)

    joined_clean = ":".join(clean_parts)
    candidate = f"{clean_prefix}:{joined_clean}" if clean_parts else clean_prefix

    if not changed and 8 <= len(candidate) <= 120:
        return candidate

    raw_joined = ":".join(raw_parts)
    digest12 = hashlib.sha1(raw_joined.encode("utf-8")).hexdigest()[:12]

    max_prefix = min(len(clean_prefix), 106)
    p_head = clean_prefix[:max_prefix]
    max_head = max(0, 120 - len(p_head) - 14)
    head = joined_clean[:max_head]
    return f"{p_head}:{head}:{digest12}"


def _truncate_ref(value: str | None) -> str | None:
    if value is None:
        return None
    s = str(value).strip()
    if not s:
        return None
    return s[:200]


def _normalize_rel_path(path: str, repo_roots: Iterable[str | Path] = ()) -> str:
    p = str(path).strip().replace("\\", "/")
    if not p:
        return ""

    for root in repo_roots:
        if not root:
            continue
        candidates: list[str] = []
        raw_root = str(root).replace("\\", "/").rstrip("/")
        if raw_root:
            candidates.append(raw_root)
        try:
            res_root = str(Path(root).resolve()).replace("\\", "/").rstrip("/")
            if res_root and res_root not in candidates:
                candidates.append(res_root)
        except OSError:
            pass
        for cand in candidates:
            prefix = cand + "/"
            if os.name == "nt":
                if p.lower().startswith(prefix.lower()):
                    p = p[len(prefix) :]
                    break
                if p.lower() == cand.lower():
                    p = ""
                    break
            else:
                if p.startswith(prefix):
                    p = p[len(prefix) :]
                    break
                if p == cand:
                    p = ""
                    break

    while p.startswith("./"):
        p = p[2:]
    p = p.lstrip("/")

    # Strip any remaining drive-letter or UNC prefix so no absolute local path leaks.
    if len(p) >= 3 and p[0].isalpha() and p[1] == ":" and p[2] == "/":
        p = p[3:].lstrip("/")
    if p.startswith("//"):
        parts = [seg for seg in p.split("/") if seg]
        p = "/".join(parts[2:]) if len(parts) > 2 else Path(p).name
    return p


def _sanitize_local_paths(text: str, repo_roots: Iterable[str | Path] = ()) -> str:
    if not text:
        return ""
    out = text

    root_variants: list[str] = []
    for root in repo_roots:
        if not root:
            continue
        for candidate in (str(root),):
            if candidate:
                root_variants.append(candidate)
                root_variants.append(candidate.replace("\\", "/"))
                root_variants.append(candidate.replace("/", "\\"))
        try:
            resolved = str(Path(root).resolve())
            root_variants.append(resolved)
            root_variants.append(resolved.replace("\\", "/"))
            root_variants.append(resolved.replace("/", "\\"))
        except OSError:
            pass

    # Replace longest root variants first so full paths are masked before prefixes.
    unique_roots = sorted({r.rstrip("/\\") for r in root_variants if r.strip()}, key=len, reverse=True)
    for r in unique_roots:
        pat = re.compile(re.escape(r) + r"(?:[\\/][^\s\"'<>|]*)?", re.IGNORECASE if os.name == "nt" else 0)

        def _root_repl(m: re.Match[str]) -> str:
            s = m.group(0)
            trailing = ""
            while s and s[-1] in _TRAILING_PUNCT:
                trailing = s[-1] + trailing
                s = s[:-1]
            return "<local>" + trailing

        out = pat.sub(_root_repl, out)

    def _tok_repl(m: re.Match[str]) -> str:
        s = m.group(0)
        trailing = ""
        while s and s[-1] in _TRAILING_PUNCT:
            trailing = s[-1] + trailing
            s = s[:-1]
        if not s:
            return m.group(0)
        return "<local>" + trailing

    out = _DRIVE_PATH_RE.sub(_tok_repl, out)
    out = _UNC_PATH_RE.sub(_tok_repl, out)
    out = _USERS_WIN_RE.sub(_tok_repl, out)
    out = _POSIX_ABS_RE.sub(_tok_repl, out)
    return out


def _collapse_ws(text: str) -> str:
    return " ".join(text.split())


def _normalize_ts(value: str | datetime | None) -> str:
    if value is None:
        return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    if isinstance(value, datetime):
        dt = value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)
        return dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    s = str(value).strip()
    if not s:
        return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", s):
        dt = datetime.strptime(s, "%Y-%m-%d").replace(tzinfo=timezone.utc)
        return dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    iso_cand = s[:-1] + "+00:00" if s.endswith("Z") else s
    try:
        dt = datetime.fromisoformat(iso_cand)
        dt = dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)
        return dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    except ValueError:
        pass
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M:%S.%f", "%Y/%m/%d %H:%M:%S"):
        try:
            dt = datetime.strptime(s, fmt).replace(tzinfo=timezone.utc)
            return dt.strftime("%Y-%m-%dT%H:%M:%SZ")
        except ValueError:
            continue
    raise ValueError(f"Unparseable timestamp: {value!r}")


# ---------------------------------------------------------------------------
# Config loading and glob-based area assignment
# ---------------------------------------------------------------------------


def _require_str_list(val: Any, label: str, *, allow_empty_items: bool = False) -> list[str]:
    if not isinstance(val, list):
        raise ValueError(f"{label} must be a list of strings")
    out: list[str] = []
    for idx, item in enumerate(val):
        if not isinstance(item, str):
            raise ValueError(f"{label}[{idx}] must be a string")
        if not allow_empty_items and not item.strip():
            raise ValueError(f"{label}[{idx}] must be non-empty")
        out.append(item)
    return out


def _validate_area(item: Any, idx: int) -> dict[str, Any]:
    if not isinstance(item, Mapping):
        raise ValueError(f"areas[{idx}] must be a mapping")
    unknown = set(item.keys()) - _ALLOWED_AREA_KEYS
    if unknown:
        raise ValueError(f"areas[{idx}] has unknown keys: {sorted(unknown)}")
    name = item.get("name")
    if not isinstance(name, str) or not name.strip():
        raise ValueError(f"areas[{idx}].name must be a non-empty string")
    if "path_globs" not in item:
        raise ValueError(f"areas[{idx}].path_globs is required")
    path_globs = _require_str_list(item["path_globs"], f"areas[{idx}].path_globs")
    out: dict[str, Any] = {
        "name": name.strip(),
        "path_globs": [g.replace("\\", "/").lstrip("./") for g in path_globs],
    }
    for opt_str in ("branch", "worktree", "deploy_target", "description"):
        if opt_str in item and item[opt_str] is not None:
            if not isinstance(item[opt_str], str):
                raise ValueError(f"areas[{idx}].{opt_str} must be a string")
            out[opt_str] = item[opt_str]
    for opt_list in ("entrypoints", "tests", "tags"):
        if opt_list in item and item[opt_list] is not None:
            out[opt_list] = _require_str_list(item[opt_list], f"areas[{idx}].{opt_list}")
    return out


def load_config(path_or_dict: str | os.PathLike[str] | Mapping[str, Any]) -> dict[str, Any]:
    """Load and validate an importer configuration from a path or mapping."""
    if isinstance(path_or_dict, (str, os.PathLike)):
        raw_text = Path(path_or_dict).read_text(encoding="utf-8")
        raw = json.loads(raw_text)
    elif isinstance(path_or_dict, Mapping):
        raw = dict(path_or_dict)
    else:
        raise ValueError(f"Config must be a path or mapping, got {type(path_or_dict).__name__}")

    if not isinstance(raw, Mapping):
        raise ValueError("Config root must be a JSON object")

    unknown = set(raw.keys()) - _ALLOWED_CONFIG_KEYS
    if unknown:
        raise ValueError(f"Unknown config key(s): {sorted(unknown)}")

    areas_raw = raw.get("areas", [])
    if not isinstance(areas_raw, list):
        raise ValueError("areas must be a list")
    areas: list[dict[str, Any]] = []
    seen_area_names: set[str] = set()
    for idx, item in enumerate(areas_raw):
        area = _validate_area(item, idx)
        if area["name"] in seen_area_names:
            raise ValueError(f"Duplicate area name: {area['name']!r}")
        seen_area_names.add(area["name"])
        areas.append(area)

    exclude_globs = _require_str_list(raw.get("exclude_globs", []), "exclude_globs")

    topic_areas_raw = raw.get("topic_areas", {})
    if not isinstance(topic_areas_raw, Mapping):
        raise ValueError("topic_areas must be a mapping")
    topic_areas: dict[str, str] = {}
    for k, v in topic_areas_raw.items():
        if not isinstance(k, str) or not k.strip() or not isinstance(v, str) or not v.strip():
            raise ValueError("topic_areas keys and values must be non-empty strings")
        topic_areas[k.strip()] = v.strip()

    handoff_globs = _require_str_list(raw.get("handoff_globs", []), "handoff_globs")

    validated: dict[str, Any] = {
        "areas": areas,
        "exclude_globs": [g.replace("\\", "/").lstrip("./") for g in exclude_globs],
        "topic_areas": topic_areas,
        "handoff_globs": handoff_globs,
    }

    if "git" in raw and raw["git"] is not None:
        g = raw["git"]
        if not isinstance(g, Mapping):
            raise ValueError("git must be a mapping")
        unknown_g = set(g.keys()) - _ALLOWED_GIT_KEYS
        if unknown_g:
            raise ValueError(f"git has unknown keys: {sorted(unknown_g)}")
        repo = g.get("repo")
        if isinstance(repo, os.PathLike):
            repo = str(repo)
        if not isinstance(repo, str) or not repo.strip():
            raise ValueError("git.repo must be a non-empty string")
        branches = _require_str_list(g.get("branches"), "git.branches")
        git_cfg: dict[str, Any] = {"repo": repo, "branches": branches}
        since = g.get("since")
        if since is not None:
            if not isinstance(since, str) or not since.strip():
                raise ValueError("git.since must be a non-empty string")
            git_cfg["since"] = since
        max_c = g.get("max_commits_per_branch")
        if max_c is not None:
            if isinstance(max_c, bool) or not isinstance(max_c, int) or max_c < 1:
                raise ValueError("git.max_commits_per_branch must be a positive integer")
            git_cfg["max_commits_per_branch"] = max_c
        validated["git"] = git_cfg

    sb_raw = raw.get("switchboard", {})
    if sb_raw is None:
        sb_raw = {}
    if not isinstance(sb_raw, Mapping):
        raise ValueError("switchboard must be a mapping")
    unknown_sb = set(sb_raw.keys()) - _ALLOWED_SWITCHBOARD_KEYS
    if unknown_sb:
        raise ValueError(f"switchboard has unknown keys: {sorted(unknown_sb)}")

    sb_cfg: dict[str, Any] = {}
    for path_key in ("state_db", "quarantine_dir"):
        val = sb_raw.get(path_key)
        if val is not None:
            if isinstance(val, os.PathLike):
                val = str(val)
            if not isinstance(val, str) or not val.strip():
                raise ValueError(f"switchboard.{path_key} must be a non-empty string")
            sb_cfg[path_key] = val
    sb_cfg["notes_projects"] = _require_str_list(
        sb_raw.get("notes_projects", []), "switchboard.notes_projects"
    )

    match_raw = sb_raw.get("match", {})
    if match_raw is None:
        match_raw = {}
    if not isinstance(match_raw, Mapping):
        raise ValueError("switchboard.match must be a mapping")
    unknown_m = set(match_raw.keys()) - _ALLOWED_MATCH_KEYS
    if unknown_m:
        raise ValueError(f"switchboard.match has unknown keys: {sorted(unknown_m)}")
    match_cfg: dict[str, Any] = {
        "projects": _require_str_list(match_raw.get("projects", []), "switchboard.match.projects"),
        "root_prefixes": _require_str_list(
            match_raw.get("root_prefixes", []), "switchboard.match.root_prefixes"
        ),
    }
    topics_rx = match_raw.get("topics_regex")
    if topics_rx is not None:
        if not isinstance(topics_rx, str) or not topics_rx:
            raise ValueError("switchboard.match.topics_regex must be a non-empty string")
        try:
            re.compile(topics_rx)
        except re.error as exc:
            raise ValueError(f"Invalid switchboard.match.topics_regex: {exc}") from exc
        match_cfg["topics_regex"] = topics_rx
    sb_cfg["match"] = match_cfg
    validated["switchboard"] = sb_cfg

    if "demo_aliases" in raw:
        validated["demo_aliases"] = raw["demo_aliases"]
    if "hide_terms" in raw:
        validated["hide_terms"] = raw["hide_terms"]

    return validated


@functools.lru_cache(maxsize=1024)
def _compile_glob(pattern: str) -> re.Pattern[str]:
    pat = pattern.replace("\\", "/").lstrip("./")
    parts: list[str] = []
    i = 0
    n = len(pat)
    while i < n:
        if pat.startswith("**/", i):
            parts.append("(?:.*/)?")
            i += 3
        elif pat.startswith("/**", i) and i + 3 == n:
            parts.append("(?:/.*)?")
            i += 3
        elif pat.startswith("**", i):
            parts.append(".*")
            i += 2
        elif pat[i] == "*":
            parts.append(".*")
            i += 1
        elif pat[i] == "?":
            parts.append(".")
            i += 1
        elif pat[i] == "[":
            j = i + 1
            if j < n and pat[j] in ("!", "^"):
                j += 1
            if j < n and pat[j] == "]":
                j += 1
            while j < n and pat[j] != "]":
                j += 1
            if j >= n:
                parts.append(r"\[")
                i += 1
            else:
                stuff = pat[i + 1 : j].replace("\\", r"\\")
                if stuff.startswith("!"):
                    stuff = "^" + stuff[1:]
                elif stuff.startswith("^"):
                    stuff = "\\" + stuff
                parts.append(f"[{stuff}]")
                i = j + 1
        else:
            parts.append(re.escape(pat[i]))
            i += 1
    return re.compile(r"\A" + "".join(parts) + r"\Z")


def _matches_any_glob(rel_path: str, globs: Iterable[str]) -> bool:
    for g in globs:
        if _compile_glob(g).fullmatch(rel_path):
            return True
    return False


def assign_area(files: Iterable[str], config: Mapping[str, Any]) -> tuple[str | None, dict[str, int]]:
    """Assign the dominant area for ``files`` after excluding ``exclude_globs``."""
    exclude_globs = config.get("exclude_globs") or []
    areas = config.get("areas") or []

    counts: dict[str, int] = {}
    for raw_file in files:
        norm = _normalize_rel_path(str(raw_file))
        if not norm or _matches_any_glob(norm, exclude_globs):
            continue
        for area in areas:
            globs = area.get("path_globs") or []
            if _matches_any_glob(norm, globs):
                name = area["name"]
                counts[name] = counts.get(name, 0) + 1
                break

    if not counts:
        return None, {}

    best_name: str | None = None
    best_count = -1
    for area in areas:
        name = area["name"]
        cnt = counts.get(name, 0)
        if cnt > best_count and cnt > 0:
            best_count = cnt
            best_name = name
    return best_name, counts


# ---------------------------------------------------------------------------
# State / cursor persistence and segment dedupe
# ---------------------------------------------------------------------------


def _state_file_path(project: str, home: str | Path | None = None) -> Path:
    return pme._resolve_project_dir(project, home) / "map" / "import_state.json"


def _load_state(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def _save_state(path: Path, state: Mapping[str, Any]) -> None:
    content = json.dumps(state, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
    _atomic_write_text(path, content, encoding="utf-8")


def _load_existing_event_ids(project: str, home: str | Path | None = None) -> set[str]:
    seen: set[str] = set()
    for seg in pme.list_segments(project, home=home):
        for ev, _ in pme.iter_events(seg):
            if "_corrupt" not in ev and isinstance(ev.get("id"), str):
                seen.add(ev["id"])
    return seen


def _emit_if_new(
    writer: pme.EventWriter,
    seen_ids: set[str],
    *,
    event_id: str,
    event_type: str,
    payload: dict[str, Any],
    refs: dict[str, Any] | None = None,
    actor: dict[str, Any] | None = None,
    causes: list[str] | None = None,
    trust: str = "machine",
    ts: str | datetime | None = None,
) -> bool:
    if event_id in seen_ids:
        return False
    writer.append(
        type=event_type,
        payload=payload,
        refs=refs,
        actor=actor,
        causes=causes,
        trust=trust,
        event_id=event_id,
        ts=ts,
    )
    seen_ids.add(event_id)
    return True


def _resolve_writer_and_seen(
    project: str,
    writer: pme.EventWriter | None,
    home: str | Path | None,
    seen_ids: set[str] | None,
) -> tuple[pme.EventWriter, set[str], str | Path | None]:
    if writer is not None:
        eff_home = writer._explicit_home if home is None else home
        seen = seen_ids if seen_ids is not None else _load_existing_event_ids(writer.project, eff_home)
        return writer, seen, eff_home
    w = pme.EventWriter(project=project, home=home, host="import")
    seen = seen_ids if seen_ids is not None else _load_existing_event_ids(project, home)
    return w, seen, home


# ---------------------------------------------------------------------------
# 1. import_areas
# ---------------------------------------------------------------------------


def _collect_repo_roots(config: Mapping[str, Any]) -> list[str]:
    roots = list(config.get("repo_roots", ()))
    git_cfg = config.get("git")
    if isinstance(git_cfg, Mapping) and git_cfg.get("repo"):
        roots.append(str(git_cfg["repo"]))
    sb_cfg = config.get("switchboard")
    if isinstance(sb_cfg, Mapping):
        match_cfg = sb_cfg.get("match")
        if isinstance(match_cfg, Mapping):
            for pref in match_cfg.get("root_prefixes") or []:
                if isinstance(pref, str) and pref.strip():
                    roots.append(pref.strip())
    return roots


def import_areas(
    project: str,
    config: Mapping[str, Any],
    *,
    writer: pme.EventWriter | None = None,
    home: str | Path | None = None,
    seen_ids: set[str] | None = None,
) -> dict[str, Any]:
    """Emit ``area.declared`` events (trust ``verified``) for each configured area."""
    w, seen, _ = _resolve_writer_and_seen(project, writer, home, seen_ids)
    repo_roots = _collect_repo_roots(config)
    emitted = 0
    skipped_existing = 0
    errors: list[str] = []

    for area in config.get("areas") or []:
        name = str(area["name"]).strip()
        canonical = json.dumps(area, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
        digest10 = hashlib.sha1(canonical.encode("utf-8")).hexdigest()[:10]
        event_id = make_event_id("cfg-area", name, digest10)

        payload: dict[str, Any] = {
            "name": name,
            "path_globs": list(area.get("path_globs") or []),
        }
        for key in ("branch", "worktree", "deploy_target", "description", "entrypoints", "tests", "tags"):
            if key in area and area[key] is not None:
                val = area[key]
                if key in ("description", "worktree") and isinstance(val, str):
                    val = _sanitize_local_paths(val, repo_roots)
                payload[key] = val

        refs = {"area": _truncate_ref(name)}
        actor = {"host": "import", "lane": "config"}
        if _emit_if_new(
            w,
            seen,
            event_id=event_id,
            event_type="area.declared",
            payload=payload,
            refs=refs,
            actor=actor,
            trust="verified",
        ):
            emitted += 1
        else:
            skipped_existing += 1

        if config.get("atlas_mode"):
            for entrypoint in area.get("entrypoints", ()):
                path, _, symbol = entrypoint.partition(":")
                if _emit_if_new(
                    w, seen, event_id=make_event_id("cfg-anchor", name, path, symbol),
                    event_type="anchor.proposed", refs=refs, actor=actor, trust="pending",
                    payload={"anchor_kind": "symbol" if symbol else "component",
                             "path": path, "qualname": symbol},
                ):
                    emitted += 1
                else:
                    skipped_existing += 1

    return {"emitted": emitted, "skipped_existing": skipped_existing, "errors": errors}


# ---------------------------------------------------------------------------
# 2. import_git
# ---------------------------------------------------------------------------


def _run_git_cmd(runner: Callable[..., Any] | None, cmd: list[str]) -> tuple[int, str, str]:
    if runner is None:
        proc = subprocess.run(
            cmd,
            stdin=subprocess.DEVNULL,
            env={**os.environ, "GIT_NO_LAZY_FETCH": "1"},
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
        return proc.returncode, proc.stdout or "", proc.stderr or ""

    # Support injected test runners accepting either (cmd,) or (cmd, **kwargs).
    try:
        sig = inspect.signature(runner)
        params = sig.parameters.values()
        accepts_kwargs = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params)
        if accepts_kwargs or "capture_output" in sig.parameters:
            res = runner(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", check=False)
        else:
            res = runner(cmd)
    except (ValueError, TypeError):
        res = runner(cmd)

    if isinstance(res, str):
        return 0, res, ""
    if isinstance(res, tuple) and len(res) >= 2:
        rc = int(res[0])
        out = str(res[1] or "")
        err = str(res[2] or "") if len(res) > 2 else ""
        return rc, out, err
    rc = int(getattr(res, "returncode", 0))
    out = getattr(res, "stdout", "") or ""
    err = getattr(res, "stderr", "") or ""
    return rc, str(out), str(err)


def _parse_git_log_output(stdout: str) -> list[dict[str, Any]]:
    commits: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None
    for raw_line in stdout.splitlines():
        if "\x1f" in raw_line:
            parts = raw_line.split("\x1f", 2)
            if len(parts) == 3:
                if current is not None:
                    commits.append(current)
                current = {
                    "sha": parts[0].strip(),
                    "date": parts[1].strip(),
                    "subject": parts[2].strip(),
                    "files": [],
                }
                continue
        line = raw_line.strip()
        if line and current is not None:
            current["files"].append(line)
    if current is not None:
        commits.append(current)
    return commits


def _pin_git(git_cfg, runner):
    heads, errors = {}, []
    if not git_cfg:
        return heads, errors
    repo = git_cfg["repo"]
    # A synthetic log runner can supply history without a checkout.
    synthetic = runner is not None and not Path(repo).is_dir()
    for branch in git_cfg["branches"]:
        if synthetic:
            heads[branch] = None
            continue
        try:
            rc, stdout, stderr = _run_git_cmd(None, [
                "git", "-C", repo, "rev-parse", "--verify", "--end-of-options", f"{branch}^{{commit}}",
            ])
        except OSError as exc:
            errors.append(f"git rev-parse {branch}: {exc}")
            continue
        if rc != 0:
            errors.append(f"git rev-parse {branch} failed (rc={rc}): {stderr.strip()}")
        else:
            heads[branch] = stdout.strip()
    return heads, errors


def import_git(
    project: str,
    config: Mapping[str, Any],
    *,
    writer: pme.EventWriter | None = None,
    home: str | Path | None = None,
    state: dict[str, Any] | None = None,
    runner: Callable[..., Any] | None = None,
    seen_ids: set[str] | None = None,
    pinned: Any = None,
) -> dict[str, Any]:
    """Import git commit history per configured branch (never author name/email)."""
    w, seen, eff_home = _resolve_writer_and_seen(project, writer, home, seen_ids)
    git_cfg = config.get("git")
    if not git_cfg:
        return {"emitted": 0, "skipped_existing": 0, "skipped_excluded": 0, "errors": []}

    own_state = state is None
    st_path = _state_file_path(project, eff_home)
    if own_state:
        state = _load_state(st_path)
    git_state = state.setdefault("git", {})
    if not isinstance(git_state, dict):
        git_state = {}
        state["git"] = git_state

    repo = git_cfg["repo"]
    since = git_cfg.get("since")
    max_commits = git_cfg.get("max_commits_per_branch")
    exclude_globs = config.get("exclude_globs") or []
    include_globs = config.get("include_globs") or []

    emitted = 0
    skipped_existing = 0
    skipped_excluded = 0
    heads, pin_errors = pinned if pinned is not None else _pin_git(git_cfg, runner)
    errors = list(pin_errors)

    git_cmd = ["git", "-C", str(repo)]
    for branch, head_sha in heads.items():
        previous_errors = len(errors)
        revision = branch
        operation = "rev-parse"
        try:
            if head_sha is not None:
                verify = [*git_cmd, "rev-parse", "--verify"]
                # Walk the same head we will checkpoint if the branch moves during import.
                revision = head_sha
                cursor = git_state.get(branch)
                if isinstance(cursor, str) and cursor:
                    rc, stdout, stderr = _run_git_cmd(
                        None, [*verify, "--quiet", "--end-of-options", f"{cursor}^{{commit}}"]
                    )
                    if rc not in (0, 1):
                        errors.append(f"git rev-parse {branch} cursor failed (rc={rc}): {stderr.strip()}")
                        continue
                    if rc == 0:
                        cursor_sha = stdout.strip()
                        operation = "merge-base"
                        rc, _, stderr = _run_git_cmd(
                            None, [*git_cmd, "merge-base", "--is-ancestor", cursor_sha, head_sha]
                        )
                        if rc not in (0, 1):
                            errors.append(f"git merge-base {branch} failed (rc={rc}): {stderr.strip()}")
                            continue
                        if rc == 0:
                            revision = f"{cursor_sha}..{head_sha}"

            operation = "log"
            cmd = [*git_cmd, "log", revision, "--format=%H%x1f%cI%x1f%s", "--name-only"]
            if since:
                cmd.append(f"--since={since}")
            if max_commits is not None:
                cmd.extend(["-n", str(max_commits)])
            rc, stdout, stderr = _run_git_cmd(runner, cmd)
        except OSError as exc:
            errors.append(f"git {operation} {branch}: {exc}")
            continue

        if rc != 0:
            errors.append(f"git log {branch} failed (rc={rc}): {stderr.strip()}")
            continue

        commits = _parse_git_log_output(stdout)

        for commit in commits:
            sha = commit["sha"]
            if not sha:
                continue

            raw_files = [_normalize_rel_path(f, [repo]) for f in commit["files"]]
            raw_files = [f for f in raw_files if f]
            remaining_files = [f for f in raw_files if not _matches_any_glob(f, exclude_globs)]
            if include_globs:
                remaining_files = [f for f in remaining_files if _matches_any_glob(f, include_globs)]

            # Skip commits whose files are all excluded.
            if raw_files and not remaining_files:
                skipped_excluded += 1
                continue

            area, _counts = assign_area(remaining_files, config)
            capped_files = remaining_files[: pme.MAX_LIST_ITEMS]
            clean_subject = _sanitize_local_paths(commit["subject"], [repo])
            event_id = make_event_id("git", sha, branch)

            try:
                ts = _normalize_ts(commit["date"])
            except ValueError as exc:
                errors.append(f"git commit {sha[:12]} bad date: {exc}")
                continue

            payload = {
                "sha": sha,
                "branch": branch,
                "files": capped_files,
                "message": clean_subject,
            }
            refs: dict[str, Any] = {
                "commit": _truncate_ref(sha),
                "branch": _truncate_ref(branch),
            }
            if area:
                refs["area"] = _truncate_ref(area)

            if _emit_if_new(
                w,
                seen,
                event_id=event_id,
                event_type="commit.recorded",
                payload=payload,
                refs=refs,
                actor={"host": "import", "lane": "git"},
                trust="machine",
                ts=ts,
            ):
                emitted += 1
            else:
                skipped_existing += 1

        if head_sha is not None and len(errors) == previous_errors:
            git_state[branch] = head_sha

    if own_state:
        _save_state(st_path, state)

    return {
        "emitted": emitted,
        "skipped_existing": skipped_existing,
        "skipped_excluded": skipped_excluded,
        "errors": errors,
    }


# ---------------------------------------------------------------------------
# 3. import_handoffs
# ---------------------------------------------------------------------------


def _slugify_heading(heading: str) -> str:
    cleaned = re.sub(r"[^\w\s-]", "", heading.lower())
    slug = re.sub(r"[\s_-]+", "-", cleaned).strip("-")
    return slug or "section"


def _classify_stage_kind_text(text: str) -> str | None:
    low = text.lower()
    if any(k in low for k in ("deploy", "live", "release", "promote")):
        return "deploy"
    if any(k in low for k in ("decid", "verdict", "consult")):
        return "decision"
    if any(k in low for k in ("fail", "refus", "rollback", "revert", "broke")):
        return "failed"
    if "fix" in low:
        return "fix"
    return None


def _classify_stage_kind(heading: str, body: str) -> str:
    return (
        _classify_stage_kind_text(heading)
        or _classify_stage_kind_text(body)
        or "progress"
    )


def _split_handoff_sections(text: str) -> list[tuple[str, str]]:
    sections: list[tuple[str, str]] = []
    cur_heading: str | None = None
    cur_lines: list[str] = []
    in_fence = False
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith(("```", "~~~")):
            in_fence = not in_fence
            if cur_heading is not None:
                cur_lines.append(line)
            continue
        m = None if in_fence else _H2_HEADING_RE.match(line)
        if m:
            if cur_heading is not None:
                sections.append((cur_heading, "\n".join(cur_lines)))
            cur_heading = m.group(1).strip()
            cur_lines = []
        elif cur_heading is not None:
            cur_lines.append(line)
    if cur_heading is not None:
        sections.append((cur_heading, "\n".join(cur_lines)))
    return sections


def _extract_heading_date(heading: str) -> str | None:
    m = _DATE_RE.search(heading)
    if not m:
        return None
    cand = m.group(1)
    try:
        datetime.strptime(cand, "%Y-%m-%d")
        return cand
    except ValueError:
        return None


def _extract_commit_ref(text: str) -> str | None:
    m = _COMMIT_REF_RE.search(text)
    if not m:
        return None
    token = m.group(1) or m.group(2)
    return token.lower() if token else None


def _normalize_claim_heading(heading: str) -> str:
    cleaned = heading.strip().rstrip(":").strip()
    while True:
        updated = _HEADING_PREFIX_NUM_RE.sub("", cleaned).strip()
        if updated == cleaned:
            break
        cleaned = updated
    cleaned = _HEADING_DATE_SUFFIX_RE.sub("", cleaned).strip().rstrip(":").strip()
    return _collapse_ws(cleaned)


def _classify_claim_heading(heading: str) -> str | None:
    norm = _normalize_claim_heading(heading)
    if not norm or norm.endswith("?"):
        return None
    if _CLAIM_HOLD_HEADING_RE.fullmatch(norm):
        return "hold"
    if _CLAIM_DECISION_HEADING_RE.fullmatch(norm):
        return "decision"
    if _CLAIM_WANTED_HEADING_RE.fullmatch(norm):
        return "wanted"
    if _CLAIM_PROCESS_HEADING_RE.fullmatch(norm):
        return "process"
    if _CLAIM_IMPROVEMENT_HEADING_RE.fullmatch(norm):
        return "improvement"
    if _CLAIM_REGRESSION_HEADING_RE.fullmatch(norm):
        return "regression"
    if _CLAIM_DISCUSSED_HEADING_RE.fullmatch(norm):
        return "discussed"
    return None


def _is_ambiguous_claim_text(text: str) -> bool:
    s = _collapse_ws(text)
    if len(s) < 4 or sum(1 for ch in s if ch.isalnum()) < 2:
        return True
    if s.endswith("?"):
        return True
    if _PLACEHOLDER_BULLET_RE.fullmatch(s):
        return True
    if _AMBIGUOUS_BULLET_RE.search(s) or _EITHER_OR_RE.search(s):
        return True
    return False


def _extract_handoff_claims(
    source_path: str,
    file_revision: str,
    section_heading: str,
    section_body: str,
    sec_ts: str,
    repo_roots: Iterable[str | Path],
    per_heading_idx: dict[str, int] | None = None,
) -> list[tuple[str, dict[str, Any], str | None]]:
    """Extract deterministic PENDING claims from explicit section headings and bullet items."""
    out: list[tuple[str, dict[str, Any], str | None]] = []

    active_heading = section_heading
    active_kind = _classify_claim_heading(section_heading)
    bullets_for_heading: list[tuple[str, str, str]] = []
    current_bullet: list[str] | None = None
    in_fence = False

    def _flush_bullet() -> None:
        nonlocal current_bullet
        if current_bullet is not None and active_kind is not None:
            joined = _collapse_ws(" ".join(current_bullet))
            if joined:
                bullets_for_heading.append((active_heading, active_kind, joined))
        current_bullet = None

    for raw_line in section_body.splitlines():
        stripped = raw_line.strip()
        if stripped.startswith(("```", "~~~")):
            _flush_bullet()
            in_fence = not in_fence
            continue
        if in_fence:
            continue

        h3_match = _H3_HEADING_RE.match(raw_line)
        if h3_match:
            _flush_bullet()
            sub_h = h3_match.group(1).strip()
            active_heading = sub_h
            active_kind = _classify_claim_heading(sub_h)
            continue

        if not stripped or stripped.startswith(("|", ">")):
            _flush_bullet()
            continue

        b_match = _BULLET_LINE_RE.match(raw_line)
        if b_match:
            _flush_bullet()
            if active_kind is not None:
                current_bullet = [b_match.group(1).strip()]
            continue

        if current_bullet is not None and raw_line[:1].isspace():
            current_bullet.append(stripped)
        else:
            _flush_bullet()

    _flush_bullet()

    if per_heading_idx is None:
        per_heading_idx = {}
    clean_source_path = _sanitize_local_paths(source_path, repo_roots)
    workflow_map = {
        "wanted": "proposed",
        "discussed": "proposed",
        "decision": "active",
        "hold": "on_hold",
        "regression": "active",
        "improvement": "done",
        "process": "active",
    }

    for raw_heading, kind, raw_bullet in bullets_for_heading:
        clean_heading = _collapse_ws(_sanitize_local_paths(raw_heading, repo_roots))
        clean_bullet = _collapse_ws(_sanitize_local_paths(raw_bullet, repo_roots))[:300]
        if _is_ambiguous_claim_text(clean_bullet):
            continue
        if kind == "improvement" and not claims.has_outcome_evidence(clean_bullet):
            continue

        idx = per_heading_idx.get(clean_heading, 0) + 1
        per_heading_idx[clean_heading] = idx

        claim_id = claims.make_claim_id("clm", clean_source_path, file_revision, clean_heading, idx)
        event_id = make_event_id("claim", clean_source_path, file_revision, clean_heading, idx)
        reason = (
            clean_bullet
            if kind in ("hold", "improvement", "regression")
            else f"Handoff section: {clean_heading}"
        )
        evidence = clean_bullet if kind == "improvement" else None
        payload = claims.build_claim(
            claim_id=claim_id,
            subject=clean_bullet,
            kind=kind,
            workflow_state=workflow_map[kind],
            verification_state="pending",
            actor="import",
            time=sec_ts,
            source_revision=file_revision,
            anchor={"path": clean_source_path, "heading": clean_heading, "row": idx},
            reason=reason,
            evidence=evidence,
        )
        out.append((event_id, payload, _extract_commit_ref(raw_bullet)))

    return out


def import_handoffs(
    project: str,
    config: Mapping[str, Any],
    *,
    writer: pme.EventWriter | None = None,
    home: str | Path | None = None,
    state: dict[str, Any] | None = None,
    seen_ids: set[str] | None = None,
    pinned: Any = None,
) -> dict[str, Any]:
    """Import topic issues and ``## `` sections from configured handoff globs."""
    w, seen, eff_home = _resolve_writer_and_seen(project, writer, home, seen_ids)
    patterns = config.get("handoff_globs") or []
    if not patterns:
        return {"emitted": 0, "skipped_existing": 0, "errors": []}

    own_state = state is None
    st_path = _state_file_path(project, eff_home)
    if own_state:
        state = _load_state(st_path)
    handoff_state = state.setdefault("handoffs", {})
    if not isinstance(handoff_state, dict):
        handoff_state = {}
        state["handoffs"] = handoff_state
    atlas_mode = config.get("atlas_mode")
    stage_revisions = state.setdefault("handoff_stages", {}) if atlas_mode else {}

    captured, pin_errors = pinned if pinned is not None else atlas.pin_handoffs(patterns, config.get("docs_root"))

    topic_areas = config.get("topic_areas") or {}
    repo_roots = _collect_repo_roots(config)

    emitted = 0
    skipped_existing = 0
    errors = list(pin_errors)

    parsed_files: list[dict[str, Any]] = []
    topic_earliest_date: dict[str, str] = {}

    for p, raw_bytes in captured:
        m = _HANDOFF_NAME_RE.match(p.name)
        if m:
            topic, file_date = m.groups()
        elif atlas_mode:
            if config.get("current_handoffs") and p.name.startswith("SESSION_HANDOFF"):
                continue
            topic = p.stem.removeprefix("HANDOFF_")
            heading = raw_bytes.decode("utf-8-sig", errors="replace").split("\n", 1)[0]
            file_date = _extract_heading_date(heading) or "1970-01-01"
        else:
            errors.append(f"Unexpected handoff filename format: {p.name}")
            continue
        try:
            datetime.strptime(file_date, "%Y-%m-%d")
        except ValueError:
            errors.append(f"Invalid date in handoff filename: {p.name}")
            continue

        if topic not in topic_earliest_date or file_date < topic_earliest_date[topic]:
            topic_earliest_date[topic] = file_date

        sha256_hex = atlas.file_revision(raw_bytes)
        parsed_files.append(
            {
                "path": p,
                "topic": topic,
                "file_date": file_date,
                "sha256": sha256_hex,
                "raw_bytes": raw_bytes,
            }
        )

    if config.get("current_handoffs"):
        active = {}
        # An undated canonical handoff, when present, supersedes dated versions.
        for info in sorted(parsed_files, key=lambda item: (
            item["path"].name == f"HANDOFF_{item['topic']}.md", item["file_date"], item["path"].as_posix()
        )):
            active[info["topic"]] = info
        parsed_files = list(active.values())

    for info in parsed_files:
        p = info["path"]
        topic = info["topic"]
        file_date = info["file_date"]
        sha256_hex = info["sha256"]

        path_name = p.relative_to(config["docs_root"]).as_posix() if config.get("docs_root") else p.name
        # The legacy cursor is digest-keyed, while Atlas records paths and their pinned revisions.
        if (handoff_state.get(path_name) == sha256_hex if atlas_mode else sha256_hex in handoff_state):
            continue

        area = topic_areas.get(topic)
        issue_ref = _truncate_ref(f"topic-{topic}")
        topic_event_id = make_event_id("topic", topic)
        topic_ts = _normalize_ts(topic_earliest_date[topic])
        topic_refs: dict[str, Any] = {"issue": issue_ref}
        if area:
            topic_refs["area"] = _truncate_ref(area)

        if _emit_if_new(
            w,
            seen,
            event_id=topic_event_id,
            event_type="issue.opened",
            payload={"title": f"Topic: {topic}", "kind": "topic"},
            refs=topic_refs,
            actor={"host": "import", "lane": "handoffs"},
            trust="machine",
            ts=topic_ts,
        ):
            emitted += 1
        else:
            skipped_existing += 1

        text = info["raw_bytes"].decode("utf-8-sig", errors="replace")
        raw_sections = _split_handoff_sections(text)
        sections = raw_sections
        if atlas_mode and not sections:
            sections = [(p.stem, text)]
        source_rel_path = _normalize_rel_path(path_name, repo_roots) or p.name
        per_heading_idx: dict[str, int] = {}
        for sec_idx, (heading, body) in enumerate(sections):
            stage_hash = hashlib.sha1((p.name + heading).encode("utf-8")).hexdigest()[:16]
            stage_id = make_event_id("handoff", stage_hash)
            if atlas_mode:
                stage_key = f"{path_name}#{heading}"
                digest = atlas.file_revision(body.encode("utf-8"))
                previous = stage_revisions.get(stage_key)
                if previous and digest != previous["digest"]:
                    # Link revisions to the previous event so A → B → A is a
                    # new update, while retrying B against the same cursor isn't.
                    stage_id = make_event_id("handoff-rev", stage_hash, previous["id"], digest)
                elif previous:
                    stage_id = previous["id"]
                stage_revisions[stage_key] = {"id": stage_id, "digest": digest}
            anchor = _slugify_heading(heading)
            raw_summary = _collapse_ws(body) if body.strip() else _collapse_ws(heading)
            summary = _sanitize_local_paths(raw_summary, repo_roots)[:300]
            stage_kind = _classify_stage_kind(heading, body)
            sec_date = _extract_heading_date(heading) or file_date
            sec_ts = _normalize_ts(sec_date)
            commit_ref = _extract_commit_ref(heading + "\n" + body)

            stage_refs: dict[str, Any] = {
                "issue": issue_ref,
                "handoff": _truncate_ref(f"{p.name}#{anchor}"),
            }
            if area:
                stage_refs["area"] = _truncate_ref(area)
            if commit_ref:
                stage_refs["commit"] = _truncate_ref(commit_ref)

            stage_payload = {
                "path": p.name,
                "anchor": anchor,
                "summary": summary,
                "stage_kind": stage_kind,
            }

            if _emit_if_new(
                w,
                seen,
                event_id=stage_id,
                event_type="handoff.stage",
                payload=stage_payload,
                refs=stage_refs,
                actor={"host": "import", "lane": "handoffs"},
                trust="machine",
                ts=sec_ts,
            ):
                emitted += 1
            else:
                skipped_existing += 1

            if atlas_mode:
                for failure_id, behavior, disposition in atlas.failure_rows(heading, body):
                    issue = make_event_id("failure", topic, failure_id)
                    row_revision = atlas.file_revision(json.dumps([behavior, disposition]).encode("utf-8"))[:16]
                    refs = {**stage_refs, "issue": issue}
                    if _emit_if_new(
                        w, seen, event_id=make_event_id("failure", topic, failure_id, row_revision),
                        event_type="issue.opened", refs=refs, trust="pending", ts=sec_ts,
                        actor={"host": "import", "lane": "handoffs"},
                        payload={"title": failure_id, "kind": "failure", "status": "pending",
                                 "text": _sanitize_local_paths(behavior, repo_roots),
                                 "resolution": _sanitize_local_paths(disposition, repo_roots)},
                    ):
                        emitted += 1
                    else:
                        skipped_existing += 1

            if raw_sections:
                for claim_event_id, claim_payload, bullet_commit in _extract_handoff_claims(
                    source_rel_path,
                    sha256_hex,
                    heading,
                    body,
                    sec_ts,
                    repo_roots,
                    per_heading_idx=per_heading_idx,
                ):
                    claim_refs: dict[str, Any] = {
                        "claim": _truncate_ref(claim_payload["id"]),
                        "issue": issue_ref,
                        "handoff": _truncate_ref(f"{p.name}#{anchor}"),
                    }
                    if area:
                        claim_refs["area"] = _truncate_ref(area)
                    if bullet_commit:
                        claim_refs["commit"] = _truncate_ref(bullet_commit)
                    if _emit_if_new(
                        w,
                        seen,
                        event_id=claim_event_id,
                        event_type="claim.recorded",
                        payload=claim_payload,
                        refs=claim_refs,
                        actor={"host": "import", "lane": "handoffs"},
                        trust="pending",
                        ts=sec_ts,
                    ):
                        emitted += 1
                    else:
                        skipped_existing += 1

        if atlas_mode:
            handoff_state[path_name] = sha256_hex
        else:
            handoff_state[sha256_hex] = p.name

    if own_state:
        _save_state(st_path, state)

    return {"emitted": emitted, "skipped_existing": skipped_existing, "errors": errors}


# ---------------------------------------------------------------------------
# 4. import_switchboard
# ---------------------------------------------------------------------------


def _source_projects(project: str, sb_cfg: Mapping[str, Any]) -> set[str]:
    match_cfg = sb_cfg.get("match") or {}
    return {project, *(match_cfg.get("projects") or [])}


def _canonical_source_match(source: str | None, projects: set[str], registry: dict) -> bool:
    if not source:
        return False
    canonical, reason, _ = project_resolver.canonical_project(source, registry=registry)
    return reason in {"id", "alias", "legacy"} and canonical in projects


def _norm_prefix_path(path: str) -> str:
    normalized = path.strip().replace("\\", "/").rstrip("/")
    return normalized.lower() if os.name == "nt" else normalized


def _source_attribution(*rows: Mapping[str, Any]) -> dict[str, str]:
    refs: dict[str, str] = {}
    for row in rows:
        for fields in (row, row.get("refs"), row.get("payload")):
            if not isinstance(fields, Mapping):
                continue
            for source, ref in (
                ("project", "project"),
                ("work_package_id", "package"),
                ("package_id", "package"),
                ("package", "package"),
            ):
                value = fields.get(source)
                if isinstance(value, str) and value.strip():
                    refs.setdefault(ref, value.strip())
    return refs


def _extract_goal_from_prompt(prompt: str, repo_roots: Iterable[str | Path]) -> str:
    prompt = "\n".join(prompt.splitlines()).lstrip()
    while prompt.startswith(("[REQUIRED MODEL:", "[Preferred model:", "[REQUIRED CLAUDE EFFORT:")):
        _, marker, request = prompt.partition("\n---\n\n")
        if not marker:
            break
        prompt = request
    if prompt.startswith("Shared context pack for this topic:"):
        _, marker, request = prompt.partition("\n\nCurrent request:\n\n")
        if marker:
            prompt = request
    if prompt.startswith("Task kind: ") and "\nResponse budget: " in prompt:
        _, marker, request = prompt.partition("\n\nRequest:\n\n")
        if marker:
            prompt = request

    lines = prompt.splitlines()
    start_idx = 0
    for idx, line in enumerate(lines):
        if _PACKAGE_ID_RE.search(line):
            start_idx = idx + 1
            break

    chosen = ""
    for line in lines[start_idx:] + lines[:start_idx]:
        stripped = line.strip()
        if not stripped:
            continue
        if stripped in ("---", "```", "</flash_workhorse_contract>", "<bounded_request>", "Request:"):
            continue
        if stripped.startswith("</") and stripped.endswith(">"):
            continue
        if stripped.startswith(("[Agent Switchboard]", "[Switchboard child")) or _PACKAGE_ID_RE.search(stripped):
            continue
        chosen = stripped
        break

    cleaned = _collapse_ws(_sanitize_local_paths(chosen, repo_roots))
    return cleaned[:160]


def _ledger_effort(row: Mapping[str, Any], *model_fields: str) -> str | None:
    effort = str(row.get("effort") or "").strip()
    if effort:
        return effort
    for field in model_fields:
        match = _MODEL_EFFORT_RE.search(str(row.get(field) or ""))
        if match:
            return match.group(1).lower()
    return None


def _extract_prompt_area(
    topic: str | None,
    prompt: str,
    config: Mapping[str, Any],
    repo_roots: Iterable[str | Path],
) -> str | None:
    topic_areas = config.get("topic_areas") or {}
    if isinstance(topic, str) and topic.strip() and topic.strip() in topic_areas:
        return topic_areas[topic.strip()]
    snippet = prompt[:4000]
    if config.get("atlas_mode"):
        symbols = set(re.findall(r"\b[A-Za-z_]\w*\b", snippet))
        matches = [area["name"] for area in config.get("areas", ()) if any(
            anchor.partition(":")[2] in symbols for anchor in area.get("entrypoints", ())
        )]
        if len(matches) == 1:
            return matches[0]
    tokens = _PATH_TOKEN_RE.findall(snippet)
    rel_tokens = [_normalize_rel_path(tok, repo_roots) for tok in tokens]
    rel_tokens = [t for t in rel_tokens if t]
    if not rel_tokens:
        return None
    area, _ = assign_area(rel_tokens, config)
    return area


def _request_tables(config):
    return (*_REQUEST_TABLES, ("antigravity_requests", "antigravity")) if config.get("atlas_mode") else _REQUEST_TABLES


def import_switchboard(
    project: str,
    config: Mapping[str, Any],
    *,
    writer: pme.EventWriter | None = None,
    home: str | Path | None = None,
    state: dict[str, Any] | None = None,
    seen_ids: set[str] | None = None,
    pinned: Any = None,
) -> dict[str, Any]:
    """Read-only import from Switchboard ``state.sqlite`` paged by rowid / id."""
    w, seen, eff_home = _resolve_writer_and_seen(project, writer, home, seen_ids)
    sb_cfg = config.get("switchboard") or {}
    state_db = sb_cfg.get("state_db")
    if not state_db:
        return {"emitted": 0, "skipped_existing": 0, "skipped_other_project": 0, "errors": []}

    db_path = Path(state_db)
    if not db_path.is_file():
        return {"emitted": 0, "skipped_existing": 0, "skipped_other_project": 0,
                "errors": [f"state_db not found: {db_path.name}"]}

    own_state = state is None
    st_path = _state_file_path(project, eff_home)
    if own_state:
        state = _load_state(st_path)
    sb_state = state.setdefault("switchboard", {})
    if not isinstance(sb_state, dict):
        sb_state = {}
        state["switchboard"] = sb_state

    projects = _source_projects(project, sb_cfg)
    registry = config.get("registry")
    if registry is None:
        path = registry_path(Path(eff_home) / "code-graph") if eff_home is not None else None
        registry = project_resolver.load_registry(path)
    strict_projects = set(sb_cfg["canonical_projects"]) if "canonical_projects" in sb_cfg else None
    match_cfg = sb_cfg.get("match") or {}
    prefixes = [_norm_prefix_path(p) for p in (match_cfg.get("root_prefixes") or []) if p.strip()]
    topics_regex = match_cfg.get("topics_regex")
    topic_re = re.compile(topics_regex) if topics_regex else None
    topic_areas = config.get("topic_areas") or {}
    repo_roots = _collect_repo_roots(config)

    emitted = 0
    skipped_existing = 0
    skipped_other_project = 0
    errors: list[str] = []
    batch_size = 500

    def match_row(row: Mapping[str, Any], source_project: str | None) -> str | None:
        nonlocal skipped_other_project
        if strict_projects is not None:
            if _canonical_source_match(source_project, strict_projects, registry):
                return "matched"
            skipped_other_project += 1
            return None
        if source_project:
            if source_project in projects:
                return "matched"
            registered, reason, _ = project_resolver.canonical_project(source_project, registry=registry)
            if registered and reason in {"id", "alias", "legacy"}:
                if registered in projects:
                    return "matched"
                skipped_other_project += 1
                return None

        # Older ledger rows can carry a workstream label in the project column.
        # Without a registered project, use the same cues as for unnamed rows.
        root = row.get("root_path")
        if isinstance(root, str) and root.strip():
            normalized = _norm_prefix_path(root)
            if any(normalized == prefix or normalized.startswith(prefix + "/") for prefix in prefixes):
                return "matched"
        topic = row.get("topic")
        if isinstance(topic, str) and topic.strip():
            if topic.strip() in topic_areas or (topic_re is not None and topic_re.search(topic)):
                return "matched"
        return None if source_project else "_unassigned"

    with ExitStack() as stack:
        tables = _request_tables(config)
        conn, high_water = pinned if pinned is not None else stack.enter_context(
            atlas.pin_ledger(db_path, tuple(table for table, _ in tables))
        )
        for table, lane in tables:
            if table not in high_water:
                continue

            tbl_state_raw = sb_state.get(table)
            if isinstance(tbl_state_raw, int):
                last_rowid = tbl_state_raw
                open_rowids: list[int] = []
            elif isinstance(tbl_state_raw, dict):
                last_rowid = int(tbl_state_raw.get("rowid", 0))
                open_rowids = [int(r) for r in (tbl_state_raw.get("open_rowids") or [])]
            else:
                last_rowid = 0
                open_rowids = []
            high_rowid = high_water[table]
            if high_rowid < last_rowid:
                last_rowid, open_rowids = 0, []
            table_errors = len(errors)

            new_open_rowids: list[int] = []

            def _process_request_row(row_map: dict[str, Any], rowid_val: int) -> None:
                nonlocal emitted, skipped_existing
                source_refs = _source_attribution(row_map)
                match = match_row(row_map, source_refs.get("project"))
                if match is None:
                    return

                row_id = str(row_map["id"])
                prompt_text = str(row_map.get("prompt") or "")
                pkg_match = _PACKAGE_ID_RE.search(prompt_text)
                attempt_ref = pkg_match.group(1) if pkg_match else f"{table}-{rowid_val}"
                attempt_ref = _truncate_ref(attempt_ref) or f"{table}-{rowid_val}"

                model = row_map.get("responder_model") or row_map.get("target_model")
                model_str = str(model).strip() if model else None
                goal = _extract_goal_from_prompt(str(row_map.get("title") or prompt_text), repo_roots)
                effort = _ledger_effort(row_map, "responder_model", "target_model")
                area = (
                    _extract_prompt_area(row_map.get("topic"), prompt_text, config, repo_roots)
                    if match == "matched" else match
                )
                if pkg_match:
                    source_refs.setdefault("package", pkg_match.group(1))
                refs: dict[str, Any] = {key: _truncate_ref(value) for key, value in source_refs.items()}
                refs["attempt"] = attempt_ref
                if area:
                    refs["area"] = _truncate_ref(area)

                actor: dict[str, Any] = {"host": "import", "lane": lane}
                if model_str:
                    actor["model"] = model_str

                start_id = make_event_id("sb", table, row_id, "start")
                attribution = {}
                if "package" in refs:
                    attribution["work_package_id"] = refs["package"]
                if effort:
                    attribution["effort"] = effort
                start_payload: dict[str, Any] = {"lane": lane, **attribution}
                if model_str:
                    start_payload["model"] = model_str
                if goal:
                    start_payload["goal"] = goal

                try:
                    created_ts = _normalize_ts(row_map.get("created_at"))
                except ValueError as exc:
                    errors.append(f"{table} row {rowid_val} bad created_at: {exc}")
                    return

                if _emit_if_new(
                    w,
                    seen,
                    event_id=start_id,
                    event_type="attempt.started",
                    payload=start_payload,
                    refs=refs,
                    actor=actor,
                    trust="machine",
                    ts=created_ts,
                ):
                    emitted += 1
                else:
                    skipped_existing += 1

                completed_at = row_map.get("completed_at")
                if completed_at:
                    try:
                        finished_ts = _normalize_ts(completed_at)
                    except ValueError as exc:
                        errors.append(f"{table} row {rowid_val} bad completed_at: {exc}")
                        return
                    finish_id = make_event_id("sb", table, row_id, "finish")
                    finish_payload = {"status": str(row_map.get("status") or "completed")}
                    if _emit_if_new(
                        w,
                        seen,
                        event_id=finish_id,
                        event_type="attempt.finished",
                        payload=finish_payload,
                        refs=refs,
                        actor=actor,
                        causes=[start_id],
                        trust="machine",
                        ts=finished_ts,
                    ):
                        emitted += 1
                    else:
                        skipped_existing += 1
                else:
                    new_open_rowids.append(rowid_val)

            # Re-check previously incomplete matching rows first.
            for offset in range(0, len(open_rowids), batch_size):
                batch = open_rowids[offset:offset + batch_size]
                placeholders = ",".join("?" for _ in batch)
                recheck_rows = conn.execute(
                    f"SELECT rowid AS _rowid_, * FROM {table} WHERE rowid IN ({placeholders}) ORDER BY rowid",
                    batch,
                ).fetchall()
                for r in recheck_rows:
                    row_map = dict(r)
                    rowid_val = int(row_map.pop("_rowid_"))
                    _process_request_row(row_map, rowid_val)

            # Page forward by rowid.
            while True:
                rows = conn.execute(
                    f"SELECT rowid AS _rowid_, * FROM {table} WHERE rowid > ? AND rowid <= ? ORDER BY rowid LIMIT ?",
                    (last_rowid, high_rowid, batch_size),
                ).fetchall()
                if not rows:
                    break
                for r in rows:
                    row_map = dict(r)
                    rowid_val = int(row_map.pop("_rowid_"))
                    last_rowid = rowid_val
                    _process_request_row(row_map, rowid_val)

            if len(errors) == table_errors:
                sb_state[table] = {"rowid": high_rowid, "open_rowids": new_open_rowids}

        if "consultations" in high_water:
            last_consult_id = int(sb_state.get("consultations", 0) or 0)
            high_consult_id = high_water["consultations"]
            if high_consult_id < last_consult_id:
                last_consult_id = 0
            consult_errors = len(errors)
            while True:
                rows = conn.execute(
                    "SELECT * FROM consultations WHERE id > ? AND id <= ? ORDER BY id LIMIT ?",
                    (last_consult_id, high_consult_id, batch_size),
                ).fetchall()
                if not rows:
                    break
                for r in rows:
                    row_map = dict(r)
                    cid = int(row_map["id"])
                    last_consult_id = cid
                    source_refs = _source_attribution(row_map)
                    match = match_row(row_map, source_refs.get("project"))
                    if match is None:
                        continue

                    final_model = str(row_map.get("consulted_model") or "").strip()
                    verdict = str(row_map.get("status") or "").strip()
                    try:
                        ts = _normalize_ts(row_map.get("finished_at") or row_map.get("started_at"))
                    except ValueError as exc:
                        errors.append(f"consultations id {cid} bad ts: {exc}")
                        continue

                    event_id = make_event_id("sb-consult", cid)
                    payload: dict[str, Any] = {}
                    if final_model:
                        payload["final_model"] = final_model
                    if verdict:
                        payload["verdict"] = verdict

                    refs = {key: _truncate_ref(value) for key, value in source_refs.items()}
                    if "package" in refs:
                        payload["work_package_id"] = refs["package"]
                    title = row_map.get("title") or (row_map.get("prompt") if "package" in refs else None)
                    if title:
                        cleaned_title = _extract_goal_from_prompt(str(title), repo_roots)
                        if cleaned_title:
                            payload["title"] = cleaned_title
                            payload["summary"] = cleaned_title
                    effort = _ledger_effort(row_map, "consulted_model")
                    if effort:
                        payload["effort"] = effort
                    if row_map.get("complexity"):
                        payload["complexity"] = row_map["complexity"]
                    refs["decision"] = _truncate_ref(f"consult-{cid}")
                    if match == "_unassigned":
                        refs["area"] = match
                    if row_map.get("commit_sha"):
                        refs["commit"] = _truncate_ref(str(row_map["commit_sha"]))
                    if row_map.get("branch"):
                        refs["branch"] = _truncate_ref(str(row_map["branch"]))

                    actor: dict[str, Any] = {"host": "import", "lane": "consult"}
                    if final_model:
                        actor["model"] = final_model
                    if effort:
                        actor["effort"] = effort

                    if _emit_if_new(
                        w,
                        seen,
                        event_id=event_id,
                        event_type="decision.recorded",
                        payload=payload,
                        refs=refs,
                        actor=actor,
                        trust="machine",
                        ts=ts,
                    ):
                        emitted += 1
                    else:
                        skipped_existing += 1

            if len(errors) == consult_errors:
                sb_state["consultations"] = high_consult_id

    if own_state:
        _save_state(st_path, state)

    return {"emitted": emitted, "skipped_existing": skipped_existing,
            "skipped_other_project": skipped_other_project, "errors": errors}


# ---------------------------------------------------------------------------
# 5. import_quarantine
# ---------------------------------------------------------------------------


def _quarantine_ts(date_dir_name: str, mtime: float, manifest: dict[str, Any] | None) -> str:
    if manifest and isinstance(manifest.get("created_at"), str) and manifest["created_at"].strip():
        try:
            return _normalize_ts(manifest["created_at"])
        except ValueError:
            pass
    if re.fullmatch(r"\d{8}", date_dir_name):
        try:
            dt = datetime.strptime(date_dir_name, "%Y%m%d").replace(tzinfo=timezone.utc)
            return dt.strftime("%Y-%m-%dT%H:%M:%SZ")
        except ValueError:
            pass
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", date_dir_name):
        try:
            return _normalize_ts(date_dir_name)
        except ValueError:
            pass
    return datetime.fromtimestamp(mtime, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def import_quarantine(
    project: str,
    config: Mapping[str, Any],
    *,
    writer: pme.EventWriter | None = None,
    home: str | Path | None = None,
    seen_ids: set[str] | None = None,
    state: dict[str, Any] | None = None,
    pinned: Any = None,
) -> dict[str, Any]:
    """Import refused quarantine bundles containing ``structured_output.json``."""
    w, seen, eff_home = _resolve_writer_and_seen(project, writer, home, seen_ids)
    sb_cfg = config.get("switchboard") or {}
    q_dir_raw = sb_cfg.get("quarantine_dir")
    if not q_dir_raw:
        return {"emitted": 0, "skipped_existing": 0, "skipped_other_project": 0, "errors": []}

    own_state = state is None
    st_path = _state_file_path(project, eff_home)
    if own_state:
        state = _load_state(st_path)
    previous = state.get("quarantine") or {}
    revisions = {}
    strict_projects = sb_cfg.get("canonical_projects")
    projects = set(strict_projects) if strict_projects is not None else _source_projects(project, sb_cfg)
    repo_roots = _collect_repo_roots(config)
    bundles, pin_errors = pinned if pinned is not None else atlas.pin_quarantine(Path(q_dir_raw), pme.MAX_LIST_ITEMS)
    emitted = 0
    skipped_existing = 0
    skipped_other_project = 0
    errors = list(pin_errors)

    for bundle in bundles:
        key = f"{bundle.date}/{bundle.name}"
        revisions[key] = bundle.digest
        if config.get("atlas_mode") and previous.get(key) == revisions[key]:
            continue
        try:
            so_data = json.loads(bundle.output.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            errors.append(f"quarantine {bundle.name}: {exc}")
            continue
        if not isinstance(so_data, dict):
            errors.append(f"quarantine {bundle.name}: structured_output.json is not an object")
            continue

        manifest_data = None
        if bundle.manifest is not None:
            try:
                parsed_m = json.loads(bundle.manifest.decode("utf-8"))
                if isinstance(parsed_m, dict):
                    manifest_data = parsed_m
            except (UnicodeDecodeError, json.JSONDecodeError):
                pass

        source_refs = _source_attribution(manifest_data or {}, so_data)
        source_project = source_refs.get("project")
        if strict_projects is not None:
            matched = _canonical_source_match(source_project, projects, config["registry"])
        else:
            matched = not source_project or source_project in projects
        if not matched:
            skipped_other_project += 1
            continue

        changed_files = list(bundle.files)
        refusal_reason: str | None = None
        for key in ("refusal_reason", "reason", "error", "summary", "message"):
            val = so_data.get(key)
            if isinstance(val, str) and val.strip():
                refusal_reason = val
                break
        if refusal_reason is None and manifest_data:
            vf = manifest_data.get("validation_failures")
            if isinstance(vf, list) and vf:
                refusal_reason = "; ".join(str(x) for x in vf if x)

        raw_risks = so_data.get("risks")
        risks: list[str] = []
        if isinstance(raw_risks, list):
            for item in raw_risks[:5]:
                s = _collapse_ws(_sanitize_local_paths(str(item), repo_roots))
                if s:
                    risks.append(s)

        attempt_ref = _QUARANTINE_HEX_SUFFIX_RE.sub("", bundle.name)
        attempt_ref = _truncate_ref(attempt_ref) or _truncate_ref(bundle.name) or "unknown"

        payload: dict[str, Any] = {
            "status": "refused",
            "changed_files": changed_files,
            "risks": risks,
        }
        if refusal_reason:
            payload["summary"] = _collapse_ws(_sanitize_local_paths(refusal_reason, repo_roots))[:300]

        refs: dict[str, Any] = {key: _truncate_ref(value) for key, value in source_refs.items()}
        refs["attempt"] = attempt_ref
        if not source_project:
            refs["area"] = "_unassigned"
        else:
            topic = (manifest_data or {}).get("topic") or so_data.get("topic")
            area = (config.get("topic_areas") or {}).get(topic.strip()) if isinstance(topic, str) else None
            if not area and changed_files:
                area, _ = assign_area(changed_files, config)
            if area:
                refs["area"] = _truncate_ref(area)

        event_id = make_event_id("q", bundle.name)
        ts = _quarantine_ts(bundle.date, bundle.modified, manifest_data)

        if _emit_if_new(
            w,
            seen,
            event_id=event_id,
            event_type="attempt.finished",
            payload=payload,
            refs=refs,
            actor={"host": "import", "lane": "quarantine"},
            trust="machine",
            ts=ts,
        ):
            emitted += 1
        else:
            skipped_existing += 1

    if not errors:
        state["quarantine"] = revisions
        if own_state:
            _save_state(st_path, state)

    return {"emitted": emitted, "skipped_existing": skipped_existing,
            "skipped_other_project": skipped_other_project, "errors": errors}


# ---------------------------------------------------------------------------
# 6. import_notes
# ---------------------------------------------------------------------------


def _pin_notes(config: Mapping[str, Any], home: str | Path | None):
    logs, errors = {}, []
    notes_home = config.get("notes_root") or home
    for project in (config.get("switchboard") or {}).get("notes_projects", []):
        try:
            data = project_notes.read_note_log(project, home=notes_home)
        except (OSError, ValueError):
            errors.append(f"Could not read notes for {project}")
            continue
        if data is not None:
            logs[project] = data
    return logs, errors


def import_notes(
    project: str,
    config: Mapping[str, Any],
    *,
    writer: pme.EventWriter | None = None,
    home: str | Path | None = None,
    seen_ids: set[str] | None = None,
    state: dict[str, Any] | None = None,
    pinned: Any = None,
) -> dict[str, Any]:
    """Project note additions and reviews from revision-pinned note logs."""
    w, seen, eff_home = _resolve_writer_and_seen(project, writer, home, seen_ids)
    own_state = state is None
    st_path = _state_file_path(project, eff_home)
    if own_state:
        state = _load_state(st_path)
    previous = state.get("notes") or {}
    logs, pin_errors = pinned if pinned is not None else _pin_notes(config, eff_home)
    revisions = {member: atlas.file_revision(data) for member, data in logs.items()}
    repo_roots = _collect_repo_roots(config)
    emitted = skipped_existing = 0
    notes, reviews = {}, []

    for member, data in logs.items():
        if revisions[member] == previous.get(member):
            continue
        notes_in_log = {}
        latest_status = {}
        history = config.get("atlas_mode") or member in previous
        for record in project_notes.iter_note_records(data):
            note_id = record.get("id")
            if not isinstance(note_id, str) or not note_id.strip():
                continue
            note_id = note_id.strip()
            status = record.get("status") or "pending"
            if record["type"] == "note":
                origin = project_notes.note_origin(record.get("origin_id"))
                identity = make_event_id("work-memory", origin) if origin else note_id
                notes_in_log[note_id] = identity
                notes.setdefault(identity, record)
                latest_status[identity] = status
            elif note_id in notes_in_log and status in project_notes.STATUSES:
                identity = notes_in_log[note_id]
                latest_status[identity] = status
                if history:
                    reviews.append((identity, record))
        if not history:
            # Legacy map_config bootstrap used the final status as of first import.
            for identity, status in latest_status.items():
                notes[identity] = {**notes[identity], "status": status}

    def emit(identity, record, review=False):
        nonlocal emitted, skipped_existing
        note = notes[identity]
        status = str(record.get("status") or "pending")
        base_id = make_event_id("note", identity)
        actor = {"host": "import", "lane": "notes"}
        payload = {"note_id": identity, "status": status}
        if note.get("kind"):
            payload["kind"] = str(note["kind"])
        if isinstance(note.get("text"), str) and note["text"].strip():
            payload["summary"] = _collapse_ws(_sanitize_local_paths(note["text"], repo_roots))[:300]
        event_id = base_id
        if review:
            reviewer = record.get("by")
            reason = record.get("reason")
            if isinstance(reviewer, str):
                actor["author"] = _sanitize_local_paths(reviewer, repo_roots)
            if isinstance(reason, str):
                payload["review_reason"] = _sanitize_local_paths(reason, repo_roots)
            review_key = record.get("review_id") or atlas.file_revision(
                json.dumps([status, reviewer, reason, record.get("ts")], ensure_ascii=False).encode("utf-8")
            )[:20]
            event_id = make_event_id("note-review", identity, review_key)
        try:
            ts = _normalize_ts(record.get("ts" if review else "created_at"))
        except ValueError:
            ts = _normalize_ts(None)
        if _emit_if_new(
            w, seen, event_id=event_id, event_type="note.linked", payload=payload,
            refs={"note": _truncate_ref(identity)}, actor=actor, causes=[base_id] if review else None,
            trust="verified" if status == "verified" else "pending", ts=ts,
        ):
            emitted += 1
        else:
            skipped_existing += 1

    for identity, note in notes.items():
        emit(identity, note)
    for identity, record in reviews:
        emit(identity, record, review=True)

    if not pin_errors and revisions != previous:
        state["notes"] = revisions
        if own_state:
            _save_state(st_path, state)
    return {"emitted": emitted, "skipped_existing": skipped_existing, "errors": list(pin_errors)}


# ---------------------------------------------------------------------------
# 7. run_import orchestrator
# ---------------------------------------------------------------------------


def run_import(
    project: str,
    config: str | os.PathLike[str] | Mapping[str, Any] | None = None,
    home: str | Path | None = None,
    sources: Iterable[str] | None = None,
    *,
    runner: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """Pin inputs, then append and checkpoint each successfully imported source."""
    t0 = time.perf_counter()
    broker_home = pme._resolve_home(home)

    def map_config(owner):
        if config is not None:
            return load_config(config)
        default = pme._resolve_project_dir(owner, home) / "map_config.json"
        return load_config(default if default.is_file() else {})

    registry_home = broker_home / "code-graph" if home is not None and not os.environ.get(
        "AGENT_BROKER_CODE_GRAPH_HOME"
    ) else None
    profile = atlas.load_profile(
        project, broker_home, registry_file=registry_path(registry_home),
        ledger_fallback=lambda owner: map_config(owner)["switchboard"].get("state_db"),
    )
    if profile is not None:
        project = profile.project
        jobs = [atlas.AtlasSource("areas", "areas", {"areas": profile.areas, "atlas_mode": True}), *profile.sources]
    else:
        cfg = map_config(project)
        jobs = [atlas.AtlasSource(source, source, cfg) for source in ALL_SOURCES]
    if sources is None:
        selected = set(ALL_SOURCES)
    else:
        req = list(sources)
        unknown = [s for s in req if s not in ALL_SOURCES]
        if unknown:
            raise ValueError(f"Unknown import source(s): {unknown}")
        selected = set(req)
    jobs = [job for family in ALL_SOURCES if family in selected for job in jobs if job.importer == family]
    st_path = _state_file_path(project, home)
    with FileLock(st_path.with_suffix(".lock"), stale_seconds=3600), ExitStack() as stack:
        pins = [_pin_job(job, broker_home, runner, stack) for job in jobs]
        per_source = _import_jobs(project, home, jobs, pins, st_path, profile is not None, runner)

    result = {
        "project": project,
        "emitted": sum(res["emitted"] for res in per_source.values()),
        "skipped_existing": sum(res["skipped_existing"] for res in per_source.values()),
        "skipped_excluded": sum(res.get("skipped_excluded", 0) for res in per_source.values()),
        "skipped_other_project": sum(res.get("skipped_other_project", 0) for res in per_source.values()),
        "errors": [error for res in per_source.values() for error in res["errors"]],
        "sources": per_source,
        "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 3),
    }
    if profile is not None:
        result["display_name"] = profile.display_name
    return result


def _pin_job(job, home, runner, stack):
    cfg = job.config
    sb = cfg.get("switchboard") or {}
    if job.importer == "git":
        return _pin_git(cfg.get("git"), runner), []
    if job.importer == "handoffs":
        return atlas.pin_handoffs(cfg.get("handoff_globs", []), cfg.get("docs_root")), []
    if job.importer == "notes":
        return _pin_notes(cfg, home), []
    if job.importer == "quarantine" and sb.get("quarantine_dir"):
        return atlas.pin_quarantine(Path(sb["quarantine_dir"]), pme.MAX_LIST_ITEMS), []
    if job.importer == "switchboard" and sb.get("state_db"):
        db = Path(sb["state_db"])
        if not db.is_file():
            return None, [f"state_db not found: {db.name}"]
        try:
            pin = stack.enter_context(
                atlas.pin_ledger(db, tuple(table for table, _ in _request_tables(cfg)))
            )
        except sqlite3.Error as exc:
            return None, [f"Could not pin ledger {db.name}: {exc}"]
        return pin, []
    return None, []


def _import_jobs(project, home, jobs, pins, st_path, atlas_mode, runner):
    writer = pme.EventWriter(project=project, home=home, host="import")
    seen_ids = _load_existing_event_ids(project, home)
    state = _load_state(st_path)
    per_source = {}
    importers = {
        "areas": import_areas,
        "git": import_git,
        "handoffs": import_handoffs,
        "switchboard": import_switchboard,
        "quarantine": import_quarantine,
        "notes": import_notes,
    }
    for job, (pin, pin_errors) in zip(jobs, pins):
        src = job.importer
        if pin_errors:
            res = {"emitted": 0, "skipped_existing": 0, "errors": pin_errors}
        else:
            target = state.setdefault("atlas", {}) if atlas_mode and src != "areas" else state
            current = target.get(job.id, {}) if target is not state else state
            pending = deepcopy(current)
            options = {"writer": writer, "home": home, "seen_ids": seen_ids}
            if src != "areas":
                options.update(state=pending, pinned=pin)
            if src == "git":
                options["runner"] = runner
            res = importers[src](project, job.config, **options)
            # EventWriter.append has returned after fsync. A crash before this
            # replace leaves the old cursor and stable event IDs make replay safe.
            if not res["errors"] and pending != current:
                if target is state:
                    state = pending
                else:
                    target[job.id] = pending
                _save_state(st_path, state)
        if src not in per_source:
            per_source[src] = res
        else:
            for key, value in res.items():
                if key == "errors":
                    per_source[src][key].extend(value)
                else:
                    per_source[src][key] = per_source[src].get(key, 0) + value
    if not st_path.exists():
        _save_state(st_path, state)
    return per_source
