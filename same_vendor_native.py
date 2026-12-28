"""Same-vendor native routing decision (WP-203).

When a labour or review mix slot names a model from the calling host's own
vendor and the package is read-only, the host can spawn its own read-only
subagent with the exact model and effort instead of a nested CLI run.
"""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any

import model_releases
import run_ledger

_READ_ONLY_KINDS = frozenset({"research", "search", "quick_check", "review", "sanity_check"})
_WRITE_MODES = frozenset({"accept-edits", "acceptedits", "workspace-write", "danger-full-access"})
_CLAUDE_ALIASES = frozenset({"opus", "sonnet", "haiku", "fable"})
_EFFORTS = frozenset({"low", "medium", "high", "xhigh", "max"})
_OFF_VALUES = frozenset({"0", "false", "off", "no"})
_ON_VALUES = frozenset({"1", "true", "on", "yes"})
_DEFAULT_OFF_WHY = (
    "same-vendor native is off by default (decision WP-211); "
    "set AGENT_BROKER_SAME_VENDOR_NATIVE=1 to opt in"
)
_WRITES_WHY = "writes stay on Switchboard until native containment is proven (WP-203)"


def _no(why: str | None) -> dict[str, Any]:
    return {"native": False, "why_not": why}


def _norm(value: Any) -> str:
    return str(value or "").strip().lower()


def _mode_writes(mode: Any) -> bool:
    m = _norm(mode).replace("_", "-")
    return m in _WRITE_MODES or m.replace("-", "") in _WRITE_MODES


def _claude_alias(slot_model: str) -> str | None:
    if slot_model in _CLAUDE_ALIASES:
        return slot_model
    rel = model_releases.parse("claude", slot_model)
    if rel is not None and rel.family in _CLAUDE_ALIASES:
        return rel.family
    return None


def _toml_fields(path: Path) -> dict[str, str]:
    text = path.read_text(encoding="utf-8")
    try:
        import tomllib  # type: ignore[import-not-found]
    except ImportError:
        tomllib = None  # type: ignore[assignment]
    if tomllib is not None:
        data = tomllib.loads(text)
        return {
            k: str(data.get(k) or "")
            for k in ("sandbox_mode", "model", "model_reasoning_effort")
        }
    out: dict[str, str] = {}
    for key in ("sandbox_mode", "model", "model_reasoning_effort"):
        m = re.search(rf"^\s*{key}\s*=\s*[\"']([^\"']*)[\"']", text, re.MULTILINE)
        out[key] = m.group(1) if m else ""
    return out


def _codex_role(slot_model: str, slot_effort: str, agents_dir: Path | None) -> str | None:
    base = agents_dir if agents_dir is not None else Path.home() / ".codex" / "agents"
    if not base.is_dir():
        return None
    for path in sorted(base.glob("*.toml")):
        try:
            f = _toml_fields(path)
        except Exception:  # noqa: BLE001 - unreadable role files simply do not qualify
            continue
        if (
            f["sandbox_mode"] == "read-only"
            and f["model"] == slot_model
            and f["model_reasoning_effort"] == slot_effort
        ):
            return path.stem
    return None


def decide(
    *,
    caller_host: Any,
    slot_agent: Any,
    slot_model: Any,
    slot_effort: Any,
    task_kind: Any,
    mode: Any,
    has_writes: bool,
    home: Any = None,
    codex_agents_dir: Any = None,
) -> dict[str, Any]:
    try:
        host = _norm(caller_host)
        agent = _norm(slot_agent)
        if host not in {"claude", "codex"} or host != agent:
            return _no(None)
        flag = _norm(os.environ.get("AGENT_BROKER_SAME_VENDOR_NATIVE"))
        if flag in _OFF_VALUES:
            return _no("disabled by AGENT_BROKER_SAME_VENDOR_NATIVE")
        if flag not in _ON_VALUES:
            return _no(_DEFAULT_OFF_WHY)
        kind = _norm(task_kind)
        if kind not in _READ_ONLY_KINDS:
            return _no(f"task kind {kind or 'unknown'} is not read-only")
        if has_writes or _mode_writes(mode):
            return _no(_WRITES_WHY)
        model = _norm(slot_model)
        effort = _norm(slot_effort)
        if host == "claude":
            alias = _claude_alias(model)
            if alias is None:
                return _no(f"cannot map {model or 'unknown'} to a Claude alias")
            if effort not in _EFFORTS:
                return _no(f"effort {effort or 'unset'} cannot be pinned on a Claude subagent")
            native_role, native_model, native_effort = "Explore", alias, effort
        else:
            agents_dir = Path(codex_agents_dir) if codex_agents_dir is not None else None
            stem = _codex_role(model, effort, agents_dir)
            if stem is None:
                return _no(f"no read-only Codex role pins {model or 'unknown'}/{effort or 'unset'}")
            native_role, native_model, native_effort = stem, model, effort
        if run_ledger.native_latched(host=host, model=native_model, home=home):
            return _no(f"native {host}:{native_model} latched after a model mismatch")
        return {
            "native": True,
            "why_not": None,
            "native_role": native_role,
            "role": "reader",
            "native_model": native_model,
            "native_effort": native_effort,
            "why": (
                f"same-vendor native: {host} slot {model}/{effort} -> "
                f"{native_role} {native_model}/{native_effort} (read-only)"
            ),
        }
    except Exception as exc:  # noqa: BLE001 - the decision must never break routing
        return _no(f"same-vendor check failed: {type(exc).__name__}")
