"""project_map_events.py

Append-only per-process event segment log for Switchboard's project map.
Stdlib-only plus ``project_notes`` (for home/project directory helpers and
redaction terms format); never imports ``agent_broker_mcp``.
"""

from __future__ import annotations

import builtins
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import secrets
import threading
import time
from typing import Any, Iterator

import project_notes

# Keep wire version 2 unsupported under the existing validation contract.
SCHEMA_VERSION = 3
_ATLAS_TYPES = frozenset({"folder.file", "manifest.summary", "claim.recorded", "claim.superseded"})

MAX_STRING_CHARS = 2000
MAX_LIST_ITEMS = 50
MAX_NESTING_DEPTH = 3
MAX_CAUSES = 8
MAX_LINE_BYTES = 16 * 1024
_HARD_RECURSION_CAP = 32

TRUNCATED_MARKER = "...[truncated]"
REDACTION_REPLACEMENT = "[REDACTED]"

EVENT_ID_REGEX = re.compile(r"[A-Za-z0-9_.:-]{8,120}")

EVENT_TYPES: frozenset[str] = frozenset(
    {
        "area.declared",
        "issue.opened",
        "issue.updated",
        "issue.closed",
        "anchor.proposed",
        "anchor.verified",
        "attempt.started",
        "attempt.finished",
        "commit.recorded",
        "deploy.recorded",
        "decision.recorded",
        "handoff.stage",
        "note.linked",
        "correction",
        "capture.gap",
    }
) | _ATLAS_TYPES

TRUST_LEVELS: frozenset[str] = frozenset({"machine", "pending", "verified"})

ACTOR_KEYS: frozenset[str] = frozenset({"host", "model", "effort", "lane", "author"})

REFS_KEYS: frozenset[str] = frozenset(
    {
        "issue",
        "attempt",
        "package",
        "request",
        "receipt",
        "commit",
        "branch",
        "area",
        "note",
        "decision",
        "handoff",
        "target_event",
        "claim",
    }
)

_ISSUE_PAYLOAD_DROP_KEYS = frozenset({"payload.issue_id", "payload.issue", "payload.issue_ref"})

_ISSUE_FIELDS = frozenset({"title", "text", "status", "area", "kind", "severity", "resolution", "labels"})
_ANCHOR_FIELDS = frozenset(
    {
        "anchor_kind",
        "path",
        "qualname",
        "symbol_kind",
        "test_id",
        "endpoint",
        "line",
        "end_line",
        "signature",
        "check_name",
        "reason",
    }
)

PAYLOAD_FIELDS: dict[str, frozenset[str]] = {
    "area.declared": frozenset(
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
    ),
    "issue.opened": _ISSUE_FIELDS,
    "issue.updated": _ISSUE_FIELDS,
    "issue.closed": _ISSUE_FIELDS,
    "anchor.proposed": _ANCHOR_FIELDS,
    "anchor.verified": _ANCHOR_FIELDS,
    "attempt.started": frozenset(
        {
            "model",
            "effort",
            "lane",
            "branch",
            "base_commit",
            "dirty",
            "allowed_files",
            "goal",
            "work_package_id",
            "surface",
            "task_kind",
            "ticket",
            "host",
            "why",
        }
    ),
    "attempt.finished": frozenset(
        {
            "ticket",
            "why",
            "why_not",
            "fallback",
            "usage",
            "observed_model",
            "observed_effort",
            "attestation",
            "lane",
            "status",
            "result_commit",
            "changed_files",
            "changed_symbols",
            "checks",
            "regressions",
            "risks",
            "summary",
            "error",
            "duration_s",
        }
    ),
    "commit.recorded": frozenset({"sha", "branch", "files", "message", "author", "parent_sha"}),
    "deploy.recorded": frozenset({"target", "release_id", "rollback", "files", "status", "environment", "summary"}),
    "decision.recorded": frozenset(
        {
            "verdict",
            "complexity",
            "evaluator_model",
            "final_model",
            "summary",
            "proposed_choice",
            "rationale",
            "risks",
            "work_package_id",
            "title",
            "effort",
            "options",
            "why_not",
            "evaluator_verdict",
            "questions",
        }
    ),
    "handoff.stage": frozenset({"path", "anchor", "stage_kind", "summary", "from_lane", "to_lane", "status"}),
    "note.linked": frozenset({"note_id", "kind", "status", "summary"}),
    "correction": frozenset({"reason", "fields", "summary"}),
    "capture.gap": frozenset({"source", "reason", "since", "until", "details", "count"}),
    "folder.file": frozenset({"source", "workstream", "item_id", "path", "change"}),
    "manifest.summary": frozenset({"source", "workstream", "item_id", "file_count", "total_bytes",
                                  "newest_mtime_ns", "sample_names"}),
    "claim.recorded": frozenset(
        {
            "id",
            "subject",
            "kind",
            "workflow_state",
            "verification_state",
            "actor",
            "time",
            "source_revision",
            "anchor",
            "reason",
            "supersedes",
            "evidence",
        }
    ),
    "claim.superseded": frozenset(
        {
            "claim_id",
            "id",
            "superseded_by",
            "reason",
            "actor",
            "time",
            "verification_state",
            "anchor",
        }
    ),
}

