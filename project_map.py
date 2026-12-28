"""project_map.py

Operations layer for Switchboard's project map.
Built on ``project_map_events`` and ``project_map_index`` using stdlib only
(plus lazy imports of ``project_map_import`` and ``project_map_export``).
Never imports ``agent_broker_mcp``.
"""

from __future__ import annotations

import copy
from contextlib import closing
from datetime import datetime, timedelta, timezone
import inspect
import json
import math
import os
from pathlib import Path
import re
import sqlite3
from typing import Any, Callable

import project_map_events as pme
import project_map_index as pmi

# Allow intake marker on issue.opened without modifying project_map_events.py.
pme.PAYLOAD_FIELDS["issue.opened"] |= {"intake"}

DEFAULT_MAX_CHARS = 4000
MIN_MAX_CHARS = 500
MAX_MAX_CHARS = 12000

_HUB_MIN_DEGREE = 60.0
_HUB_PERCENTILE = 0.98

_SPECIFIC_ANCHOR_KINDS = frozenset({"sym", "test", "endpoint", "check"})
_COMPONENT_ANCHOR_KINDS = frozenset({"file", "component"})
_ALL_ANCHOR_KINDS = _SPECIFIC_ANCHOR_KINDS | _COMPONENT_ANCHOR_KINDS
_EXCLUDED_INTERMEDIATE_KINDS = frozenset({"area", "branch", "gap"})
_ENTITY_KINDS = frozenset({"issue", "topic", "attempt", "commit", "decision", "handoff", "deploy", "note"})
_INTAKE_KINDS = frozenset({"issue", "idea", "project"})
_INTAKE_DEDUP_WINDOW = timedelta(hours=24)


class NotFoundError(LookupError):
    """Raised when a requested project-map entity or config file is not found."""


def _validate_max_chars(max_chars: Any) -> int:
    if max_chars is None:
        return DEFAULT_MAX_CHARS
    if isinstance(max_chars, bool) or not isinstance(max_chars, int):
        raise ValueError(f"max_chars must be an integer, got {type(max_chars).__name__}")
    if max_chars < MIN_MAX_CHARS:
        return MIN_MAX_CHARS
    if max_chars > MAX_MAX_CHARS:
        return MAX_MAX_CHARS
    return max_chars


def _validate_non_negative_int(value: Any, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"{name} must be a non-negative integer")
    return value


def _to_json_safe(value: Any) -> Any:
    if value is None or isinstance(value, (bool, int, str)):
        return value
    if isinstance(value, float):
        if math.isnan(value) or math.isinf(value):
            raise ValueError("Non-finite float values are not JSON-safe")
        return value
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, dict):
        return {str(k): _to_json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_to_json_safe(item) for item in value]
    if isinstance(value, (set, frozenset)):
        return sorted((_to_json_safe(item) for item in value), key=str)
    return str(value)


def _json_len(obj: Any) -> int:
    return len(json.dumps(obj, ensure_ascii=True, allow_nan=False))


def _find_longest_list(obj: Any, depth: int = 0) -> tuple[int, int, list[Any]] | None:
    """Return ``(len, depth, list_ref)`` for the largest non-empty list in ``obj``."""
    best: tuple[int, int, list[Any]] | None = None
    if isinstance(obj, list):
        if obj:
            best = (len(obj), depth, obj)
        for item in obj:
            cand = _find_longest_list(item, depth + 1)
            if cand is not None and (best is None or (cand[0], cand[1]) > (best[0], best[1])):
                best = cand
    elif isinstance(obj, dict):
        for v in obj.values():
            cand = _find_longest_list(v, depth + 1)
            if cand is not None and (best is None or (cand[0], cand[1]) > (best[0], best[1])):
                best = cand
    return best


def _find_largest_trimmable_dict(obj: Any) -> dict[str, Any] | None:
    """Find a non-empty sub-dict suitable for key trimming when all lists are empty."""
    preferred_keys = ("different_area", "nodes_by_kind", "counts", "payload", "data", "refs")
    if isinstance(obj, dict):
        for key in preferred_keys:
            sub = obj.get(key)
            if isinstance(sub, dict) and sub:
                return sub
        best: dict[str, Any] | None = None
        for v in obj.values():
            cand = _find_largest_trimmable_dict(v)
            if cand is not None and (best is None or len(cand) > len(best)):
                best = cand
            elif isinstance(v, dict) and v and (best is None or len(v) > len(best)):
                best = v
        return best
    if isinstance(obj, list):
        best = None
        for item in obj:
            cand = _find_largest_trimmable_dict(item)
            if cand is not None and (best is None or len(cand) > len(best)):
                best = cand
        return best
    return None


