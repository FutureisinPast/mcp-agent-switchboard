"""Run tickets: open at dispatch, close at finish, every run and decision written to the project map."""

from __future__ import annotations

import functools
import hashlib
import json
import logging
import re
import time
import uuid
from pathlib import Path
from typing import Any

import model_releases
import project_map
from atomic_io import FileLock, atomic_write_text
from broker_layout import broker_home

log = logging.getLogger(__name__)

STATUSES = frozenset(
    {"completed", "failed", "blocked", "rejected", "unavailable", "handed_off", "orphaned", "cancelled"}
)
_KEEP = 2000
_LOCK_TIMEOUT_SECONDS = 2.0
_EFFORT_RE = re.compile(r"-(low|medium|high|xhigh|max)$")
_DATE_RE = re.compile(r"-\d{8}$")
_VENDOR_PREFIX = (("gpt-", "codex"), ("claude-", "claude"), ("gemini-", "antigravity"))
_VENDOR_FAMILIES: dict[str, frozenset[str]] = {
    "codex": frozenset({"astra", "sol", "luna", "terra", "mini", "gpt"}),
    "claude": frozenset({"opus", "fable", "sonnet", "haiku"}),
    "antigravity": frozenset({"carbon", "neon", "hydrogen", "flash", "pro", "argon"}),
}


def _safe(fn):
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except Exception as exc:  # the ledger must never break a dispatch
            log.warning("run_ledger.%s failed: %s: %s", fn.__name__, type(exc).__name__, exc)
            return None

    return wrapper


def _dir(home: str | Path | None) -> Path:
    path = (Path(home) if home is not None else broker_home()) / "run-ledger"
    path.mkdir(parents=True, exist_ok=True)
    return path


def _load(path: Path, default: Any) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def _save(path: Path, data: Any) -> None:
    atomic_write_text(path, json.dumps(data, ensure_ascii=False, indent=1))


def _lock(base: Path) -> FileLock:
    return FileLock(base / "ledger.lock", timeout=_LOCK_TIMEOUT_SECONDS)


def _closed(base: Path) -> dict[str, list[str]]:
    data = _load(base / "closed.json", {})
    return {"tickets": list(data.get("tickets", [])), "decisions": list(data.get("decisions", []))}


def _resolve_project(project: Any, home: str | Path | None) -> str | None:
    if not isinstance(project, (str, Path)) or not str(project).strip():
        return None
    text = str(project).strip()
    # Native hooks pass the subagent's working directory: resolve it as a cwd, not as a name.
    if Path(text).is_absolute() and Path(text).is_dir():
        resolved = project_map._resolve_intake_project(None, "", text, home)[0]
        if resolved:
            return resolved
    return project_map._resolve_intake_project(text, "", None, home)[0]


def _clean(data: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in data.items() if v is not None}


USAGE_FIELDS = (
    "input_tokens",
    "output_tokens",
    "cache_read_input_tokens",
    "cache_creation_input_tokens",
    "total_tokens",
)


def _usage_clean(usage: Any) -> dict[str, int] | None:
    """Keep only the known token counters that are real non-negative ints."""
    if not isinstance(usage, dict):
        return None
    out = {
        k: usage[k]
        for k in USAGE_FIELDS
        if isinstance(usage.get(k), int) and not isinstance(usage.get(k), bool) and usage[k] >= 0
    }
    return out or None


def _refs(entry: dict[str, Any]) -> dict[str, Any]:
    al = entry.get("aliases", {})
    return _clean(
        {
            "attempt": entry["ticket"],
            "package": entry.get("work_package_id"),
            "request": al.get("request_id"),
            "receipt": al.get("receipt"),
        }
    )


@_safe
def ticket_id(*, request_id: str | None = None, agent_id: str | None = None) -> str:
    if request_id:
        raw = f"run-{request_id}"
    elif agent_id:
        raw = f"native-{agent_id}"
    else:
        raw = f"run-{uuid.uuid4().hex}"
    return re.sub(r"[^A-Za-z0-9_.:-]", "-", raw)[:100]