_REQUIRED_ENVELOPE_KEYS = frozenset(
    {"v", "id", "ts", "project", "type", "actor", "refs", "causes", "trust", "payload"}
)

_OWNER_TOKEN = object()

_RE_EVIDENCE_COMMIT = re.compile(
    r"(?i:\b(?:commit|sha|rev|revision|pr)\s*[:=#`]?\s*(?:[0-9a-f]{7,40}|#?\d+)\b)"
    r"|`[0-9a-fA-F]{7,40}`"
    r"|(?<![A-Za-z0-9/])(?=[0-9a-fA-F]*[0-9])(?=[0-9a-fA-F]*[a-fA-F])[0-9a-fA-F]{7,40}(?![A-Za-z0-9])"
)
_RE_EVIDENCE_TEST = re.compile(
    r"(?i:\b\d+\s+(?:passed|failed|errors?|xfailed|xpassed|skipped|assertions?|tests?|checks?)\b)"
    r"|(?i:\b\d+\s*/\s*\d+\s*(?:passed|pass|failed|tests?|checks?|ok)\b)"
    r"|(?i:\b(?:pytest|unittest|jest|vitest|mocha|cargo\s+test|go\s+test|npm\s+test|tox|nox|ruff|mypy)\b"
    r"[^.\n]{0,60}\b(?:pass(?:ed|es|ing)?|fail(?:ed|s|ing)?|ok|green|red|error|exit\s*\d+|rc\s*=|\d+|tests?/|test_))|"
    r"\b(?:test_[A-Za-z0-9_]+|[\w./-]+::test_[A-Za-z0-9_]+)\b"
    r"|(?i:\btests?/[\w./-]+\.(?:py|js|ts|go|rs)\b[^.\n]{0,40}\b(?:pass(?:ed|es|ing)?|fail(?:ed|s|ing)?|ok|error|reproduc|assert|traceback|\d+)\b)"
    r"|(?i:\b(?:exit(?:\s+code)?\s*[:=]?\s*\d+|rc\s*=\s*\d+|returncode\s*=\s*\d+|status\s*[:=]?\s*\d{3}|http\s+\d{3})\b)"
    r"|(?i:\b(?:reproduced\s+(?:with|by|in)|traceback|assertionerror|stack\s*trace)\b)"
    r"|(?i:\b(?:check|suite|build|ci)\b[^.\n]{0,30}\b(?:pass(?:ed|ing)?|fail(?:ed|ing)?|green|red|succeeded)\b)"
)
_RE_EVIDENCE_METRIC = re.compile(
    r"(?i:\b\d+(?:\.\d+)?\s*(?:ms|us|ns|s|sec|secs|seconds|min|mins|minutes|%|percent|kb|mb|gb|tb|bytes|rps|qps|ops/s|fps|hz|x)\b)"
    r"|(?i:\b\d+(?:\.\d+)?\s*(?:->|to)\s*\d+(?:\.\d+)?\b)"
    r"|(?i:\b(?:latency|throughput|p50|p90|p95|p99|memory|cpu|duration|elapsed|runtime|score|coverage|hit\s+rate|error\s+rate|pass\s+rate|speedup)\b[^.\n]{0,30}\b\d+(?:\.\d+)?)"
)
_RE_EVIDENCE_LABEL = re.compile(
    r"(?i:\b(?:evidence|metric|benchmark|log|trace|report|attempt)\s*[:=]\s*"
    r"(?!none\b|n/a\b|null\b|tbd\b|unknown\b|true\b|false\b|yes\b|no\b)[A-Za-z0-9_./#-]{3,})"
)