def _truncate_longest_string(obj: Any) -> bool:
    """Shorten the longest string (> 40 chars) in ``obj`` to shrink JSON safely."""
    target_holder: tuple[Any, Any, int] | None = None

    def _walk(node: Any) -> None:
        nonlocal target_holder
        if isinstance(node, dict):
            for k, v in node.items():
                if k in ("ok", "op", "tier", "code", "id"):
                    continue
                if isinstance(v, str) and len(v) > 40:
                    if target_holder is None or len(v) > target_holder[2]:
                        target_holder = (node, k, len(v))
                else:
                    _walk(v)
        elif isinstance(node, list):
            for idx, v in enumerate(node):
                if isinstance(v, str) and len(v) > 40:
                    if target_holder is None or len(v) > target_holder[2]:
                        target_holder = (node, idx, len(v))
                else:
                    _walk(v)

    _walk(obj)
    if target_holder is None:
        return False
    parent, key, length = target_holder
    new_len = max(16, length // 2)
    parent[key] = parent[key][:new_len] + "..."
    return True


def _trim_relate_dict(rel: dict[str, Any]) -> bool:
    """Pop one item from a ``relate``-shaped dict following priority order."""
    for key in ("layered", "direct"):
        lst = rel.get(key)
        if isinstance(lst, list) and lst:
            lst.pop()
            counts = rel.get("counts")
            if isinstance(counts, dict) and isinstance(counts.get(key), dict):
                total = counts[key].get("total")
                if isinstance(total, int) and not isinstance(total, bool):
                    counts[key]["omitted"] = max(0, total - len(lst))
            return True
    diff = rel.get("different_area")
    if isinstance(diff, dict) and diff:
        last_key = next(reversed(diff))
        del diff[last_key]
        return True
    return False


def _bound_output(data: dict[str, Any], max_chars: int = DEFAULT_MAX_CHARS) -> dict[str, Any]:
    limit = _validate_max_chars(max_chars)
    safe = _to_json_safe(copy.deepcopy(data))
    if not isinstance(safe, dict):
        raise ValueError("Operation result must be a dict")

    if _json_len(safe) <= limit:
        return safe

    trimmed = False
    while _json_len(safe) > limit:
        progressed = False
        if isinstance(safe.get("relate"), dict) and _trim_relate_dict(safe["relate"]):
            progressed = True
        elif ("layered" in safe or "direct" in safe) and _trim_relate_dict(safe):
            progressed = True
        else:
            longest = _find_longest_list(safe)
            if longest is not None:
                longest[2].pop()
                progressed = True
            else:
                sub_dict = _find_largest_trimmable_dict(safe)
                if sub_dict is not None:
                    last_key = next(reversed(sub_dict))
                    del sub_dict[last_key]
                    progressed = True
                elif _truncate_longest_string(safe):
                    progressed = True

        if not progressed:
            break
        trimmed = True
        if not safe.get("truncated"):
            safe["truncated"] = True

    if trimmed:
        safe["truncated"] = True
        while _json_len(safe) > limit:
            if isinstance(safe.get("relate"), dict) and _trim_relate_dict(safe["relate"]):
                continue
            if ("layered" in safe or "direct" in safe) and _trim_relate_dict(safe):
                continue
            longest = _find_longest_list(safe)
            if longest is not None:
                longest[2].pop()
                continue
            sub_dict = _find_largest_trimmable_dict(safe)
            if sub_dict is not None:
                del sub_dict[next(reversed(sub_dict))]
                continue
            if _truncate_longest_string(safe):
                continue
            break

    return safe


def _normalize_actor(actor: Any, *, required: bool = False) -> dict[str, Any] | None:
    if actor is None:
        if required:
            raise ValueError("actor is required")
        return None
    if isinstance(actor, dict):
        return dict(actor)
    if isinstance(actor, str):
        cleaned = actor.strip()
        if not cleaned:
            raise ValueError("actor string must not be empty")
        return {"author": cleaned}
    raise ValueError(f"actor must be a dict, str, or None, got {type(actor).__name__}")


def _host_from_actor(actor: dict[str, Any] | None) -> str:
    if isinstance(actor, dict):
        host = actor.get("host")
        if isinstance(host, str) and host.strip():
            return host.strip()
    return "unknown"


def _normalize_issue_id(issue_id: Any, *, field_name: str = "issue_id (or alias issue)") -> str:
    if not isinstance(issue_id, str) or not issue_id.strip():
        raise ValueError(f"{field_name} must be a non-empty string")
    cleaned = issue_id.strip()
    if cleaned.startswith("issue:"):
        cleaned = cleaned[len("issue:") :].strip()
    if not cleaned:
        raise ValueError(f"{field_name} must be a non-empty string")
    return cleaned


def _redact_anchor_spec(spec: dict[str, Any], redact_terms: list[str]) -> dict[str, Any]:
    """Apply the event writer's string sanitization to anchor identity fields."""
    identity_fields = {"path", "qualname", "test_id", "endpoint", "check_name", "name", "component"}
    return {
        key: pme._sanitize_value(value, redact_terms, depth=0)[0]
        if key in identity_fields and isinstance(value, str)
        else value
        for key, value in spec.items()
    }


def _parse_anchor_spec(
    anchor: Any,
    *,
    allow_component: bool = False,
    redact_terms: list[str] | None = None,
) -> tuple[dict[str, Any], tuple[str, str, str]]:
    """Validate/normalize an anchor spec dict or node-id string.

    Returns the original payload fields and the resolved (optionally redacted) identity.
    """
    if isinstance(anchor, str):
        raw = anchor.strip()
        if not raw:
            raise ValueError("anchor string must not be empty")
        if raw.startswith("sym:"):
            rest = raw[4:]
            if "::" not in rest:
                raise ValueError("Invalid sym anchor string: expected a path and qualname separated by '::'")
            path_part, qual_part = rest.split("::", 1)
            spec: dict[str, Any] = {
                "anchor_kind": "sym",
                "path": path_part.strip(),
                "qualname": qual_part.strip(),
            }
        elif raw.startswith("file:"):
            spec = {"anchor_kind": "file", "path": raw[5:].strip()}
        elif raw.startswith("test:"):
            spec = {"anchor_kind": "test", "test_id": raw[5:].strip()}
        elif raw.startswith("endpoint:"):
            spec = {"anchor_kind": "endpoint", "endpoint": raw[9:].strip()}
        elif raw.startswith("check:"):
            spec = {"anchor_kind": "check", "check_name": raw[6:].strip()}
        elif allow_component and raw.startswith("component:"):
            comp_name = raw[10:].strip()
            if not comp_name:
                raise ValueError("Invalid component anchor string: expected a name")
            spec = {"anchor_kind": "component", "path": comp_name}
        else:
            raise ValueError("Unsupported anchor string format")
    elif isinstance(anchor, dict):
        spec = dict(anchor)
    else:
        raise ValueError(f"anchor must be a dict or anchor-id string, got {type(anchor).__name__}")

    lookup_spec = spec if redact_terms is None else _redact_anchor_spec(spec, redact_terms)
    ak = lookup_spec.get("anchor_kind")
    if allow_component and isinstance(ak, str) and ak.strip() == "component":
        comp_val = lookup_spec.get("name") or lookup_spec.get("path") or lookup_spec.get("component")
        if not isinstance(comp_val, str) or not comp_val.strip():
            raise ValueError("Incomplete component anchor spec")
        comp_clean = comp_val.strip()
        return spec, (f"component:{comp_clean}", "component", comp_clean)

    resolved = pmi._resolve_anchor(lookup_spec)
    if resolved is None:
        raise ValueError("Incomplete or invalid anchor spec")
    return spec, resolved


def declare_area(
    project: str,
    name: str,
    path_globs: list[str] | tuple[str, ...] | str,
    branch: str | None = None,
    worktree: str | None = None,
    deploy_target: str | None = None,
    description: str | None = None,
    actor: dict[str, Any] | str | None = None,
    trust: str = "verified",
    home: str | Path | None = None,
    max_chars: int = DEFAULT_MAX_CHARS,
) -> dict[str, Any]:
    """Declare a project area via an ``area.declared`` event."""
    if not isinstance(name, str) or not name.strip():
        raise ValueError("name must be a non-empty string")
    clean_name = name.strip()

    if isinstance(path_globs, str):
        globs = [path_globs.strip()] if path_globs.strip() else []
    elif isinstance(path_globs, (list, tuple)):
        globs = []
        for g in path_globs:
            if not isinstance(g, str) or not g.strip():
                raise ValueError("each entry in path_globs must be a non-empty string")
            globs.append(g.strip())
    else:
        raise ValueError("path_globs must be a list/tuple of strings or a string")

    norm_actor = _normalize_actor(actor, required=False)
    payload: dict[str, Any] = {
        "name": clean_name,
        "path_globs": globs,
    }
    if branch is not None:
        if not isinstance(branch, str) or not branch.strip():
            raise ValueError("branch must be a non-empty string when provided")
        payload["branch"] = branch.strip()
    if worktree is not None:
        if not isinstance(worktree, str) or not worktree.strip():
            raise ValueError("worktree must be a non-empty string when provided")
        payload["worktree"] = worktree.strip()
    if deploy_target is not None:
        if not isinstance(deploy_target, str) or not deploy_target.strip():
            raise ValueError("deploy_target must be a non-empty string when provided")
        payload["deploy_target"] = deploy_target.strip()
    if description is not None:
        if not isinstance(description, str):
            raise ValueError("description must be a string when provided")
        payload["description"] = description

    refs: dict[str, Any] = {"area": clean_name}
    if "branch" in payload:
        refs["branch"] = payload["branch"]

    writer = pme.get_writer(project, home=home, host=_host_from_actor(norm_actor))
    res = writer.append(
        type="area.declared",
        payload=payload,
        refs=refs,
        actor=norm_actor,
        trust=trust,
    )
    out = {
        **res,
        "type": "area.declared",
        "area": clean_name,
        "node_id": f"area:{clean_name}",
    }
    return _bound_output(out, max_chars=max_chars)


def _resolve_text_alias(text: Any, description: Any) -> str:
    if text is not None and not isinstance(text, str):
        raise ValueError("text must be a string")
    if description is not None and not isinstance(description, str):
        raise ValueError("description must be a string")
    if text is not None and text != "":
        return text
    if description is not None:
        return description
    return "" if text is None else text


def _parse_anchor_list(
    anchors: Any,
    *,
    allow_component: bool = False,
    redact_terms: list[str] | None = None,
) -> list[dict[str, Any]]:
    if anchors is None:
        return []
    if not isinstance(anchors, (list, tuple)):
        raise ValueError("anchors must be a list or tuple of anchor specs")
    parsed: list[dict[str, Any]] = []
    for spec in anchors:
        anchor_payload, _ = _parse_anchor_spec(
            spec,
            allow_component=allow_component,
            redact_terms=redact_terms,
        )
        parsed.append(anchor_payload)
    return parsed


def _append_issue_and_anchors(
    writer: pme.EventWriter,
    *,
    title: str,
    text: str,
    kind: str,
    area: str | None,
    parsed_anchors: list[dict[str, Any]],
    norm_actor: dict[str, Any] | None,
    intake_flag: bool = False,
) -> tuple[str, dict[str, Any], list[dict[str, Any]]]:
    ev_id = pme._generate_event_id()
    issue_id = f"iss-{ev_id}"

    payload: dict[str, Any] = {
        "title": title,
        "text": text,
        "kind": kind,
        "status": "open",
    }
    if intake_flag:
        payload["intake"] = True
    refs: dict[str, Any] = {"issue": issue_id}
    if area is not None:
        payload["area"] = area
        refs["area"] = area

    opened_res = writer.append(
        type="issue.opened",
        payload=payload,
        refs=refs,
        actor=norm_actor,
        trust="machine",
        event_id=ev_id,
    )

    anchor_events: list[dict[str, Any]] = []
    anchor_refs: dict[str, Any] = {"issue": issue_id}
    if area is not None:
        anchor_refs["area"] = area

    for anchor_payload in parsed_anchors:
        a_res = writer.append(
            type="anchor.proposed",
            payload=anchor_payload,
            refs=anchor_refs,
            actor=norm_actor,
            causes=[opened_res["id"]],
            trust="pending",
        )
        anchor_events.append(a_res)

    return issue_id, opened_res, anchor_events


def open_issue(
    project: str,
    title: str,
    text: str = "",
    area: str | None = None,
    kind: str = "issue",
    anchors: list[dict[str, Any] | str] | tuple[dict[str, Any] | str, ...] | None = None,
    actor: dict[str, Any] | str | None = None,
    home: str | Path | None = None,
    max_chars: int = DEFAULT_MAX_CHARS,
    description: str | None = None,
) -> dict[str, Any]:
    """Open an issue, propose optional anchors, and immediately compute ``relate``."""
    if not isinstance(title, str) or not title.strip():
        raise ValueError("title must be a non-empty string")
    resolved_text = _resolve_text_alias(text, description)
    if not isinstance(kind, str) or not kind.strip():
        raise ValueError("kind must be a non-empty string")

    clean_area: str | None = None
    if area is not None:
        if not isinstance(area, str) or not area.strip():
            raise ValueError("area must be a non-empty string when provided")
        clean_area = area.strip()

    parsed_anchors = _parse_anchor_list(anchors, allow_component=False)
    norm_actor = _normalize_actor(actor, required=False)
    writer = pme.get_writer(project, home=home, host=_host_from_actor(norm_actor))

    issue_id, opened_res, anchor_events = _append_issue_and_anchors(
        writer,
        title=title.strip(),
        text=resolved_text,
        kind=kind.strip(),
        area=clean_area,
        parsed_anchors=parsed_anchors,
        norm_actor=norm_actor,
        intake_flag=False,
    )

    limit_chars = _validate_max_chars(max_chars)
    rel = relate(project, issue_id=issue_id, max_chars=limit_chars, home=home)
    out: dict[str, Any] = {
        "issue_id": issue_id,
        "event_id": opened_res["id"],
        "segment": opened_res["segment"],
        "offset_end": opened_res["offset_end"],
        "anchors_proposed": len(anchor_events),
        "relate": rel,
    }
    return _bound_output(out, max_chars=limit_chars)


def _normalize_intake_title(title: str) -> str:
    return " ".join(title.split()).casefold()


def _has_project_store(project_id: str, home: str | Path | None) -> bool:
    if not isinstance(project_id, str) or not pme.project_notes.PROJECT_ID_REGEX.fullmatch(project_id):
        return False
    project_dir = pme._resolve_project_dir(project_id, home=home)
    return (
        bool(pme.list_segments(project_id, home=home))
        or (project_dir / "map_config.json").is_file()
        or (project_dir / "map" / "CURRENT").is_file()
    )


def _resolve_intake_project(
    project: str | None,
    title: str,
    cwd: str | Path | None,
    home: str | Path | None,
) -> tuple[str | None, Any, list[str]]:
    import project_atlas_registry
    import project_atlas_sources
    import project_resolver

    if project is not None and not isinstance(project, (str, Path)):
        raise ValueError("project must be a string or Path when provided")
    if cwd is not None and not isinstance(cwd, (str, Path)):
        raise ValueError("cwd must be a string or Path when provided")

    raw_proj = str(project).strip() if project is not None else ""
    resolved_home = pme._resolve_home(home)
    reg_home = resolved_home / "code-graph" if home is not None else None
    reg_file = project_atlas_registry.registry_path(reg_home)
    registry = project_resolver.load_registry(reg_file)

    cwd_arg = str(cwd) if cwd is not None else (str(Path.cwd()) if not raw_proj else None)
    canonical, reason, canon_candidates = project_resolver.canonical_project(
        raw_proj or None,
        cwd=cwd_arg,
        registry=registry,
    )
    if reason == "ambiguous":
        return None, None, sorted(canon_candidates)

    if canonical is not None and canonical in registry:
        try:
            profile = project_atlas_sources.load_profile(canonical, resolved_home, registry_file=reg_file)
        except ValueError:
            return None, None, sorted(registry.keys())
        resolved_id = profile.project if profile is not None else canonical
        return resolved_id, registry.get(resolved_id) or registry.get(canonical), []

    if raw_proj:
        try:
            profile = project_atlas_sources.load_profile(raw_proj, resolved_home, registry_file=reg_file)
        except ValueError:
            return None, None, sorted(registry.keys())
        if profile is not None:
            return profile.project, registry.get(profile.project), []
        if _has_project_store(raw_proj, home=home):
            return raw_proj, registry.get(raw_proj), []

    query_text = " ".join(part for part in (raw_proj, title.strip()) if part)
    resolution = project_resolver.resolve(query_text, cwd=cwd_arg, registry=registry)
    candidates = list(resolution.ids) if resolution.ids else sorted(registry.keys())
    return None, None, candidates


def _match_named_value(
    candidate: str,
    choices: list[str],
    normalizer: Callable[[str], str] | None = None,
) -> str | None:
    clean = candidate.strip()
    if not clean:
        return None
    for choice in choices:
        if choice == clean:
            return choice
    folded = clean.casefold()
    ci_matches = [choice for choice in choices if choice.casefold() == folded]
    if len(ci_matches) == 1:
        return ci_matches[0]
    if normalizer is not None:
        norm = normalizer(clean)
        if norm:
            norm_matches = [choice for choice in choices if normalizer(choice) == norm]
            if len(norm_matches) == 1:
                return norm_matches[0]
    return None


def _collect_project_areas_and_workstreams(
    project: str,
    entry: Any,
    home: str | Path | None,
) -> tuple[list[str], list[dict[str, Any]]]:
    areas: list[str] = []
    seen_areas: set[str] = set()
    workstreams: list[dict[str, Any]] = []

    def _add_area(val: Any) -> None:
        if isinstance(val, str):
            cleaned = val.strip()
            if cleaned and cleaned != "_unassigned" and cleaned not in seen_areas:
                seen_areas.add(cleaned)
                areas.append(cleaned)

    atlas = getattr(entry, "atlas", None) if entry is not None else None
    if isinstance(atlas, dict):
        for stream in atlas.get("workstreams") or []:
            if not isinstance(stream, dict):
                continue
            workstreams.append(stream)
            stream_areas = stream.get("areas") or []
            for a in stream_areas:
                _add_area(a)
            if not stream_areas:
                _add_area(stream.get("id"))
        for src in atlas.get("sources") or []:
            if isinstance(src, dict):
                _add_area(src.get("area"))

    project_dir = pme._resolve_project_dir(project, home=home)
    cfg_path = project_dir / "map_config.json"
    if cfg_path.is_file():
        try:
            cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            cfg = {}
        if isinstance(cfg, dict):
            for item in cfg.get("areas") or []:
                if isinstance(item, dict):
                    _add_area(item.get("name"))
            topic_areas = cfg.get("topic_areas")
            if isinstance(topic_areas, dict):
                for val in topic_areas.values():
                    _add_area(val)

    has_store = bool(pme.list_segments(project, home=home)) or (
        pmi._read_current_generation(pmi._map_dir(project, home)) is not None
    )
    if has_store:
        conn = pmi.open_projection(project, home=home, catch_up=True)
        try:
            rows = conn.execute(
                "SELECT area, label FROM nodes WHERE kind = 'area' AND id != 'area:_unassigned'"
            ).fetchall()
            for r in rows:
                _add_area(r["area"] or r["label"])
        finally:
            conn.close()

    return areas, workstreams


def _resolve_intake_area(
    project: str,
    area: str | None,
    workstream: str | None,
    entry: Any,
    home: str | Path | None,
) -> str:
    import project_resolver

    if area is not None and not isinstance(area, str):
        raise ValueError("area must be a string when provided")
    if workstream is not None and not isinstance(workstream, str):
        raise ValueError("workstream must be a string when provided")

    clean_area = area.strip() if isinstance(area, str) and area.strip() else None
    clean_ws = workstream.strip() if isinstance(workstream, str) and workstream.strip() else None
    if clean_area is None and clean_ws is None:
        return "_unassigned"

    declared_areas, workstreams = _collect_project_areas_and_workstreams(project, entry, home)

    if clean_ws is not None:
        matched_ws: dict[str, Any] | None = None
        for stream in workstreams:
            if stream.get("id") == clean_ws or stream.get("label") == clean_ws:
                matched_ws = stream
                break
        if matched_ws is None:
            ws_fold = clean_ws.casefold()
            matches = [
                stream
                for stream in workstreams
                if (isinstance(stream.get("id"), str) and stream["id"].casefold() == ws_fold)
                or (isinstance(stream.get("label"), str) and stream["label"].casefold() == ws_fold)
            ]
            if len(matches) == 1:
                matched_ws = matches[0]
        if matched_ws is None:
            return "_unassigned"

        ws_areas = [
            a.strip()
            for a in (matched_ws.get("areas") or [])
            if isinstance(a, str) and a.strip() and a.strip() != "_unassigned"
        ]
        ws_id = matched_ws.get("id")
        if clean_area is not None:
            allowed = ws_areas if ws_areas else ([ws_id] if isinstance(ws_id, str) and ws_id else []) + declared_areas
            resolved = _match_named_value(clean_area, allowed, project_resolver.normalize_name)
            return resolved if resolved is not None else "_unassigned"
        if isinstance(ws_id, str) and ws_id in ws_areas:
            return ws_id
        if ws_areas:
            return ws_areas[0]
        if isinstance(ws_id, str) and ws_id.strip():
            return ws_id.strip()
        return "_unassigned"

    assert clean_area is not None
    resolved = _match_named_value(clean_area, declared_areas, project_resolver.normalize_name)
    return resolved if resolved is not None else "_unassigned"


def _find_recent_intake_duplicate(
    project: str,
    kind: str,
    title: str,
    redact_terms: list[str],
    home: str | Path | None,
) -> str | None:
    has_store = bool(pme.list_segments(project, home=home)) or (
        pmi._read_current_generation(pmi._map_dir(project, home)) is not None
    )
    if not has_store:
        return None

    clean_title, _ = pme._sanitize_value(title.strip(), redact_terms, depth=0)
    targets = {_normalize_intake_title(title)}
    if isinstance(clean_title, str) and clean_title.strip():
        targets.add(_normalize_intake_title(clean_title))

    now = datetime.now(timezone.utc)
    conn = pmi.open_projection(project, home=home, catch_up=True)
    try:
        rows = conn.execute(
            "SELECT id, ts, issue, json FROM events WHERE type = 'issue.opened' ORDER BY ts DESC, rowid DESC"
        ).fetchall()
    finally:
        conn.close()

    for row in rows:
        ts_str = row["ts"]
        if not isinstance(ts_str, str) or not ts_str.endswith("Z"):
            continue
        try:
            ev_dt = datetime.fromisoformat(ts_str[:-1] + "+00:00")
        except ValueError:
            continue
        age = now - ev_dt
        if age < timedelta(0) or age > _INTAKE_DEDUP_WINDOW:
            continue
        try:
            ev_obj = json.loads(row["json"]) if row["json"] else {}
        except json.JSONDecodeError:
            continue
        if not isinstance(ev_obj, dict):
            continue
        payload = ev_obj.get("payload") or {}
        if not isinstance(payload, dict):
            continue
        ev_kind = str(payload.get("kind") or "issue").strip()
        if ev_kind != kind:
            continue
        ev_title = payload.get("title")
        if not isinstance(ev_title, str):
            continue
        if _normalize_intake_title(ev_title) in targets:
            refs = ev_obj.get("refs") or {}
            issue_id = row["issue"] or (refs.get("issue") if isinstance(refs, dict) else None) or row["id"]
            return str(issue_id)
    return None


def intake(
    project: str | None = None,
    title: str = "",
    text: str = "",
    description: str | None = None,
    kind: str = "issue",
    area: str | None = None,
    workstream: str | None = None,
    anchors: list[dict[str, Any] | str] | tuple[dict[str, Any] | str, ...] | None = None,
    actor: dict[str, Any] | str | None = None,
    limit: int = 10,
    home: str | Path | None = None,
    max_chars: int = DEFAULT_MAX_CHARS,
    cwd: str | Path | None = None,
) -> dict[str, Any]:
    """Intake an issue/idea/project with project/area resolution, 24h idempotency, and ``relate``."""
    if not isinstance(title, str) or not title.strip():
        raise ValueError("title must be a non-empty string")
    resolved_text = _resolve_text_alias(text, description)
    if not isinstance(kind, str) or kind.strip() not in _INTAKE_KINDS:
        raise ValueError(f"kind must be one of {sorted(_INTAKE_KINDS)}")
    clean_kind = kind.strip()
    lim = _validate_non_negative_int(limit, "limit")
    limit_chars = _validate_max_chars(max_chars)
    norm_actor = _normalize_actor(actor, required=False)

    if area is not None and not isinstance(area, str):
        raise ValueError("area must be a string when provided")
    if workstream is not None and not isinstance(workstream, str):
        raise ValueError("workstream must be a string when provided")

    redact_terms = pme._load_redact_terms_for_home(home) if anchors else []
    parsed_anchors = _parse_anchor_list(anchors, allow_component=False, redact_terms=redact_terms)

    resolved_project, registry_entry, candidates = _resolve_intake_project(
        project,
        title,
        cwd=cwd,
        home=home,
    )
    if resolved_project is None:
        return _bound_output(
            {
                "status": "needs_project",
                "candidates": candidates,
            },
            max_chars=limit_chars,
        )

    dup_terms = redact_terms if anchors else pme._load_redact_terms_for_home(home)
    existing_issue_id = _find_recent_intake_duplicate(
        resolved_project,
        clean_kind,
        title,
        dup_terms,
        home=home,
    )
    if existing_issue_id is not None:
        rel = relate(resolved_project, issue_id=existing_issue_id, limit=lim, max_chars=limit_chars, home=home)
        dup_out: dict[str, Any] = {
            "status": "duplicate",
            "project": resolved_project,
            "kind": clean_kind,
            "area": rel.get("area"),
            "issue_id": existing_issue_id,
            "duplicate_of": existing_issue_id,
            "tier": rel["tier"],
            "direct": rel["direct"],
            "layered": rel["layered"],
            "different_area": rel["different_area"],
            "counts": rel["counts"],
        }
        if "reason" in rel:
            dup_out["reason"] = rel["reason"]
        if rel.get("truncated"):
            dup_out["truncated"] = True
        return _bound_output(dup_out, max_chars=limit_chars)

    resolved_area = _resolve_intake_area(resolved_project, area, workstream, registry_entry, home=home)
    writer = pme.get_writer(resolved_project, home=home, host=_host_from_actor(norm_actor))
    issue_id, opened_res, anchor_events = _append_issue_and_anchors(
        writer,
        title=title.strip(),
        text=resolved_text,
        kind=clean_kind,
        area=resolved_area,
        parsed_anchors=parsed_anchors,
        norm_actor=norm_actor,
        intake_flag=True,
    )

    rel = relate(resolved_project, issue_id=issue_id, limit=lim, max_chars=limit_chars, home=home)
    out: dict[str, Any] = {
        "status": "recorded",
        "project": resolved_project,
        "kind": clean_kind,
        "area": resolved_area,
        "issue_id": issue_id,
        "event_id": opened_res["id"],
        "anchors_proposed": len(anchor_events),
        "tier": rel["tier"],
        "direct": rel["direct"],
        "layered": rel["layered"],
        "different_area": rel["different_area"],
        "counts": rel["counts"],
    }
    if "reason" in rel:
        out["reason"] = rel["reason"]
    if rel.get("truncated"):
        out["truncated"] = True
    return _bound_output(out, max_chars=limit_chars)


def record(
    project: str,
    type: str,
    payload: dict[str, Any],
    refs: dict[str, Any] | None = None,
    actor: dict[str, Any] | None = None,
    causes: list[str] | tuple[str, ...] | None = None,
    trust: str = "machine",
    event_id: str | None = None,
    ts: Any = None,
    home: str | Path | None = None,
    max_chars: int = DEFAULT_MAX_CHARS,
) -> dict[str, Any]:
    """Validated passthrough to ``EventWriter.append``."""
    if actor is not None and not isinstance(actor, dict):
        raise ValueError("actor must be a dict or None")
    writer = pme.get_writer(project, home=home, host=_host_from_actor(actor))
    res = writer.append(
        type=type,
        payload=payload,
        refs=refs,
        actor=actor,
        causes=causes,
        trust=trust,
        event_id=event_id,
        ts=ts,
    )
    return _bound_output(res, max_chars=max_chars)


def verify_anchor(
    project: str,
    issue_id: str,
    anchor: dict[str, Any] | str,
    actor: dict[str, Any] | str,
    home: str | Path | None = None,
    max_chars: int = DEFAULT_MAX_CHARS,
) -> dict[str, Any]:
    """Write an ``anchor.verified`` event with ``trust='verified'``."""
    clean_issue_id = _normalize_issue_id(issue_id)
    norm_actor = _normalize_actor(actor, required=True)
    anchor_payload, (anchor_node_id, _, _) = _parse_anchor_spec(
        anchor, redact_terms=pme._load_redact_terms_for_home(home)
    )

    writer = pme.get_writer(project, home=home, host=_host_from_actor(norm_actor))
    res = writer.append(
        type="anchor.verified",
        payload=anchor_payload,
        refs={"issue": clean_issue_id},
        actor=norm_actor,
        trust="verified",
    )
    out = {
        **res,
        "type": "anchor.verified",
        "issue_id": clean_issue_id,
        "anchor_id": anchor_node_id,
    }
    return _bound_output(out, max_chars=max_chars)


def _compute_p98(sorted_values: list[int]) -> float:
    n = len(sorted_values)
    if n == 0:
        return 0.0
    if n == 1:
        return float(sorted_values[0])
    pos = _HUB_PERCENTILE * (n - 1)
    lo = int(pos)
    hi = min(n - 1, lo + 1)
    frac = pos - lo
    return sorted_values[lo] + frac * (sorted_values[hi] - sorted_values[lo])


def _edge_confirmed(trust: str) -> bool:
    return trust in ("verified", "machine")


def _build_relate_item(
    node: dict[str, Any],
    tier: str,
    confirmed: bool,
    path: list[list[str]],
    path_event_ids: list[list[str]],
) -> dict[str, Any]:
    return {
        "id": node["id"],
        "label": node["label"],
        "kind": node["kind"],
        "area": node["area"],
        "tier": tier,
        "trust": "confirmed" if confirmed else "pending",
        "last_ts": node["last_ts"],
        "path": path,
        "path_event_ids": path_event_ids,
    }


def _load_graph(conn: sqlite3.Connection) -> tuple[dict[str, dict[str, Any]], dict[str, list[dict[str, Any]]]]:
    nodes: dict[str, dict[str, Any]] = {}
    for row in conn.execute(
        "SELECT id, kind, label, area, status, trust, first_ts, last_ts FROM nodes"
    ).fetchall():
        nodes[str(row["id"])] = {
            "id": str(row["id"]),
            "kind": str(row["kind"]),
            "label": row["label"],
            "area": row["area"],
            "status": row["status"],
            "trust": str(row["trust"]),
            "first_ts": str(row["first_ts"]),
            "last_ts": str(row["last_ts"]),
        }

    edge_ev_map = pmi.edge_event_ids(conn)
    adj: dict[str, list[dict[str, Any]]] = {nid: [] for nid in nodes}
    for row in conn.execute(
        "SELECT src, dst, kind, trust, event_id, ts FROM edges ORDER BY ts DESC, rowid DESC"
    ).fetchall():
        src = str(row["src"])
        dst = str(row["dst"])
        kind = str(row["kind"])
        ev_id = str(row["event_id"])
        ev_ids = list(edge_ev_map.get((src, dst, kind), ()))
        if not ev_ids and ev_id:
            ev_ids = [ev_id]
        edge = {
            "src": src,
            "dst": dst,
            "kind": kind,
            "trust": str(row["trust"]),
            "event_id": ev_id,
            "event_ids": ev_ids,
            "ts": str(row["ts"]),
        }
        adj.setdefault(edge["src"], []).append(edge)
        adj.setdefault(edge["dst"], []).append(edge)

    return nodes, adj


def _infer_target_area(
    target_node_id: str | None,
    nodes: dict[str, dict[str, Any]],
    adj: dict[str, list[dict[str, Any]]],
    explicit_area: str | None,
) -> str | None:
    if explicit_area is not None:
        if not isinstance(explicit_area, str) or not explicit_area.strip():
            raise ValueError("area must be a non-empty string when provided")
        return explicit_area.strip()
    if target_node_id is None:
        return None
    node = nodes.get(target_node_id)
    if node is not None and isinstance(node.get("area"), str) and node["area"].strip():
        return node["area"].strip()
    for edge in adj.get(target_node_id, []):
        if edge["kind"] == "in_area":
            other = edge["dst"] if edge["src"] == target_node_id else edge["src"]
            if other.startswith("area:"):
                return other[5:]
    return None


def _compute_different_area_counts(
    target_area: str,
    nodes: dict[str, dict[str, Any]],
    adj: dict[str, list[dict[str, Any]]],
) -> dict[str, dict[str, int]]:
    counts: dict[str, dict[str, int]] = {}

    def _ensure_area(name: str) -> dict[str, int]:
        return counts.setdefault(name, {"issues": 0, "attempts": 0})

    issue_area: dict[str, str] = {}
    for nid, node in nodes.items():
        if node["kind"] == "area":
            a_name = (node.get("area") or node.get("label") or nid[5:]).strip()
            if a_name and a_name != target_area:
                _ensure_area(a_name)
        elif node["kind"] == "issue":
            a_val = node.get("area")
            if not isinstance(a_val, str) or not a_val.strip():
                for edge in adj.get(nid, []):
                    if edge["kind"] == "in_area":
                        other = edge["dst"] if edge["src"] == nid else edge["src"]
                        if other.startswith("area:"):
                            a_val = other[5:]
                            break
            if isinstance(a_val, str) and a_val.strip():
                clean_a = a_val.strip()
                issue_area[nid] = clean_a
                if clean_a != target_area:
                    _ensure_area(clean_a)["issues"] += 1

    for nid, node in nodes.items():
        if node["kind"] != "attempt":
            continue
        a_val = node.get("area")
        clean_a = a_val.strip() if isinstance(a_val, str) and a_val.strip() else None
        if clean_a is None:
            for edge in adj.get(nid, []):
                if edge["kind"] == "for":
                    other = edge["dst"] if edge["src"] == nid else edge["src"]
                    if other in issue_area:
                        clean_a = issue_area[other]
                        break
        if clean_a is not None and clean_a != target_area:
            _ensure_area(clean_a)["attempts"] += 1

    return {k: counts[k] for k in sorted(counts)}


def _sort_relate_items(items: list[dict[str, Any]], limit: int) -> list[dict[str, Any]]:
    def _sort_key(item: dict[str, Any]) -> tuple[int, str, str]:
        trust_rank = 0 if item["trust"] == "confirmed" else 1
        # Negate timestamp ordering via a secondary pass or sort reverse on last_ts.
        return (trust_rank, item["last_ts"] or "", item["id"])

    # Python's Timsort is stable: sort by id asc, then last_ts desc, then trust rank asc.
    ordered = sorted(items, key=lambda x: x["id"])
    ordered.sort(key=lambda x: x["last_ts"] or "", reverse=True)
    ordered.sort(key=lambda x: 0 if x["trust"] == "confirmed" else 1)
    return ordered[:limit]


def relate(
    project: str,
    issue_id: str | None = None,
    anchors: list[dict[str, Any] | str] | tuple[dict[str, Any] | str, ...] | None = None,
    area: str | None = None,
    limit: int = 10,
    max_chars: int = DEFAULT_MAX_CHARS,
    home: str | Path | None = None,
) -> dict[str, Any]:
    """Compute deterministic ``direct``, ``layered``, ``different_area``, or ``unknown`` relations."""
    pme.project_notes.validate_project_id(project)
    lim = _validate_non_negative_int(limit, "limit")
    limit_chars = _validate_max_chars(max_chars)

    clean_issue_id: str | None = None
    target_node_id: str | None = None
    if issue_id is not None:
        clean_issue_id = _normalize_issue_id(issue_id)
        target_node_id = f"issue:{clean_issue_id}"

    virtual_anchors: list[tuple[str, str, str, str]] = []
    if anchors is not None:
        if not isinstance(anchors, (list, tuple)):
            raise ValueError("anchors must be a list or tuple of anchor specs")
        redact_terms = pme._load_redact_terms_for_home(home) if anchors else []
        for spec in anchors:
            spec_dict, (anchor_id, anchor_kind, _) = _parse_anchor_spec(
                spec, allow_component=True, redact_terms=redact_terms
            )
            spec_trust = spec_dict.get("trust")
            v_trust = spec_trust if spec_trust in pme.TRUST_LEVELS else "machine"
            virtual_anchors.append((anchor_id, anchor_kind, "touches", v_trust))

    has_existing_store = bool(pme.list_segments(project, home=home)) or (
        pmi._read_current_generation(pmi._map_dir(project, home)) is not None
    )

    def _empty_counts() -> dict[str, dict[str, int]]:
        return {
            "direct": {"total": 0, "omitted": 0},
            "layered": {"total": 0, "omitted": 0},
        }

    if target_node_id is None and not has_existing_store:
        target_area = _infer_target_area(None, {}, {}, area)
        if not virtual_anchors and target_area is None:
            return _bound_output(
                {
                    "project": project,
                    "issue_id": None,
                    "area": None,
                    "tier": "unknown",
                    "reason": "Target has no anchors, no edges, and no area.",
                    "direct": [],
                    "layered": [],
                    "different_area": {},
                    "counts": _empty_counts(),
                },
                max_chars=limit_chars,
            )
        return _bound_output(
            {
                "project": project,
                "issue_id": None,
                "area": target_area,
                "tier": "none",
                "direct": [],
                "layered": [],
                "different_area": {},
                "counts": _empty_counts(),
            },
            max_chars=limit_chars,
        )

    conn = pmi.open_projection(project, home=home, catch_up=True)
    try:
        nodes, adj = _load_graph(conn)
    finally:
        conn.close()

    if target_node_id is not None and target_node_id not in nodes:
        raise NotFoundError(f"Issue not found: {clean_issue_id}")

    target_area = _infer_target_area(target_node_id, nodes, adj, area)

    target_edges: list[dict[str, Any]] = []
    virtual_src = target_node_id or "target"
    if target_node_id is not None:
        target_edges.extend(adj.get(target_node_id, []))
    for anchor_id, _, v_kind, v_trust in virtual_anchors:
        if anchor_id in nodes:
            target_edges.append(
                {
                    "src": virtual_src,
                    "dst": anchor_id,
                    "kind": v_kind,
                    "trust": v_trust,
                    "event_id": "",
                    "event_ids": [],
                    "ts": "",
                }
            )

    has_anchors = bool(virtual_anchors) or any(
        (
            nodes.get(e["dst"] if e["src"] == virtual_src else e["src"], {}).get("kind")
            in _ALL_ANCHOR_KINDS
        )
        for e in target_edges
    )
    has_edges = bool(target_edges)

    if not has_anchors and not has_edges and target_area is None:
        return _bound_output(
            {
                "project": project,
                "issue_id": clean_issue_id,
                "area": None,
                "tier": "unknown",
                "reason": "Target has no anchors, no edges, and no area.",
                "direct": [],
                "layered": [],
                "different_area": {},
                "counts": _empty_counts(),
            },
            max_chars=limit_chars,
        )

    # Compute degrees and hub threshold across the projected graph.
    degrees = sorted(len(adj.get(nid, [])) for nid in nodes)
    hub_threshold = max(_HUB_MIN_DEGREE, _compute_p98(degrees))
    hubs = {nid for nid in nodes if len(adj.get(nid, [])) > hub_threshold}

    direct_candidates: dict[str, tuple[bool, int, list[list[str]], list[list[str]]]] = {}
    layered_candidates: dict[str, tuple[bool, int, list[list[str]], list[list[str]]]] = {}

    def _record_candidate(
        bucket: dict[str, tuple[bool, int, list[list[str]], list[list[str]]]],
        nid: str,
        confirmed: bool,
        path: list[list[str]],
        path_event_ids: list[list[str]],
    ) -> None:
        cand = (confirmed, -len(path), path, path_event_ids)
        prev = bucket.get(nid)
        if prev is None:
            bucket[nid] = cand
            return
        prev_rank = (1 if prev[0] else 0, prev[1])
        new_rank = (1 if cand[0] else 0, cand[1])
        if new_rank > prev_rank:
            bucket[nid] = cand

    for e1 in target_edges:
        n1 = e1["dst"] if e1["src"] == virtual_src else e1["src"]
        if n1 == target_node_id or n1 in hubs:
            continue
        node1 = nodes.get(n1)
        if node1 is None:
            continue
        kind1 = node1["kind"]
        if kind1 in _EXCLUDED_INTERMEDIATE_KINDS:
            continue

        e1_confirmed = _edge_confirmed(e1["trust"])
        p1 = [e1["src"], e1["kind"], e1["dst"]]
        e1_ev_ids = list(e1.get("event_ids") or ())

        # Direct 1-edge entity neighbor.
        if kind1 in _ENTITY_KINDS:
            _record_candidate(direct_candidates, n1, e1_confirmed, [p1], [e1_ev_ids])

        # Expand 2nd hop from non-hub, non-branch/area intermediate n1.
        for e2 in adj.get(n1, []):
            n2 = e2["dst"] if e2["src"] == n1 else e2["src"]
            if n2 == target_node_id or n2 == n1 or n2 in hubs:
                continue
            node2 = nodes.get(n2)
            if node2 is None or node2["kind"] not in _ENTITY_KINDS:
                continue

            p2 = [e2["src"], e2["kind"], e2["dst"]]
            e2_ev_ids = list(e2.get("event_ids") or ())
            e2_confirmed = _edge_confirmed(e2["trust"])
            both_confirmed = e1_confirmed and e2_confirmed

            if kind1 in _ALL_ANCHOR_KINDS:
                _record_candidate(direct_candidates, n2, both_confirmed, [p1, p2], [e1_ev_ids, e2_ev_ids])
            else:
                # LAYERED never crosses a pending edge past the first hop.
                if e2["trust"] == "pending":
                    continue
                _record_candidate(layered_candidates, n2, both_confirmed, [p1, p2], [e1_ev_ids, e2_ev_ids])

    all_direct_items = [
        _build_relate_item(nodes[nid], "direct", conf, path, path_event_ids)
        for nid, (conf, _, path, path_event_ids) in direct_candidates.items()
    ]
    all_layered_items = [
        _build_relate_item(nodes[nid], "layered", conf, path, path_event_ids)
        for nid, (conf, _, path, path_event_ids) in layered_candidates.items()
        if nid not in direct_candidates
    ]
    direct_items = _sort_relate_items(all_direct_items, limit=lim)
    layered_items = _sort_relate_items(all_layered_items, limit=lim)

    counts = {
        "direct": {
            "total": len(all_direct_items),
            "omitted": max(0, len(all_direct_items) - len(direct_items)),
        },
        "layered": {
            "total": len(all_layered_items),
            "omitted": max(0, len(all_layered_items) - len(layered_items)),
        },
    }

    different_area = (
        _compute_different_area_counts(target_area, nodes, adj)
        if target_area is not None
        else {}
    )

    if direct_items:
        tier = "direct"
    elif layered_items:
        tier = "layered"
    elif different_area:
        tier = "different_area"
    else:
        tier = "none"

    result: dict[str, Any] = {
        "project": project,
        "issue_id": clean_issue_id,
        "area": target_area,
        "tier": tier,
        "direct": direct_items,
        "layered": layered_items,
        "different_area": different_area,
        "counts": counts,
    }
    return _bound_output(result, max_chars=limit_chars)


def timeline(
    project: str,
    issue: str | None = None,
    area: str | None = None,
    limit: int = 30,
    max_chars: int = DEFAULT_MAX_CHARS,
    home: str | Path | None = None,
) -> dict[str, Any]:
    """Return bounded newest-first event timeline for ``project``."""
    lim = _validate_non_negative_int(limit, "limit")
    limit_chars = _validate_max_chars(max_chars)
    events = pmi.timeline(project, issue=issue, area=area, limit=lim, home=home, catch_up=True)
    out = {
        "project": project,
        "issue": issue,
        "area": area,
        "count": len(events),
        "events": events,
    }
    return _bound_output(out, max_chars=limit_chars)


def health(
    project: str,
    home: str | Path | None = None,
    max_chars: int = DEFAULT_MAX_CHARS,
) -> dict[str, Any]:
    """Return projection health metrics for ``project``."""
    limit_chars = _validate_max_chars(max_chars)
    res = pmi.health(project, home=home, catch_up=True)
    return _bound_output(res, max_chars=limit_chars)


def import_history(
    project: str,
    config: str | Path | dict[str, Any] | None = None,
    sources: list[str] | tuple[str, ...] | None = None,
    home: str | Path | None = None,
    max_chars: int = DEFAULT_MAX_CHARS,
) -> dict[str, Any]:
    """Import project history via ``project_map_import`` and run ``catch_up``."""
    limit_chars = _validate_max_chars(max_chars)
    project_dir = pme._resolve_project_dir(project, home=home)

    if config is None:
        default_cfg = project_dir / "map_config.json"
        cfg_input: Any = default_cfg if default_cfg.is_file() else {}
    elif isinstance(config, dict):
        cfg_input = config
    elif isinstance(config, (str, Path)):
        cfg_path = Path(config)
        if not cfg_path.is_file():
            raise FileNotFoundError(f"map config not found: {cfg_path}")
        cfg_input = cfg_path
    else:
        raise ValueError("config must be a file path, dict, or None")

    import project_map_import  # lazy sibling import

    loaded_cfg = project_map_import.load_config(cfg_input)
    imp_res = project_map_import.run_import(project, loaded_cfg, home=home, sources=sources)
    catch_res = pmi.catch_up(project, home=home)
    health_res = pmi.health(project, home=home, catch_up=False)

    out = {
        "project": project,
        "counts": imp_res,
        "catch_up": catch_res,
        "health": health_res,
    }
    return _bound_output(out, max_chars=limit_chars)


def _read_map_config_json(project_dir: Path) -> dict[str, Any]:
    cfg_path = project_dir / "map_config.json"
    if not cfg_path.is_file():
        return {}
    raw = cfg_path.read_text(encoding="utf-8")
    parsed = json.loads(raw)
    if not isinstance(parsed, dict):
        raise ValueError(f"map_config.json must be a JSON object: {cfg_path}")
    return parsed


def export(
    project: str,
    out_path: str | Path | None = None,
    mode: str = "local",
    title: str | None = None,
    home: str | Path | None = None,
    max_chars: int = DEFAULT_MAX_CHARS,
) -> dict[str, Any]:
    """Export project map HTML viewer via ``project_map_export.write_viewer``."""
    if not isinstance(mode, str) or not mode.strip():
        raise ValueError("mode must be a non-empty string")
    clean_mode = mode.strip()
    limit_chars = _validate_max_chars(max_chars)

    project_dir = pme._resolve_project_dir(project, home=home)
    resolved_out = (
        project_dir / "map" / f"viewer-{clean_mode}.html"
        if out_path is None
        else Path(out_path)
    )

    cfg = _read_map_config_json(project_dir)
    demo_aliases = cfg.get("demo_aliases") if isinstance(cfg.get("demo_aliases"), dict) else {}
    hide_terms = cfg.get("hide_terms") if isinstance(cfg.get("hide_terms"), list) else []

    import project_map_export  # lazy sibling import

    res = project_map_export.write_viewer(
        project,
        resolved_out,
        mode=clean_mode,
        title=title,
        home=home,
        demo_aliases=demo_aliases,
        hide_terms=hide_terms,
    )
    if not isinstance(res, dict):
        res = {"result": res}
    return _bound_output(res, max_chars=limit_chars)


def brief(
    project: str,
    max_chars: int = 2000,
    home: str | Path | None = None,
) -> dict[str, Any]:
    """Return a compact, budgeted, allowlisted project summary with pending labels and evidence IDs."""
    import project_atlas_memory as atlas_memory  # lazy sibling import

    return atlas_memory.build_brief(project, max_chars=max_chars, home=home)


def _resolve_search_query(query: Any, text: Any) -> str:
    if query is None and text is None:
        raise ValueError("search requires 'query' (or alias 'text')")
    if query is not None and not isinstance(query, str):
        raise ValueError("query (or alias text) must be a string")
    if text is not None and not isinstance(text, str):
        raise ValueError("text (alias of query) must be a string")
    resolved = query if (query is not None and query.strip()) else (text if text is not None else query)
    if not isinstance(resolved, str) or not resolved.strip():
        raise ValueError("search requires a non-empty 'query' (or alias 'text')")
    return resolved


_SEARCH_WORD_RE = re.compile(r"\w+(?:[.\-]\w+)*")
_SEARCH_SUBWORD_SPLIT_RE = re.compile(r"[.\-_]+")
_SEARCH_STOPWORDS = frozenset({"a", "an", "the", "of", "for", "to", "in", "on", "and", "or", "is"})
# Initials that are everyday words ("order fill" -> "of") must not count as an abbreviation match.
_COMMON_TWO_LETTER_WORDS = _SEARCH_STOPWORDS | frozenset(
    "am an as at be by do go he hi if in is it me my no of ok on or so to up us we".split()
)
_NO_MATCH_HINT ="no match; try one distinctive word"


def _search_words(text: str) -> list[str]:
    """Casefolded words of ``text``; letters, digits and ``_ . -`` stay inside a word."""
    return [w.casefold() for w in _SEARCH_WORD_RE.findall(text or "")]


def _search_query_words(query: str) -> list[str]:
    """Distinct query words in order, without one-character words and stopwords."""
    seen: set[str] = set()
    out: list[str] = []
    for word in _search_words(query):
        if len(word) < 2 or word in _SEARCH_STOPWORDS or word in seen:
            continue
        seen.add(word)
        out.append(word)
    return out


class _SearchText:
    """Word set of one node's searchable text (label plus stored text)."""

    def __init__(self, text: str) -> None:
        words: list[str] = []
        seen: set[str] = set()
        for word in _search_words(text):
            parts = [word]
            if any(ch in word for ch in ".-_"):
                parts.extend(p for p in _SEARCH_SUBWORD_SPLIT_RE.split(word) if p)
            for part in parts:
                if part not in seen:
                    seen.add(part)
                    words.append(part)
        self.words = seen
        self._ordered = words
        self._blob = " ".join(words)

    def has_word(self, word: str) -> bool:
        """Whole word or word prefix (the prefix rule the full-text index uses)."""
        if word in self.words:
            return True
        if word not in self._blob:
            return False
        return any(w.startswith(word) for w in self._ordered)


def _matched_word_indices(words: list[str], text: _SearchText) -> set[int]:
    """Indices of query words found in ``text``.

    An adjacent pair also matches through its joined form ("hugging face" -> "huggingface",
    prefix rule) or its initials as a whole word ("hf"); either counts for both words.
    """
    hit = {i for i, w in enumerate(words) if text.has_word(w)}
    for i in range(len(words) - 1):
        a, b = words[i], words[i + 1]
        initials = a[0] + b[0]
        if text.has_word(a + b) or (initials not in _COMMON_TWO_LETTER_WORDS and initials in text.words):
            hit.update((i, i + 1))
    return hit


def _word_tier_nodes(
    project: str,
    words: list[str],
    exclude_ids: set[str],
    room: int,
    home: str | Path | None,
    claim_map: dict[str, dict[str, Any]],
) -> list[tuple[str, dict[str, Any]]]:
    """Ranked ``(tier, node)`` pairs matching all or some of ``words``, at most ``room``."""
    n_words = len(words)
    min_some = 2 if n_words >= 3 else 1
    all_hits: list[tuple[int, dict[str, Any]]] = []
    some_hits: list[tuple[int, int, dict[str, Any]]] = []
    conn = pmi.open_projection(project, home=home, catch_up=False)
    try:
        rows = conn.execute(
            "SELECT id, kind, label, area, status, trust, first_ts, last_ts, data "
            "FROM nodes ORDER BY last_ts DESC, rowid DESC"
        ).fetchall()
        for order, row in enumerate(rows):
            if row["id"] in exclude_ids:
                continue
            node = pmi._row_to_node_dict(row)
            parts = [str(node.get("label") or ""), pmi._extract_searchable_text(node["data"])]
            clm = claim_map.get(str(node["id"])) if node.get("kind") == "claim" else None
            if clm:
                parts.extend(str(clm.get(k) or "") for k in ("subject", "evidence", "reason"))
            matched = len(_matched_word_indices(words, _SearchText(" ".join(parts))))
            if matched == n_words:
                all_hits.append((order, node))
            elif matched >= min_some:
                some_hits.append((-matched, order, node))
        some_hits.sort(key=lambda t: (t[0], t[1]))
        picked: list[tuple[str, dict[str, Any]]] = [("all_words", n) for _, n in all_hits]
        picked.extend(("some_words", n) for _, _, n in some_hits)
        picked = picked[:room]

        if picked and pmi._has_table(conn, "node_events"):
            ids = [n["id"] for _, n in picked]
            marks = ",".join("?" for _ in ids)
            ev_by_node: dict[str, list[str]] = {}
            for r in conn.execute(
                f"""
                SELECT ne.node_id, ne.event_id
                  FROM node_events ne
                  LEFT JOIN events e ON e.id = ne.event_id
                 WHERE ne.node_id IN ({marks})
                 ORDER BY COALESCE(e.ts, ''), COALESCE(e.rowid, ne.rowid), ne.rowid
                """,
                ids,
            ).fetchall():
                lst = ev_by_node.setdefault(str(r["node_id"]), [])
                if str(r["event_id"]) and str(r["event_id"]) not in lst:
                    lst.append(str(r["event_id"]))
            for _, n in picked:
                n["event_ids"] = ev_by_node.get(n["id"], [])
        else:
            for _, n in picked:
                n["event_ids"] = []
        return picked
    finally:
        conn.close()


def search(
    project: str,
    query: str | None = None,
    limit: int = 20,
    max_chars: int = DEFAULT_MAX_CHARS,
    home: str | Path | None = None,
    text: str | None = None,
) -> dict[str, Any]:
    """Search node titles and stored text with allowlist, redaction, and evidence IDs.

    Ranking: today's phrase/single-word hits first, then items holding every query word, then
    items holding some words (most words first). Within a tier, newest first.
    """
    import project_atlas_memory as atlas_memory  # lazy sibling import

    pme.project_notes.validate_project_id(project)
    resolved_query = _resolve_search_query(query, text)
    lim = _validate_non_negative_int(limit, "limit")
    limit_chars = _validate_max_chars(max_chars)
    redact_terms = pme._load_redact_terms_for_home(home)
    clean_query = atlas_memory.cap_text(resolved_query, 200, redact_terms=redact_terms)

    if lim == 0 or not _has_project_store(project, home=home):
        return _bound_output(
            {
                "project": project,
                "query": clean_query,
                "count": 0,
                "results": [],
                "evidence_ids": [],
                "match": "none",
                "hint": _NO_MATCH_HINT,
            },
            max_chars=limit_chars,
        )

    raw_nodes = pmi.search_with_events(project, resolved_query, limit=lim, home=home, catch_up=True)
    tiers: list[str] = ["phrase"] * len(raw_nodes)

    claim_map: dict[str, dict[str, Any]] = {}
    claims_loaded = False
    query_words = _search_query_words(resolved_query)
    if len(query_words) >= 2 and len(raw_nodes) < lim:
        for clm in pmi.list_claims(project, home=home, catch_up=False):
            claim_map[clm["node_id"]] = clm
        claims_loaded = True
        extra = _word_tier_nodes(
            project,
            query_words,
            {str(n["id"]) for n in raw_nodes},
            lim - len(raw_nodes),
            home,
            claim_map,
        )
        raw_nodes = [*raw_nodes, *(n for _, n in extra)]
        tiers.extend(t for t, _ in extra)

    known_commits = atlas_memory.collect_known_commits(raw_nodes)

    if not claims_loaded and any(n.get("kind") == "claim" for n in raw_nodes):
        for clm in pmi.list_claims(project, home=home, catch_up=False):
            claim_map[clm["node_id"]] = clm

    items: list[dict[str, Any]] = []
    evidence_ids: list[str] = []
    seen_ev: set[str] = set()
    target_budget = max(250, limit_chars - 32)
    trimmed = False

    for node in raw_nodes:
        nid = str(node["id"])
        kind = str(node["kind"])
        ev_ids = list(node.get("event_ids") or [])
        clm = claim_map.get(nid) if kind == "claim" else None
        if clm and clm.get("event_id") and clm["event_id"] not in ev_ids:
            ev_ids.append(clm["event_id"])

        raw_title = node.get("label") or (clm.get("subject") if clm else None) or nid
        raw_summary = atlas_memory.extract_node_summary(node, claim_map=claim_map)
        state_val = node.get("status")
        if clm is not None:
            state_val = clm.get("workflow_state") or state_val
        trust_val = str(node.get("trust") or "pending")
        is_pending = trust_val == "pending" or str(state_val or "").lower() == "pending"
        if clm is not None and clm.get("verification_state") == "pending":
            is_pending = True

        raw_item: dict[str, Any] = {
            "id": nid,
            "kind": kind,
            "title": raw_title,
            "summary": raw_summary if raw_summary and raw_summary != raw_title else None,
            "state": state_val,
            "trust": trust_val,
            "pending": is_pending,
            "date": node.get("last_ts") or node.get("first_ts") or "",
            "first_ts": node.get("first_ts") or "",
            "last_ts": node.get("last_ts") or "",
            "area": node.get("area"),
            "event_ids": ev_ids,
        }
        if clm is not None:
            raw_item["claim_kind"] = clm.get("kind")
            raw_item["verification_state"] = clm.get("verification_state")
            raw_item["is_current"] = clm.get("is_current")

        item = atlas_memory.allowlist_item(
            raw_item,
            redact_terms=redact_terms,
            known_commits=known_commits,
        )
        cand_items = [*items, item]
        cand_ev = list(evidence_ids)
        for eid in item.get("event_ids") or []:
            if eid not in cand_ev:
                cand_ev.append(eid)
        probe = {
            "project": project,
            "query": clean_query,
            "count": len(cand_items),
            "results": cand_items,
            "evidence_ids": cand_ev,
        }
        if _json_len(probe) <= target_budget:
            items = cand_items
            for eid in item.get("event_ids") or []:
                if eid not in seen_ev:
                    seen_ev.add(eid)
                    evidence_ids.append(eid)
        else:
            trimmed = True
            break

    out: dict[str, Any] = {
        "project": project,
        "query": clean_query,
        "count": len(items),
        "results": items,
        "evidence_ids": evidence_ids,
        "match": tiers[0] if raw_nodes else "none",
    }
    if not raw_nodes:
        out["hint"] = _NO_MATCH_HINT
    if trimmed:
        out["truncated"] = True
        out["omitted"] = max(1, len(raw_nodes) - len(items))
    return _bound_output(out, max_chars=limit_chars)


def _normalize_claim_id(claim_id: Any) -> str:
    if not isinstance(claim_id, str) or not claim_id.strip():
        raise ValueError("claim_id (or alias event_id) must be a non-empty string")
    cleaned = claim_id.strip()
    if cleaned.startswith("claim:"):
        cleaned = cleaned[len("claim:") :].strip()
    if not cleaned:
        raise ValueError("claim_id (or alias event_id) must be a non-empty string")
    return cleaned


def _normalize_event_id(event_id: Any) -> str:
    if not isinstance(event_id, str) or not event_id.strip():
        raise ValueError("event_id (alias of issue_id/claim_id) must be a non-empty string")
    return event_id.strip()


def _resolve_event_id_seeds(
    conn: sqlite3.Connection,
    clean_event_id: str,
    nodes: dict[str, dict[str, Any]],
    claims_by_id: dict[str, dict[str, Any]],
    claims_list: list[dict[str, Any]],
    node_ev_map: dict[str, list[str]],
    edge_ev_map: dict[tuple[str, str, str], list[str]],
    package_to_nodes: dict[str, set[str]],
    redact_terms: list[str],
    atlas_memory: Any,
) -> tuple[list[str], str]:
    """Resolve an ``event_id`` alias (issue id, claim id, or event id) to seed node IDs."""
    if clean_event_id.startswith("issue:"):
        tid = clean_event_id
        raw_id = tid[len("issue:") :].strip()
        if not raw_id:
            raise ValueError("event_id (alias of issue_id/claim_id) must be a non-empty string")
        if tid not in nodes:
            raise NotFoundError(f"Issue not found: {atlas_memory.redact_text(raw_id, redact_terms)}")
        return [tid], str(nodes[tid].get("label") or tid)

    if clean_event_id.startswith("claim:"):
        tid = clean_event_id
        cid = tid[len("claim:") :].strip()
        if not cid:
            raise ValueError("event_id (alias of issue_id/claim_id) must be a non-empty string")
        if tid not in nodes and cid not in claims_by_id:
            raise NotFoundError(f"Claim not found: {atlas_memory.redact_text(cid, redact_terms)}")
        clm_obj = claims_by_id.get(cid)
        return [tid], str((clm_obj or {}).get("subject") or (nodes.get(tid) or {}).get("label") or tid)

    issue_tid = f"issue:{clean_event_id}"
    if issue_tid in nodes:
        return [issue_tid], str(nodes[issue_tid].get("label") or issue_tid)

    claim_tid = f"claim:{clean_event_id}"
    if claim_tid in nodes or clean_event_id in claims_by_id:
        clm_obj = claims_by_id.get(clean_event_id)
        return [claim_tid], str((clm_obj or {}).get("subject") or (nodes.get(claim_tid) or {}).get("label") or claim_tid)

    seeds: list[str] = []

    def _add_seed(nid: str) -> None:
        if nid and nid not in seeds and (nid in nodes or nid.startswith("claim:")):
            seeds.append(nid)

    for clm in claims_list:
        if clm.get("event_id") == clean_event_id:
            _add_seed(str(clm["node_id"]))

    kind_priority = {"issue": 0, "claim": 1, "decision": 2, "attempt": 3, "handoff": 4}
    ev_nodes = [nid for nid, evs in node_ev_map.items() if clean_event_id in evs]
    ev_nodes.sort(key=lambda nid: (kind_priority.get((nodes.get(nid) or {}).get("kind", ""), 9), nid))
    for nid in ev_nodes:
        _add_seed(nid)

    ev_row = conn.execute(
        "SELECT id, type, issue, attempt, package, commit_sha FROM events WHERE id = ?",
        (clean_event_id,),
    ).fetchone()
    if ev_row is not None:
        if ev_row["issue"]:
            _add_seed(f"issue:{str(ev_row['issue']).strip()}")
        if ev_row["attempt"]:
            _add_seed(f"attempt:{str(ev_row['attempt']).strip()}")
        if ev_row["package"]:
            for pn in sorted(package_to_nodes.get(str(ev_row["package"]).strip(), ())):
                _add_seed(pn)
        if ev_row["commit_sha"]:
            _add_seed(f"commit:{str(ev_row['commit_sha']).strip()}")
        if ev_row["type"] == "correction":
            corr = conn.execute(
                "SELECT target_event FROM corrections WHERE event_id = ?",
                (clean_event_id,),
            ).fetchone()
            if corr is not None and corr["target_event"]:
                target_ev = str(corr["target_event"])
                for nid, evs in node_ev_map.items():
                    if target_ev in evs:
                        _add_seed(nid)

    for (src, dst, _), evs in edge_ev_map.items():
        if clean_event_id in evs:
            for ep in (src, dst):
                if (nodes.get(ep) or {}).get("kind") in ("issue", "claim", "decision", "attempt"):
                    _add_seed(ep)

    if not seeds:
        raise NotFoundError(f"Event or target not found: {atlas_memory.redact_text(clean_event_id, redact_terms)}")

    primary = seeds[0]
    if primary.startswith("claim:"):
        clm_obj = claims_by_id.get(primary[6:])
        label = str((clm_obj or {}).get("subject") or (nodes.get(primary) or {}).get("label") or primary)
    else:
        label = str((nodes.get(primary) or {}).get("label") or primary)
    return seeds, label


def _resolve_why_anchor(
    anchor: Any,
    nodes: dict[str, dict[str, Any]],
    claims_list: list[dict[str, Any]],
    redact_terms: list[str],
    atlas_memory: Any,
) -> tuple[str, list[str]]:
    """Resolve an anchor spec/string or claim anchor into seed node IDs."""
    import project_atlas_claims as pac

    if isinstance(anchor, str) and anchor.strip().startswith("handoff:"):
        raw_h = anchor.strip()[len("handoff:") :]
        clean_h = atlas_memory.redact_text(pmi._normalize_path(raw_h), redact_terms)
        hid = f"handoff:{clean_h}"
        if hid in nodes:
            return hid, [hid]
        raise NotFoundError(f"Anchor not found: {clean_h}")

    try:
        spec_dict, (anchor_id, anchor_kind, anchor_label) = _parse_anchor_spec(
            anchor, allow_component=True, redact_terms=redact_terms
        )
    except ValueError:
        spec_dict = None
        anchor_id = ""
        anchor_kind = ""
        anchor_label = ""

    if spec_dict is not None:
        seeds: list[str] = []
        if anchor_id in nodes:
            seeds.append(anchor_id)
        if anchor_kind == "component":
            prefix = anchor_label.rstrip("/") + "/"
            for nid, node in nodes.items():
                if node["kind"] in _ALL_ANCHOR_KINDS:
                    label = str(node.get("label") or "")
                    if label == anchor_label or label.startswith(prefix):
                        if nid not in seeds:
                            seeds.append(nid)
        elif anchor_kind == "file":
            for nid, node in nodes.items():
                if nid.startswith("atlas-file:"):
                    data = node.get("data") or {}
                    if data.get("relative_path") == anchor_label or data.get("path") == anchor_label:
                        if nid not in seeds:
                            seeds.append(nid)
            for clm in claims_list:
                if (clm.get("anchor") or {}).get("path") == anchor_label:
                    if clm["node_id"] not in seeds:
                        seeds.append(clm["node_id"])
        if seeds:
            return anchor_id, seeds
        clean_missing = atlas_memory.redact_text(anchor_id, redact_terms)
        raise NotFoundError(f"Anchor not found: {clean_missing}")

    # Fall back to claim-style anchor (path#heading, path#row:N, or {"path": ..., "heading": ...})
    norm_claim_anchor = pac.normalize_anchor(anchor)
    clean_path = pme._sanitize_value(norm_claim_anchor["path"], redact_terms, depth=0)[0]
    clean_heading = (
        pme._sanitize_value(norm_claim_anchor["heading"], redact_terms, depth=0)[0]
        if "heading" in norm_claim_anchor
        else None
    )
    clean_row = str(norm_claim_anchor["row"]) if "row" in norm_claim_anchor else None

    seeds = []
    for nid, node in nodes.items():
        if node["kind"] == "handoff":
            data = node.get("data") or {}
            h_path = str(data.get("path") or "")
            if h_path == clean_path or nid.startswith(f"handoff:{clean_path}#"):
                if clean_heading is None or clean_heading.lower().replace(" ", "-") in nid.lower():
                    if nid not in seeds:
                        seeds.append(nid)
    for clm in claims_list:
        c_anchor = clm.get("anchor") or {}
        if c_anchor.get("path") != clean_path:
            continue
        if clean_heading is not None and c_anchor.get("heading") != clean_heading:
            continue
        if clean_row is not None and str(c_anchor.get("row") or "") != clean_row:
            continue
        if clm["node_id"] not in seeds:
            seeds.append(clm["node_id"])
    if not seeds and clean_heading is None and clean_row is None:
        file_nid = f"file:{clean_path}"
        if file_nid in nodes:
            seeds.append(file_nid)

    target_str = atlas_memory.format_anchor_text(
        {"path": clean_path, **({"heading": clean_heading} if clean_heading else {}), **({"row": clean_row} if clean_row else {})}
    )
    if not seeds:
        raise NotFoundError(f"Anchor not found: {target_str}")
    return target_str, seeds


def why(
    project: str,
    issue_id: str | None = None,
    anchor: dict[str, Any] | str | None = None,
    claim_id: str | None = None,
    limit: int = 30,
    max_chars: int = DEFAULT_MAX_CHARS,
    home: str | Path | None = None,
    issue: str | None = None,
    event_id: str | None = None,
) -> dict[str, Any]:
    """Explain an issue, anchor, claim, or event via its chain of decisions, attempts, and claims."""
    import project_atlas_memory as atlas_memory  # lazy sibling import

    pme.project_notes.validate_project_id(project)
    lim = _validate_non_negative_int(limit, "limit")
    limit_chars = _validate_max_chars(max_chars)
    redact_terms = pme._load_redact_terms_for_home(home)

    if issue_id is not None and not isinstance(issue_id, str):
        raise ValueError("issue_id (or alias issue) must be a non-empty string")
    if issue is not None and not isinstance(issue, str):
        raise ValueError("issue (alias of issue_id) must be a non-empty string")

    raw_issue = issue_id if (issue_id is not None and issue_id.strip()) else (issue if issue is not None else issue_id)

    if raw_issue is None and anchor is None and claim_id is None and event_id is None:
        raise ValueError(
            "why requires one of issue_id (or alias issue), claim_id, event_id, or anchor"
        )

    clean_issue = _normalize_issue_id(raw_issue) if raw_issue is not None else None
    clean_claim = _normalize_claim_id(claim_id) if claim_id is not None else None
    clean_event = _normalize_event_id(event_id) if event_id is not None else None

    if not _has_project_store(project, home=home):
        raise NotFoundError(f"Project store not found for {project}")

    with closing(pmi.open_projection(project, home=home, catch_up=True)) as conn:
        conn.execute("BEGIN")
        snap = pmi.snapshot_state(conn)

        nodes = {n["id"]: n for n in snap["nodes"]}
        edges = snap["edges"]
        edge_ev_map = snap["edge_events"]
        node_ev_map = snap["node_events"]
        claims_list = snap["claims"]
        attempt_actors = snap["attempt_actors"]
        decision_actors = snap["decision_actors"]
        known_commits = atlas_memory.collect_known_commits(snap["nodes"], edges)

        claims_by_id = {c["id"]: c for c in claims_list}
        claims_by_node = {c["node_id"]: c for c in claims_list}
        claims_by_chain: dict[str, list[dict[str, Any]]] = {}
        for clm in sorted(claims_list, key=lambda c: (c["time"], c["id"])):
            claims_by_chain.setdefault(clm["chain_id"], []).append(clm)

        package_to_nodes: dict[str, set[str]] = {}
        issue_to_nodes: dict[str, set[str]] = {}
        for nid, info in attempt_actors.items():
            if info.get("package"):
                package_to_nodes.setdefault(info["package"], set()).add(nid)
            if info.get("issue"):
                issue_to_nodes.setdefault(f"issue:{info['issue']}", set()).add(nid)
        for nid, info in decision_actors.items():
            if info.get("package"):
                package_to_nodes.setdefault(info["package"], set()).add(nid)
            if info.get("issue"):
                issue_to_nodes.setdefault(f"issue:{info['issue']}", set()).add(nid)
            if info.get("attempt"):
                package_to_nodes.setdefault(f"__att__:{info['attempt']}", set()).add(nid)
        for nid, node in nodes.items():
            if node["kind"] in ("attempt", "decision"):
                pkg = (node.get("data") or {}).get("work_package_id")
                if isinstance(pkg, str) and pkg.strip():
                    package_to_nodes.setdefault(pkg.strip(), set()).add(nid)

        event_seeds: list[str] = []
        event_label = ""
        if clean_event is not None:
            event_seeds, event_label = _resolve_event_id_seeds(
                conn,
                clean_event,
                nodes,
                claims_by_id,
                claims_list,
                node_ev_map,
                edge_ev_map,
                package_to_nodes,
                redact_terms,
                atlas_memory,
            )

    adj: dict[str, list[dict[str, Any]]] = {nid: [] for nid in nodes}
    for e in edges:
        ev_ids = list(edge_ev_map.get((e["src"], e["dst"], e["kind"]), ()))
        if not ev_ids and e.get("event_id"):
            ev_ids = [e["event_id"]]
        rec = {**e, "event_ids": ev_ids}
        adj.setdefault(e["src"], []).append(rec)
        adj.setdefault(e["dst"], []).append(rec)

    degrees = sorted(len(adj.get(nid, [])) for nid in nodes)
    hub_threshold = max(_HUB_MIN_DEGREE, _compute_p98(degrees))
    hubs = {nid for nid in nodes if len(adj.get(nid, [])) > hub_threshold}

    seed_nodes: list[str] = []
    target_label = ""
    primary_target_id = ""
    if clean_issue is not None:
        tid = f"issue:{clean_issue}"
        if tid not in nodes:
            raise NotFoundError(f"Issue not found: {atlas_memory.redact_text(clean_issue, redact_terms)}")
        seed_nodes.append(tid)
        primary_target_id = tid
        target_label = str(nodes[tid].get("label") or tid)
    if clean_claim is not None:
        tid = f"claim:{clean_claim}"
        if tid not in nodes and clean_claim not in claims_by_id:
            raise NotFoundError(f"Claim not found: {atlas_memory.redact_text(clean_claim, redact_terms)}")
        if tid not in seed_nodes:
            seed_nodes.append(tid)
        if not primary_target_id:
            primary_target_id = tid
            clm_obj = claims_by_id.get(clean_claim)
            target_label = str((clm_obj or {}).get("subject") or (nodes.get(tid) or {}).get("label") or tid)
    if event_seeds:
        for s in event_seeds:
            if s not in seed_nodes:
                seed_nodes.append(s)
        if not primary_target_id:
            primary_target_id = event_seeds[0]
            target_label = event_label
    if anchor is not None:
        a_label, a_seeds = _resolve_why_anchor(anchor, nodes, claims_list, redact_terms, atlas_memory)
        for s in a_seeds:
            if s not in seed_nodes:
                seed_nodes.append(s)
        if not primary_target_id:
            primary_target_id = a_seeds[0]
            target_label = a_label

    explained_vias: dict[str, list[str]] = {}
    explained_edge_evs: dict[str, list[str]] = {}

    def _record_explained(nid: str, via: str, ev_ids: Iterable[str] = ()) -> None:
        if nid not in nodes and not nid.startswith("claim:"):
            return
        node = nodes.get(nid)
        if node is not None and node["kind"] not in ("decision", "attempt", "claim"):
            return
        v_list = explained_vias.setdefault(nid, [])
        if via and via not in v_list:
            v_list.append(via)
        e_list = explained_edge_evs.setdefault(nid, [])
        for eid in ev_ids:
            if eid and eid not in e_list:
                e_list.append(eid)

    def _expand_claim_chain(claim_nid: str, via: str) -> list[str]:
        clm = claims_by_node.get(claim_nid) or claims_by_id.get(claim_nid[6:])
        if clm is None:
            _record_explained(claim_nid, via)
            return [claim_nid] if claim_nid in nodes else []
        chain = claims_by_chain.get(clm["chain_id"], [clm])
        added: list[str] = []
        for member in chain:
            mnid = member["node_id"]
            ev_list = [member["event_id"]] if member.get("event_id") else []
            _record_explained(mnid, "supersession" if mnid != claim_nid else via, ev_list)
            added.append(mnid)
        return added

    def _expand_package_peers(nid: str) -> None:
        pkg = None
        if nid in attempt_actors:
            pkg = attempt_actors[nid].get("package")
        elif nid in decision_actors:
            pkg = decision_actors[nid].get("package")
        if not pkg and nid in nodes:
            pkg = (nodes[nid].get("data") or {}).get("work_package_id")
        if isinstance(pkg, str) and pkg.strip():
            for peer in package_to_nodes.get(pkg.strip(), ()):
                if peer != nid:
                    _record_explained(peer, f"package:{pkg.strip()}")

    visited_issues: set[str] = set()
    visited_commits: set[str] = set()
    visited_handoffs: set[str] = set()

    def _expand_issue(issue_nid: str, via_prefix: str = "") -> None:
        if issue_nid in visited_issues:
            return
        visited_issues.add(issue_nid)
        for edge in adj.get(issue_nid, []):
            other = edge["dst"] if edge["src"] == issue_nid else edge["src"]
            ekind = edge["kind"]
            evs = edge.get("event_ids") or ()
            other_node = nodes.get(other)
            if other_node is None:
                continue
            okind = other_node["kind"]
            if okind in ("decision", "attempt"):
                _record_explained(other, f"{via_prefix}{ekind}", evs)
                _expand_package_peers(other)
                if okind == "attempt":
                    for ae in adj.get(other, []):
                        ao = ae["dst"] if ae["src"] == other else ae["src"]
                        a_node = nodes.get(ao)
                        if a_node and a_node["kind"] == "decision":
                            _record_explained(ao, ae["kind"], ae.get("event_ids") or ())
                        elif a_node and a_node["kind"] == "commit":
                            _expand_commit(ao)
            elif okind == "claim":
                for cnid in _expand_claim_chain(other, f"{via_prefix}{ekind}"):
                    for ce in adj.get(cnid, []):
                        co = ce["dst"] if ce["src"] == cnid else ce["src"]
                        if nodes.get(co, {}).get("kind") == "commit":
                            _expand_commit(co)
            elif okind == "handoff":
                _expand_handoff(other)
            elif okind in _ALL_ANCHOR_KINDS and other not in hubs and edge["trust"] != "pending":
                for ae in adj.get(other, []):
                    ao = ae["dst"] if ae["src"] == other else ae["src"]
                    if ao == issue_nid or ae["trust"] == "pending":
                        continue
                    a_node = nodes.get(ao)
                    if a_node is None:
                        continue
                    if a_node["kind"] in ("decision", "attempt"):
                        _record_explained(ao, f"shared_anchor:{ae['kind']}", ae.get("event_ids") or ())
                        _expand_package_peers(ao)
                    elif a_node["kind"] == "claim":
                        _expand_claim_chain(ao, f"shared_anchor:{ae['kind']}")

        for actor_nid in issue_to_nodes.get(issue_nid, ()):
            _record_explained(actor_nid, "issue_ref")
            _expand_package_peers(actor_nid)

    def _expand_commit(commit_nid: str) -> None:
        if commit_nid in visited_commits:
            return
        visited_commits.add(commit_nid)
        for edge in adj.get(commit_nid, []):
            other = edge["dst"] if edge["src"] == commit_nid else edge["src"]
            other_node = nodes.get(other)
            if other_node is None:
                continue
            if other_node["kind"] in ("attempt", "decision"):
                _record_explained(other, edge["kind"], edge.get("event_ids") or ())
                _expand_package_peers(other)
            elif other_node["kind"] == "claim":
                _expand_claim_chain(other, edge["kind"])

    def _expand_handoff(handoff_nid: str) -> None:
        if handoff_nid in visited_handoffs:
            return
        visited_handoffs.add(handoff_nid)
        for edge in adj.get(handoff_nid, []):
            other = edge["dst"] if edge["src"] == handoff_nid else edge["src"]
            other_node = nodes.get(other)
            if other_node is None:
                continue
            if other_node["kind"] == "claim":
                _expand_claim_chain(other, edge["kind"])
            elif other_node["kind"] in ("attempt", "decision"):
                _record_explained(other, edge["kind"], edge.get("event_ids") or ())
                _expand_package_peers(other)

    for seed in seed_nodes:
        snode = nodes.get(seed)
        skind = snode["kind"] if snode else ("claim" if seed.startswith("claim:") else "")
        if skind == "issue":
            _expand_issue(seed)
        elif skind == "claim":
            chain_nids = _expand_claim_chain(seed, "target")
            for cnid in chain_nids:
                for edge in adj.get(cnid, []):
                    other = edge["dst"] if edge["src"] == cnid else edge["src"]
                    okind = nodes.get(other, {}).get("kind")
                    if okind == "issue":
                        _expand_issue(other, "claim_issue:")
                    elif okind == "commit":
                        _expand_commit(other)
                    elif okind == "handoff":
                        _expand_handoff(other)
                clm_obj = claims_by_node.get(cnid)
                a_path = ((clm_obj or {}).get("anchor") or {}).get("path")
                if a_path and f"file:{a_path}" in nodes and f"file:{a_path}" not in hubs:
                    for fe in adj.get(f"file:{a_path}", []):
                        fo = fe["dst"] if fe["src"] == f"file:{a_path}" else fe["src"]
                        fnode = nodes.get(fo)
                        if fnode and fnode["kind"] in ("attempt", "decision"):
                            _record_explained(fo, f"shared_file:{fe['kind']}", fe.get("event_ids") or ())
                            _expand_package_peers(fo)
        elif skind == "handoff":
            _expand_handoff(seed)
        elif skind == "decision":
            _record_explained(seed, "target")
            _expand_package_peers(seed)
            d_issue = decision_actors.get(seed, {}).get("issue")
            if d_issue and f"issue:{d_issue}" in nodes:
                _expand_issue(f"issue:{d_issue}", "decision_issue:")
            for edge in adj.get(seed, []):
                other = edge["dst"] if edge["src"] == seed else edge["src"]
                evs = edge.get("event_ids") or ()
                okind = nodes.get(other, {}).get("kind")
                if okind == "issue":
                    _expand_issue(other, "decision_issue:")
                elif okind == "attempt":
                    _record_explained(other, edge["kind"], evs)
                    _expand_package_peers(other)
                    a_issue = attempt_actors.get(other, {}).get("issue")
                    if a_issue and f"issue:{a_issue}" in nodes:
                        _expand_issue(f"issue:{a_issue}", "attempt_issue:")
                elif okind == "claim":
                    _expand_claim_chain(other, edge["kind"])
        elif skind == "attempt":
            _record_explained(seed, "target")
            _expand_package_peers(seed)
            a_issue = attempt_actors.get(seed, {}).get("issue")
            if a_issue and f"issue:{a_issue}" in nodes:
                _expand_issue(f"issue:{a_issue}", "attempt_issue:")
            for edge in adj.get(seed, []):
                other = edge["dst"] if edge["src"] == seed else edge["src"]
                evs = edge.get("event_ids") or ()
                okind = nodes.get(other, {}).get("kind")
                if okind == "issue":
                    _expand_issue(other, "attempt_issue:")
                elif okind == "decision":
                    _record_explained(other, edge["kind"], evs)
                    _expand_package_peers(other)
                elif okind == "claim":
                    _expand_claim_chain(other, edge["kind"])
                elif okind == "commit":
                    _expand_commit(other)
                elif okind == "handoff":
                    _expand_handoff(other)
        elif skind == "commit":
            _expand_commit(seed)
        else:
            # Anchor node (file, sym, test, endpoint, check, atlas-file, etc.)
            for edge in adj.get(seed, []):
                other = edge["dst"] if edge["src"] == seed else edge["src"]
                evs = edge.get("event_ids") or ()
                okind = nodes.get(other, {}).get("kind")
                if okind == "claim":
                    _expand_claim_chain(other, edge["kind"])
                elif okind in ("attempt", "decision"):
                    _record_explained(other, edge["kind"], evs)
                    _expand_package_peers(other)
                elif okind == "issue":
                    _expand_issue(other, "anchor_issue:")
                elif okind == "commit":
                    _expand_commit(other)

    # Materialize allowlisted chain items in chronological order
    raw_chain_records: list[tuple[str, int, str, dict[str, Any]]] = []
    kind_order = {"claim": 0, "attempt": 1, "decision": 2}
    for nid, vias in explained_vias.items():
        node = nodes.get(nid)
        data = (node.get("data") or {}) if node else {}
        ev_ids: list[str] = []
        for eid in [*node_ev_map.get(nid, []), *explained_edge_evs.get(nid, [])]:
            if eid and eid not in ev_ids:
                ev_ids.append(eid)

        if nid.startswith("claim:") or (node and node["kind"] == "claim"):
            clm = claims_by_node.get(nid) or claims_by_id.get(nid[6:])
            if clm and clm.get("event_id") and clm["event_id"] not in ev_ids:
                ev_ids.insert(0, clm["event_id"])
            ts = (clm or {}).get("time") or (node or {}).get("first_ts") or ""
            vstate = (clm or {}).get("verification_state") or data.get("verification_state") or "pending"
            wstate = (clm or {}).get("workflow_state") or (node or {}).get("status") or "proposed"
            raw_item = {
                "id": nid,
                "kind": "claim",
                "claim_kind": (clm or {}).get("kind") or data.get("kind"),
                "title": (clm or {}).get("subject") or (node or {}).get("label") or nid,
                "reason": (clm or {}).get("reason") or data.get("reason"),
                "evidence": (clm or {}).get("evidence") or data.get("evidence"),
                "state": wstate,
                "workflow_state": wstate,
                "verification_state": vstate,
                "trust": "verified" if vstate == "verified" else ((node or {}).get("trust") or "pending"),
                "pending": vstate == "pending",
                "is_current": (clm or {}).get("is_current"),
                "supersedes": (clm or {}).get("supersedes"),
                "superseded_by": (clm or {}).get("superseded_by"),
                "anchor": (clm or {}).get("anchor") or data.get("anchor"),
                "area": (clm or {}).get("area") or (node or {}).get("area"),
                "date": ts,
                "via": ", ".join(vias[:3]),
                "event_ids": ev_ids,
            }
            sort_kind = "claim"
        elif node and node["kind"] == "decision":
            act = decision_actors.get(nid, {})
            ts = node.get("last_ts") or node.get("first_ts") or ""
            verdict = data.get("verdict") or node.get("status") or "recorded"
            model = data.get("final_model") or data.get("evaluator_model") or data.get("model") or act.get("model")
            effort = data.get("effort") or data.get("complexity") or act.get("effort")
            is_pend = node["trust"] == "pending" or str(verdict).lower() in ("pending", "running")
            raw_item = {
                "id": nid,
                "kind": "decision",
                "title": data.get("title") or node.get("label") or nid,
                "summary": data.get("summary") or data.get("rationale") or data.get("proposed_choice"),
                "verdict": verdict,
                "state": verdict,
                "model": model,
                "effort": effort,
                "trust": node["trust"],
                "pending": is_pend,
                "area": node.get("area"),
                "date": ts,
                "via": ", ".join(vias[:3]),
                "event_ids": ev_ids,
            }
            sort_kind = "decision"
        elif node and node["kind"] == "attempt":
            act = attempt_actors.get(nid, {})
            ts = node.get("first_ts") or node.get("last_ts") or ""
            status = str(node.get("status") or "unknown")
            lane = data.get("lane") or act.get("lane")
            model = data.get("model") or act.get("model")
            effort = data.get("effort") or act.get("effort")
            is_pend = node["trust"] == "pending" or status.lower() in ("running", "pending", "queued")
            raw_item = {
                "id": nid,
                "kind": "attempt",
                "title": node.get("label") or nid,
                "summary": data.get("summary") or data.get("goal") or data.get("error"),
                "state": status,
                "lane": lane,
                "model": model,
                "effort": effort,
                "trust": node["trust"],
                "pending": is_pend,
                "area": node.get("area"),
                "date": ts,
                "last_ts": node.get("last_ts") or ts,
                "via": ", ".join(vias[:3]),
                "event_ids": ev_ids,
            }
            sort_kind = "attempt"
        else:
            continue

        item = atlas_memory.allowlist_item(
            raw_item,
            redact_terms=redact_terms,
            known_commits=known_commits,
        )
        raw_chain_records.append((str(ts), kind_order.get(sort_kind, 9), nid, item))

    raw_chain_records.sort(key=lambda rec: (rec[0], rec[1], rec[2]))
    all_chain_items = [rec[3] for rec in raw_chain_records][:lim]

    target_ev_ids: list[str] = []
    for s in seed_nodes:
        for eid in node_ev_map.get(s, []):
            if eid not in target_ev_ids:
                target_ev_ids.append(eid)
        if s in claims_by_node and claims_by_node[s].get("event_id"):
            ceid = claims_by_node[s]["event_id"]
            if ceid not in target_ev_ids:
                target_ev_ids.insert(0, ceid)

    target_node = nodes.get(primary_target_id)
    target_info = atlas_memory.allowlist_item(
        {
            "id": primary_target_id,
            "kind": (target_node or {}).get("kind") or ("anchor" if anchor is not None else "claim"),
            "title": target_label,
            "state": (target_node or {}).get("status"),
            "trust": (target_node or {}).get("trust"),
            "area": (target_node or {}).get("area"),
            "date": (target_node or {}).get("last_ts") or "",
            "event_ids": target_ev_ids,
        },
        redact_terms=redact_terms,
        known_commits=known_commits,
    )

    kept_chain: list[dict[str, Any]] = []
    evidence_ids: list[str] = list(target_info.get("event_ids") or [])
    seen_ev = set(evidence_ids)
    target_budget = max(250, limit_chars - 32)
    trimmed = len(raw_chain_records) > len(all_chain_items)

    def _counts(items: list[dict[str, Any]]) -> dict[str, int]:
        return {
            "decisions": sum(1 for it in items if it.get("kind") == "decision"),
            "attempts": sum(1 for it in items if it.get("kind") == "attempt"),
            "claims": sum(1 for it in items if it.get("kind") == "claim"),
            "total": len(items),
        }

    for item in all_chain_items:
        cand_chain = [*kept_chain, item]
        cand_ev = list(evidence_ids)
        for eid in item.get("event_ids") or []:
            if eid not in cand_ev:
                cand_ev.append(eid)
        probe = {
            "project": project,
            "target": target_info,
            "chain": cand_chain,
            "counts": _counts(cand_chain),
            "evidence_ids": cand_ev,
        }
        if _json_len(probe) <= target_budget:
            kept_chain = cand_chain
            for eid in item.get("event_ids") or []:
                if eid not in seen_ev:
                    seen_ev.add(eid)
                    evidence_ids.append(eid)
        else:
            trimmed = True
            break

    out: dict[str, Any] = {
        "project": project,
        "target": target_info,
        "chain": kept_chain,
        "counts": _counts(kept_chain),
        "evidence_ids": evidence_ids,
    }
    if trimmed:
        out["truncated"] = True
        out["omitted"] = max(1, len(raw_chain_records) - len(kept_chain))
    return _bound_output(out, max_chars=limit_chars)


_OPS: dict[str, Callable[..., dict[str, Any]]] = {
    "declare_area": declare_area,
    "open_issue": open_issue,
    "intake": intake,
    "record": record,
    "verify_anchor": verify_anchor,
    "relate": relate,
    "timeline": timeline,
    "health": health,
    "import_history": import_history,
    "export": export,
    "brief": brief,
    "search": search,
    "why": why,
}

OPS_SCHEMA: dict[str, dict[str, Any]] = {
    "declare_area": {
        "description": "Declare a project area and its path globs.",
        "parameters": {
            "type": "object",
            "properties": {
                "project": {"type": "string"},
                "name": {"type": "string"},
                "path_globs": {"type": "array", "items": {"type": "string"}},
                "branch": {"type": "string"},
                "worktree": {"type": "string"},
                "deploy_target": {"type": "string"},
                "description": {"type": "string"},
                "actor": {"type": "object"},
                "trust": {"type": "string", "enum": sorted(pme.TRUST_LEVELS)},
                "home": {"type": "string"},
                "max_chars": {"type": "integer", "minimum": MIN_MAX_CHARS, "maximum": MAX_MAX_CHARS},
            },
            "required": ["project", "name", "path_globs"],
        },
    },
    "open_issue": {
        "description": "Open an issue with proposed anchors and immediately return relate results.",
        "parameters": {
            "type": "object",
            "properties": {
                "project": {"type": "string"},
                "title": {"type": "string"},
                "text": {"type": "string"},
                "description": {"type": "string"},
                "area": {"type": "string"},
                "kind": {"type": "string"},
                "anchors": {"type": "array", "items": {"type": "object"}},
                "actor": {"type": "object"},
                "home": {"type": "string"},
                "max_chars": {"type": "integer", "minimum": MIN_MAX_CHARS, "maximum": MAX_MAX_CHARS},
            },
            "required": ["project", "title"],
        },
    },
    "intake": {
        "description": "Intake an issue, idea, or project with project/area resolution, 24h idempotency, and relate results.",
        "parameters": {
            "type": "object",
            "properties": {
                "project": {"type": "string"},
                "title": {"type": "string"},
                "text": {"type": "string"},
                "description": {"type": "string"},
                "kind": {"type": "string"},
                "area": {"type": "string"},
                "workstream": {"type": "string"},
                "anchors": {"type": "array", "items": {"type": "object"}},
                "actor": {"type": "object"},
                "limit": {"type": "integer", "minimum": 0},
                "home": {"type": "string"},
                "max_chars": {"type": "integer", "minimum": MIN_MAX_CHARS, "maximum": MAX_MAX_CHARS},
                "cwd": {"type": "string"},
            },
            "required": ["title"],
        },
    },
    "record": {
        "description": "Append a validated project-map event; link an issue via refs.issue (not in payload).",
        "parameters": {
            "type": "object",
            "properties": {
                "project": {"type": "string"},
                "type": {"type": "string", "enum": sorted(pme.EVENT_TYPES)},
                "payload": {
                    "type": "object",
                    "description": (
                        "Allowlisted event fields (for deploy.recorded: target, release_id, rollback, "
                        "files, status, environment, summary). Link an issue via refs.issue, not payload."
                    ),
                },
                "refs": {
                    "type": "object",
                    "description": "Event references (link an issue via refs.issue).",
                },
                "actor": {"type": "object"},
                "causes": {"type": "array", "items": {"type": "string"}},
                "trust": {"type": "string", "enum": sorted(pme.TRUST_LEVELS)},
                "event_id": {"type": "string"},
                "ts": {"type": "string"},
                "home": {"type": "string"},
                "max_chars": {"type": "integer", "minimum": MIN_MAX_CHARS, "maximum": MAX_MAX_CHARS},
            },
            "required": ["project", "type", "payload"],
        },
    },
    "verify_anchor": {
        "description": "Verify an anchor on an issue with trust='verified'.",
        "parameters": {
            "type": "object",
            "properties": {
                "project": {"type": "string"},
                "issue_id": {"type": "string"},
                "anchor": {"type": "object"},
                "actor": {"type": "object"},
                "home": {"type": "string"},
                "max_chars": {"type": "integer", "minimum": MIN_MAX_CHARS, "maximum": MAX_MAX_CHARS},
            },
            "required": ["project", "issue_id", "anchor", "actor"],
        },
    },
    "relate": {
        "description": "Compute deterministic direct, layered, different_area, or unknown relations.",
        "parameters": {
            "type": "object",
            "properties": {
                "project": {"type": "string"},
                "issue_id": {"type": "string"},
                "anchors": {"type": "array", "items": {"type": "object"}},
                "area": {"type": "string"},
                "limit": {"type": "integer", "minimum": 0},
                "max_chars": {"type": "integer", "minimum": MIN_MAX_CHARS, "maximum": MAX_MAX_CHARS},
                "home": {"type": "string"},
            },
            "required": ["project"],
        },
    },
    "timeline": {
        "description": "Return newest-first project-map events filtered by issue and/or area.",
        "parameters": {
            "type": "object",
            "properties": {
                "project": {"type": "string"},
                "issue": {"type": "string"},
                "area": {"type": "string"},
                "limit": {"type": "integer", "minimum": 0},
                "max_chars": {"type": "integer", "minimum": MIN_MAX_CHARS, "maximum": MAX_MAX_CHARS},
                "home": {"type": "string"},
            },
            "required": ["project"],
        },
    },
    "health": {
        "description": "Return project-map projection health metrics.",
        "parameters": {
            "type": "object",
            "properties": {
                "project": {"type": "string"},
                "home": {"type": "string"},
                "max_chars": {"type": "integer", "minimum": MIN_MAX_CHARS, "maximum": MAX_MAX_CHARS},
            },
            "required": ["project"],
        },
    },
    "import_history": {
        "description": "Import project history from configured sources and catch up the projection.",
        "parameters": {
            "type": "object",
            "properties": {
                "project": {"type": "string"},
                "config": {"type": "string"},
                "sources": {"type": "array", "items": {"type": "string"}},
                "home": {"type": "string"},
                "max_chars": {"type": "integer", "minimum": MIN_MAX_CHARS, "maximum": MAX_MAX_CHARS},
            },
            "required": ["project"],
        },
    },
    "export": {
        "description": "Export the project-map HTML viewer.",
        "parameters": {
            "type": "object",
            "properties": {
                "project": {"type": "string"},
                "out_path": {"type": "string"},
                "mode": {"type": "string"},
                "title": {"type": "string"},
                "home": {"type": "string"},
                "max_chars": {"type": "integer", "minimum": MIN_MAX_CHARS, "maximum": MAX_MAX_CHARS},
            },
            "required": ["project"],
        },
    },
    "brief": {
        "description": "Return a concise budgeted project summary with as-of revision, pending labels, and evidence IDs.",
        "parameters": {
            "type": "object",
            "properties": {
                "project": {"type": "string"},
                "home": {"type": "string"},
                "max_chars": {"type": "integer", "minimum": MIN_MAX_CHARS, "maximum": 6000},
            },
            "required": ["project"],
        },
    },
    "search": {
        "description": "Full-text search over node titles and summaries with allowlisted fields and redaction.",
        "parameters": {
            "type": "object",
            "properties": {
                "project": {"type": "string"},
                "query": {"type": "string"},
                "text": {"type": "string"},
                "limit": {"type": "integer", "minimum": 0},
                "home": {"type": "string"},
                "max_chars": {"type": "integer", "minimum": MIN_MAX_CHARS, "maximum": MAX_MAX_CHARS},
            },
            "required": ["project"],
        },
    },
    "why": {
        "description": "Explain an issue, anchor, claim, or event via its chain of decisions, attempts, and claims with event IDs.",
        "parameters": {
            "type": "object",
            "properties": {
                "project": {"type": "string"},
                "issue_id": {"type": "string"},
                "issue": {"type": "string"},
                "anchor": {"type": "object"},
                "claim_id": {"type": "string"},
                "event_id": {"type": "string"},
                "limit": {"type": "integer", "minimum": 0},
                "home": {"type": "string"},
                "max_chars": {"type": "integer", "minimum": MIN_MAX_CHARS, "maximum": MAX_MAX_CHARS},
            },
            "required": ["project"],
        },
    },
}


# Ops that only read the store. Only these may drop advertised fields they do not take;
# a write op rejects them so it never runs with part of its request missing.
_READ_OPS = frozenset({"brief", "search", "why", "relate", "timeline", "health"})
_WHY_SELECTORS = ("issue_id", "issue", "anchor", "claim_id", "event_id")
_META_ARG_NAMES = frozenset({"home", "max_chars"})


def _bad_arg_names_response(op: str, bad_names: list[str], sig: inspect.Signature) -> dict[str, Any]:
    """Build a bad_args error response listing the chosen op's accepted parameter names."""
    return {
        "ok": False,
        "error": f"op={op} does not take {', '.join(bad_names)}",
        "code": "bad_args",
        "accepted_args": sorted(k for k in sig.parameters if k not in _META_ARG_NAMES),
    }


def _shared_arg_names() -> frozenset[str]:
    names: set[str] = {"max_chars"}
    for spec in OPS_SCHEMA.values():
        names.update((spec.get("parameters") or {}).get("properties") or {})
    return frozenset(names)


def _with_meta(out: dict[str, Any], meta: dict[str, Any]) -> dict[str, Any]:
    for key, value in meta.items():
        if key == "note" and out.get("note"):
            out["note"] = f"{value}; {out['note']}"
        else:
            out[key] = value
    return out


def resolve_read_project(op: Any, params: dict[str, Any]) -> dict[str, Any] | None:
    """Guard read ops against project names the code-graph registry does not know.

    Returns an ``unregistered`` error dict only when the projects registry file exists and loads,
    ``canonical_project`` does not resolve the name, and no stored map exists for it. When the name
    resolves (id, alias, legacy name or path), ``params["project"]`` is replaced by the canonical id.
    Anything else (no registry file, unreadable registry, ambiguous name, stored map) is left alone.
    """
    if op not in _READ_OPS:
        return None
    name = params.get("project")
    if not isinstance(name, str) or not name.strip():
        return None
    try:
        import project_atlas_registry
        import project_resolver

        reg_path = project_atlas_registry.registry_path()
        if not reg_path.is_file():
            return None
        project_atlas_registry.load_registry(reg_path)  # raises on unreadable or invalid registry
        registry = project_resolver.load_registry(reg_path)
        if not registry:
            return None
        cid, reason, _ = project_resolver.canonical_project(name.strip(), registry=registry)
    except Exception:
        return None
    if cid is not None and cid in registry:
        params["project"] = cid
        return None
    if reason != "unregistered" or _has_project_store(name.strip(), home=params.get("home")):
        return None
    return {
        "ok": False,
        "error": "unregistered",
        "project": name,
        "registered": sorted(registry),
        "hint": "use a registered project id",
    }


def dispatch(op: str, **kwargs: Any) -> dict[str, Any]:
    """Single non-raising entry point for MCP tools.

    The MCP tool advertises one flattened schema for every op, so callers send fields
    (query, limit, area, ...) that the chosen op does not take. Null extras are dropped on
    every op; other advertised extras are dropped and reported as ignored_args on read ops
    and rejected on write ops. A field no op advertises and the op does not take is bad_args.
    """
    if not isinstance(op, str) or op not in _OPS:
        return {
            "ok": False,
            "error": f"Unknown op: {op!r}",
            "code": "bad_op",
        }

    meta: dict[str, Any] = {}
    try:
        fn = _OPS[op]
        sig = inspect.signature(fn)
        shared = _shared_arg_names()
        unknown = sorted(k for k in kwargs if k not in shared and k not in sig.parameters)
        if unknown:
            return _bad_arg_names_response(op, unknown, sig)

        query = kwargs.get("query")
        if (
            op == "why"
            and isinstance(query, str)
            and query.strip()
            and all(kwargs.get(key) is None for key in _WHY_SELECTORS)
        ):
            # A why call with only free text cannot name a chain; answer it as a search instead.
            op = "search"
            fn = _OPS[op]
            sig = inspect.signature(fn)
            meta["redirected_from"] = "why"
            meta["note"] = "why needs issue_id, claim_id, event_id or anchor; ran search on the query instead"

        extras = [k for k in kwargs if k not in sig.parameters]
        live_extras = sorted(k for k in extras if kwargs[k] is not None)
        if live_extras and op not in _READ_OPS:
            return _bad_arg_names_response(op, live_extras, sig)
        if live_extras:
            meta["ignored_args"] = live_extras
            if "query" in live_extras and "note" not in meta:
                meta["note"] = "query is only used by op=search"
        call_kwargs = {k: v for k, v in kwargs.items() if k not in extras}
        sig.bind(**call_kwargs)
    except (TypeError, ValueError) as exc:
        return _with_meta({"ok": False, "error": str(exc), "code": "bad_args"}, meta)

    try:
        limit_chars = _validate_max_chars(call_kwargs.get("max_chars"))
        result = fn(**call_kwargs)
        out = _with_meta({**result, "ok": True, "op": op}, meta)
        return _bound_output(out, max_chars=limit_chars)
    except NotFoundError as exc:
        return _with_meta({"ok": False, "error": str(exc), "code": "not_found"}, meta)
    except FileNotFoundError as exc:
        return _with_meta({"ok": False, "error": str(exc), "code": "not_found"}, meta)
    except (ValueError, TypeError, json.JSONDecodeError) as exc:
        return _with_meta({"ok": False, "error": str(exc), "code": "bad_args"}, meta)
    except (OSError, sqlite3.Error, TimeoutError, ImportError, RuntimeError) as exc:
        return _with_meta({"ok": False, "error": str(exc), "code": "io_error"}, meta)
    except Exception as exc:  # pragma: no cover - safety net so dispatch never raises
        return _with_meta({"ok": False, "error": str(exc), "code": "io_error"}, meta)
