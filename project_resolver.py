"""project_resolver.py

Fast, dependency-free (stdlib only) project resolver for Agent Switchboard.
Maps user messages and session cwd to registered local projects so hooks
can inject a compact pointer into model context.
"""

from __future__ import annotations

from bisect import bisect_right
from dataclasses import dataclass, field
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import sys
from typing import Any

from project_atlas_registry import load_registry as load_raw_registry, registry_path


@dataclass
class Entry:
    id: str
    root: Path
    out_dir: Path
    aliases: list[str] = field(default_factory=list)
    weak_aliases: list[str] = field(default_factory=list)
    group: str | None = None
    related: list[str] = field(default_factory=list)
    label: str | None = None
    exclude: list[str] = field(default_factory=list)
    legacy_names: list[str] = field(default_factory=list)
    start_here: str | None = None
    atlas: dict[str, Any] | None = None



@dataclass
class Resolution:
    ids: list[str] = field(default_factory=list)
    reasons: dict[str, str] = field(default_factory=dict)
    ambiguous: list[str] = field(default_factory=list)


# File cache: path -> ((mtime_ns, size, inode), dict[str, Entry])
_CACHE: dict[Path, tuple[tuple[int, int, int], dict[str, Entry]]] = {}

CUE_PRIORITIES = {
    "id": 1,
    "alias": 2,
    "path": 3,
    "cwd": 4,
    "weak-in-group": 5,
}


def clear_cache() -> None:
    """Clear in-memory parsed registry cache."""
    _CACHE.clear()


def load_registry(path: Path | str | None = None) -> dict[str, Entry]:
    """Load and parse projects registry file. Never raises; returns empty dict on error."""
    try:
        resolved_path = (registry_path() if path is None else Path(path)).resolve()
        try:
            st = resolved_path.stat()
        except OSError:
            return {}

        cache_key = (st.st_mtime_ns, st.st_size, st.st_ino)
        cached = _CACHE.get(resolved_path)
        if cached is not None and cached[0] == cache_key:
            return dict(cached[1])

        raw_data = load_raw_registry(resolved_path)

        registry: dict[str, Entry] = {}
        for pid, val in raw_data.items():
            if not isinstance(pid, str) or not isinstance(val, dict):
                continue
            raw_root = val.get("root")
            raw_out = val.get("out_dir")
            if not isinstance(raw_root, str) or not isinstance(raw_out, str):
                continue
            if not raw_root.strip() or not raw_out.strip():
                continue

            root_path = Path(os.path.realpath(raw_root))
            out_dir_path = Path(raw_out)

            raw_aliases = val.get("aliases")
            aliases = (
                [str(a) for a in raw_aliases if isinstance(a, str)]
                if isinstance(raw_aliases, list)
                else []
            )

            raw_weak = val.get("weak_aliases")
            weak_aliases = (
                [str(w) for w in raw_weak if isinstance(w, str)]
                if isinstance(raw_weak, list)
                else []
            )

            raw_group = val.get("group")
            group = str(raw_group) if isinstance(raw_group, str) and raw_group else None

            raw_related = val.get("related")
            related = (
                [str(r) for r in raw_related if isinstance(r, str)]
                if isinstance(raw_related, list)
                else []
            )

            raw_label = val.get("label")
            label = str(raw_label) if isinstance(raw_label, str) else None

            raw_exclude = val.get("exclude")
            exclude = (
                [str(e) for e in raw_exclude if isinstance(e, str)]
                if isinstance(raw_exclude, list)
                else []
            )

            raw_legacy = val.get("legacy_names")
            legacy_names = (
                [str(a) for a in raw_legacy if isinstance(a, str)]
                if isinstance(raw_legacy, list)
                else []
            )

            raw_start = val.get("start_here")
            start_here = (
                str(raw_start)
                if isinstance(raw_start, str) and len(raw_start) <= 160
                else None
            )

            entry = Entry(
                id=pid,
                root=root_path,
                out_dir=out_dir_path,
                aliases=aliases,
                weak_aliases=weak_aliases,
                group=group,
                related=related,
                label=label,
                exclude=exclude,
                legacy_names=legacy_names,
                start_here=start_here,
                atlas=val.get("atlas"),
            )
            registry[pid] = entry

        _CACHE[resolved_path] = (cache_key, registry)
        return dict(registry)
    except Exception:
        return {}