def _is_owner_actor_value(value: Any) -> bool:
    return isinstance(value, str) and value.strip().casefold() == "owner"


def _has_outcome_evidence(*texts: str | None) -> bool:
    for raw in texts:
        if not isinstance(raw, str):
            continue
        s = raw.strip()
        if not s:
            continue
        if (
            _RE_EVIDENCE_COMMIT.search(s)
            or _RE_EVIDENCE_TEST.search(s)
            or _RE_EVIDENCE_METRIC.search(s)
            or _RE_EVIDENCE_LABEL.search(s)
        ):
            return True
    return False

# ---------------------------------------------------------------------------
# Secret redaction patterns
# ---------------------------------------------------------------------------
_RE_PEM_BLOCK = re.compile(
    r"-----BEGIN[ A-Z0-9_-]*PRIVATE KEY-----[\s\S]*?-----END[ A-Z0-9_-]*PRIVATE KEY-----",
    re.IGNORECASE,
)
_RE_PEM_HEADER = re.compile(r"-----BEGIN[ A-Z0-9_-]*PRIVATE KEY-----", re.IGNORECASE)
_RE_AWS_KEY = re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16,}\b")
_RE_GITHUB_TOKEN = re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9_]{10,}|github_pat_[A-Za-z0-9_]{10,})\b")
_RE_SLACK_TOKEN = re.compile(r"\bxox[a-zA-Z0-9]-[A-Za-z0-9_-]{8,}\b")
_RE_SK_HYPHEN = re.compile(r"\bsk-(?:ant-[A-Za-z0-9_-]{4,}|[A-Za-z0-9_-]{10,})\b")
_RE_SK_UNDER = re.compile(r"\bsk_(?:live|test)_[A-Za-z0-9_-]{10,}\b")
_RE_GOOGLE_KEY = re.compile(r"\bAIza[0-9A-Za-z_-]{30,}\b")
_RE_JWT = re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]+\b")
_RE_BEARER = re.compile(r"(?i)\b(Bearer)(\s+)(?!\[REDACTED\])[^\s,;]+")
_RE_KV_SECRET = re.compile(
    r'(?i)\b(password|passwd|secret|token|api_key)\s*=\s*(?!\[REDACTED\])(?:"[^"\r\n]*"|\'[^\'\r\n]*\'|[^\s,;]+)'
)
_RE_KEYLIKE_LONG_RUN = re.compile(
    r"(?i)\b([a-z0-9_-]*(?:key|secret|token|password|passwd|pwd|auth|credential|bearer|jwt))\b"
    r"((?:\s*[:=]\s*|\s+)['\"]?)([A-Za-z0-9+/=_-]{32,})(['\"]?)"
)
_RE_HEX_32 = re.compile(r"[0-9a-fA-F]{32,}")
_RE_PATH_LIKE = re.compile(r"[A-Za-z0-9_.\-/\\]+")

# ---------------------------------------------------------------------------
# Process-local writer cache and monotonic start_ms guard
# ---------------------------------------------------------------------------
_WRITERS_LOCK = threading.Lock()
_WRITERS_CACHE: dict[tuple[str, str, str, int], "EventWriter"] = {}
_START_MS_LOCK = threading.Lock()
_LAST_START_MS = 0


