"""Model release parsing, live version watermarks, and pin resolution."""

from __future__ import annotations

import copy
import json
import os
import re
import threading
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Iterator

from atomic_io import FileLock, atomic_write_text
from broker_layout import broker_home

RELEASES_FILE = "model-releases.json"
_LOCK_FILE = ".model-releases.lock"

_VENDORS = frozenset({"codex", "claude", "antigravity"})
_COMPLEXITIES = ("bounded", "architecture", "critical")
_STAGES = ("evaluators", "verdicts")

_FAMILY_WORD_RE = re.compile(r"^[a-z][a-z0-9]*$")
_CODEX_RE = re.compile(
    r"^gpt-(\d+(?:\.\d+)*)(?:-([a-z][a-z0-9]*(?:-[a-z][a-z0-9]*)*))?$"
)
_CLAUDE_RE = re.compile(
    r"^claude-([a-z][a-z0-9]*)-(\d{1,2})(?:-(\d{1,2}))?(?:-(\d{8}))?(?:\[1m\])?$"
)
_AG_GEMINI_RE = re.compile(
    r"^gemini-(\d+(?:\.\d+)*)-([a-z][a-z0-9]*)(?:-(minimal|low|medium|high|xhigh|max))?$"
)
_AG_CLAUDE_RE = re.compile(
    r"^claude-([a-z][a-z0-9]*)-(\d{1,2})-(\d{1,2})(-thinking)?$"
)

_THREAD_LOCKS_GUARD = threading.Lock()
_THREAD_LOCKS: dict[str, threading.Lock] = {}


@dataclass(frozen=True)
class Release:
    vendor: str
    family: str
    version: tuple[int, ...]
    model_id: str


@dataclass(frozen=True)
class Resolution:
    model: str
    floating: bool
    expired: bool


def _resolve_home(home: str | Path | None) -> Path:
    if home is None:
        return broker_home()
    return Path(home)


def _empty_store() -> dict[str, Any]:
    return {"schema": 1, "vendors": {}}


def _normalize_version(parts: Iterable[int]) -> tuple[int, ...]:
    nums = list(parts)
    while len(nums) > 1 and nums[-1] == 0:
        nums.pop()
    return tuple(nums)


def _thread_lock_for(path: Path) -> threading.Lock:
    key = os.path.abspath(str(path))
    with _THREAD_LOCKS_GUARD:
        lock = _THREAD_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _THREAD_LOCKS[key] = lock
        return lock


def _format_now(now: Any) -> str:
    if now is None:
        return datetime.now(timezone.utc).isoformat()
    if isinstance(now, datetime):
        dt = now if now.tzinfo is not None else now.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc).isoformat()
    if isinstance(now, (int, float)) and not isinstance(now, bool):
        return datetime.fromtimestamp(now, tz=timezone.utc).isoformat()
    return str(now)


def parse(vendor: str, model_id: str) -> Release | None:
    """Parse a concrete versioned model id for codex, claude, or antigravity."""
    if not isinstance(vendor, str) or not isinstance(model_id, str):
        return None
    v = vendor.strip().lower()
    m = model_id.strip().lower()
    if v not in _VENDORS or not m:
        return None

    if v == "codex":
        match = _CODEX_RE.fullmatch(m)
        if not match:
            return None
        ver_str, family = match.groups()
        version = _normalize_version(int(p) for p in ver_str.split("."))
        return Release(
            vendor=v,
            family=family or "gpt",
            version=version,
            model_id=m,
        )

    if v == "claude":
        match = _CLAUDE_RE.fullmatch(m)
        if not match:
            return None
        family, major_s, minor_s, _date_s = match.groups()
        parts = [int(major_s)]
        if minor_s is not None:
            parts.append(int(minor_s))
        clean_id = m[:-4] if m.endswith("[1m]") else m
        return Release(
            vendor=v,
            family=family,
            version=_normalize_version(parts),
            model_id=clean_id,
        )

    # antigravity
    g_match = _AG_GEMINI_RE.fullmatch(m)
    if g_match:
        ver_str, family, _effort = g_match.groups()
        version = _normalize_version(int(p) for p in ver_str.split("."))
        return Release(
            vendor=v,
            family=family,
            version=version,
            model_id=f"gemini-{ver_str}-{family}",
        )

    c_match = _AG_CLAUDE_RE.fullmatch(m)
    if c_match:
        family_base, major_s, minor_s, thinking = c_match.groups()
        family = f"claude-{family_base}{thinking or ''}"
        version = _normalize_version((int(major_s), int(minor_s)))
        return Release(
            vendor=v,
            family=family,
            version=version,
            model_id=m,
        )

    return None


def is_family_word(vendor: str, model: str) -> bool:
    """True for a single bare lowercase-able word that does not parse as a version."""
    if not isinstance(model, str):
        return False
    cleaned = model.strip().lower()
    if not _FAMILY_WORD_RE.fullmatch(cleaned):
        return False
    return parse(vendor, cleaned) is None