def _match_phrase(phrase: str, text: str, *, min_len: int = 3) -> bool:
    """Check if phrase matches text with word boundaries and case-insensitivity."""
    phrase = phrase.strip()
    if len(phrase) < min_len:
        return False
    if phrase.lower() not in text.lower():
        return False
    prefix = r"\b" if re.match(r"\w", phrase[0]) else r"(?<!\S)"
    suffix = r"\b" if re.match(r"\w", phrase[-1]) else r"(?!\S)"
    pattern = rf"{prefix}{re.escape(phrase)}{suffix}"
    return bool(re.search(pattern, text, re.IGNORECASE))


_MAX_QUOTED_PATH_CHARS = 400
_MAX_SEG_CHARS = 120
_MAX_FILENAME_CHARS = 160
_MAX_FOLDER_SEGMENTS = 40
_SCAN_EDGE_CHARS = 12_000
_MAX_EXTRACTED_PATHS = 200

_QUOTED_PATH_RE = re.compile(
    rf"""(["'])(?=[^"'<>|*?\r\n/\\]{{0,{_MAX_QUOTED_PATH_CHARS - 1}}}[\\/])([^"'<>|*?\r\n]{{1,{_MAX_QUOTED_PATH_CHARS}}})\1"""
)
_SEG_CHARS = r"""[^\s"'<>|*?\\/:()\[\]{}]"""
_EXT_LOOKBEHIND = (
    r"(?<!\.[A-Za-z0-9]{1})"
    r"(?<!\.[A-Za-z0-9]{2})"
    r"(?<!\.[A-Za-z0-9]{3})"
    r"(?<!\.[A-Za-z0-9]{4})"
    r"(?<!\.[A-Za-z0-9]{5})"
)
_SEG_PAT = (
    rf"{_SEG_CHARS}{{1,{_MAX_SEG_CHARS}}}"
    rf"(?:{_EXT_LOOKBEHIND} {_SEG_CHARS}{{1,{_MAX_SEG_CHARS}}}){{0,2}}"
)
_TAIL_CHARS = rf"""[^\s"'<>|*?\r\n/\\]{{1,{_MAX_FILENAME_CHARS}}}"""
_UNQUOTED_PATH_RE = re.compile(
    rf"""(?:"""
    rf"""[A-Za-z]:[\\/](?:{_SEG_PAT}[\\/]){{0,{_MAX_FOLDER_SEGMENTS}}}(?:{_TAIL_CHARS})?"""
    rf"""|\\\\(?=(?P<_s2>{_SEG_CHARS}{{1,{_MAX_SEG_CHARS}}}))(?P=_s2)[\\/](?:{_SEG_PAT}[\\/]){{0,{_MAX_FOLDER_SEGMENTS - 1}}}(?:{_TAIL_CHARS})?"""
    rf"""|(?<![A-Za-z0-9_:])/(?!/)(?:{_SEG_PAT}[\\/]){{0,{_MAX_FOLDER_SEGMENTS}}}(?:{_TAIL_CHARS})?"""
    rf"""|(?<![A-Za-z0-9_:/\\])(?=(?P<_s4>{_SEG_CHARS}{{1,{_MAX_SEG_CHARS}}}))(?P=_s4)[\\/](?:{_SEG_PAT}[\\/]){{0,{_MAX_FOLDER_SEGMENTS - 1}}}(?:{_TAIL_CHARS})?"""
    rf""")"""
)


def _normalize_fn_token(s: str) -> str:
    """Fold '-', '_', and whitespace runs into a single space for file-name comparisons."""
    return re.sub(r"[-_\s]+", " ", s.strip()).strip()