def _next_start_ms() -> int:
    global _LAST_START_MS
    now_ms = time.time_ns() // 1_000_000
    with _START_MS_LOCK:
        if now_ms <= _LAST_START_MS:
            now_ms = _LAST_START_MS + 1
        _LAST_START_MS = now_ms
        return now_ms


def _resolve_home(home: str | Path | None) -> Path:
    if home is None:
        return project_notes._base_home()
    return Path(home).expanduser()


def _resolve_project_dir(project: str, home: str | Path | None = None) -> Path:
    project_notes.validate_project_id(project)
    if home is None:
        return project_notes._project_dir(project)
    return _resolve_home(home) / "projects" / project


def _sanitize_filename_part(value: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_.-]+", "_", value.strip()).strip("._")
    return cleaned or "unknown"


def _load_redact_terms_for_home(explicit_home: str | Path | None) -> list[str]:
    if explicit_home is None:
        try:
            return project_notes._load_redact_terms()
        except Exception:
            return []
    try:
        path = _resolve_home(explicit_home) / "code-graph" / "redact_terms.json"
        if not path.is_file():
            return []
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, list):
            terms = [str(x) for x in data if isinstance(x, str) and x.strip()]
            terms.sort(key=len, reverse=True)
            return terms
    except Exception:
        pass
    return []


def _looks_like_secret_run(candidate: str) -> bool:
    if candidate == REDACTION_REPLACEMENT or "://" in candidate:
        return False
    if _RE_PATH_LIKE.fullmatch(candidate) and (
        "/" in candidate or "\\" in candidate or bool(re.search(r"\.[A-Za-z0-9]{1,6}$", candidate))
    ):
        return False
    if _RE_HEX_32.fullmatch(candidate):
        return True
    # Avoid matching snake_case identifiers with no uppercase or base64 symbols.
    if "_" in candidate and candidate.islower() and not any(c in "+/=" for c in candidate):
        return False
    classes = sum(
        [
            any(c.islower() for c in candidate),
            any(c.isupper() for c in candidate),
            any(c.isdigit() for c in candidate),
            any(c in "+/=" for c in candidate),
        ]
    )
    return classes >= 2


def _redact_string(text: str, extra_terms: list[str]) -> tuple[str, int]:
    if not text:
        return text, 0

    count = 0

    def _subn(pattern: re.Pattern[str], repl: Any, value: str) -> str:
        nonlocal count
        new_val, n = pattern.subn(repl, value)
        count += n
        return new_val

    text = _subn(_RE_PEM_BLOCK, REDACTION_REPLACEMENT, text)
    text = _subn(_RE_PEM_HEADER, REDACTION_REPLACEMENT, text)
    text = _subn(_RE_AWS_KEY, REDACTION_REPLACEMENT, text)
    text = _subn(_RE_GITHUB_TOKEN, REDACTION_REPLACEMENT, text)
    text = _subn(_RE_SLACK_TOKEN, REDACTION_REPLACEMENT, text)
    text = _subn(_RE_SK_HYPHEN, REDACTION_REPLACEMENT, text)
    text = _subn(_RE_SK_UNDER, REDACTION_REPLACEMENT, text)
    text = _subn(_RE_GOOGLE_KEY, REDACTION_REPLACEMENT, text)
    text = _subn(_RE_JWT, REDACTION_REPLACEMENT, text)

    def _bearer_repl(m: re.Match[str]) -> str:
        nonlocal count
        count += 1
        return f"{m.group(1)}{m.group(2)}{REDACTION_REPLACEMENT}"

    text = _RE_BEARER.sub(_bearer_repl, text)

    def _kv_repl(m: re.Match[str]) -> str:
        nonlocal count
        count += 1
        return f"{m.group(1)}={REDACTION_REPLACEMENT}"

    text = _RE_KV_SECRET.sub(_kv_repl, text)

    def _keylike_repl(m: re.Match[str]) -> str:
        nonlocal count
        cand = m.group(3)
        if _looks_like_secret_run(cand):
            count += 1
            return f"{m.group(1)}{m.group(2)}{REDACTION_REPLACEMENT}{m.group(4)}"
        return m.group(0)

    text = _RE_KEYLIKE_LONG_RUN.sub(_keylike_repl, text)

    for term in extra_terms:
        if not term:
            continue
        pat = re.compile(re.escape(term), re.IGNORECASE)
        text = _subn(pat, REDACTION_REPLACEMENT, text)

    return text, count