@_safe
def open_run(
    *,
    project: str,
    lane: str,
    task_kind: str | None = None,
    work_package_id: str | None = None,
    model: str | None = None,
    effort: str | None = None,
    surface: str | None = None,
    goal: str | None = None,
    allowed_files: list[str] | None = None,
    host: str | None = None,
    session_id: str | None = None,
    request_id: str | None = None,
    receipt: str | None = None,
    agent_id: str | None = None,
    why: str | None = None,
    ticket: str | None = None,
    home: str | Path | None = None,
) -> str | None:
    pid = _resolve_project(project, home)
    if pid is None:
        return None
    tid = ticket or ticket_id(request_id=request_id, agent_id=agent_id)
    base = _dir(home)
    with _lock(base):
        opened = _load(base / "open.json", {})
        if tid in opened or tid in _closed(base)["tickets"]:
            return tid
        entry = _clean(
            {
                "ticket": tid,
                "ts": time.time(),
                "project": pid,
                "lane": lane,
                "model": model,
                "effort": effort,
                "work_package_id": work_package_id,
                "session_id": session_id,
                "host": host,
                "aliases": _clean({"request_id": request_id, "agent_id": agent_id, "receipt": receipt}),
            }
        )
        payload = _clean(
            {
                "model": model,
                "effort": effort,
                "lane": lane,
                "surface": surface,
                "task_kind": task_kind,
                "work_package_id": work_package_id,
                "goal": goal,
                "allowed_files": allowed_files,
                "ticket": tid,
                "host": host,
                "why": why,
            }
        )
        project_map.record(
            pid,
            "attempt.started",
            payload,
            refs=_refs(entry),
            actor=_clean({"host": host, "model": model, "effort": effort, "lane": lane}),
            event_id=f"{tid}.start",
            home=home,
        )
        opened[tid] = entry
        _save(base / "open.json", opened)
    return tid


def _find(opened: dict[str, Any], agent_id: str | None, request_id: str | None, receipt: str | None) -> str | None:
    want = _clean({"agent_id": agent_id, "request_id": request_id, "receipt": receipt})
    if not want:
        return None
    for tid, entry in opened.items():
        al = entry.get("aliases", {})
        if any(al.get(k) == v for k, v in want.items()):
            return tid
    return None


@_safe
def link(
    ticket: str,
    *,
    agent_id: str | None = None,
    request_id: str | None = None,
    receipt: str | None = None,
    home: str | Path | None = None,
) -> bool:
    base = _dir(home)
    with _lock(base):
        opened = _load(base / "open.json", {})
        if ticket not in opened:
            return False
        opened[ticket].setdefault("aliases", {}).update(
            _clean({"agent_id": agent_id, "request_id": request_id, "receipt": receipt})
        )
        _save(base / "open.json", opened)
    return True


@_safe
def find(
    *,
    agent_id: str | None = None,
    request_id: str | None = None,
    receipt: str | None = None,
    home: str | Path | None = None,
) -> str | None:
    return _find(_load(_dir(home) / "open.json", {}), agent_id, request_id, receipt)


@_safe
def get_open(ticket: str, *, home: str | Path | None = None) -> dict[str, Any] | None:
    base = _dir(home)
    with _lock(base):
        opened = _load(base / "open.json", {})
    entry = opened.get(ticket) if isinstance(opened, dict) else None
    return dict(entry) if isinstance(entry, dict) else None


@_safe
def latch_native(
    *, host: str, model: str, why: str, home: str | Path | None = None
) -> bool:
    h = str(host or "").strip().lower()
    m = str(model or "").strip().lower()
    if not h or not m:
        return False
    base = _dir(home)
    path = base / "native-latch.json"
    with _lock(base):
        data = _load(path, {})
        if not isinstance(data, dict):
            data = {}
        data[f"{h}:{m}"] = {
            "host": h,
            "model": m,
            "ts": time.time(),
            "why": str(why or "")[:500],
        }
        _save(path, data)
    return True