def _extract_chunk_paths(
    full_text: str,
    base_offset: int,
    chunk: str,
    root_norms: set[str],
    case_fold: bool,
) -> list[tuple[int, int, int, int, str]]:
    """Extract sorted (start, end, folder_start, folder_end, file_name) spans for one chunk."""
    if "/" not in chunk and "\\" not in chunk:
        return []

    raw_spans: list[tuple[int, int, int, int, str]] = []
    occupied: list[tuple[int, int]] = []
    occupied_starts: list[int] = []

    def _overlaps(s: int, e: int) -> bool:
        idx = bisect_right(occupied_starts, s)
        if idx > 0 and s < occupied[idx - 1][1]:
            return True
        if idx < len(occupied) and e > occupied[idx][0]:
            return True
        return False

    for m in _QUOTED_PATH_RE.finditer(chunk):
        inner = m.group(2)
        if "://" in inner:
            continue
        sep_idx = max(inner.rfind("/"), inner.rfind("\\"))
        if sep_idx < 0:
            continue
        full_norm = inner.replace("\\", "/").rstrip("/")
        if case_fold:
            full_norm = full_norm.lower()
        ms = base_offset + m.start()
        me = base_offset + m.end()
        fs = base_offset + m.start(2)
        if full_norm in root_norms:
            raw_spans.append((ms, me, fs, base_offset + m.end(2), ""))
        else:
            raw_spans.append((ms, me, fs, fs + sep_idx + 1, inner[sep_idx + 1 :]))
        occupied.append((m.start(), m.end()))
        occupied_starts.append(m.start())

    for m in _UNQUOTED_PATH_RE.finditer(chunk):
        s, e = m.start(), m.end()
        if _overlaps(s, e):
            continue
        matched = m.group(0)
        abs_s = base_offset + s
        if "://" in matched or full_text[max(0, abs_s - 3) : abs_s].endswith("://"):
            continue
        sep_idx = max(matched.rfind("/"), matched.rfind("\\"))
        if sep_idx < 0:
            continue
        tail_raw = matched[sep_idx + 1 :]
        file_name = tail_raw.rstrip(".,;:!?)]}\"'")
        trim_len = len(tail_raw) - len(file_name)
        eff_end = e - trim_len
        full_trimmed = matched[: len(matched) - trim_len]
        full_norm = full_trimmed.replace("\\", "/").rstrip("/")
        if case_fold:
            full_norm = full_norm.lower()
        abs_eff_end = base_offset + eff_end
        if full_norm in root_norms:
            raw_spans.append((abs_s, abs_eff_end, abs_s, abs_eff_end, ""))
        else:
            raw_spans.append((abs_s, abs_eff_end, abs_s, abs_s + sep_idx + 1, file_name))

    raw_spans.sort(key=lambda item: item[0])
    return raw_spans