def _truncate_string(text: str) -> str:
    if len(text) <= MAX_STRING_CHARS:
        return text
    keep = MAX_STRING_CHARS - len(TRUNCATED_MARKER)
    return text[:keep] + TRUNCATED_MARKER


def _sanitize_value(value: Any, extra_terms: list[str], depth: int) -> tuple[Any, int]:
    if value is None or isinstance(value, (bool, int)):
        return value, 0
    if isinstance(value, float):
        if value != value or value in (float("inf"), float("-inf")):
            raise ValueError("Non-finite float values are not valid JSON")
        return value, 0
    if isinstance(value, Path):
        value = str(value)
    if isinstance(value, str):
        redacted, n = _redact_string(value, extra_terms)
        return _truncate_string(redacted), n

    if depth > _HARD_RECURSION_CAP:
        return TRUNCATED_MARKER, 0

    if isinstance(value, (list, tuple)):
        items = list(value[:MAX_LIST_ITEMS])
        out_list: list[Any] = []
        total_redactions = 0
        for item in items:
            clean_item, n = _sanitize_value(item, extra_terms, depth + 1)
            out_list.append(clean_item)
            total_redactions += n
        if depth > MAX_NESTING_DEPTH:
            collapsed = json.dumps(out_list, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
            return _truncate_string(collapsed), total_redactions
        return out_list, total_redactions

    if isinstance(value, dict):
        out_dict: dict[str, Any] = {}
        total_redactions = 0
        for k, v in value.items():
            if not isinstance(k, str):
                raise ValueError(f"Mapping keys must be strings, got {builtins.type(k).__name__}")
            clean_k, nk = _redact_string(k, extra_terms)
            clean_k = _truncate_string(clean_k)
            clean_v, nv = _sanitize_value(v, extra_terms, depth + 1)
            out_dict[clean_k] = clean_v
            total_redactions += nk + nv
        if depth > MAX_NESTING_DEPTH:
            collapsed = json.dumps(out_dict, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
            return _truncate_string(collapsed), total_redactions
        return out_dict, total_redactions

    raise ValueError(f"Unsupported value type in event data: {builtins.type(value).__name__}")


def _generate_event_id() -> str:
    ms = time.time_ns() // 1_000_000
    return f"{ms:013x}{secrets.token_hex(6)}"


def _validate_and_format_ts(ts: str | datetime | None) -> str:
    if ts is None:
        return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    if isinstance(ts, datetime):
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=timezone.utc)
        else:
            ts = ts.astimezone(timezone.utc)
        return ts.strftime("%Y-%m-%dT%H:%M:%SZ")
    if isinstance(ts, str):
        if not ts.endswith("Z"):
            raise ValueError(f"Timestamp must be ISO UTC ending with 'Z', got {ts!r}")
        try:
            datetime.fromisoformat(ts[:-1] + "+00:00")
        except ValueError as exc:
            raise ValueError(f"Invalid ISO UTC timestamp: {ts!r}") from exc
        return ts
    raise ValueError(f"Timestamp must be str, datetime, or None, got {builtins.type(ts).__name__}")


def _filter_allowlist(
    mapping: dict[str, Any] | None,
    allowlist: frozenset[str],
    prefix: str,
    label: str,
) -> tuple[dict[str, Any], list[str]]:
    if mapping is None:
        return {}, []
    if not isinstance(mapping, dict):
        raise ValueError(f"{label} must be a dict")
    kept: dict[str, Any] = {}
    dropped: list[str] = []
    for k, v in mapping.items():
        if not isinstance(k, str):
            raise ValueError(f"{label} keys must be strings, got {builtins.type(k).__name__}")
        if k in allowlist:
            kept[k] = v
        else:
            dropped.append(f"{prefix}{k}")
    return kept, dropped


def _validate_envelope(event: Any) -> dict[str, Any]:
    if not isinstance(event, dict):
        raise ValueError("Event must be a JSON object")
    missing = _REQUIRED_ENVELOPE_KEYS - event.keys()
    if missing:
        raise ValueError(f"Missing envelope keys: {sorted(missing)}")

    upcasted = upcast(event)

    ev_id = upcasted.get("id")
    if not isinstance(ev_id, str) or not EVENT_ID_REGEX.fullmatch(ev_id):
        raise ValueError(f"Invalid event id: {ev_id!r}")

    _validate_and_format_ts(upcasted.get("ts"))

    project = upcasted.get("project")
    project_notes.validate_project_id(project)

    ev_type = upcasted.get("type")
    if not isinstance(ev_type, str) or ev_type not in EVENT_TYPES:
        raise ValueError(f"Unknown event type: {ev_type!r}")

    actor = upcasted.get("actor")
    if not isinstance(actor, dict):
        raise ValueError("actor must be a dict")

    refs = upcasted.get("refs")
    if not isinstance(refs, dict):
        raise ValueError("refs must be a dict")
    if ev_type == "correction":
        target_ev = refs.get("target_event")
        if not isinstance(target_ev, str) or not target_ev.strip():
            raise ValueError("correction events must carry non-empty refs.target_event")

    causes = upcasted.get("causes")
    if not isinstance(causes, list) or len(causes) > MAX_CAUSES:
        raise ValueError(f"causes must be a list of at most {MAX_CAUSES} event ids")
    for c in causes:
        if not isinstance(c, str) or not c.strip():
            raise ValueError("each cause must be a non-empty string")

    trust = upcasted.get("trust")
    if not isinstance(trust, str) or trust not in TRUST_LEVELS:
        raise ValueError(f"Invalid trust level: {trust!r}")

    payload = upcasted.get("payload")
    if not isinstance(payload, dict):
        raise ValueError("payload must be a dict")

    return upcasted


def upcast(event: dict[str, Any]) -> dict[str, Any]:
    """Accept both wire versions. Legacy payloads require no field conversion."""
    if not isinstance(event, dict):
        raise ValueError("Event must be a dict")
    version = event.get("v")
    kind = event.get("type")
    if type(version) is not int or version not in (1, SCHEMA_VERSION) or (
        version == 1 and isinstance(kind, str) and kind in _ATLAS_TYPES
    ):
        raise ValueError(f"Unsupported event schema version: {version!r}")
    return event


def list_segments(project: str, home: str | Path | None = None) -> list[Path]:
    """Return all segment file paths for ``project`` sorted by filename."""
    events_dir = _resolve_project_dir(project, home) / "events"
    if not events_dir.is_dir():
        return []
    return sorted(
        (p for p in events_dir.iterdir() if p.is_file() and p.suffix == ".jsonl"),
        key=lambda p: p.name,
    )


def iter_events(
    segment_path: str | os.PathLike[str],
    start_offset: int = 0,
) -> Iterator[tuple[dict[str, Any], int]]:
    """Stream complete events (or ``_corrupt`` markers) from ``segment_path``.

    Stops before any trailing partial line (torn tail) without advancing past it.
    Never modifies the segment file.
    """
    if start_offset < 0:
        raise ValueError("start_offset must be >= 0")
    path = Path(segment_path)
    if not path.is_file():
        return

    with open(path, "rb") as f:
        f.seek(start_offset)
        offset = start_offset
        while True:
            line_start = offset
            raw_line = f.readline()
            if not raw_line:
                break
            if not raw_line.endswith(b"\n"):
                # Torn tail: stop without consuming partial line.
                break
            end_offset = line_start + len(raw_line)
            offset = end_offset

            try:
                text = raw_line.rstrip(b"\r\n").decode("utf-8")
            except UnicodeDecodeError as exc:
                yield (
                    {"_corrupt": True, "offset": line_start, "reason": f"invalid_utf8: {exc}"},
                    end_offset,
                )
                continue

            try:
                parsed = json.loads(text)
            except json.JSONDecodeError as exc:
                yield (
                    {"_corrupt": True, "offset": line_start, "reason": f"invalid_json: {exc.msg}"},
                    end_offset,
                )
                continue

            try:
                validated = _validate_envelope(parsed)
            except ValueError as exc:
                yield (
                    {"_corrupt": True, "offset": line_start, "reason": f"invalid_envelope: {exc}"},
                    end_offset,
                )
                continue

            yield (validated, end_offset)


class EventWriter:
    """Thread-safe, append-only per-process event writer for a single project."""

    def __init__(
        self,
        project: str,
        home: str | Path | None = None,
        host: str = "unknown",
    ) -> None:
        project_notes.validate_project_id(project)
        if not isinstance(host, str) or not host.strip():
            raise ValueError("host must be a non-empty string")
        self.project = project
        self._explicit_home = home
        self.home = _resolve_home(home)
        self._project_dir = _resolve_project_dir(project, home)
        self.host = host
        self._safe_host = _sanitize_filename_part(host)
        self.pid = os.getpid()
        self.start_ms = _next_start_ms()
        self.events_dir = self._project_dir / "events"
        self.segment_path = self.events_dir / f"{self._safe_host}-{self.pid}-{self.start_ms}.jsonl"
        self._lock = threading.Lock()

    def append(
        self,
        type: str,
        payload: dict[str, Any],
        refs: dict[str, Any] | None = None,
        actor: dict[str, Any] | None = None,
        causes: list[str] | tuple[str, ...] | None = None,
        trust: str = "machine",
        event_id: str | None = None,
        ts: str | datetime | None = None,
        *,
        _owner_token: object | None = None,
    ) -> dict[str, Any]:
        """Validate, redact, bound, serialize, append, flush, and fsync one event."""
        event_type = type
        project_notes.validate_project_id(self.project)

        if not isinstance(event_type, str) or event_type not in EVENT_TYPES:
            raise ValueError(f"Unknown event type: {event_type!r}")
        if not isinstance(trust, str) or trust not in TRUST_LEVELS:
            raise ValueError(f"Invalid trust level: {trust!r}")

        if event_id is None:
            resolved_id = _generate_event_id()
        else:
            if not isinstance(event_id, str) or not EVENT_ID_REGEX.fullmatch(event_id):
                raise ValueError(f"Invalid event_id: {event_id!r}")
            resolved_id = event_id

        resolved_ts = _validate_and_format_ts(ts)

        if not isinstance(payload, dict):
            raise ValueError("payload must be a dict")

        if causes is None:
            clean_causes: list[str] = []
        elif isinstance(causes, (list, tuple)):
            if len(causes) > MAX_CAUSES:
                raise ValueError(f"causes must contain at most {MAX_CAUSES} event ids")
            clean_causes = []
            for c in causes:
                if not isinstance(c, str) or not c.strip():
                    raise ValueError("each cause must be a non-empty string")
                clean_causes.append(c)
        else:
            raise ValueError("causes must be a list or tuple of event ids")

        filtered_actor, dropped_actor = _filter_allowlist(actor, ACTOR_KEYS, "actor.", "actor")
        filtered_refs, dropped_refs = _filter_allowlist(refs, REFS_KEYS, "refs.", "refs")
        filtered_payload, dropped_payload = _filter_allowlist(
            payload, PAYLOAD_FIELDS[event_type], "payload.", "payload"
        )
        dropped_keys = dropped_actor + dropped_refs + dropped_payload

        if event_type == "correction":
            target_ev = filtered_refs.get("target_event")
            if not isinstance(target_ev, str) or not target_ev.strip():
                raise ValueError("correction events must carry non-empty refs.target_event")

        if event_type in ("claim.recorded", "claim.superseded"):
            owner_claimed = (
                _is_owner_actor_value(self.host)
                or _is_owner_actor_value(filtered_payload.get("actor"))
                or any(_is_owner_actor_value(v) for v in filtered_actor.values())
            )
            if owner_claimed and _owner_token is not _OWNER_TOKEN:
                raise ValueError("actor 'owner' is restricted to the local atlas CLI")
            if event_type == "claim.recorded":
                claim_kind = filtered_payload.get("kind")
                claim_vstate = filtered_payload.get("verification_state")
                if claim_kind in ("regression", "improvement") and claim_vstate == "verified":
                    if not _has_outcome_evidence(
                        filtered_payload.get("evidence"),
                        filtered_payload.get("reason"),
                        filtered_payload.get("subject"),
                    ):
                        raise ValueError(
                            f"{claim_kind} claims can be marked verified only when referencing outcome evidence"
                        )

        extra_terms = _load_redact_terms_for_home(self._explicit_home)
        clean_actor, red_actor = _sanitize_value(filtered_actor, extra_terms, depth=0)
        clean_refs, red_refs = _sanitize_value(filtered_refs, extra_terms, depth=0)
        clean_payload, red_payload = _sanitize_value(filtered_payload, extra_terms, depth=0)
        total_redactions = red_actor + red_refs + red_payload

        if event_type == "correction":
            target_after = clean_refs.get("target_event")
            if not isinstance(target_after, str) or not target_after.strip():
                raise ValueError("correction events must carry non-empty refs.target_event")

        if event_type in ("claim.recorded", "claim.superseded"):
            owner_after = (
                _is_owner_actor_value(clean_payload.get("actor"))
                or any(_is_owner_actor_value(v) for v in clean_actor.values())
            )
            if owner_after and _owner_token is not _OWNER_TOKEN:
                raise ValueError("actor 'owner' is restricted to the local atlas CLI")

        envelope = {
            "v": SCHEMA_VERSION if event_type in _ATLAS_TYPES else 1,
            "id": resolved_id,
            "ts": resolved_ts,
            "project": self.project,
            "type": event_type,
            "actor": clean_actor,
            "refs": clean_refs,
            "causes": clean_causes,
            "trust": trust,
            "payload": clean_payload,
        }

        line_str = json.dumps(envelope, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
        encoded = (line_str + "\n").encode("utf-8")
        if len(encoded) > MAX_LINE_BYTES:
            raise ValueError(
                f"Serialized event line exceeds {MAX_LINE_BYTES} bytes ({len(encoded)} bytes)"
            )

        with self._lock:
            self.events_dir.mkdir(parents=True, exist_ok=True)
            with open(self.segment_path, "ab") as f:
                f.write(encoded)
                f.flush()
                os.fsync(f.fileno())
                offset_end = os.fstat(f.fileno()).st_size

        result: dict[str, Any] = {
            "id": resolved_id,
            "segment": str(self.segment_path),
            "offset_end": offset_end,
            "dropped_keys": dropped_keys,
            "redactions": total_redactions,
        }
        if dropped_keys:
            result["allowed_keys"] = {
                "payload": sorted(PAYLOAD_FIELDS[event_type]),
                "refs": sorted(REFS_KEYS),
                "actor": sorted(ACTOR_KEYS),
            }
            if any(k in _ISSUE_PAYLOAD_DROP_KEYS for k in dropped_payload):
                result["hint"] = "link an issue with refs.issue"
        return result


def get_writer(
    project: str,
    home: str | Path | None = None,
    host: str = "unknown",
) -> EventWriter:
    """Return the cached process-local EventWriter for ``(home, project, host)``."""
    project_notes.validate_project_id(project)
    if not isinstance(host, str) or not host.strip():
        raise ValueError("host must be a non-empty string")
    resolved_home = _resolve_home(home)
    home_key = os.path.normcase(os.path.abspath(str(resolved_home)))
    key = (home_key, project, host, os.getpid())
    with _WRITERS_LOCK:
        writer = _WRITERS_CACHE.get(key)
        if writer is None:
            writer = EventWriter(project=project, home=home, host=host)
            _WRITERS_CACHE[key] = writer
        return writer