def _is_valid_store(data: Any) -> bool:
    if not isinstance(data, dict):
        return False
    schema = data.get("schema")
    if not isinstance(schema, int) or isinstance(schema, bool) or schema != 1:
        return False
    vendors = data.get("vendors")
    if not isinstance(vendors, dict):
        return False
    return all(isinstance(k, str) and isinstance(v, dict) for k, v in vendors.items())


def load_releases(home: str | Path | None = None) -> dict[str, Any]:
    """Load model-releases.json or return an empty schema-1 store. Never raises."""
    try:
        path = _resolve_home(home) / RELEASES_FILE
        raw = path.read_text(encoding="utf-8")
        data = json.loads(raw)
    except Exception:
        return _empty_store()
    if not _is_valid_store(data):
        return _empty_store()
    return data


def head(releases: dict[str, Any] | None, vendor: str, family: str) -> Release | None:
    """Return the parsed stored newest Release for (vendor, family), or None."""
    if not isinstance(releases, dict) or not isinstance(vendor, str) or not isinstance(family, str):
        return None
    v = vendor.strip().lower()
    f = family.strip().lower()
    if not v or not f:
        return None
    vendors = releases.get("vendors")
    if not isinstance(vendors, dict):
        return None
    vendor_map = vendors.get(v)
    if not isinstance(vendor_map, dict):
        return None
    entry = vendor_map.get(f)
    if not isinstance(entry, dict):
        return None
    newest = entry.get("newest")
    rel = parse(v, newest)
    if rel is None or rel.family != f:
        return None
    return rel


def _merge_releases(
    current: dict[str, Any],
    vendor_key: str,
    incoming: dict[str, Release],
    seen_at: str,
    source_text: str,
) -> tuple[dict[str, Any], bool]:
    out = copy.deepcopy(current) if _is_valid_store(current) else _empty_store()
    vendors = out["vendors"]
    vendor_bucket = vendors.get(vendor_key)
    if not isinstance(vendor_bucket, dict):
        vendor_bucket = {}
        vendors[vendor_key] = vendor_bucket

    changed = False
    for family, rel in incoming.items():
        existing_rel = head(out, vendor_key, family)
        if existing_rel is None or rel.version > existing_rel.version:
            vendor_bucket[family] = {
                "newest": rel.model_id,
                "seen_at": seen_at,
                "source": source_text,
            }
            changed = True
    return out, changed


def record_live(
    home: str | Path | None,
    vendor: str,
    model_ids: Iterable[str],
    *,
    source: str = "",
    now: Any = None,
) -> dict[str, Any]:
    """Monotonically advance stored newest versions per family from live model ids."""
    vendor_key = vendor.strip().lower() if isinstance(vendor, str) else ""
    best_incoming: dict[str, Release] = {}
    for raw_id in model_ids or ():
        rel = parse(vendor_key, raw_id)
        if rel is None:
            continue
        prev = best_incoming.get(rel.family)
        if prev is None or rel.version > prev.version:
            best_incoming[rel.family] = rel

    if not best_incoming:
        return load_releases(home)

    base = _resolve_home(home)
    releases_path = base / RELEASES_FILE
    lock_path = base / _LOCK_FILE
    seen_at = _format_now(now)
    source_text = str(source) if source is not None else ""

    merged_fallback: dict[str, Any] | None = None
    try:
        with _thread_lock_for(lock_path):
            with FileLock(lock_path):
                current = load_releases(base)
                merged, changed = _merge_releases(
                    current, vendor_key, best_incoming, seen_at, source_text
                )
                merged_fallback = merged
                if changed:
                    atomic_write_text(releases_path, json.dumps(merged, indent=2) + "\n")
                return merged
    except OSError:
        if merged_fallback is not None:
            return merged_fallback
        current = load_releases(base)
        merged, _ = _merge_releases(
            current, vendor_key, best_incoming, seen_at, source_text
        )
        return merged


def resolve(
    vendor: str,
    model: str,
    pinned_over: str | None,
    releases: dict[str, Any] | None,
) -> Resolution:
    """Resolve whether a slot's model is floating, an active pin, or an expired pin."""
    parsed = parse(vendor, model)
    if parsed is None:
        return Resolution(
            model=model,
            floating=is_family_word(vendor, model),
            expired=False,
        )

    baseline = parsed.version
    if isinstance(pinned_over, str):
        pinned_parsed = parse(vendor, pinned_over)
        if pinned_parsed is not None and pinned_parsed.family == parsed.family:
            if pinned_parsed.version > baseline:
                baseline = pinned_parsed.version

    current_head = head(releases, parsed.vendor, parsed.family)
    if current_head is not None and current_head.version > baseline:
        # Only a bare word can be dispatched as "newest"; a multi-word family
        # ('claude-opus-thinking') moves to the newest exact id instead.
        word = is_family_word(vendor, parsed.family)
        return Resolution(
            model=parsed.family if word else current_head.model_id,
            floating=word,
            expired=True,
        )

    return Resolution(model=model, floating=False, expired=False)