def _extract_paths_from_text(
    text: str, root_norms: set[str], case_fold: bool
) -> list[tuple[int, int, str]]:
    """Extract (folder_start, folder_end, file_name) tuples for paths found in text."""
    if "/" not in text and "\\" not in text:
        return []

    if len(text) <= _SCAN_EDGE_CHARS * 2:
        spans = _extract_chunk_paths(text, 0, text, root_norms, case_fold)
        selected = spans[:_MAX_EXTRACTED_PATHS]
    else:
        head_spans = _extract_chunk_paths(
            text, 0, text[:_SCAN_EDGE_CHARS], root_norms, case_fold
        )
        tail_offset = len(text) - _SCAN_EDGE_CHARS
        tail_spans = _extract_chunk_paths(
            text, tail_offset, text[tail_offset:], root_norms, case_fold
        )
        if len(head_spans) + len(tail_spans) <= _MAX_EXTRACTED_PATHS:
            selected = head_spans + tail_spans
        else:
            tail_keep = min(
                len(tail_spans),
                max(_MAX_EXTRACTED_PATHS // 2, _MAX_EXTRACTED_PATHS - len(head_spans)),
            )
            head_keep = _MAX_EXTRACTED_PATHS - tail_keep
            head_part = head_spans[:head_keep] if head_keep > 0 else []
            tail_part = tail_spans[-tail_keep:] if tail_keep > 0 else []
            selected = head_part + tail_part

    return [(fs, fe, fn) for _, _, fs, fe, fn in selected]


def _mask_folder_spans(text: str, paths: list[tuple[int, int, str]]) -> str:
    """Replace folder spans in text with spaces, leaving prose and file names intact."""
    out: list[str] = []
    cursor = 0
    for fs, fe, _ in paths:
        if fs < cursor:
            continue
        out.append(text[cursor:fs])
        out.append(" ")
        cursor = fe
    out.append(text[cursor:])
    return "".join(out)


def _match_text_only_pids(
    text: str,
    registry: dict[str, Entry],
    alias_map: dict[str, tuple[set[str], str]],
    case_fold: bool,
    active_set: set[str],
) -> set[str]:
    """Return project IDs matched directly in ``text`` via id, alias, root path, or weak-in-group."""
    if not text:
        return set()
    hits: set[str] = set()
    tokens = {t.lower() for t in re.findall(r"[A-Za-z0-9_-]+", text)}
    for pid in registry:
        if re.fullmatch(r"[A-Za-z0-9_-]+", pid):
            if pid.lower() in tokens:
                hits.add(pid)
        else:
            pattern = rf"(?<![A-Za-z0-9_-]){re.escape(pid)}(?![A-Za-z0-9_-])"
            if re.search(pattern, text, re.IGNORECASE):
                hits.add(pid)

    for norm_alias, (pids, _) in alias_map.items():
        if len(pids) == 1 and _match_phrase(norm_alias, text):
            hits.add(next(iter(pids)))

    norm_text = text.replace("\\", "/")
    cmp_text = norm_text.lower() if case_fold else norm_text
    for pid, entry in registry.items():
        norm_root = str(entry.root).replace("\\", "/").rstrip("/")
        if not norm_root:
            continue
        cmp_root = norm_root.lower() if case_fold else norm_root
        start = 0
        while True:
            idx = cmp_text.find(cmp_root, start)
            if idx == -1:
                break
            after = idx + len(cmp_root)
            if after == len(cmp_text) or cmp_text[after] in ("/", "\\"):
                hits.add(pid)
                break
            start = idx + 1

    anchors = active_set | hits
    active_groups: dict[str, set[str]] = {}
    for pid in anchors:
        e = registry.get(pid)
        if e and e.group:
            active_groups.setdefault(e.group, set()).add(pid)
    for group, group_anchors in active_groups.items():
        group_projects = [e for e in registry.values() if e.group == group]
        group_weak_map: dict[str, set[str]] = {}
        for e in group_projects:
            for w in e.weak_aliases:
                raw_w = w.strip()
                if len(raw_w) < 3:
                    continue
                group_weak_map.setdefault(raw_w.lower(), set()).add(e.id)
        for norm_w, pids_in_group in group_weak_map.items():
            if len(pids_in_group) == 1 and _match_phrase(norm_w, text):
                cand_pid = next(iter(pids_in_group))
                if any(p != cand_pid for p in group_anchors):
                    hits.add(cand_pid)

    return hits


def resolve(
    text: str | None,
    cwd: Path | str | None = None,
    registry: dict[str, Entry] | None = None,
    active_ids: Any = (),
) -> Resolution:
    """Resolve projects matching text and cwd. Never raises on invalid input."""
    try:
        if text is None or not isinstance(text, str) or not text:
            return Resolution()

        if registry is None:
            registry = load_registry()
        if not registry:
            return Resolution()

        active_set: set[str] = set(active_ids) if active_ids else set()
        matched: dict[str, tuple[int, str]] = {}

        def add_match(pid: str, reason: str) -> None:
            prio = CUE_PRIORITIES[reason]
            if pid not in matched or prio < matched[pid][0]:
                matched[pid] = (prio, reason)

        # (a) Canonical ID match: whole token outside [A-Za-z0-9_-]
        tokens = {t.lower() for t in re.findall(r"[A-Za-z0-9_-]+", text)}
        for pid in registry:
            if re.fullmatch(r"[A-Za-z0-9_-]+", pid):
                if pid.lower() in tokens:
                    add_match(pid, "id")
            else:
                pattern = rf"(?<![A-Za-z0-9_-]){re.escape(pid)}(?![A-Za-z0-9_-])"
                if re.search(pattern, text, re.IGNORECASE):
                    add_match(pid, "id")

        # (b) Alias phrase match
        alias_map: dict[str, tuple[set[str], str]] = {}
        fn_alias_map: dict[str, tuple[set[str], str]] = {}
        for pid, entry in registry.items():
            for alias in entry.aliases:
                raw_alias = alias.strip()
                if len(raw_alias) < 3:
                    continue
                norm_alias = raw_alias.lower()
                if norm_alias not in alias_map:
                    alias_map[norm_alias] = (set(), raw_alias)
                alias_map[norm_alias][0].add(pid)

                fn_alias = _normalize_fn_token(norm_alias)
                if len(fn_alias) >= 3:
                    if fn_alias not in fn_alias_map:
                        fn_alias_map[fn_alias] = (set(), raw_alias)
                    fn_alias_map[fn_alias][0].add(pid)

        ambiguous_aliases: list[str] = []
        for norm_alias, (pids, display_phrase) in alias_map.items():
            if _match_phrase(norm_alias, text):
                if len(pids) > 1:
                    if display_phrase not in ambiguous_aliases:
                        ambiguous_aliases.append(display_phrase)
                elif len(pids) == 1:
                    target_pid = next(iter(pids))
                    add_match(target_pid, "alias")

        # (c) Path cue: text contains registered root path
        norm_text = text.replace("\\", "/")
        case_fold = (
            (sys.platform == "win32")
            or (os.name == "nt")
            or any(len(str(e.root)) >= 2 and str(e.root)[1] == ":" for e in registry.values())
        )
        cmp_text = norm_text.lower() if case_fold else norm_text

        root_norms: set[str] = set()
        for pid, entry in registry.items():
            norm_root = str(entry.root).replace("\\", "/").rstrip("/")
            if not norm_root:
                continue
            cmp_root = norm_root.lower() if case_fold else norm_root
            root_norms.add(cmp_root)

            start = 0
            while True:
                idx = cmp_text.find(cmp_root, start)
                if idx == -1:
                    break
                after = idx + len(cmp_root)
                if after == len(cmp_text) or cmp_text[after] in ("/", "\\"):
                    add_match(pid, "path")
                    break
                start = idx + 1

        # (c2) File-name cues from paths in text ('-', '_', and space are equal)
        paths = _extract_paths_from_text(text, root_norms, case_fold)
        fn_targets: list[tuple[str, str]] = []
        for _, _, file_name in paths:
            if not file_name:
                continue
            stem = (
                file_name.rsplit(".", 1)[0]
                if ("." in file_name and not file_name.startswith("."))
                else file_name
            )
            norm_stem = _normalize_fn_token(stem)
            norm_full_fn = _normalize_fn_token(file_name)
            if norm_stem or norm_full_fn:
                fn_targets.append((norm_stem, norm_full_fn))

        file_name_matches: set[str] = set()
        for norm_stem, norm_full_fn in fn_targets:
            for pid in registry:
                pid_norm = _normalize_fn_token(pid.lower())
                if len(pid_norm) < 2:
                    continue
                target_fn = norm_full_fn if "." in pid_norm else norm_stem
                if target_fn and _match_phrase(pid_norm, target_fn, min_len=2):
                    add_match(pid, "id")
                    file_name_matches.add(pid)

            for fn_alias, (pids, display_phrase) in fn_alias_map.items():
                target_fn = norm_full_fn if "." in fn_alias else norm_stem
                if target_fn and _match_phrase(fn_alias, target_fn):
                    if len(pids) > 1:
                        if display_phrase not in ambiguous_aliases:
                            ambiguous_aliases.append(display_phrase)
                    elif len(pids) == 1:
                        target_pid = next(iter(pids))
                        add_match(target_pid, "alias")
                        file_name_matches.add(target_pid)

        # (d) CWD match: longest registered root equal to or containing cwd at directory boundary
        if cwd:
            try:
                cwd_path = Path(os.path.realpath(cwd))
                cwd_parts_lower = [p.lower() for p in cwd_path.parts]
                cwd_candidates: list[Entry] = []
                for entry in registry.values():
                    root_path = Path(entry.root)
                    root_parts_lower = [p.lower() for p in root_path.parts]
                    if (
                        len(cwd_parts_lower) >= len(root_parts_lower)
                        and cwd_parts_lower[: len(root_parts_lower)] == root_parts_lower
                    ):
                        cwd_candidates.append(entry)
                if cwd_candidates:
                    cwd_candidates.sort(
                        key=lambda e: (len(Path(e.root).parts), len(str(e.root)), e.id),
                        reverse=True,
                    )
                    best_cwd_entry = cwd_candidates[0]
                    add_match(best_cwd_entry.id, "cwd")
            except Exception:
                pass

        # (e) Weak aliases: count only when another project of the same group is in active_ids
        # or was selected by (a)-(d) in this same call, and only if unique within group.
        anchors = active_set | set(matched.keys())
        active_groups: dict[str, set[str]] = {}
        for pid in anchors:
            e = registry.get(pid)
            if e and e.group:
                active_groups.setdefault(e.group, set()).add(pid)

        for group, group_anchors in active_groups.items():
            group_projects = [e for e in registry.values() if e.group == group]
            group_weak_map: dict[str, tuple[set[str], str]] = {}
            fn_weak_map: dict[str, tuple[set[str], str]] = {}
            for e in group_projects:
                for w in e.weak_aliases:
                    raw_w = w.strip()
                    if len(raw_w) < 3:
                        continue
                    norm_w = raw_w.lower()
                    if norm_w not in group_weak_map:
                        group_weak_map[norm_w] = (set(), raw_w)
                    group_weak_map[norm_w][0].add(e.id)

                    fn_w = _normalize_fn_token(norm_w)
                    if len(fn_w) >= 3:
                        if fn_w not in fn_weak_map:
                            fn_weak_map[fn_w] = (set(), raw_w)
                        fn_weak_map[fn_w][0].add(e.id)

            for norm_w, (pids_in_group, display_phrase) in group_weak_map.items():
                if _match_phrase(norm_w, text):
                    if len(pids_in_group) > 1:
                        if display_phrase not in ambiguous_aliases:
                            ambiguous_aliases.append(display_phrase)
                    elif len(pids_in_group) == 1:
                        cand_pid = next(iter(pids_in_group))
                        other_anchors = [p for p in group_anchors if p != cand_pid]
                        if other_anchors:
                            add_match(cand_pid, "weak-in-group")

            for fn_w, (pids_in_group, display_phrase) in fn_weak_map.items():
                for norm_stem, norm_full_fn in fn_targets:
                    target_fn = norm_full_fn if "." in fn_w else norm_stem
                    if target_fn and _match_phrase(fn_w, target_fn):
                        if len(pids_in_group) > 1:
                            if display_phrase not in ambiguous_aliases:
                                ambiguous_aliases.append(display_phrase)
                        elif len(pids_in_group) == 1:
                            cand_pid = next(iter(pids_in_group))
                            other_anchors = [p for p in group_anchors if p != cand_pid]
                            if other_anchors:
                                add_match(cand_pid, "weak-in-group")
                                file_name_matches.add(cand_pid)

        # File name beats folder: if a project matches through a file name while
        # another matches only through a folder part of a path, promote file-name
        # matches ahead of folder-only matches.
        folder_only_matches: set[str] = set()
        if paths and file_name_matches and len(matched) > 1:
            non_folder_text = _mask_folder_spans(text, paths)
            non_folder_hits = _match_text_only_pids(
                non_folder_text, registry, alias_map, case_fold, active_set
            )
            for pid in matched:
                if pid not in file_name_matches and pid not in non_folder_hits:
                    folder_only_matches.add(pid)

        if file_name_matches and folder_only_matches:
            def _tier(pid: str) -> int:
                if pid in file_name_matches:
                    return 0
                if pid in folder_only_matches:
                    return 2
                return 1

            sorted_matches = sorted(
                matched.items(),
                key=lambda item: (_tier(item[0]), item[1][0], item[0]),
            )
        else:
            # Sort matches by cue strength then id
            sorted_matches = sorted(matched.items(), key=lambda item: (item[1][0], item[0]))
        final_ids = [pid for pid, _ in sorted_matches[:4]]
        final_reasons = {pid: reason for pid, (_, reason) in sorted_matches[:4]}

        return Resolution(
            ids=final_ids,
            reasons=final_reasons,
            ambiguous=ambiguous_aliases,
        )
    except Exception:
        return Resolution()


def freshness(entry: Entry | None) -> str | None:
    """Read <out_dir>/published/current.json and format freshness.

    Returns:
    - 'built Nm ago' / 'built Nh ago' / 'built Nd ago'
    - 'no map yet' when the file is absent
    - None on any other error
    """
    if entry is None or entry.out_dir is None:
        return None
    try:
        current_path = Path(entry.out_dir) / "published" / "current.json"
        if not current_path.is_file():
            return "no map yet"

        with open(current_path, "r", encoding="utf-8") as f:
            data = json.load(f)

        if not isinstance(data, dict):
            return None

        built_at = data.get("built_at")
        if not isinstance(built_at, str):
            return None

        dt_str = built_at.replace("Z", "+00:00")
        dt = datetime.fromisoformat(dt_str)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)

        now = datetime.now(timezone.utc)
        seconds = (now - dt).total_seconds()
        if seconds < 0:
            seconds = 0

        if seconds < 3600:
            minutes = int(seconds // 60)
            return f"built {minutes}m ago"
        elif seconds < 86400:
            hours = int(seconds // 3600)
            return f"built {hours}h ago"
        else:
            days = int(seconds // 86400)
            return f"built {days}d ago"
    except Exception:
        return None


def format_pointer(
    resolution: Resolution,
    registry: dict[str, Entry] | None,
    freshness_map: dict[str, str | None] | None = None,
    max_chars: int = 300,
) -> str:
    """Format one-line project pointer for model context. Never leaks paths or labels."""
    if not resolution or not resolution.ids:
        return ""

    primary_id = resolution.ids[0]
    entry = registry.get(primary_id) if registry else None

    # Freshness lookup
    if freshness_map is not None and primary_id in freshness_map:
        fresh_str = freshness_map[primary_id]
    elif entry is not None:
        fresh_str = freshness(entry)
    else:
        fresh_str = None

    group = entry.group if entry and entry.group else None
    related = list(entry.related) if entry and entry.related else []
    ids_str = ", ".join(resolution.ids)

    def _render(inc_group: bool, inc_related: bool, inc_freshness: bool, id_list_str: str) -> str:
        parts: list[str] = []
        if inc_group and group:
            parts.append(f"group {group}")
        if inc_related and related:
            parts.append(f"related {', '.join(related)}")

        info_str = f" ({'; '.join(parts)})" if parts else ""
        fresh_part = f" [{fresh_str}]" if inc_freshness and fresh_str else ""

        return (
            f"Switchboard project context: {id_list_str}{info_str}. "
            f"Map: code_graph project={primary_id}{fresh_part}. "
            f"Memory: get_context_pack project={primary_id}. "
            f"Locators only; read cited lines."
        )

    # 1. Try with everything
    line = _render(inc_group=True, inc_related=True, inc_freshness=True, id_list_str=ids_str)
    if len(line) <= max_chars:
        return line

    # 2. Drop related
    line = _render(inc_group=True, inc_related=False, inc_freshness=True, id_list_str=ids_str)
    if len(line) <= max_chars:
        return line

    # 3. Drop freshness
    line = _render(inc_group=True, inc_related=False, inc_freshness=False, id_list_str=ids_str)
    if len(line) <= max_chars:
        return line

    # 4. Drop group
    line = _render(inc_group=False, inc_related=False, inc_freshness=False, id_list_str=ids_str)
    if len(line) <= max_chars:
        return line

    # 5. If still exceeding, drop ids from tail
    curr_ids = list(resolution.ids)
    while len(curr_ids) > 1:
        curr_ids.pop()
        line = _render(
            inc_group=False,
            inc_related=False,
            inc_freshness=False,
            id_list_str=", ".join(curr_ids),
        )
        if len(line) <= max_chars:
            return line

    return line[:max_chars]


def normalize_name(s: str) -> str:
    """Normalize a project name, alias, or legacy name.

    lowercase, strip, collapse any run of whitespace/underscores into '-',
    collapse repeated '-'.
    """
    if not isinstance(s, str):
        return ""
    res = s.lower().strip()
    res = re.sub(r"[\s_]+", "-", res)
    res = re.sub(r"-+", "-", res)
    return res


def _normalize_path_components(p: Path | str | None) -> list[str]:
    if p is None:
        return []
    s = str(p).replace("\\", "/").strip()
    if not s:
        return []
    raw_parts = [seg for seg in s.split("/") if seg and seg != "."]
    parts: list[str] = []
    for seg in raw_parts:
        if seg == "..":
            if parts and parts[-1] != "..":
                parts.pop()
            else:
                parts.append("..")
        else:
            parts.append(seg)
    case_fold = (
        (sys.platform == "win32")
        or (os.name == "nt")
        or any(len(part) >= 2 and part[1] == ":" for part in parts)
    )
    if case_fold:
        parts = [part.lower() for part in parts]
    return parts


def _match_path_rule(
    target_path: Path | str,
    registry: dict[str, Entry],
    reason_name: str,
) -> tuple[str | None, str, list[str]]:
    target_parts = _normalize_path_components(target_path)
    if not target_parts:
        return (None, "unregistered", [])

    equal_or_containing: list[tuple[int, int, str]] = []
    parent_of_roots: list[str] = []

    for pid, entry in registry.items():
        if not isinstance(entry, Entry) or not entry.root:
            continue
        root_parts = _normalize_path_components(entry.root)
        if not root_parts:
            continue
        if len(target_parts) >= len(root_parts) and target_parts[: len(root_parts)] == root_parts:
            equal_or_containing.append((len(root_parts), len(str(entry.root)), pid))
        elif len(target_parts) < len(root_parts) and root_parts[: len(target_parts)] == target_parts:
            parent_of_roots.append(pid)

    if equal_or_containing:
        equal_or_containing.sort(key=lambda item: (item[0], item[1], item[2]), reverse=True)
        return (equal_or_containing[0][2], reason_name, [])

    if parent_of_roots:
        return (None, "ambiguous", sorted(parent_of_roots))

    return (None, "unregistered", [])


def canonical_project(
    name: str | Path | None = None,
    cwd: Path | str | None = None,
    registry: dict[str, Entry] | None = None,
) -> tuple[str | None, str, list[str]]:
    """Determine the canonical project ID for a name, path, or cwd.

    Returns (project_id, reason, candidates).
    Never raises (any error -> (None, 'error', [])).
    """
    try:
        if registry is None:
            registry = load_registry()
        if not isinstance(registry, dict):
            return (None, "error", [])

        name_given = False
        name_str = ""
        if name is not None and not isinstance(name, type):
            if isinstance(name, (str, Path)):
                name_str = str(name).strip()
                if name_str:
                    name_given = True
            elif hasattr(name, "__str__"):
                name_str = str(name).strip()
                if name_str:
                    name_given = True

        if name_given:
            # a. name given and non-empty:
            # 1. equals a registered id (case-insensitive) -> (id, 'id', [])
            name_lower = name_str.lower()
            for pid in registry:
                if isinstance(pid, str) and pid.lower() == name_lower:
                    return (pid, "id", [])

            # 2. normalize_name(name) equals normalize_name of exactly one project's alias -> (id, 'alias', [])
            norm_name = normalize_name(name_str)
            if norm_name:
                alias_matches: list[str] = [
                    pid
                    for pid, entry in registry.items()
                    if isinstance(entry, Entry)
                    and any(normalize_name(a) == norm_name for a in entry.aliases if normalize_name(a))
                ]
                if len(alias_matches) == 1:
                    return (alias_matches[0], "alias", [])
                if len(alias_matches) > 1:
                    return (None, "ambiguous", sorted(alias_matches))

                # 3. normalize_name(name) equals normalize_name of a legacy name listed by exactly one project -> (id, 'legacy', [])
                # A legacy name listed by two or more projects is ambiguous: return (None, 'ambiguous', sorted ids)
                legacy_matches: list[str] = [
                    pid
                    for pid, entry in registry.items()
                    if isinstance(entry, Entry)
                    and any(normalize_name(leg) == norm_name for leg in entry.legacy_names if normalize_name(leg))
                ]
                if len(legacy_matches) == 1:
                    return (legacy_matches[0], "legacy", [])
                if len(legacy_matches) > 1:
                    return (None, "ambiguous", sorted(legacy_matches))

            # 4. name looks like a path (contains / or \):
            if "/" in name_str or "\\" in name_str or isinstance(name, Path):
                res = _match_path_rule(name, registry, "path")
                if res[1] != "unregistered":
                    return res
                if cwd is not None:
                    try:
                        cwd_str = str(cwd).strip()
                        if cwd_str:
                            combined = Path(cwd) / name_str
                            res_comb = _match_path_rule(combined, registry, "path")
                            if res_comb[1] != "unregistered":
                                return res_comb
                    except Exception:
                        pass
                return res

            # 5. otherwise (None, 'unregistered', [])
            return (None, "unregistered", [])

        # b. name empty/None and cwd given: same path rule applied to cwd -> (id, 'cwd', [])
        # or (None, 'ambiguous', ids under cwd) or (None, 'unregistered', [])
        if cwd is not None and not isinstance(cwd, type):
            cwd_str = str(cwd).strip()
            if cwd_str:
                return _match_path_rule(cwd, registry, "cwd")

        # c. nothing given -> (None, 'unregistered', [])
        return (None, "unregistered", [])
    except Exception:
        return (None, "error", [])