@_safe
def native_latched(
    *,
    host: str,
    model: str,
    ttl_s: float = 86400,
    now: float | None = None,
    home: str | Path | None = None,
) -> bool:
    h = str(host or "").strip().lower()
    m = str(model or "").strip().lower()
    if not h or not m or ttl_s <= 0:
        return False
    check_now = time.time() if now is None else float(now)
    base = _dir(home)
    with _lock(base):
        data = _load(base / "native-latch.json", {})
    if not isinstance(data, dict):
        return False
    entry = data.get(f"{h}:{m}")
    if not isinstance(entry, dict):
        return False
    ts = entry.get("ts")
    if not isinstance(ts, (int, float)) or isinstance(ts, bool):
        return False
    return (check_now - float(ts)) < ttl_s


def _norm(model: str) -> str:
    m = model.strip().lower().replace("[1m]", "")
    m = _EFFORT_RE.sub("", m)
    return _DATE_RE.sub("", m)


@_safe
def model_matches(requested: str | None, observed: str | None) -> bool:
    if not requested or not requested.strip():
        return True
    req, obs = _norm(requested), _norm(observed or "")
    if re.fullmatch(r"[a-z]+", req):
        vendor = next((v for p, v in _VENDOR_PREFIX if obs.startswith(p)), None)
        if vendor and req not in _VENDOR_FAMILIES.get(vendor, frozenset()):
            return True  # an alias such as "best" names no family to compare
        return re.search(rf"(?<![a-z]){req}(?![a-z])", obs) is not None
    if req == obs:
        return True
    parsed = []
    for m in (req, obs):
        vendor = next((v for p, v in _VENDOR_PREFIX if m.startswith(p)), None)
        parsed.append(model_releases.parse(vendor, m) if vendor else None)
    a, b = parsed
    return bool(a and b and a.vendor == b.vendor and a.family == b.family and a.version == b.version)


def _finish(
    base: Path,
    opened: dict[str, Any],
    tid: str,
    *,
    status: str,
    why: str | None,
    why_not: str | None,
    observed_model: str | None,
    observed_effort: str | None,
    attestation: Any,
    fallback: Any,
    checks: list[dict[str, str]] | None,
    summary: str | None,
    error: str | None,
    changed_files: list[str] | None,
    home: str | Path | None,
    now: float,
    usage: dict[str, Any] | None = None,
) -> dict[str, Any]:
    if status not in STATUSES:
        raise ValueError(f"bad status {status!r}")
    entry = opened[tid]
    requested = entry.get("model")
    if observed_model and model_matches(requested, observed_model) is False:
        status = "rejected"
        note = f"observed model {observed_model} differs from requested {requested}"
        why = f"{why}; {note}" if why else note

    regressions: list[dict[str, str]] = []
    stored: dict[str, Any] | None = None
    if checks:
        stored = _load(base / "checks.json", {})
        seen = stored.setdefault(entry["project"], {})
        for chk in checks:
            cmd, st = chk["command"], chk["status"]
            prev = seen.get(cmd)
            if prev and prev["status"] == "passed" and st == "failed":
                regressions.append({"check": cmd, "last_passed": prev["ticket"]})
            seen[cmd] = {"status": st, "ticket": tid}

    payload = _clean(
        {
            "status": status,
            "summary": summary,
            "error": error,
            "checks": checks,
            "regressions": regressions if checks else None,
            "changed_files": changed_files,
            "duration_s": round(max(0.0, now - entry["ts"]), 3),
            "ticket": tid,
            "why": why,
            "why_not": why_not,
            "fallback": fallback,
            "usage": _usage_clean(usage),
            "observed_model": observed_model,
            "observed_effort": observed_effort,
            "attestation": attestation,
            "lane": entry.get("lane"),
        }
    )
    project_map.record(
        entry["project"],
        "attempt.finished",
        payload,
        refs=_refs(entry),
        actor=_clean(
            {
                "host": entry.get("host"),
                "model": observed_model or requested,
                "effort": observed_effort or entry.get("effort"),
                "lane": entry.get("lane"),
            }
        ),
        event_id=f"{tid}.finish",
        home=home,
    )
    if stored is not None:
        _save(base / "checks.json", stored)
    del opened[tid]
    _save(base / "open.json", opened)
    done = _closed(base)
    done["tickets"] = (done["tickets"] + [tid])[-_KEEP:]
    _save(base / "closed.json", done)
    return payload