def iter_slots(settings: dict[str, Any] | None) -> Iterator[tuple[tuple[str, ...], dict[str, Any]]]:
    """Yield (path_tuple, slot_dict) across labour_mix, review_mix, and decision."""
    if not isinstance(settings, dict):
        return

    for section in ("labour_mix", "review_mix"):
        sec = settings.get(section)
        if not isinstance(sec, dict):
            continue
        hosts = sec.get("hosts")
        if not isinstance(hosts, dict):
            continue
        for host, slots in hosts.items():
            if not isinstance(host, str) or not isinstance(slots, list):
                continue
            for slot in slots:
                if isinstance(slot, dict):
                    yield (section, host), slot

    decision = settings.get("decision")
    if isinstance(decision, dict):
        for complexity in _COMPLEXITIES:
            tier = decision.get(complexity)
            if not isinstance(tier, dict):
                continue
            for stage in _STAGES:
                slots = tier.get(stage)
                if not isinstance(slots, list):
                    continue
                for slot in slots:
                    if isinstance(slot, dict):
                        yield ("decision", complexity, stage), slot


def effective_settings(
    settings: dict[str, Any] | None,
    releases: dict[str, Any] | None,
) -> dict[str, Any] | None:
    """Return a deep copy with expired pins reverted to their family word."""
    if settings is None:
        return None
    out = copy.deepcopy(settings)
    for _path, slot in iter_slots(out):
        agent = slot.get("agent")
        if not isinstance(agent, str):
            continue
        agent_key = agent.strip().lower()
        if agent_key not in _VENDORS:
            continue
        model = slot.get("model")
        if not isinstance(model, str):
            continue
        res = resolve(agent_key, model, slot.get("pinned_over"), releases)
        if res.expired:
            slot["model"] = res.model
            slot.pop("pinned_over", None)
    return out


def _find_matching_old_slot(
    old_by_path: dict[tuple[str, ...], list[dict[str, Any]]],
    path: tuple[str, ...],
    slot: dict[str, Any],
    agent_key: str,
    model_key: str,
) -> dict[str, Any] | None:
    slot_id = slot.get("id")
    for cand in old_by_path.get(path, ()):
        if cand.get("id") != slot_id:
            continue
        cand_agent = cand.get("agent")
        cand_model = cand.get("model")
        if not isinstance(cand_agent, str) or not isinstance(cand_model, str):
            continue
        if cand_agent.strip().lower() != agent_key:
            continue
        if cand_model.strip().lower() != model_key:
            continue
        return cand
    return None


def stamp_pins(
    new_settings: dict[str, Any] | None,
    old_settings: dict[str, Any] | None,
    releases: dict[str, Any] | None,
) -> dict[str, Any] | None:
    """Return a deep copy of new_settings with authoritative pinned_over baselines stamped."""
    if new_settings is None:
        return None
    out = copy.deepcopy(new_settings)

    old_by_path: dict[tuple[str, ...], list[dict[str, Any]]] = {}
    for path, old_slot in iter_slots(old_settings):
        old_by_path.setdefault(path, []).append(old_slot)

    for path, slot in iter_slots(out):
        agent = slot.get("agent")
        if not isinstance(agent, str):
            continue
        agent_key = agent.strip().lower()
        if agent_key not in _VENDORS:
            continue

        model = slot.get("model")
        parsed = parse(agent_key, model) if isinstance(model, str) else None
        if parsed is None:
            slot.pop("pinned_over", None)
            continue

        model_key = model.strip().lower()
        old_slot = _find_matching_old_slot(old_by_path, path, slot, agent_key, model_key)
        if old_slot is not None:
            old_pinned = old_slot.get("pinned_over")
            old_model = old_slot["model"]
            old_res = resolve(agent_key, old_model, old_pinned, releases)
            if not old_res.expired:
                old_parsed = parse(agent_key, old_model)
                pinned_parsed = (
                    parse(agent_key, old_pinned) if isinstance(old_pinned, str) else None
                )
                if (
                    pinned_parsed is not None
                    and old_parsed is not None
                    and pinned_parsed.family == old_parsed.family
                    and pinned_parsed.version >= old_parsed.version
                ):
                    slot["pinned_over"] = pinned_parsed.model_id
                elif old_parsed is not None:
                    slot["pinned_over"] = old_parsed.model_id
                else:
                    slot["pinned_over"] = parsed.model_id
                continue

        current_head = head(releases, parsed.vendor, parsed.family)
        if current_head is not None and current_head.version >= parsed.version:
            slot["pinned_over"] = current_head.model_id
        else:
            slot["pinned_over"] = parsed.model_id

    return out