@_safe
def close_run(
    ticket: str,
    *,
    status: str,
    why: str | None = None,
    why_not: str | None = None,
    observed_model: str | None = None,
    observed_effort: str | None = None,
    attestation: Any = None,
    fallback: Any = None,
    checks: list[dict[str, str]] | None = None,
    summary: str | None = None,
    error: str | None = None,
    changed_files: list[str] | None = None,
    usage: dict[str, Any] | None = None,
    home: str | Path | None = None,
) -> dict[str, Any] | None:
    base = _dir(home)
    with _lock(base):
        opened = _load(base / "open.json", {})
        if ticket not in opened:
            return None
        return _finish(
            base,
            opened,
            ticket,
            status=status,
            why=why,
            why_not=why_not,
            observed_model=observed_model,
            observed_effort=observed_effort,
            attestation=attestation,
            fallback=fallback,
            checks=checks,
            summary=summary,
            error=error,
            changed_files=changed_files,
            home=home,
            now=time.time(),
            usage=usage,
        )


@_safe
def sweep_orphans(
    *, max_age_s: float = 21600, now: float | None = None, home: str | Path | None = None
) -> list[str]:
    now = time.time() if now is None else now
    base = _dir(home)
    swept: list[str] = []
    with _lock(base):
        opened = _load(base / "open.json", {})
        old: list[str] = []
        bad: list[str] = []
        for t, e in opened.items():
            ts = e.get("ts") if isinstance(e, dict) else None
            if isinstance(ts, bool) or not isinstance(ts, (int, float)):
                bad.append(t)
            elif now - ts > max_age_s:
                old.append(t)
        if bad:
            log.warning("run_ledger.sweep_orphans skipped %d entries without a numeric ts: %s", len(bad), bad[:5])
        for tid in old:
            try:
                _finish(
                    base,
                    opened,
                    tid,
                    status="orphaned",
                    why=f"no finish event within {max_age_s / 3600:g} h",
                    why_not=None,
                    observed_model=None,
                    observed_effort=None,
                    attestation=None,
                    fallback=None,
                    checks=None,
                    summary=None,
                    error=None,
                    changed_files=None,
                    home=home,
                    now=now,
                )
                swept.append(tid)
            except Exception as exc:
                log.warning("run_ledger.sweep_orphans %s failed: %s", tid, exc)
    return swept


@_safe
def record_decision(
    *,
    project: str,
    work_package_id: str,
    complexity: str | None = None,
    title: str | None = None,
    proposed_choice: str | None = None,
    options: list[Any] | None = None,
    questions: list[str] | None = None,
    evaluator_model: str | None = None,
    evaluator_verdict: str | None = None,
    final_model: str | None = None,
    verdict: str | None = None,
    rationale: str | None = None,
    risks: list[str] | None = None,
    why_not: str | None = None,
    effort: str | None = None,
    summary: str | None = None,
    home: str | Path | None = None,
) -> str | None:
    pid = _resolve_project(project, home)
    if pid is None or not work_package_id:
        return None
    digest = hashlib.sha256(f"{pid}|{verdict}|{final_model}".encode("utf-8")).hexdigest()[:10]
    wp = re.sub(r"[^A-Za-z0-9_.:-]", "-", work_package_id)[:90]
    eid = f"decision-{wp}-{digest}"
    base = _dir(home)
    with _lock(base):
        done = _closed(base)
        if eid in done["decisions"]:
            return eid
        payload = _clean(
            {
                "complexity": complexity,
                "title": title,
                "proposed_choice": proposed_choice,
                "options": options,
                "questions": questions,
                "evaluator_model": evaluator_model,
                "evaluator_verdict": evaluator_verdict,
                "final_model": final_model,
                "verdict": verdict,
                "rationale": rationale,
                "risks": risks,
                "why_not": why_not,
                "effort": effort,
                "summary": summary,
                "work_package_id": work_package_id,
            }
        )
        project_map.record(
            pid,
            "decision.recorded",
            payload,
            refs={"package": work_package_id},
            actor=_clean({"model": final_model, "effort": effort}),
            event_id=eid,
            home=home,
        )
        done["decisions"] = (done["decisions"] + [eid])[-_KEEP:]
        _save(base / "closed.json", done)
    return eid
