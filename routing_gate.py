"""Routing gate for native-first labour and opposite-vendor consultations.

Dependency-free (stdlib only). Invoked by the host (Codex/Claude Code) as a
command hook: JSON on stdin, JSON on stdout. Both hosts use the same
`hooks.<Event>[].hooks[]` structural shape and the same Stop decision shape
(`{"decision": "block", "reason": "..."}` to block once, `{}` to allow).
PreToolUse atomically records direct labour and denies work beyond a bounded
threshold until a managed native cheap-role agent starts or the brain registers
a package override. PostToolUse quarantines oversized MCP responses before they
enter brain context.
Codex replaces the result with block feedback; Claude uses its host-specific
``updatedToolOutput`` response.

Design constraints (hard, repeat-checked):
- Fail-open: any doubt (unreachable ledger, re-entrant stop, missing session id)
  allows rather than blocks.
- Stop is loop-bounded: a session is blocked at most once; the second Stop call
  for the same unresolved session allows. PreToolUse can deny repeatedly, but
  native Agent/Task creation remains unblocked so it always has an exit path.
- Never parses arbitrary transcript files -- only scans the `last_assistant_message`
  string the host hook payload already provides, via narrow regexes.
- Native receipts are host-attested from SubagentStart/SubagentStop events. Broker
  receipts remain ledger-attested; neither trusts an agent's prose identity.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import shlex
import sqlite3
import subprocess
import sys
import time
import uuid
from pathlib import Path

try:
    from switchboard_version import BROKER_VERSION
except Exception:  # noqa: BLE001 - the gate must load even from a partial install
    BROKER_VERSION = "unknown"

import atomic_io
import availability_reset

BROKER_HOME = Path(os.environ.get("AGENT_BROKER_HOME", Path.home() / ".agent-broker"))
STATE_DIR = BROKER_HOME / "routing-gate"
DB_PATH = BROKER_HOME / "state.sqlite"
EVIDENCE_DIR = BROKER_HOME / "context-evidence"


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, str(default)))
    except (TypeError, ValueError):
        return default


STATE_TTL_SECONDS = 24 * 60 * 60
# The allowance covers non-mutating micro-work only: reading your own handoff and
# adjudicating a premise or two before the first delegation. It was ten, which in
# practice exempted almost every real turn -- a brain finished the whole task inside
# the allowance and the gate never engaged. Four is enough to orient and no more.
DIRECT_LABOUR_LIMIT_DEFAULT = 4
DIRECT_LABOUR_LIMIT = max(
    1, _env_int("AGENT_BROKER_DIRECT_LABOUR_LIMIT", DIRECT_LABOUR_LIMIT_DEFAULT)
)
GATE_MODE_ENV = "AGENT_BROKER_GATE_MODE"
# How long a hook waits for the per-session state lock before failing open. See
# _update_state for why this is a trade rather than a bug.
STATE_LOCK_TIMEOUT_SECONDS = max(
    1.0, float(os.environ.get("AGENT_BROKER_STATE_LOCK_TIMEOUT") or 4.0)
)


def gate_mode() -> str:
    """`enforce` (deny past the allowance) or `warn` (log the denial, allow the call).

    `warn` exists for one shakedown session after a policy change: a gate that starts
    denying on day one of a new classifier gets disabled by the user, and a disabled
    gate enforces nothing at all."""
    mode = str(os.environ.get(GATE_MODE_ENV, "enforce")).strip().lower()
    return "warn" if mode in {"warn", "warning", "shadow", "observe"} else "enforce"


def native_flash_skip_mode() -> str:
    """`enforce` (default), `warn`, or `off`."""
    mode = str(os.environ.get(NATIVE_FLASH_SKIP_ENV, "enforce")).strip().lower()
    if mode in {"off", "disable", "disabled", "false", "0"}:
        return "off"
    if mode in {"warn", "warning", "shadow", "observe"}:
        return "warn"
    return "enforce"


def effective_direct_labour_limit() -> int:
    """The allowance actually applied.

    The configured value is honoured rather than silently clamped: this env var is
    owner-facing configuration, and an owner who sets 10 should get 10. The risk it
    creates -- `AGENT_BROKER_DIRECT_LABOUR_LIMIT=999` quietly turning the policy off
    while every report still claims the gate is active -- is handled by making it
    LOUD instead of impossible; see `policy_is_relaxed()`, which surfaces in the
    per-turn status line and in routing-report."""
    return DIRECT_LABOUR_LIMIT


def policy_is_relaxed() -> bool:
    """True when the running configuration is weaker than the shipped default."""
    return gate_mode() == "warn" or DIRECT_LABOUR_LIMIT > DIRECT_LABOUR_LIMIT_DEFAULT


OVERRIDE_MAX_BUDGET_DEFAULT = 6
OVERRIDE_HOURLY_BUDGET_DEFAULT = 12
OVERRIDE_CAP_ENV = "AGENT_BROKER_OVERRIDE_CAP"


def override_cap_mode() -> str:
    """`enforce` (default), `warn`, or `off`."""
    mode = str(os.environ.get(OVERRIDE_CAP_ENV, "enforce")).strip().lower()
    if mode in {"off", "disable", "disabled", "false", "0"}:
        return "off"
    if mode in {"warn", "warning", "shadow", "observe"}:
        return "warn"
    return "enforce"


def override_max_budget() -> int:
    configured = _env_int("AGENT_BROKER_OVERRIDE_MAX_BUDGET", OVERRIDE_MAX_BUDGET_DEFAULT)
    if override_cap_mode() != "off":
        configured = max(1, min(12, configured))
    return max(effective_direct_labour_limit(), configured)


def override_hourly_budget() -> int:
    configured = _env_int("AGENT_BROKER_OVERRIDE_HOURLY_BUDGET", OVERRIDE_HOURLY_BUDGET_DEFAULT)
    return max(1, min(48, configured))


def _clamp_override_budget(budget: int | None) -> int | None:
    if budget is None:
        return None
    try:
        val = int(budget)
    except (TypeError, ValueError):
        return None
    return max(effective_direct_labour_limit(), min(val, override_max_budget()))


CONTEXT_INGRESS_MAX_CHARS = max(
    2_000, _env_int("AGENT_BROKER_CONTEXT_INGRESS_MAX_CHARS", 8_000)
)
CONTEXT_EVIDENCE_MAX_CHARS = max(
    CONTEXT_INGRESS_MAX_CHARS,
    _env_int("AGENT_BROKER_CONTEXT_EVIDENCE_MAX_CHARS", 5_000_000),
)

MUTATING_TOOL_NAMES = {
    "edit", "write", "multiedit", "notebookedit", "apply_patch", "applypatch", "patch",
}
SHELL_TOOL_NAMES = {"bash", "shell", "exec", "run_command", "localshell", "terminal", "powershell"}
READ_TOOL_NAMES = {"read", "readfile", "read_file"}
SEARCH_TOOL_NAMES = {"grep", "glob", "find", "search", "search_files"}
WEB_RESEARCH_TOOL_NAMES = {"webfetch", "websearch"}
DELEGATION_TOOL_NAMES = {"agent", "task", "spawn_agent", "followup_task"}
COORDINATION_TOOL_NAMES = {
    "send_message", "sendmessage", "send-message",
    "wait_agent", "list_agents", "interrupt_agent",
}
NATIVE_FLASH_SKIP_ENV = "AGENT_BROKER_NATIVE_FLASH_SKIP"
FLASH_SKIP_RE = re.compile(
    r"flash_skip:\s*(host-tools|unshared-state|flash-failed|flash-unavailable|atomic-oversize|mix-assigned):\s*(\S[^\n]{7,})",
    re.IGNORECASE,
)
MIX_RECEIPT_RE = re.compile(r"^mix:([0-9a-f]{32})$", re.IGNORECASE)
FLASH_UNAVAILABLE_TTL_SECONDS = 30 * 60
FLASH_AVAILABILITY_OUTCOMES = {
    "unavailable_pre_mutation",
    "unavailable",
    "flash_unavailable",
    "flash-unavailable",
    "provider_unavailable",
    "model_unavailable",
    "service_unavailable",
    "cli_missing",
    "quota",
    "quota_exceeded",
    "rate_limit",
    "rate_limited",
    "timeout",
    "timed_out",
    "deadline_exceeded",
    "subscription_disabled",
    "organization_disabled",
    "family_access_unavailable",
}
FLASH_IN_PROGRESS_OUTCOMES = {"queued", "running", "pending", "async_started"}
WORK_PACKAGE_TOKEN_RE = re.compile(r"(?<![A-Za-z0-9_-])(WP-[A-Za-z0-9._-]+)", re.IGNORECASE)
FLASH_SKIP_HINT = (
    "Route this bounded package to Flash with route_agent_task "
    "(target_agent='antigravity', surface='cli', target_model='hydrogen', "
    "effort='high'; 'xhigh' for heavier packages). "
    "If the package needs the repo's tests, resend it with stage_repo=true. "
    "Or add one line `flash_skip: <host-tools|unshared-state|flash-failed|flash-unavailable|atomic-oversize>:<evidence>`; "
    "flash-failed/unavailable must cite the broker receipt."
)
STANDARD_HOST_TOOLS = {
    "bash", "shell", "powershell", "read", "grep", "glob",
    "edit", "write", "apply_patch", "exec", "execute", "view_image", "search",
}
# Bounded-request cap for a delegation call that explicitly names a flagship
# model (fable/opus). Single source of truth: agent_broker_mcp.py's
# DECISION_PROVIDER_PROMPT_MAX_BYTES is set equal to this constant where
# import order allows (see WP-SB2), with a pinning test either way.
FLAGSHIP_PROMPT_MAX_BYTES = 14_000
# WP-SB8A item 6: a tiered cap. Up to FLAGSHIP_PROMPT_MAX_BYTES is allowed silently as
# before; between that and FLAGSHIP_PROMPT_EXTENDED_MAX_BYTES is allowed but logged and
# flagged in the permission reason so the extended budget is visible, not silent; past
# the extended cap the call is denied exactly as before, with both limits named.
FLAGSHIP_PROMPT_EXTENDED_MAX_BYTES = 42_000
SWITCHBOARD_CONTROL_SUFFIXES = {
    "consult_decision", "consult_codex", "consult_claude", "consult_gemini", "consult_antigravity",
    "queue_codex_request", "queue_claude_request", "request_status",
    "request_result", "route_agent_task",
}
# WP-SB8A item 3: these mcp__agent_switchboard__ tools are broker-probe/read-only
# lookups (evidence retrieval, status/result polling, catalog listing) rather than
# labour the gate should count as "evidence". Matched against the tool segment AFTER
# the mcp__agent_switchboard__ prefix (normalize_tool_name already folds the
# hyphenated Claude spelling to the same underscore form as Codex's).
SWITCHBOARD_EVIDENCE_EXEMPT_TOOLS = {
    "run_evidence_probe", "retrieve_shared_context", "resolve_model_request",
    "request_status", "request_result", "compact_topic",
    # Recording project lessons/memory is required by the rules (and prompted by the Stop
    # reminder), so it must never consume the direct-labour allowance.
    "project_brief", "record_work_memory",
}
CODE_GRAPH_TOOLS = {"code_graph", "code-graph"}
CODE_GRAPH_EXEMPT_OPS = {
    "locate",
    "expand",
    "path",
    "stats",
    "health",
    "find_text",
    "context_for",
}
PROJECT_MAP_TOOLS = {"project_map", "project-map"}
OWNER_RULES_TOOLS = {"owner_rules", "owner-rules"}
PROJECT_MAP_EXEMPT_OPS = {
    "brief",
    "search",
    "why",
    "relate",
    "timeline",
    "health",
    "intake",
    "open_issue",
    "record",
    "verify_anchor",
    "declare_area",
}
# WP-SB6: the narrower set of Switchboard tools a delegated child (a codex/claude CLI
# subprocess the broker itself launched, AGENT_BROKER_CHILD=1) is never allowed to call --
# a depth-1 adviser must answer from its brief, not spawn agents or open another
# consultation. Matched against tool names the same way SWITCHBOARD_CONTROL_SUFFIXES is:
# a bare name, or an mcp__agent_switchboard__ (or hyphenated mcp__agent-switchboard__,
# folded by normalize_tool_name) namespaced name ending in one of these.
CHILD_GUARD_SWITCHBOARD_SUFFIXES = {
    "consult_decision", "route_agent_task", "consult_codex", "consult_claude",
    "consult_gemini", "consult_antigravity", "queue_codex_request", "queue_claude_request",
    "project_brief", "project_map", "project-map", "owner_rules", "owner-rules",
}
CLAUDE_UNAVAILABLE_REASONS = {
    "quota",
    "subscription_disabled",
    "organization_disabled",
    "cli_missing",
    "family_access_unavailable",
    "provider_unavailable",
}
CLAUDE_CONSULT_TOOL_NAMES = {
    "mcp__agent_switchboard__consult_claude",
    "mcp__agent_switchboard__consult-claude",
    "mcp__agent_switchboard__queue_claude_request",
    "mcp__agent_switchboard__queue-claude-request",
}
ROUTE_AGENT_TASK_TOOL_NAMES = {
    "mcp__agent_switchboard__route_agent_task",
    "mcp__agent_switchboard__route-agent-task",
}
CLAUDE_AGENT_NAMES = {
    "claude",
    "claude_code",
    "claude-code",
    "claude_cli",
    "claude-cli",
    "claude_ext",
    "claude-ext",
    "claude_app",
    "claude-app",
}
CLAUDE_MODEL_ALIASES = {"fable", "opus", "sonnet", "haiku"}
CLAUDE_CIRCUIT_CONTEXT = (
    "Claude consultation is temporarily unavailable until the reset window passes. "
    "Before then, a needed second opinion may go to one bounded Gemini Hydrogen High package as a "
    "degraded, non-authoritative fallback (the brain keeps judgment). If the user explicitly asks "
    "for a Claude model, attempt it (retry_unavailable=true where supported) and report the real "
    "result - never call a model unavailable without a fresh attempt."
)
USER_CLAUDE_OVERRIDE_RE = re.compile(
    r"\b(?:use|try|ask|consult|run|route|send|call|with|via)\b.{0,30}\b(?:claude|opus|sonnet|haiku|fable)\b|"
    r"\b(?:claude|opus|sonnet|haiku|fable)\b.{0,30}\b(?:use|try|ask|consult|run|route|send|call|with|via)\b",
    re.IGNORECASE | re.DOTALL,
)


def format_claude_circuit_context(marker: dict | None) -> str:
    """Render dynamic circuit breaker guidance for an active Claude failure marker."""
    if not isinstance(marker, dict):
        return CLAUDE_CIRCUIT_CONTEXT
    raw_model = str(marker.get("model") or "").strip()
    model_str = "(all models)" if not raw_model or raw_model == "*" else raw_model
    since = marker.get("since")
    since_str = availability_reset.fmt_utc(since) if since is not None else "earlier"
    until = marker.get("until")
    until_str = availability_reset.fmt_utc(until) if until is not None else "later"
    kind_str = str(marker.get("kind") or "quota")
    return (
        f"Claude {model_str} failed at {since_str} ({kind_str}); automatic routing skips it until "
        f"{until_str}, then the normal hierarchy applies again. Before then, a needed second "
        "opinion may go to one bounded Gemini Hydrogen High package as a degraded, non-authoritative "
        "fallback (the brain keeps judgment). If the user explicitly asks for a Claude model, "
        "attempt it (retry_unavailable=true where supported) and report the real result - "
        "never call a model unavailable without a fresh attempt."
    )

ROUTING_OVERRIDE_COMMAND_RE = re.compile(
    r"^\s*(?:&\s*)?(?:"
    r"\"(?:[^\"\r\n]*[\\/])?agent-switchboard(?:\.exe)?\""
    r"|'(?:[^'\r\n]*[\\/])?agent-switchboard(?:\.exe)?'"
    r"|(?:[^\s\"';&|\r\n]*[\\/])?agent-switchboard(?:\.exe)?"
    r"|(?:\"?\S*python(?:\.exe)?\"?\s+[\"']?[^;&|\r\n]*agent_broker_entry\.py[\"']?)"
    r")\s+routing-override(?:\s+[^;&|\r\n]*)?\s*$",
    re.IGNORECASE,
)
# Match ``agy`` only where a shell would treat it as the command being
# executed: at the start of a command or after a command separator. This is
# deliberately not a plain word search, so prose, arguments, and path checks
# such as ``Write-Output 'agy --help'`` or ``Test-Path C:\\tools\\agy.exe`` do
# not trip the gate.
DIRECT_AGY_COMMAND_RE = re.compile(
    r"(?:^|(?:&&|\|\||[;&|\r\n])\s*)"
    r"\s*(?:&\s*)?"
    r"(?:(?:command|exec|sudo)(?:\s+--?[A-Za-z0-9_-]+)*\s+)*"
    r"(?:env\s+(?:[A-Za-z_][A-Za-z0-9_]*=[^\s;&|]+\s+)*)?"
    r"(?:"
    r"\"(?:[^\"\r\n]*[\\/])?agy(?:\.exe)?\""
    r"|'(?:[^'\r\n]*[\\/])?agy(?:\.exe)?'"
    r"|(?:[^\s\"';&|]+[\\/])*agy(?:\.exe)?"
    r")(?=$|\s|[;&|])",
    re.IGNORECASE,
)
START_PROCESS_AGY_RE = re.compile(
    r"(?:^|(?:&&|\|\||[;&|\r\n])\s*)\s*"
    r"start-process\s+(?:-filepath\s+)?"
    r"(?:"
    r"\"(?:[^\"\r\n]*[\\/])?agy(?:\.exe)?\""
    r"|'(?:[^'\r\n]*[\\/])?agy(?:\.exe)?'"
    r"|(?:[^\s\"';&|]+[\\/])*agy(?:\.exe)?"
    r")(?=$|\s|[;&|])",
    re.IGNORECASE,
)
TEST_COMMAND_RE = re.compile(
    r"(?:^|[;&|]\s*)(?:python\s+-m\s+(?:unittest|pytest)|pytest|npm\s+test|"
    r"pnpm\s+test|yarn\s+test|cargo\s+test|go\s+test|dotnet\s+test)\b",
    re.IGNORECASE,
)
DOC_PATH_RE = re.compile(
    r"(?:^|[\\/])(?:docs?|documentation)(?:[\\/]|$)|\.(?:md|mdx|rst|txt)$",
    re.IGNORECASE,
)

# Conservative, explicit, testable in isolation -- deliberately narrow rather than
# trying to catch every possible mutating command. Each pattern targets a verb
# that mutates local/remote/user/service/file state; obvious read-only commands
# (status/list/get/show/ps/cat/ls/...) are deliberately not matched.
MUTATING_COMMAND_PATTERNS = [
    # version control writes
    re.compile(r"\bgit\s+(commit|push|merge|rebase|reset\s+--hard)\b"),
    # package installs
    re.compile(r"\b(npm|pnpm|yarn)\s+(install|ci|publish|add|remove|uninstall|run\s+deploy)\b"),
    re.compile(r"\bpip3?\s+(install|uninstall)\b"),
    re.compile(r"\b(apt|apt-get|yum|dnf|brew|choco|winget)\s+(install|remove|uninstall|upgrade)\b"),
    # remote / deployment
    re.compile(r"\bscp\b"),
    re.compile(
        r"\bssh\b.*\b(apt|apt-get|yum|dnf|systemctl|docker|podman|kubectl|terraform|"
        r"rm|mv|cp|mkdir|touch|chmod|chown|tee|useradd|usermod|userdel)\b"
    ),
    re.compile(r"\brsync\b"),
    re.compile(r"\b(deploy|terraform\s+apply|terraform\s+destroy|kubectl\s+apply)\b"),
    # containers / orchestration
    re.compile(r"\b(docker|podman)\s+(run|build|push|rm|rmi|exec|stop|kill|compose\s+up|compose\s+down)\b"),
    re.compile(r"\bkubectl\s+(apply|delete|create|patch|scale|rollout)\b"),
    # service / user management
    re.compile(r"\bsystemctl\s+(start|stop|restart|reload|enable|disable)\b"),
    re.compile(r"\b(useradd|userdel|usermod|adduser|deluser|passwd)\b"),
    # local filesystem mutation (bash/posix)
    re.compile(r"\b(rm|mv|cp|chmod|chown|mkdir|rmdir|touch)\b"),
    # PowerShell mutating cmdlets
    re.compile(r"\b(Set|New|Remove|Move|Copy)-[A-Za-z]+\b", re.IGNORECASE),
    re.compile(r"\bOut-File\b", re.IGNORECASE),
    # shell output redirection (file write), either shell family
    re.compile(r">>?\s*\S"),
]

ROUTING_AUDIT_SECTION_RE = re.compile(
    r"^#{1,6}\s+routing audit\b[^\n]*\n(.*?)(?=^#{1,6}\s|\Z)",
    re.IGNORECASE | re.MULTILINE | re.DOTALL,
)
UUID_RE = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")
BROKER_RECEIPT_RE = re.compile(
    rf"\bbroker\s*:\s*({UUID_RE.pattern})\b", re.IGNORECASE
)
NATIVE_RECEIPT_RE = re.compile(
    r"\bnative\s*:\s*([A-Za-z0-9][A-Za-z0-9_.:/-]{2,199})", re.IGNORECASE
)
STRUCTURED_OVERRIDE_RE = re.compile(
    r"\boverride:\s*brain\s*-\s*([A-Za-z0-9_.-]+)\s*:\s*(\S.{11,})",
    re.IGNORECASE,
)
AUDIT_PACKAGE_COUNT_RE = re.compile(
    r"^\s*(?:[-*]\s*)?packages\s*:\s*(\d+)\s*$", re.IGNORECASE | re.MULTILINE
)
AUDIT_ROW_RE = re.compile(
    r"^\s*(?:[-*]\s*|\|\s*)?(WP[A-Za-z0-9_.-]+|Consultation)\s*(?:\||:)(.*)$",
    re.IGNORECASE,
)
NATIVE_UNAVAILABLE_RE = re.compile(
    r"\bnative-unavailable\s*:\s*\S.{11,}", re.IGNORECASE
)
DIRECT_BRAIN_LABOUR_RE = re.compile(
    r"^\s*(?:[-*]\s*)?direct-brain-labour\s*:\s*"
    r"reads=(\d+)\s*\|\s*searches=(\d+)\s*\|\s*evidence=(\d+)\s*\|\s*"
    r"tests=(\d+)\s*\|\s*docs=(\d+)\s*\|\s*other=(\d+)\s*$",
    re.IGNORECASE | re.MULTILINE,
)
DIRECT_BRAIN_LABOUR_CATEGORIES = (
    "reads", "searches", "evidence", "tests", "docs", "other"
)
VALID_RESPONDER_PREFIXES = ("codex:", "claude:", "antigravity:")
NATIVE_CHEAP_AGENT_TYPES = {"explore", "explorer", "worker", "economy-worker"}
NATIVE_UNCHARGED_AGENT_TYPES = {"web-fetch"}
IMPORTANT_DECISION_RE = re.compile(
    r"\b(?:architect(?:ure|ural|ing)?|hard\s+diagnos(?:is|e)|"
    r"root\s+cause|security|authentication|authorization|payment|migration|"
    r"data[- ]loss|irreversible|critical\s+decision)\b",
    re.IGNORECASE,
)


def normalize_tool_name(name: str) -> str:
    """Canonicalize a tool name for classification.

    Lowercases the whole name. For an MCP-style ``mcp__<server>__<tool>``
    name, hyphens are folded to underscores ONLY in the ``<server>`` segment
    so that ``mcp__agent-switchboard__route_agent_task`` (Claude's live
    hyphenated namespace) and ``mcp__agent_switchboard__route_agent_task``
    (Codex's underscore namespace) classify identically. The split uses only
    the first two ``__`` separators, so a tool segment that itself contains
    ``__`` (or hyphens) is left untouched -- never a global hyphen/underscore
    replacement, which would collapse genuinely distinct tool names. Total:
    never raises, regardless of how many (or few) ``__`` separators appear.
    """
    text = str(name or "").strip().lower()
    if not text.startswith("mcp__"):
        return text
    parts = text.split("__", 2)
    if len(parts) < 3:
        return text
    prefix, server, tool = parts
    return f"{prefix}__{server.replace('-', '_')}__{tool}"


def _bare_collaboration_tool_name(normalized_name: str) -> str:
    """Map a normalized Codex collaboration tool name to its bare name.

    e.g. 'collaborationspawn_agent' -> 'spawn_agent',
         'collaborationfollowup_task' -> 'followup_task',
         'collaboration_spawn_agent' -> 'spawn_agent'.
    """
    text = str(normalized_name or "").strip().lower()
    if text.startswith("collaboration"):
        bare = text[len("collaboration"):]
        if bare.startswith(("_", ":", ".")):
            bare = bare[1:]
        return bare
    return text


def _hook_host(payload: dict) -> str:
    h = str(payload.get("_switchboard_host") or "").strip().lower()
    return h if h else "unknown"


def _session_path(session_id: str) -> Path:
    safe = re.sub(r"[^A-Za-z0-9_.-]", "_", session_id)[:200]
    return STATE_DIR / f"{safe}.json"


def _session_lock_path(session_id: str) -> Path:
    return _session_path(session_id).with_suffix(".lock")


def _session_log_path(session_id: str) -> Path:
    safe = re.sub(r"[^A-Za-z0-9_.-]", "_", session_id)[:200]
    return STATE_DIR / f"{safe}.log.jsonl"


def log_gate_decision(
    session_id: str,
    event: str,
    tool: str,
    category: str | None,
    decision: str,
    extra: dict | None = None,
) -> None:
    """Append one JSON decision record per line to the session's local log.

    Records classification/decision metadata only: never tool arguments,
    prompts, command strings, file contents, or tool output. Must never
    raise -- a logging failure is not allowed to affect gate behaviour.
    """
    try:
        session_id = str(session_id or "").strip()
        if not session_id:
            return
        record = {
            "ts": time.time(),
            "event": str(event or ""),
            "tool": str(tool or ""),
            "category": None if category is None else str(category),
            "decision": str(decision or ""),
        }
        if extra:
            for key, value in extra.items():
                key = str(key)
                if key not in record:
                    record[key] = value
        path = _session_log_path(session_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, ensure_ascii=False, default=str) + "\n")
    except Exception:  # noqa: BLE001 - logging must never affect gate behaviour
        pass


_TELEMETRY_STR_LIMIT = 100
_TELEMETRY_REQUEST_RESULT_TOOL = "mcp__agent_switchboard__request_result"
_TELEMETRY_SAFE_TOKEN = re.compile(r"[^A-Za-z0-9_.:/ +-]")


def _telemetry_scalar(value: object) -> str | None:
    """A short metadata token, or None. Never carries free text: only a bounded,
    character-restricted single token is accepted."""
    if isinstance(value, bool) or value is None or isinstance(value, (dict, list, tuple)):
        return None
    text = str(value).strip()
    if not text or len(text) > _TELEMETRY_STR_LIMIT or _TELEMETRY_SAFE_TOKEN.search(text):
        return None
    return text


def _parse_projection_stub(text: str) -> dict | None:
    """Parse the ingress-quarantine stub's `projection: k=v | k=v` pairs."""
    marker = "projection:"
    index = text.find(marker)
    if index < 0:
        return None
    parsed: dict = {}
    for part in text[index + len(marker):].split(" | "):
        key, sep, value = part.strip().partition("=")
        key = key.strip()
        if sep and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key):
            parsed[key] = value.strip()
    return parsed or None


def _telemetry_result(payload: dict) -> dict | None:
    """Best-effort parse of the tool response into a dict. Never raises."""
    try:
        result = _extract_dispatch_result(payload)
        if isinstance(result, dict):
            return result
        response = payload.get("tool_response")
        texts: list[str] = []
        if isinstance(response, str):
            texts.append(response)
        elif isinstance(response, list):
            for block in response:
                texts.append(str(block.get("text") if isinstance(block, dict) else block))
        elif isinstance(response, dict):
            raw = response.get("content")
            if isinstance(raw, list):
                for block in raw:
                    texts.append(str(block.get("text") if isinstance(block, dict) else block))
            elif isinstance(raw, str):
                texts.append(raw)
        for text in texts:
            stub = _parse_projection_stub(text)
            if stub:
                return stub
    except Exception:  # noqa: BLE001
        pass
    return None


def _first_scalar(*candidates: object) -> str | None:
    for candidate in candidates:
        token = _telemetry_scalar(candidate)
        if token:
            return token
    return None


def _count_of(value: object) -> int | None:
    if isinstance(value, list):
        return len(value)
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.strip().isdigit():
        return int(value.strip())
    return None


def _gate_telemetry(normalized_tool: str, payload: dict) -> dict:
    """Metadata-only telemetry fields for route_agent_task / request_result.

    Values come from the broker's RESPONSE; the request's structured routing fields
    (target_agent/target_model/task_kind/mode) are only a fallback. Prompts,
    questions, file paths and criteria are never read. Must never raise."""
    try:
        if normalized_tool == CREDITABLE_DISPATCH_TOOL:
            kind = "route"
        elif normalized_tool == _TELEMETRY_REQUEST_RESULT_TOOL:
            kind = "result"
        else:
            return {}
        result = _telemetry_result(payload) or {}
        args = payload.get("tool_input")
        args = args if isinstance(args, dict) else {}
        fields: dict = {}
        if kind == "route":
            resolution = result.get("model_resolution")
            resolution = resolution if isinstance(resolution, dict) else {}
            pairs = {
                "target_agent": _first_scalar(result.get("target_agent"), args.get("target_agent")),
                "model": _first_scalar(
                    resolution.get("target_model"), resolution.get("resolved_model"),
                    result.get("attested_model"), result.get("model"), result.get("actual_model"),
                    args.get("target_model"),
                ),
                "task_kind": _first_scalar(result.get("task_kind"), args.get("task_kind")),
                "mode": _first_scalar(result.get("mode"), args.get("mode")),
            }
            worker = result.get("async_worker")
            if isinstance(worker, dict) or result.get("async") is True:
                pairs["async_status"] = _first_scalar(result.get("status"))
            fields.update({k: v for k, v in pairs.items() if v})
            return fields
        pairs = {
            "request_id": _first_scalar(result.get("request_id"), args.get("request_id")),
            "kind": _first_scalar(result.get("kind"), result.get("request_kind"), result.get("lane")),
            "state": _first_scalar(result.get("state"), result.get("status")),
            "outcome": _first_scalar(result.get("outcome")),
            "worker_status": _first_scalar(result.get("worker_status")),
            "disposition": _first_scalar(result.get("disposition")),
            "model": _first_scalar(result.get("attested_model"), result.get("model")),
        }
        fields.update({k: v for k, v in pairs.items() if v})
        count = _count_of(result.get("applied_files"))
        if count is None:
            count = _count_of(result.get("applied_files_count"))
        if count is not None:
            fields["applied_files_count"] = count
        return fields
    except Exception:  # noqa: BLE001 - telemetry must never affect gate behaviour
        return {}


def _read_state(session_id: str) -> dict:
    path = _session_path(session_id)
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


def _write_state(session_id: str, state: dict) -> None:
    atomic_io.atomic_write_text(_session_path(session_id), json.dumps(state))


def _update_state(session_id: str, update) -> dict | None:
    """Serialize hook-process read/modify/write cycles.

    Parallel native subagents can start and stop at nearly the same time. A
    short lock prevents one receipt from overwriting another; timeout is
    fail-open because hooks must never wedge the host session.

    That fail-open is a deliberate trade, and it has a real cost: a call that
    cannot take the lock in time is allowed AND not counted, so under heavy
    concurrency the allowance can be exceeded by the number of timed-out
    reservations. Wedging the user's session is still the worse failure, so the
    fix is to make the window small rather than to hold the lock indefinitely.
    One second was tight enough to lose races in a 12-way parallel test; a few
    seconds is invisible to a human but ample for a hook that only rewrites a
    small JSON file. Every fail-open is recorded with fail_open=True so the
    routing report can show when enforcement was actually skipped.
    """
    if not session_id:
        return None
    try:
        with atomic_io.FileLock(
            _session_lock_path(session_id), timeout=STATE_LOCK_TIMEOUT_SECONDS, stale_seconds=30.0
        ):
            state = _read_state(session_id)
            update(state)
            state["updated_at"] = time.time()
            _write_state(session_id, state)
            return state
    except Exception:  # noqa: BLE001
        return None


PROJECT_ID_KEY_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")


def _validate_project_counts_dict(d: Any) -> dict[str, int] | None:
    if not isinstance(d, dict) or len(d) > 16:
        return None
    res: dict[str, int] = {}
    for k, v in d.items():
        if not isinstance(k, str) or not PROJECT_ID_KEY_RE.fullmatch(k):
            return None
        if isinstance(v, bool) or not isinstance(v, int) or v < 0:
            return None
        res[k] = v
    return res


def _validate_project_reminded_dict(d: Any) -> dict[str, bool] | None:
    if not isinstance(d, dict) or len(d) > 16:
        return None
    res: dict[str, bool] = {}
    for k, v in d.items():
        if not isinstance(k, str) or not PROJECT_ID_KEY_RE.fullmatch(k):
            return None
        if v is not True:
            return None
        res[k] = True
    return res


def _validate_atlas_pointer_emitted_dict(d: Any) -> dict[str, bool] | None:
    if not isinstance(d, dict) or len(d) > 64:
        return None
    res: dict[str, bool] = {}
    for k, v in d.items():
        if not isinstance(k, str) or not k or len(k) > 64 or v is not True:
            return None
        res[k] = True
    return res


def _validate_active_decisions_emitted_dict(d: Any) -> dict[str, dict] | None:
    if not isinstance(d, dict) or len(d) > 16:
        return None
    res: dict[str, dict] = {}
    for k, v in d.items():
        if not isinstance(k, str) or not PROJECT_ID_KEY_RE.fullmatch(k) or not isinstance(v, dict):
            return None
        ts_val = v.get("ts")
        if isinstance(ts_val, bool) or not isinstance(ts_val, (int, float)):
            return None
        ts_num = float(ts_val)
        if not math.isfinite(ts_num):
            return None
        note_ids = v.get("note_ids")
        if (
            not isinstance(note_ids, list)
            or len(note_ids) > 200
            or not all(isinstance(nid, str) and 1 <= len(nid) <= 64 for nid in note_ids)
        ):
            return None
        res[k] = {"ts": ts_num, "note_ids": list(note_ids)}
    return res


def _validate_flash_receipt_records_dict(d: Any) -> dict[str, dict] | None:
    if not isinstance(d, dict) or len(d) > 100:
        return None
    res: dict[str, dict] = {}
    for k, v in d.items():
        if not isinstance(k, str) or not k or len(k) > 200 or not isinstance(v, dict):
            return None
        aliases = v.get("aliases")
        if not isinstance(aliases, list):
            aliases = []
        clean_aliases = [str(a)[:200] for a in aliases if isinstance(a, str) and a.strip()][:10]
        ts_val = v.get("ts")
        ts_num = (
            float(ts_val)
            if isinstance(ts_val, (int, float)) and not isinstance(ts_val, bool)
            else 0.0
        )
        cts_val = v.get("consumed_ts")
        cts_num = (
            float(cts_val)
            if isinstance(cts_val, (int, float)) and not isinstance(cts_val, bool)
            else None
        )
        res[k] = {
            "receipt": str(v.get("receipt") or "")[:200],
            "request_id": str(v.get("request_id") or "")[:200],
            "aliases": clean_aliases,
            "work_package_id": str(v.get("work_package_id") or "")[:200],
            "outcome": str(v.get("outcome") or "")[:100],
            "attempt_digest": str(v.get("attempt_digest") or "")[:64],
            "ts": ts_num,
            "consumed": bool(v.get("consumed")),
            "consumed_ts": cts_num,
            "consumed_agent_id": str(v.get("consumed_agent_id") or "")[:200],
        }
    return res


def _validate_authorized_native_agents_dict(d: Any) -> dict[str, dict] | None:
    if not isinstance(d, dict) or len(d) > 100:
        return None
    res: dict[str, dict] = {}
    for k, v in d.items():
        if not isinstance(k, str) or not k or len(k) > 200 or not isinstance(v, dict):
            return None
        wp_id = str(v.get("work_package_id") or "").strip()[:200]
        if not wp_id:
            return None
        ts_val = v.get("ts")
        ts_num = (
            float(ts_val)
            if isinstance(ts_val, (int, float)) and not isinstance(ts_val, bool)
            else 0.0
        )
        res[k] = {
            "agent_id": str(v.get("agent_id") or k)[:200],
            "work_package_id": wp_id,
            "receipt": str(v.get("receipt") or "")[:200],
            "ts": ts_num,
        }
    return res


def _validate_mix_assignments_dict(d: Any) -> dict[str, dict] | None:
    if not isinstance(d, dict) or len(d) > 100:
        return None
    res: dict[str, dict] = {}
    for k, v in d.items():
        if not isinstance(k, str) or not k or len(k) > 200 or not isinstance(v, dict):
            return None
        t_val = v.get("time")
        t_num = (
            float(t_val)
            if isinstance(t_val, (int, float)) and not isinstance(t_val, bool)
            else 0.0
        )
        entry: dict[str, Any] = {
            "role": str(v.get("role") or "")[:40],
            "native_role": str(v.get("native_role") or "")[:80],
            "work_package_id": str(v.get("work_package_id") or "")[:200],
            "consumed": bool(v.get("consumed")),
            "time": t_num,
        }
        nm_val = str(v.get("native_model") or "").strip()[:80]
        if nm_val:
            entry["native_model"] = nm_val
        ne_val = str(v.get("native_effort") or "").strip().lower()[:40]
        if ne_val:
            entry["native_effort"] = ne_val
        cts_val = v.get("consumed_ts")
        if isinstance(cts_val, (int, float)) and not isinstance(cts_val, bool):
            entry["consumed_ts"] = float(cts_val)
        linked_id = str(v.get("linked_agent_id") or "").strip()[:200]
        if linked_id:
            entry["linked_agent_id"] = linked_id
        res[k] = entry
    return res


def _validate_pending_native_spawns_list(raw: Any) -> list[dict] | None:
    if not isinstance(raw, list):
        return None
    out: list[dict] = []
    for item in raw[-20:]:
        if not isinstance(item, dict):
            continue
        ts_val = item.get("ts")
        ts_num = (
            float(ts_val)
            if isinstance(ts_val, (int, float)) and not isinstance(ts_val, bool)
            else 0.0
        )
        out.append({
            "tool_use_id": str(item.get("tool_use_id") or "").strip()[:200],
            "agent_type": str(item.get("agent_type") or "").strip().lower()[:80],
            "host": str(item.get("host") or "").strip().lower()[:40],
            "cwd": str(item.get("cwd") or "").strip()[:500],
            "model": str(item.get("model") or "").strip()[:80],
            "effort": str(item.get("effort") or "").strip().lower()[:40],
            "why": str(item.get("why") or "").strip()[:500],
            "mix_receipt": str(item.get("mix_receipt") or "").strip()[:200],
            "native_model": str(item.get("native_model") or "").strip()[:80],
            "native_effort": str(item.get("native_effort") or "").strip().lower()[:40],
            "ts": ts_num,
        })
    return out


def _validate_native_started_agents_dict(d: Any) -> dict[str, dict] | None:
    if not isinstance(d, dict) or len(d) > 100:
        return None
    res: dict[str, dict] = {}
    for k, v in d.items():
        if not isinstance(k, str) or not k or len(k) > 200 or not isinstance(v, dict):
            return None
        aid = str(v.get("agent_id") or k).strip()[:200]
        atype = str(v.get("agent_type") or "").strip()[:80]
        if not aid or not atype:
            return None
        entry: dict[str, Any] = {
            "agent_id": aid,
            "agent_type": atype,
            "turn_id": str(v.get("turn_id") or "")[:200],
            "start_turn_id": str(v.get("start_turn_id") or v.get("turn_id") or "")[:200],
            "model": str(v.get("model") or "")[:80],
            "turn_reset": True,
        }
        host_val = str(v.get("host") or "").strip().lower()[:40]
        if host_val:
            entry["host"] = host_val
        mix_rec = str(v.get("mix_receipt") or "").strip()[:200]
        if mix_rec:
            entry["mix_receipt"] = mix_rec
        req_mod = str(v.get("requested_model") or "").strip()[:80]
        if req_mod:
            entry["requested_model"] = req_mod
        res[k] = entry
    return res


def reset_turn_state(session_id: str) -> None:
    """Called on UserPromptSubmit: clear any mutation/blocked flags left over
    from a prior turn so they never leak into the new turn's Stop decision."""
    if not session_id:
        return
    def update(state: dict) -> None:
        # Provider availability is session-scoped, not turn-scoped. Preserve only the
        # validated enum marker while clearing all ordinary turn state. A different host
        # session has a different state file and therefore starts with a closed circuit.
        claude_unavailable = state.get("claude_unavailable")
        atlas_pointer_emitted = _validate_atlas_pointer_emitted_dict(
            state.get("atlas_pointer_emitted")
        )
        raw_pc = state.get("project_context")
        project_context = None
        if (
            isinstance(raw_pc, list)
            and len(raw_pc) <= 8
            and all(isinstance(x, str) and len(x) <= 64 for x in raw_pc)
        ):
            project_context = list(raw_pc)

        project_edits = _validate_project_counts_dict(state.get("project_edits"))
        project_noted = _validate_project_counts_dict(state.get("project_noted"))
        project_reminded = _validate_project_reminded_dict(state.get("project_reminded"))
        raw_ap = state.get("active_project")
        active_project = (
            raw_ap
            if isinstance(raw_ap, str) and PROJECT_ID_KEY_RE.fullmatch(raw_ap)
            else None
        )
        active_decisions_emitted = _validate_active_decisions_emitted_dict(
            state.get("active_decisions_emitted")
        )

        raw_rb = state.get("relief_budget")
        relief_budget = None
        if (
            isinstance(raw_rb, int)
            and not isinstance(raw_rb, bool)
            and effective_direct_labour_limit() <= raw_rb <= override_max_budget()
        ):
            relief_budget = raw_rb

        raw_cp = state.get("cited_paths")
        cited_paths = None
        if (
            isinstance(raw_cp, list)
            and len(raw_cp) <= 200
            and all(isinstance(x, str) and len(x) <= 260 for x in raw_cp)
        ):
            cited_paths = list(raw_cp)

        raw_fr = state.get("flash_receipts")
        flash_receipts = None
        if (
            isinstance(raw_fr, list)
            and len(raw_fr) <= 50
            and all(isinstance(x, str) and len(x) <= 200 for x in raw_fr)
        ):
            flash_receipts = list(raw_fr)

        flash_receipt_records = _validate_flash_receipt_records_dict(
            state.get("flash_receipt_records")
        )
        authorized_native_agents = _validate_authorized_native_agents_dict(
            state.get("authorized_native_agents")
        )
        mix_assignments = _validate_mix_assignments_dict(
            state.get("mix_assignments")
        )
        pending_native_spawns = _validate_pending_native_spawns_list(
            state.get("pending_native_spawns")
        )
        native_started_agents = _validate_native_started_agents_dict(
            state.get("native_started_agents")
        )

        raw_fsc = state.get("flash_skip_counts")
        flash_skip_counts = None
        if (
            isinstance(raw_fsc, dict)
            and len(raw_fsc) <= 20
            and all(isinstance(k, str) and isinstance(v, int) for k, v in raw_fsc.items())
        ):
            flash_skip_counts = dict(raw_fsc)

        last_consult = state.get("last_consult_decision_ts")
        last_consult_ts = None
        if isinstance(last_consult, (int, float)) and not isinstance(last_consult, bool):
            last_consult_ts = float(last_consult)

        raw_og = state.get("override_grants")
        override_grants = None
        if isinstance(raw_og, list):
            now = time.time()
            override_grants = [
                g
                for g in raw_og
                if isinstance(g, dict)
                and isinstance(g.get("ts"), (int, float))
                and not isinstance(g.get("ts"), bool)
                and isinstance(g.get("budget"), int)
                and not isinstance(g.get("budget"), bool)
                and (now - float(g["ts"])) < 3600.0
            ]

        state.clear()
        if isinstance(claude_unavailable, dict) and claude_unavailable.get("kind") in CLAUDE_UNAVAILABLE_REASONS:
            state["claude_unavailable"] = dict(claude_unavailable)
        elif claude_unavailable in CLAUDE_UNAVAILABLE_REASONS:
            state["claude_unavailable"] = claude_unavailable
        if project_context is not None:
            state["project_context"] = project_context
        if atlas_pointer_emitted:
            state["atlas_pointer_emitted"] = atlas_pointer_emitted
        if project_edits is not None:
            state["project_edits"] = project_edits
        if project_noted is not None:
            state["project_noted"] = project_noted
        if project_reminded is not None:
            state["project_reminded"] = project_reminded
        if active_project is not None:
            state["active_project"] = active_project
        if active_decisions_emitted:
            state["active_decisions_emitted"] = active_decisions_emitted
        if relief_budget is not None:
            state["relief_budget"] = relief_budget
        if cited_paths is not None:
            state["cited_paths"] = cited_paths
        if flash_receipts is not None:
            state["flash_receipts"] = flash_receipts
        if flash_receipt_records is not None:
            state["flash_receipt_records"] = flash_receipt_records
        if authorized_native_agents is not None:
            state["authorized_native_agents"] = authorized_native_agents
        if mix_assignments is not None:
            state["mix_assignments"] = mix_assignments
        if pending_native_spawns:
            state["pending_native_spawns"] = pending_native_spawns
        if native_started_agents:
            state["native_started_agents"] = native_started_agents
        if flash_skip_counts is not None:
            state["flash_skip_counts"] = flash_skip_counts
        if last_consult_ts is not None:
            state["last_consult_decision_ts"] = last_consult_ts
        if override_grants is not None:
            state["override_grants"] = override_grants

    _update_state(session_id, update)


def mark_mutated(session_id: str) -> dict | None:
    def update(state: dict) -> None:
        state["mutated"] = True
        state["mutation_count"] = int(state.get("mutation_count") or 0) + 1

    return _update_state(session_id, update)


def _valid_override_grants(raw_grants: object, now: float) -> list[dict]:
    """Return override grant dicts within the rolling 3600s window ending at `now`."""
    if not isinstance(raw_grants, list):
        return []
    return [
        g
        for g in raw_grants
        if isinstance(g, dict)
        and isinstance(g.get("ts"), (int, float))
        and not isinstance(g.get("ts"), bool)
        and isinstance(g.get("budget"), int)
        and not isinstance(g.get("budget"), bool)
        and (now - float(g["ts"])) < 3600.0
    ]


def _grant_used_calls(grant: dict) -> int:
    """Return used call count for a grant; legacy grants without 'used' count as budget."""
    raw_used = grant.get("used")
    if isinstance(raw_used, int) and not isinstance(raw_used, bool):
        return max(0, int(raw_used))
    return max(0, int(grant.get("budget") or 0))


def _override_cap_refusal_text(
    used: int, cap: int, valid_grants: list[dict], now: float
) -> str:
    """Format the hourly override cap refusal message using the oldest counted call."""
    counted_grants = [g for g in valid_grants if _grant_used_calls(g) > 0]
    source_grants = counted_grants if counted_grants else valid_grants
    if source_grants:
        oldest_ts = min(float(g["ts"]) for g in source_grants)
        wait_ts = oldest_ts + 3600.0
    else:
        wait_ts = now + 3600.0
    wait_str = availability_reset.fmt_utc(wait_ts, now=now)
    return (
        f"hourly override budget used ({used}/{cap} direct calls in the last hour); "
        "route this labour to Flash with route_agent_task (target_agent antigravity, "
        f"surface cli, target_model hydrogen, effort high; xhigh for heavier packages) or wait until {wait_str}"
    )


def _find_active_override_grant(state: dict) -> dict | None:
    grant_id = state.get("active_override_grant_id")
    if not isinstance(grant_id, str) or not grant_id:
        return None
    grants = state.get("override_grants")
    if not isinstance(grants, list):
        return None
    for g in grants:
        if isinstance(g, dict) and g.get("id") == grant_id:
            return g
    return None


def reserve_direct_labour(
    session_id: str,
    category: str,
    tool_use_id: str,
    host: str,
    cheap_subagent_call: bool,
    decision_out: dict | None = None,
) -> tuple[bool, dict] | None:
    """Atomically reserve one direct labour call before the host executes it.

    Reservation in PreToolUse closes the parallel-batch race and counts failed
    calls too. Claude identifies cheap subagent calls explicitly; Codex does not
    document that field, so calls are conservatively exempt while a cheap role
    is active to prevent the worker from deadlocking on its parent's state.
    """
    decision: dict[str, Any] = {
        "allowed": True,
        "override_cap_refused": False,
        "override_cap_warn": False,
        "refusal_reason": "",
    }

    def update(state: dict) -> None:
        if cheap_subagent_call:
            return
        if host != "claude" and _cheap_native_agent_active(state):
            return
        reservations = state.setdefault("direct_labour_reservations", {})
        if tool_use_id and tool_use_id in reservations:
            return
        since_relief = int(state.get("direct_labour_since_relief") or 0)
        limit = state.get("relief_budget") or effective_direct_labour_limit()
        if since_relief >= limit:
            decision["allowed"] = False
            state["labour_gate_denials"] = int(state.get("labour_gate_denials") or 0) + 1
            return

        is_override_block = bool(state.get("active_override_grant_id"))
        active_grant = _find_active_override_grant(state) if is_override_block else None
        if is_override_block:
            cap_mode = override_cap_mode()
            cap = override_hourly_budget()
            if cap_mode != "off":
                now = time.time()
                valid_grants = _valid_override_grants(state.get("override_grants"), now)
                used = sum(_grant_used_calls(g) for g in valid_grants)
                if used >= cap:
                    refusal_text = _override_cap_refusal_text(used, cap, valid_grants, now)
                    if cap_mode == "warn":
                        decision["override_cap_warn"] = True
                        decision["refusal_reason"] = refusal_text
                    else:
                        decision["allowed"] = False
                        decision["override_cap_refused"] = True
                        decision["refusal_reason"] = refusal_text
                        state["labour_gate_denials"] = int(state.get("labour_gate_denials") or 0) + 1
                        return

        counts = state.setdefault("direct_labour_counts", {})
        counts[category] = int(counts.get(category) or 0) + 1
        # Session-total counts (direct_labour_counts) never reset -- the audit floor
        # check depends on them staying monotonic for the whole session. The block
        # counts below are a separate, parallel tally that resets with every relief,
        # so the deny message can show what happened in THIS block (WP-SB8A item 5).
        block_counts = state.setdefault("direct_labour_block_counts", {})
        block_counts[category] = int(block_counts.get(category) or 0) + 1
        state["direct_labour_count"] = int(state.get("direct_labour_count") or 0) + 1
        state["direct_labour_since_relief"] = since_relief + 1
        if active_grant is not None:
            raw_used = active_grant.get("used")
            if isinstance(raw_used, int) and not isinstance(raw_used, bool):
                active_grant["used"] = max(0, raw_used) + 1
            else:
                active_grant["used"] = 1
        if tool_use_id:
            reservations[tool_use_id] = category

    state = _update_state(session_id, update)
    if decision_out is not None:
        decision_out.update(decision)
    if state is None:
        return None
    return bool(decision["allowed"]), state


def has_mutation(session_id: str) -> bool:
    return bool(_read_state(session_id).get("mutated"))


def already_blocked(session_id: str) -> bool:
    return bool(_read_state(session_id).get("blocked_once"))


def mark_blocked(session_id: str) -> None:
    _update_state(session_id, lambda state: state.__setitem__("blocked_once", True))


def _decision_already_blocked(session_id: str) -> bool:
    return bool(_read_state(session_id).get("decision_blocked_once"))


def _mark_decision_blocked(session_id: str) -> None:
    _update_state(session_id, lambda state: state.__setitem__("decision_blocked_once", True))


def _normalized_agent_type(value: object) -> str:
    return str(value or "").strip().lower()


def _is_native_flagship_model(value: object) -> bool:
    model = str(value or "").strip().lower()
    return bool(re.search(r"(?:^|[:/\s-])(?:astra|fable)(?:$|[:/\s-])|gpt-6-astra", model))


def _cheap_native_agent_active(state: dict) -> bool:
    agents = state.get("native_agents") or {}
    return any(
        isinstance(item, dict)
        and _normalized_agent_type(item.get("agent_type")) in NATIVE_CHEAP_AGENT_TYPES
        and item.get("status") == "started"
        for item in agents.values()
    )


def _payload_is_cheap_native_call(payload: dict) -> bool:
    return bool(
        str(payload.get("agent_id") or "").strip()
        and _normalized_agent_type(payload.get("agent_type"))
        in NATIVE_CHEAP_AGENT_TYPES
    )


def _payload_is_uncharged_native_call(payload: dict) -> bool:
    """True for non-cheap native child types (e.g. web-fetch) exempt only from PreToolUse charging."""
    return bool(
        str(payload.get("agent_id") or "").strip()
        and _normalized_agent_type(payload.get("agent_type"))
        in NATIVE_UNCHARGED_AGENT_TYPES
    )


def _delegation_prompt_text(tool_input: dict) -> str:
    """The caller-supplied task text for a delegation call. Claude's Agent/Task
    tools use 'prompt'; Codex's spawn_agent does not -- it uses one of
    message/input/task/instructions/items instead. First non-empty field wins."""
    if not isinstance(tool_input, dict):
        return ""
    for field in ("prompt", "message", "input", "task", "instructions", "items"):
        value = tool_input.get(field)
        if isinstance(value, str) and value.strip():
            return value
        elif value is not None and not isinstance(value, (dict, list)):
            text = str(value).strip()
            if text:
                return text
    return ""


def _extract_delegation_texts(tool_input: dict) -> tuple[bool, str]:
    """Check if any delegation text field exists and return (has_text_field, combined_text).
    Checks string fields: prompt, message, task, instructions, input, items.
    """
    if not isinstance(tool_input, dict):
        return False, ""
    has_field = False
    chunks = []
    for field in ("prompt", "message", "task", "instructions", "input", "items"):
        if field in tool_input:
            val = tool_input[field]
            if isinstance(val, str):
                has_field = True
                if val:
                    chunks.append(val)
            elif isinstance(val, (int, float)):
                has_field = True
                chunks.append(str(val))
    return has_field, "\n".join(chunks)


def _canonical_receipt_id(token: object) -> str:
    text = str(token or "").strip()
    if text.lower().startswith("broker:"):
        text = text.split(":", 1)[1].strip()
    return text


def _is_flash_availability_outcome(outcome: object) -> bool:
    norm = str(outcome or "").strip().lower()
    if not norm:
        return False
    return (
        norm in FLASH_AVAILABILITY_OUTCOMES
        or norm.startswith("unavailable_")
        or norm.endswith("_unavailable")
    )


def _is_flash_non_creditable_outcome(outcome: object) -> bool:
    norm = str(outcome or "").strip().lower()
    if not norm:
        return False
    if norm in CREDITABLE_OUTCOMES or norm in FLASH_IN_PROGRESS_OUTCOMES:
        return False
    return norm not in {"ok", "success", "succeeded", "completed"}


def _is_flash_rejected_or_failed_outcome(outcome: object) -> bool:
    return _is_flash_non_creditable_outcome(outcome) and not _is_flash_availability_outcome(outcome)


def _normalize_digest_items(value: object) -> list[str]:
    if isinstance(value, (list, tuple, set)):
        items: list[str] = []
        for item in value:
            if isinstance(item, str):
                cleaned = item.strip()
            elif item is not None:
                cleaned = json.dumps(item, sort_keys=True, ensure_ascii=False)
            else:
                cleaned = ""
            if cleaned:
                items.append(cleaned)
        return sorted(items)
    if isinstance(value, str) and value.strip():
        return [value.strip()]
    return []


def _compute_attempt_digest(tool_input: object) -> str:
    """Compute a short sha256 digest of prompt + sorted read_context + sorted allowed_files."""
    if not isinstance(tool_input, dict):
        return hashlib.sha256(b"").hexdigest()[:16]
    prompt = str(tool_input.get("prompt") or tool_input.get("task") or "")
    read_ctx = _normalize_digest_items(tool_input.get("read_context"))
    allowed_files = _normalize_digest_items(tool_input.get("allowed_files"))
    if read_ctx or allowed_files:
        canonical = json.dumps(
            {
                "prompt": prompt,
                "read_context": read_ctx,
                "allowed_files": allowed_files,
            },
            ensure_ascii=False,
            separators=(",", ":"),
        )
    else:
        canonical = prompt
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]


def _extract_workhorse_metadata(payload: dict, result: dict | None) -> tuple[str, str]:
    """Extract (work_package_id, outcome) from a workhorse PostToolUse payload."""
    tool_input = payload.get("tool_input") if isinstance(payload.get("tool_input"), dict) else {}
    res = result if isinstance(result, dict) else {}
    structured = _coerce_json_dict(res.get("structured_output"))

    wp_candidates = [
        res.get("work_package_id"),
        structured.get("package_id") if isinstance(structured, dict) else None,
        tool_input.get("work_package_id"),
    ]
    work_package_id = ""
    for cand in wp_candidates:
        text = str(cand or "").strip()
        if text and text != "unnamed-package":
            work_package_id = text[:200]
            break

    outcome = str(res.get("outcome") or "").strip().lower()
    if not outcome:
        status = str(res.get("status") or "").strip().lower()
        if status in {"queued", "running", "pending"} or _async_flash_started(res):
            outcome = "async_started"
        elif status in {"unavailable", "timeout", "quota", "rejected", "blocked", "failed", "error"}:
            if status in {"failed", "error"}:
                reason = str(res.get("reason") or res.get("error_kind") or "").strip().lower()
                outcome = reason if _is_flash_availability_outcome(reason) else status
            else:
                outcome = status
        elif isinstance(structured, dict):
            st = str(structured.get("status") or "").strip().lower()
            if st in {"blocked", "failed"}:
                outcome = st
        elif res.get("isError") is True:
            outcome = "failed"
    return work_package_id, outcome[:100]


def _evidence_matches_alias(evidence: str, alias: str) -> bool:
    if not evidence or not alias:
        return False
    return bool(
        re.search(
            rf"(?<![A-Za-z0-9_-]){re.escape(alias)}(?![A-Za-z0-9_-])",
            evidence,
        )
    )


def _find_flash_receipt_record(state: dict, evidence: str) -> tuple[str | None, dict | None]:
    records = state.get("flash_receipt_records")
    if not isinstance(records, dict):
        return None, None
    best_match: tuple[int, str, dict] | None = None
    for key, rec in records.items():
        if not isinstance(rec, dict):
            continue
        candidates: list[str] = []
        for val in (key, rec.get("receipt"), rec.get("request_id"), *(rec.get("aliases") or [])):
            s = str(val or "").strip()
            if s and s not in candidates:
                candidates.append(s)
            bare = _canonical_receipt_id(s)
            if bare and bare not in candidates:
                candidates.append(bare)
        for cand in candidates:
            if _evidence_matches_alias(evidence, cand):
                score = len(cand)
                if best_match is None or score > best_match[0]:
                    best_match = (score, key, rec)
    if best_match is None:
        return None, None
    return best_match[1], best_match[2]


def _lookup_mix_assignment(
    state: dict, evidence: str
) -> tuple[str | None, dict | None, dict | None]:
    """Resolve and check a 'mix:<32 hex>' receipt in state['mix_assignments'].
    Returns (rec_key, rec, error_detail).
    """
    m_mix = MIX_RECEIPT_RE.fullmatch(evidence)
    if not m_mix:
        return None, None, {
            "reason_code": "flash_skip_invalid_mix_receipt",
            "message": "Routing gate: flash_skip mix-assigned requires a 'mix:<32 hex>' receipt.",
        }
    rec_key = f"mix:{m_mix.group(1).lower()}"
    assignments = state.get("mix_assignments")
    rec = assignments.get(rec_key) if isinstance(assignments, dict) else None
    if not isinstance(rec, dict) and isinstance(assignments, dict):
        rec = assignments.get(evidence)
        if isinstance(rec, dict):
            rec_key = evidence
    if not isinstance(rec, dict):
        return rec_key, None, {
            "reason_code": "flash_skip_unknown_mix_receipt",
            "message": (
                f"Routing gate: flash_skip mix-assigned cites unknown receipt '{rec_key}' "
                "not recorded in this session."
            ),
        }
    if rec.get("consumed") is True:
        return rec_key, rec, {
            "reason_code": "flash_skip_mix_receipt_already_used",
            "message": (
                f"Routing gate: flash_skip mix-assigned receipt '{rec_key}' has already been consumed."
            ),
        }
    return rec_key, rec, None


def _validate_flash_skip_detailed(
    state: dict,
    text: str,
    now: float | None = None,
    *,
    agent_type: str | None = None,
    model: object = None,
    effort: object = None,
    check_effort: bool = False,
) -> tuple[bool, str | None, str | None, dict]:
    """Parse and validate flash_skip in delegation text with structured failure details."""
    match = FLASH_SKIP_RE.search(text)
    if not match:
        return False, None, None, {
            "reason_code": "flash_skip_missing",
            "message": "Routing gate: native cheap-role delegation requires a valid flash_skip reason.",
        }
    kind = match.group(1).lower()
    evidence = match.group(2).strip()
    if len(evidence) < 8:
        return False, kind, evidence, {
            "reason_code": "flash_skip_short_evidence",
            "message": "Routing gate: native cheap-role delegation requires a valid flash_skip reason.",
        }

    if kind in {"unshared-state", "atomic-oversize"}:
        return True, kind, evidence, {}

    if kind == "host-tools":
        tokens = re.findall(r"[A-Za-z0-9_-]+", evidence)
        first_word = tokens[0].lower() if tokens else ""
        if first_word in STANDARD_HOST_TOOLS:
            return False, kind, evidence, {
                "reason_code": "flash_skip_standard_host_tool",
                "message": "Routing gate: flash_skip host-tools may not name a standard host tool.",
            }
        return True, kind, evidence, {}

    if kind == "flash-unavailable":
        rec_key, rec = _find_flash_receipt_record(state, evidence)
        if rec is None:
            return False, kind, evidence, {
                "reason_code": "flash_skip_unknown_receipt",
                "message": "Routing gate: flash_skip flash-unavailable cites an unknown receipt not recorded in this session.",
            }
        outcome = str(rec.get("outcome") or "").strip().lower()
        if not _is_flash_availability_outcome(outcome):
            return False, kind, evidence, {
                "reason_code": "flash_skip_not_availability_failure",
                "message": (
                    f"Routing gate: flash_skip flash-unavailable cites receipt with "
                    f"non-availability outcome '{outcome or 'unknown'}'."
                ),
            }
        check_now = time.time() if now is None else float(now)
        rec_ts = rec.get("ts")
        if (
            not isinstance(rec_ts, (int, float))
            or isinstance(rec_ts, bool)
            or float(rec_ts) <= 0
            or (check_now - float(rec_ts)) >= FLASH_UNAVAILABLE_TTL_SECONDS
        ):
            return False, kind, evidence, {
                "reason_code": "flash_skip_unavailable_expired",
                "message": (
                    "Routing gate: flash_skip flash-unavailable receipt has expired "
                    "(older than 30 minutes)."
                ),
            }
        return True, kind, evidence, {
            "record_key": rec_key,
            "work_package_id": str(rec.get("work_package_id") or ""),
        }

    if kind == "flash-failed":
        rec_key, rec = _find_flash_receipt_record(state, evidence)
        if rec is None:
            return False, kind, evidence, {
                "reason_code": "flash_skip_unknown_receipt",
                "message": "Routing gate: flash_skip flash-failed cites an unknown receipt not recorded in this session.",
            }
        outcome = str(rec.get("outcome") or "").strip().lower()
        if not _is_flash_non_creditable_outcome(outcome):
            return False, kind, evidence, {
                "reason_code": "flash_skip_not_non_creditable",
                "message": (
                    f"Routing gate: flash_skip flash-failed cites receipt with outcome "
                    f"'{outcome or 'pending'}', which is not a workhorse failure."
                ),
            }
        rec_wp = str(rec.get("work_package_id") or "").strip()
        if not rec_wp:
            return False, kind, evidence, {
                "reason_code": "flash_skip_missing_work_package",
                "message": "Routing gate: flash_skip flash-failed receipt has no recorded work_package_id.",
            }
        prompt_wps = [tok.rstrip(".") for tok in WORK_PACKAGE_TOKEN_RE.findall(text)]
        if not any(tok.lower() == rec_wp.lower() for tok in prompt_wps):
            found_str = ", ".join(dict.fromkeys(prompt_wps)) if prompt_wps else "none"
            return False, kind, evidence, {
                "reason_code": "flash_skip_wrong_package",
                "message": (
                    f"Routing gate: flash_skip flash-failed cites receipt for wrong package "
                    f"({rec_wp}); spawn prompt names {found_str}."
                ),
            }
        if rec.get("consumed") is True:
            return False, kind, evidence, {
                "reason_code": "flash_skip_receipt_already_used",
                "message": f"Routing gate: flash_skip flash-failed receipt already used for {rec_wp}.",
            }
        if _is_flash_availability_outcome(outcome):
            return True, kind, evidence, {"record_key": rec_key, "work_package_id": rec_wp}

        records = state.get("flash_receipt_records") or {}
        failed_attempts = [
            r
            for r in records.values()
            if isinstance(r, dict)
            and str(r.get("work_package_id") or "").strip().lower() == rec_wp.lower()
            and _is_flash_rejected_or_failed_outcome(r.get("outcome"))
        ]
        distinct_digests = {
            str(r.get("attempt_digest") or "").strip()
            for r in failed_attempts
            if str(r.get("attempt_digest") or "").strip()
        }
        if len(distinct_digests) < 2:
            if len(failed_attempts) <= 1:
                msg = (
                    f"Routing gate: flash_skip flash-failed for {rec_wp} has only one "
                    "rejection so far; fix and resend the package to the workhorse first."
                )
            else:
                msg = (
                    f"Routing gate: flash_skip flash-failed for {rec_wp} has only one "
                    f"distinct attempt so far (same attempt_digest across {len(failed_attempts)} "
                    "rejections); fix and resend the package to the workhorse first."
                )
            return False, kind, evidence, {
                "reason_code": "flash_skip_insufficient_rejections",
                "message": msg,
            }
        return True, kind, evidence, {"record_key": rec_key, "work_package_id": rec_wp}

    if kind == "mix-assigned":
        rec_key, rec, err = _lookup_mix_assignment(state, evidence)
        if err is not None or rec is None:
            return False, kind, evidence, err or {}
        expected_role = str(rec.get("role") or "").strip().lower()
        spawned_norm = _normalized_agent_type(agent_type)
        spawned_lane = _AGENT_LANES.get(spawned_norm)
        if expected_role and spawned_lane != expected_role:
            return False, kind, evidence, {
                "reason_code": "flash_skip_mix_wrong_role",
                "message": (
                    f"Routing gate: flash_skip mix-assigned receipt '{rec_key}' is for role "
                    f"'{expected_role}', not '{spawned_norm or 'unknown'}'."
                ),
            }
        expected_model = str(rec.get("native_model") or "").strip().lower()
        if expected_model:
            actual_model = str(model or "").strip().lower()
            if not actual_model:
                return False, kind, evidence, {
                    "reason_code": "flash_skip_mix_missing_model",
                    "message": (
                        f"Routing gate: flash_skip mix-assigned receipt '{rec_key}' requires "
                        f"model='{expected_model}', but no model was specified."
                    ),
                }
            if actual_model != expected_model:
                return False, kind, evidence, {
                    "reason_code": "flash_skip_mix_wrong_model",
                    "message": (
                        f"Routing gate: flash_skip mix-assigned receipt '{rec_key}' requires "
                        f"model='{expected_model}', not '{actual_model}'."
                    ),
                }
        if check_effort:
            expected_effort = str(rec.get("native_effort") or "").strip().lower()
            if expected_effort:
                actual_effort = (
                    str(effort or "").strip().lower()
                    if not isinstance(effort, bool)
                    else ""
                )
                if not actual_effort:
                    return False, kind, evidence, {
                        "reason_code": "flash_skip_mix_missing_effort",
                        "message": (
                            f"Routing gate: flash_skip mix-assigned receipt '{rec_key}' requires "
                            f"effort='{expected_effort}', but no effort was specified."
                        ),
                    }
                if actual_effort != expected_effort:
                    return False, kind, evidence, {
                        "reason_code": "flash_skip_mix_wrong_effort",
                        "message": (
                            f"Routing gate: flash_skip mix-assigned receipt '{rec_key}' requires "
                            f"effort='{expected_effort}', not '{actual_effort}'."
                        ),
                    }
        return True, kind, evidence, {
            "record_key": rec_key,
            "work_package_id": str(rec.get("work_package_id") or ""),
        }

    return False, None, None, {}


def _unconsumed_mix_native_model(
    state: dict, text: str, *, is_cheap_role: bool
) -> bool:
    """True when a cheap-role spawn cites an unconsumed mix-assigned receipt that
    specifies a native_model (so Step 4 defers and Step 3 enforces exact model match)."""
    if not is_cheap_role or not isinstance(state, dict) or not text:
        return False
    match = FLASH_SKIP_RE.search(text)
    if not match or match.group(1).lower() != "mix-assigned":
        return False
    _, rec, err = _lookup_mix_assignment(state, match.group(2).strip())
    if err is not None or rec is None:
        return False
    return bool(str(rec.get("native_model") or "").strip())


def _validate_flash_skip(state: dict, text: str) -> tuple[bool, str | None, str | None]:
    """Parse and validate flash_skip in delegation text.
    Returns (is_valid, skip_kind, skip_evidence).
    """
    is_valid, kind, evidence, _ = _validate_flash_skip_detailed(state, text)
    return is_valid, kind, evidence


def _attest_model_from_transcript(transcript_path: object) -> str:
    """Read at most the last 256 KB of transcript and extract the last "model":"<id>" value."""
    try:
        if not transcript_path:
            return ""
        p = Path(str(transcript_path))
        if not p.is_file():
            return ""
        size = p.stat().st_size
        read_size = min(size, 256 * 1024)
        with open(p, "rb") as f:
            if size > read_size:
                f.seek(size - read_size)
            chunk = f.read(read_size)
        text = chunk.decode("utf-8", errors="replace")
        matches = re.findall(r'"model"\s*:\s*"([^"\r\n]+)"', text)
        if matches:
            return matches[-1].strip()
    except Exception:
        pass
    return ""


_USAGE_KEYS = (
    "input_tokens",
    "output_tokens",
    "cache_read_input_tokens",
    "cache_creation_input_tokens",
)
_USAGE_MAX_BYTES = 20 * 1024 * 1024
_USAGE_MAX_LINES = 50_000


def _int_usage(raw: object) -> dict[str, int]:
    if not isinstance(raw, dict):
        return {}
    return {
        k: raw[k]
        for k in _USAGE_KEYS
        if isinstance(raw.get(k), int) and not isinstance(raw.get(k), bool) and raw[k] >= 0
    }


def _usage_from_transcript(transcript_path: object) -> dict[str, int] | None:
    """Sum token usage over assistant messages of a transcript. Bounded and fail-open.

    A message id that repeats (one line per content block) is counted once. Returns
    None when the transcript carries no usage; nothing is ever estimated.
    """
    try:
        if not transcript_path:
            return None
        p = Path(str(transcript_path))
        if not p.is_file():
            return None
        by_id: dict[str, dict[str, int]] = {}
        anonymous: list[dict[str, int]] = []
        read = 0
        with open(p, "rb") as f:
            for lineno, line in enumerate(f):
                read += len(line)
                if lineno >= _USAGE_MAX_LINES or read > _USAGE_MAX_BYTES:
                    break
                if b'"usage"' not in line:
                    continue
                try:
                    obj = json.loads(line)
                except Exception:
                    continue
                if not isinstance(obj, dict):
                    continue
                msg = obj.get("message") if isinstance(obj.get("message"), dict) else None
                if msg is None or (obj.get("type") or msg.get("role")) != "assistant":
                    continue
                usage = _int_usage(msg.get("usage"))
                if not usage:
                    continue
                mid = str(msg.get("id") or "").strip()
                if mid:
                    by_id[mid] = usage
                else:
                    anonymous.append(usage)
        parts = list(by_id.values()) + anonymous
        if not parts:
            return None
        total: dict[str, int] = {}
        for part in parts:
            for k, v in part.items():
                total[k] = total.get(k, 0) + v
        return total or None
    except Exception:
        return None


def _is_route_agent_task_tool(normalized_tool: str) -> bool:
    return (
        normalized_tool == CREDITABLE_DISPATCH_TOOL
        or normalized_tool.endswith("__route_agent_task")
        or normalized_tool.endswith("__route-agent-task")
        or normalized_tool in {"route_agent_task", "route-agent-task"}
    )


def _is_request_result_tool(normalized_tool: str) -> bool:
    return (
        normalized_tool == _TELEMETRY_REQUEST_RESULT_TOOL
        or normalized_tool.endswith("__request_result")
        or normalized_tool.endswith("__request-result")
        or normalized_tool in {"request_result", "request-result"}
    )


def _record_flash_receipts(session_id: str, payload: dict) -> None:
    if not session_id:
        return
    raw_tool = payload.get("tool_name")
    normalized_tool = normalize_tool_name(raw_tool)
    is_route = (not str(raw_tool or "").strip()) or _is_route_agent_task_tool(normalized_tool)
    is_result = _is_request_result_tool(normalized_tool)
    if not is_route and not is_result:
        return

    tool_input = payload.get("tool_input")
    result = _extract_dispatch_result(payload)
    if is_route and _is_claude_consult_route(raw_tool, tool_input or {}):
        return
    res_dict = result if isinstance(result, dict) else {}
    in_dict = tool_input if isinstance(tool_input, dict) else {}
    explicit_target = str(
        res_dict.get("target_agent") or in_dict.get("target_agent") or ""
    ).strip().lower()
    if explicit_target and explicit_target != "antigravity":
        return
    if isinstance(res_dict.get("decision_update"), dict):
        return
    kind_hint = str(
        res_dict.get("kind") or res_dict.get("request_kind") or res_dict.get("lane") or ""
    ).strip().lower()
    if kind_hint in {"decision", "consult", "codex", "claude", "flagship"}:
        return

    items: list[str] = []
    req_id_res = str(res_dict.get("request_id") or "").strip()
    receipt_res = str(res_dict.get("receipt") or "").strip()
    for candidate in (req_id_res, receipt_res):
        if candidate and candidate not in items:
            items.append(candidate)
        if candidate.startswith("broker:"):
            bare_id = candidate.split(":", 1)[1].strip()
            if bare_id and bare_id not in items:
                items.append(bare_id)

    req_id_in = str(in_dict.get("request_id") or "").strip()
    receipt_in = str(in_dict.get("receipt") or "").strip()
    for candidate in (req_id_in, receipt_in):
        if candidate and candidate not in items:
            items.append(candidate)
        if candidate.startswith("broker:"):
            bare_id = candidate.split(":", 1)[1].strip()
            if bare_id and bare_id not in items:
                items.append(bare_id)
    if not items:
        return

    primary_raw = receipt_res or req_id_res or receipt_in or req_id_in
    canon_id = _canonical_receipt_id(primary_raw)
    if not canon_id:
        return

    aliases: list[str] = []
    for item in items:
        if item and item not in aliases:
            aliases.append(item[:200])
    broker_alias = f"broker:{canon_id}"
    if broker_alias not in aliases:
        aliases.append(broker_alias[:200])

    work_package_id, outcome = _extract_workhorse_metadata(payload, result)
    if outcome == "assigned_native":
        return
    has_prompt_inputs = any(k in in_dict for k in ("prompt", "task", "read_context", "allowed_files"))
    computed_digest = _compute_attempt_digest(in_dict) if has_prompt_inputs else None
    looks_like_flash = (
        explicit_target == "antigravity"
        or kind_hint in {"flash", "workhorse", "antigravity"}
        or bool(outcome)
    )
    now_ts = time.time()

    def update(state: dict) -> None:
        records = state.setdefault("flash_receipt_records", {})
        existing_key = None
        if canon_id in records:
            existing_key = canon_id
        else:
            alias_canon_set = {_canonical_receipt_id(a) for a in aliases if _canonical_receipt_id(a)}
            for k, rec in records.items():
                if not isinstance(rec, dict):
                    continue
                rec_ids = {_canonical_receipt_id(k)} | {
                    _canonical_receipt_id(a) for a in (rec.get("aliases") or []) if _canonical_receipt_id(a)
                }
                if alias_canon_set & rec_ids:
                    existing_key = k
                    break

        if is_result and existing_key is None and not looks_like_flash:
            return

        receipts = state.setdefault("flash_receipts", [])
        for item in items:
            if item not in receipts:
                receipts.append(item)
        if len(receipts) > 50:
            state["flash_receipts"] = receipts[-50:]

        if existing_key is not None:
            rec = records[existing_key]
            merged_aliases = list(rec.get("aliases") or [])
            for a in aliases:
                if a not in merged_aliases:
                    merged_aliases.append(a)
            rec["aliases"] = merged_aliases[:10]
            if (receipt_res or receipt_in) and not rec.get("receipt"):
                rec["receipt"] = (receipt_res or receipt_in)[:200]
            if (req_id_res or req_id_in) and not rec.get("request_id"):
                rec["request_id"] = (req_id_res or req_id_in)[:200]
            if work_package_id and not rec.get("work_package_id"):
                rec["work_package_id"] = work_package_id
            if computed_digest is not None and (is_route or not rec.get("attempt_digest")):
                rec["attempt_digest"] = computed_digest
            if outcome:
                prev_outcome = str(rec.get("outcome") or "").strip().lower()
                if (
                    not prev_outcome
                    or prev_outcome in FLASH_IN_PROGRESS_OUTCOMES
                    or (outcome not in FLASH_IN_PROGRESS_OUTCOMES and outcome != prev_outcome)
                ):
                    rec["outcome"] = outcome
                    rec["ts"] = now_ts
        else:
            records[canon_id[:200]] = {
                "receipt": (receipt_res or receipt_in or broker_alias)[:200],
                "request_id": (req_id_res or req_id_in or canon_id)[:200],
                "aliases": aliases[:10],
                "work_package_id": work_package_id,
                "outcome": outcome,
                "attempt_digest": (
                    computed_digest if computed_digest is not None else _compute_attempt_digest(in_dict)
                ),
                "ts": now_ts,
                "consumed": False,
                "consumed_ts": None,
                "consumed_agent_id": "",
            }
            if len(records) > 100:
                for old_k in list(records.keys())[:-100]:
                    records.pop(old_k, None)

    _update_state(session_id, update)


def _record_mix_assignment(session_id: str, payload: dict) -> None:
    if not session_id:
        return
    raw_tool = payload.get("tool_name")
    normalized_tool = normalize_tool_name(raw_tool)
    is_route_tool = not str(raw_tool or "").strip() or _is_route_agent_task_tool(normalized_tool)
    is_result_tool = _is_request_result_tool(normalized_tool)
    if not is_route_tool and not is_result_tool:
        return
    result = _extract_dispatch_result(payload)
    if not isinstance(result, dict):
        return

    candidates: list[dict] = []
    if is_route_tool and str(result.get("outcome") or "").strip().lower() == "assigned_native":
        candidates.append(result)
    native_reviews = result.get("native_reviews_needed")
    panel_items: list[dict] = []
    if isinstance(native_reviews, list):
        for item in native_reviews:
            if isinstance(item, dict):
                candidates.append(item)
                panel_items.append(item)
    if not candidates:
        return

    now_ts = time.time()
    parent_wp_id = str(result.get("work_package_id") or "").strip()[:200]
    entries_to_store: list[tuple[str, dict[str, Any]]] = []
    for item in candidates:
        receipt = str(item.get("receipt") or "").strip().lower()
        if not MIX_RECEIPT_RE.fullmatch(receipt):
            continue
        native_role = str(item.get("native_role") or "").strip()
        role = str(item.get("role") or "").strip().lower()
        if not role and native_role:
            role = str(_AGENT_LANES.get(_normalized_agent_type(native_role)) or "").strip().lower()
        if any(item is p for p in panel_items) and (not role or not native_role):
            continue
        native_model = str(item.get("native_model") or "").strip()[:80]
        native_effort = str(item.get("native_effort") or "").strip().lower()[:40]
        work_package_id = str(item.get("work_package_id") or parent_wp_id).strip()[:200]
        entry: dict[str, Any] = {
            "role": role[:40],
            "native_role": native_role[:80],
            "work_package_id": work_package_id,
            "consumed": False,
            "time": now_ts,
        }
        if native_model:
            entry["native_model"] = native_model
        if native_effort:
            entry["native_effort"] = native_effort
        entries_to_store.append((receipt, entry))

    if not entries_to_store:
        return

    def update(state: dict) -> None:
        assignments = state.setdefault("mix_assignments", {})
        seen = state.setdefault("seen_mix_receipts", [])
        for receipt, entry in entries_to_store:
            if receipt in seen:
                continue
            existing = assignments.get(receipt)
            if isinstance(existing, dict) and existing.get("consumed") is True:
                continue
            assignments[receipt] = entry
            seen.append(receipt)
        if len(seen) > 500:
            state["seen_mix_receipts"] = seen[-500:]
        if len(assignments) > 100:
            for old_k in list(assignments.keys())[:-100]:
                assignments.pop(old_k, None)

    _update_state(session_id, update)


def _record_consumed_native_auth(
    st: dict,
    rec_key: str,
    wp_id: str,
    tool_input: object,
    payload: dict,
    now_ts: float,
) -> None:
    if not wp_id:
        return
    tuid = str(payload.get("tool_use_id") or "").strip()
    auth_entry = {
        "work_package_id": wp_id,
        "receipt": rec_key,
        "tool_use_id": tuid,
        "ts": now_ts,
    }
    if isinstance(tool_input, dict):
        req_name = str(
            tool_input.get("name")
            or tool_input.get("agent_name")
            or ""
        ).strip()
        if req_name:
            auth_entry["agent_name"] = req_name
            _bind_authorized_native_agent(st, [req_name], auth_entry)
    pending_auths = st.setdefault("pending_native_auths", [])
    pending_auths.append(auth_entry)
    if len(pending_auths) > 20:
        st["pending_native_auths"] = pending_auths[-20:]
    if tuid:
        tool_auths = st.setdefault("tool_use_native_auths", {})
        tool_auths[tuid] = dict(auth_entry)
        if len(tool_auths) > 50:
            for old_k in list(tool_auths.keys())[:-50]:
                tool_auths.pop(old_k, None)


def _bind_authorized_native_agent(
    state: dict,
    agent_ids: list[str],
    auth_entry: dict,
    primary_agent_id: str = "",
) -> None:
    wp_id = str(auth_entry.get("work_package_id") or "").strip()
    rec_key = str(auth_entry.get("receipt") or "").strip()
    if not wp_id or not agent_ids:
        return
    now_ts = time.time()
    auth_map = state.setdefault("authorized_native_agents", {})
    for aid in agent_ids:
        if not aid:
            continue
        auth_map[aid[:200]] = {
            "agent_id": aid[:200],
            "work_package_id": wp_id[:200],
            "receipt": rec_key[:200],
            "ts": now_ts,
        }
    if len(auth_map) > 100:
        for old_k in list(auth_map.keys())[:-100]:
            auth_map.pop(old_k, None)

    chosen_id = (primary_agent_id or agent_ids[0])[:200]
    records = state.get("flash_receipt_records")
    if isinstance(records, dict) and rec_key in records and isinstance(records[rec_key], dict):
        if not records[rec_key].get("consumed_agent_id") or primary_agent_id:
            records[rec_key]["consumed_agent_id"] = chosen_id
    agents = state.get("native_agents")
    if isinstance(agents, dict) and chosen_id in agents and isinstance(agents[chosen_id], dict):
        agents[chosen_id]["work_package_id"] = wp_id
        agents[chosen_id]["authorized_receipt"] = rec_key


def _extract_spawned_agent_ids(payload: dict) -> list[str]:
    ids: list[str] = []

    def add_id(val: object) -> None:
        if isinstance(val, str) and val.strip():
            s = val.strip()[:200]
            if s not in ids:
                ids.append(s)

    parsed = _extract_dispatch_result(payload)
    if isinstance(parsed, dict):
        for key in (
            "agent_id", "agentId", "spawned_agent_id", "target_agent_id",
            "subagent_id", "thread_id", "id", "nickname", "name",
        ):
            add_id(parsed.get(key))
        nested = parsed.get("agent")
        if isinstance(nested, dict):
            for key in ("agent_id", "agentId", "id", "name"):
                add_id(nested.get(key))
        elif isinstance(nested, str):
            add_id(nested)
    elif isinstance(payload.get("tool_response"), str):
        m = re.search(r"\b(?:agent_id|agentId)\s*[:=]\s*([A-Za-z0-9_.:-]+)", payload["tool_response"])
        if m:
            add_id(m.group(1))

    tool_input = payload.get("tool_input")
    if isinstance(tool_input, dict):
        add_id(tool_input.get("name"))
        add_id(tool_input.get("agent_name"))
    return ids


def _record_spawned_native_agent(session_id: str, payload: dict) -> None:
    if not session_id:
        return
    tool_use_id = str(payload.get("tool_use_id") or "").strip()
    extracted_ids = _extract_spawned_agent_ids(payload)

    def update(state: dict) -> None:
        auth_entry = None
        tool_auths = state.get("tool_use_native_auths")
        if tool_use_id and isinstance(tool_auths, dict) and tool_use_id in tool_auths:
            auth_entry = tool_auths.pop(tool_use_id, None)
        pending_auths = state.get("pending_native_auths")
        if isinstance(pending_auths, list) and pending_auths:
            if tool_use_id:
                for idx, item in enumerate(pending_auths):
                    if isinstance(item, dict) and item.get("tool_use_id") == tool_use_id:
                        popped = pending_auths.pop(idx)
                        if auth_entry is None:
                            auth_entry = popped
                        break
            elif auth_entry is None and extracted_ids:
                auth_entry = pending_auths.pop(0)
        if isinstance(auth_entry, dict) and extracted_ids:
            _bind_authorized_native_agent(
                state, extracted_ids, auth_entry, primary_agent_id=extracted_ids[0]
            )

    _update_state(session_id, update)


def _extract_followup_target_ids(tool_input: object) -> list[str]:
    if not isinstance(tool_input, dict):
        return []
    ids: list[str] = []
    for key in (
        "id", "agent_id", "target_agent_id", "to", "recipient", "target",
        "agent", "agent_name", "name",
    ):
        val = tool_input.get(key)
        if isinstance(val, str) and val.strip():
            s = val.strip()
            if s not in ids:
                ids.append(s)
    return ids


def _find_authorized_native_agent(state: dict, tool_input: object) -> tuple[str, dict] | None:
    auth_map = state.get("authorized_native_agents")
    if not isinstance(auth_map, dict) or not auth_map:
        return None
    for target_id in _extract_followup_target_ids(tool_input):
        entry = auth_map.get(target_id)
        if isinstance(entry, dict) and entry.get("work_package_id"):
            return target_id, entry
    return None


def _is_flagship_agent_model(value: object) -> bool:
    """True for an explicit flagship model request: bare 'fable'/'opus' (any
    casing/whitespace), an id starting with 'claude-fable'/'claude-opus', or
    any id containing 'astra' (the Codex frontier, e.g. 'gpt-6-astra') --
    case-insensitive. Empty values, 'sonnet', 'haiku', and other Codex tiers
    ('gpt-6-sol', 'gpt-6-luna') are never flagship -- an Agent call that merely
    inherits the brain's own model (no explicit model field) is untouched."""
    text = str(value or "").strip().lower()
    if not text:
        return False
    if text in {"fable", "opus"}:
        return True
    if "astra" in text:
        return True
    return text.startswith("claude-fable") or text.startswith("claude-opus")


PENDING_NATIVE_SPAWN_TTL_S = 900


def _run_ledger_enabled() -> bool:
    if os.environ.get("AGENT_BROKER_CHILD") == "1":
        return False
    raw = str(os.environ.get("AGENT_BROKER_RUN_LEDGER", "1")).strip().lower()
    return raw not in {"0", "false", "off", "no", "disabled"}


def _extract_flash_skip_why(text: str) -> str | None:
    if not text:
        return None
    match = FLASH_SKIP_RE.search(text)
    if not match:
        return None
    return f"{match.group(1).lower()}: {match.group(2).strip()}"[:500]


def _append_pending_native_spawn(
    st: dict,
    payload: dict,
    tool_input: object,
    *,
    host: str,
    agent_type: str,
    why: str | None = None,
    mix_receipt: str = "",
    native_model: str = "",
    native_effort: str = "",
    now_ts: float | None = None,
) -> None:
    if not isinstance(tool_input, dict):
        tool_input = {}
    raw_effort = tool_input.get("effort")
    if raw_effort is None:
        raw_effort = tool_input.get("reasoning_effort")
    effort = (
        str(raw_effort or "").strip().lower()[:40]
        if raw_effort is not None and not isinstance(raw_effort, bool)
        else ""
    )
    entry: dict[str, Any] = {
        "tool_use_id": str(payload.get("tool_use_id") or "").strip()[:200],
        "agent_type": _normalized_agent_type(agent_type)[:80],
        "host": str(host or "").strip().lower()[:40],
        "cwd": str(payload.get("cwd") or "").strip()[:500],
        "model": str(tool_input.get("model") or "").strip()[:80],
        "effort": effort,
        "why": str(why or "").strip()[:500],
        "mix_receipt": str(mix_receipt or "").strip()[:200],
        "native_model": str(native_model or "").strip()[:80],
        "native_effort": str(native_effort or "").strip().lower()[:40],
        "ts": time.time() if now_ts is None else float(now_ts),
    }
    spawns = st.setdefault("pending_native_spawns", [])
    if not isinstance(spawns, list):
        spawns = []
        st["pending_native_spawns"] = spawns
    spawns.append(entry)
    if len(spawns) > 20:
        st["pending_native_spawns"] = spawns[-20:]


def _pop_pending_native_spawn(
    state: dict, norm_type: str, payload_tuid: str
) -> dict | None:
    spawns = state.get("pending_native_spawns")
    if not isinstance(spawns, list) or not spawns:
        return None
    # A spawn that never started (refused prompt, tool error) must not lend its
    # why or mix receipt to a later spawn of the same role.
    cutoff = time.time() - PENDING_NATIVE_SPAWN_TTL_S
    spawns[:] = [
        item for item in spawns
        if isinstance(item, dict) and float(item.get("ts") or 0) >= cutoff
    ]
    if payload_tuid:
        for idx, item in enumerate(spawns):
            if isinstance(item, dict) and item.get("tool_use_id") == payload_tuid:
                return spawns.pop(idx)
    for idx, item in enumerate(spawns):
        if isinstance(item, dict) and item.get("agent_type") == norm_type:
            return spawns.pop(idx)
    lane = _AGENT_LANES.get(norm_type)
    if lane:
        for idx, item in enumerate(spawns):
            if isinstance(item, dict) and _AGENT_LANES.get(item.get("agent_type") or "") == lane:
                return spawns.pop(idx)
    return None


def _pop_unlinked_consumed_mix_assignment(
    assignments: dict, norm_type: str
) -> tuple[str | None, dict | None]:
    lane = _AGENT_LANES.get(norm_type)
    candidates: list[tuple[int, float, str, dict]] = []
    for rec_key, rec in assignments.items():
        if not isinstance(rec, dict) or rec.get("consumed") is not True or rec.get("linked_agent_id"):
            continue
        native_role = _normalized_agent_type(rec.get("native_role"))
        role = str(rec.get("role") or "").strip().lower()
        if native_role == norm_type:
            priority = 2
        elif lane and role == lane:
            priority = 1
        else:
            continue
        ts_val = rec.get("consumed_ts") if isinstance(rec.get("consumed_ts"), (int, float)) else rec.get("time")
        ts_num = float(ts_val) if isinstance(ts_val, (int, float)) and not isinstance(ts_val, bool) else 0.0
        candidates.append((priority, ts_num, str(rec_key), rec))
    if not candidates:
        return None, None
    candidates.sort(key=lambda item: (item[0], item[1]), reverse=True)
    return candidates[0][2], candidates[0][3]


def _configured_role_config(host: str, agent_type: str) -> tuple[str | None, str | None]:
    """Read configured (model, effort) from installed host role files, if present."""
    norm = _normalized_agent_type(agent_type)
    if not norm:
        return None, None
    home = Path.home()

    def read_codex() -> tuple[str | None, str | None]:
        agents_dir = home / ".codex" / "agents"
        if not agents_dir.is_dir():
            return None, None
        target = agents_dir / f"{norm}.toml"
        if not target.is_file():
            target = next((p for p in agents_dir.glob("*.toml") if p.stem.lower() == norm), None)
            if target is None or not target.is_file():
                return None, None
        text = target.read_text(encoding="utf-8")
        try:
            import tomllib
            data = tomllib.loads(text)
            model = str(data.get("model") or "").strip() or None
            effort = str(data.get("model_reasoning_effort") or data.get("effort") or "").strip().lower() or None
            return model, effort
        except Exception:
            m_mod = re.search(r'(?m)^\s*model\s*=\s*["\']([^"\']+)["\']', text)
            m_eff = re.search(r'(?m)^\s*(?:model_reasoning_effort|effort)\s*=\s*["\']([^"\']+)["\']', text)
            return (
                m_mod.group(1).strip() if m_mod else None,
                m_eff.group(1).strip().lower() if m_eff else None,
            )

    def read_claude() -> tuple[str | None, str | None]:
        agents_dir = home / ".claude" / "agents"
        if not agents_dir.is_dir():
            return None, None
        candidates = [agents_dir / f"{agent_type.strip()}.md", agents_dir / f"{norm}.md"]
        target = next((p for p in candidates if p.is_file()), None)
        if target is None:
            target = next((p for p in agents_dir.glob("*.md") if p.stem.lower() == norm), None)
        if target is None or not target.is_file():
            return None, None
        lines = target.read_text(encoding="utf-8").splitlines()
        if not lines or lines[0].strip() != "---":
            return None, None
        model = None
        effort = None
        for line in lines[1:]:
            stripped = line.strip()
            if stripped == "---":
                break
            if not stripped or stripped.startswith("#") or ":" not in stripped:
                continue
            key, _, val = stripped.partition(":")
            k = key.strip().lower()
            v = val.strip().strip("\"'")
            if k == "model" and v:
                model = v
            elif k == "effort" and v:
                effort = v.lower()
        return model, effort

    try:
        if host == "codex":
            return read_codex()
        if host == "claude":
            return read_claude()
        if norm in {"explore", "economy-worker"}:
            m, e = read_claude()
            return (m, e) if (m or e) else read_codex()
        m, e = read_codex()
        return (m, e) if (m or e) else read_claude()
    except Exception:
        return None, None


def _record_ledger_native_start(
    session_id: str,
    agent_id: str,
    agent_type: str,
    payload_model: str,
    payload_effort: str,
    meta: dict[str, str],
) -> None:
    if not _run_ledger_enabled():
        return
    try:
        import run_ledger

        existing_tid = (
            run_ledger.find(receipt=meta["mix_receipt"]) if meta["mix_receipt"] else None
        )
        if existing_tid:
            run_ledger.link(existing_tid, agent_id=agent_id)
            return
        eff_model = meta["mix_native_model"] or payload_model or meta["spawn_model"]
        eff_effort = meta["mix_native_effort"] or payload_effort or meta["spawn_effort"]
        if not eff_model or not eff_effort:
            cfg_model, cfg_effort = _configured_role_config(meta["host"], agent_type)
            eff_model = eff_model or cfg_model or ""
            eff_effort = eff_effort or cfg_effort or ""
        run_ledger.open_run(
            ticket=run_ledger.ticket_id(agent_id=agent_id),
            project=meta["cwd"],
            lane="native",
            model=eff_model or None,
            effort=eff_effort or None,
            host=meta["host"],
            session_id=session_id,
            agent_id=agent_id,
            receipt=meta["mix_receipt"] or None,
            why=meta["why"] or (f"mix-assigned: {meta['mix_receipt']}" if meta["mix_receipt"] else None),
        )
    except Exception:  # noqa: BLE001 - ledger must never break a hook
        pass


def _record_ledger_native_stop(
    payload: dict,
    agent_id: str,
    model_from_payload: str,
    attested_model: str,
    raw_last_msg: str,
    has_result: bool,
    completion: dict[str, Any],
) -> None:
    if not _run_ledger_enabled():
        return
    try:
        import run_ledger

        tid = run_ledger.find(agent_id=agent_id)
        if not tid:
            return
        open_entry = run_ledger.get_open(tid) or {}
        ticket_receipt = str((open_entry.get("aliases") or {}).get("receipt") or "").strip()
        is_mix_run = bool(
            completion["mix_receipt"] or ticket_receipt.startswith("mix:")
        )
        requested_model = (
            completion["requested_model"]
            or str(open_entry.get("model") or "").strip()
        )
        stop_host = _hook_host(payload)
        latch_host = (
            stop_host
            if stop_host != "unknown"
            else (
                completion["host"]
                if completion["host"] not in {"", "unknown"}
                else str(open_entry.get("host") or "unknown")
            )
        )
        if model_from_payload:
            observed_model: str | None = model_from_payload
            attestation = "payload"
        elif attested_model:
            observed_model = attested_model
            attestation = "transcript"
        else:
            observed_model = None
            attestation = "none"
        status = "completed" if has_result else "failed"
        why = None if has_result else "no final message"
        summary = raw_last_msg[:300] if has_result else None
        usage = _int_usage(payload.get("usage")) or _usage_from_transcript(
            payload.get("agent_transcript_path")
        )
        close_res = run_ledger.close_run(
            tid,
            status=status,
            why=why,
            observed_model=observed_model,
            attestation=attestation,
            summary=summary,
            usage=usage or None,
        )
        if (
            isinstance(close_res, dict)
            and close_res.get("status") == "rejected"
            and is_mix_run
            and requested_model
        ):
            run_ledger.latch_native(
                host=latch_host,
                model=requested_model,
                why=str(close_res.get("why") or "model mismatch"),
            )
    except Exception:  # noqa: BLE001 - ledger must never break a hook
        pass


def subagent_start(payload: dict) -> dict:
    """Record a host-issued native agent id/type without trusting prose output."""
    sweep_stale()
    session_id = str(payload.get("session_id") or "").strip()
    if os.environ.get("AGENT_BROKER_CHILD") == "1":
        # WP-SB8D item 3: a guarded child cannot legitimately reach this event
        # (PreToolUse denies the spawn that would trigger it); skip its
        # bookkeeping rather than crediting a labour-relief reset that has no
        # meaning for a depth-1 worker.
        log_gate_decision(session_id, "SubagentStart", "-", None, "child-no-block")
        return {}
    agent_id = str(payload.get("agent_id") or "").strip()
    agent_type = str(payload.get("agent_type") or "").strip()
    if not session_id or not agent_id or not agent_type:
        return {}

    norm_type = _normalized_agent_type(agent_type)
    payload_tuid = str(payload.get("tool_use_id") or "").strip()
    payload_model = str(payload.get("model") or "").strip()
    raw_effort = payload.get("effort")
    if raw_effort is None:
        raw_effort = payload.get("reasoning_effort")
    payload_effort = (
        str(raw_effort or "").strip().lower()
        if raw_effort is not None and not isinstance(raw_effort, bool)
        else ""
    )
    turn_id = str(payload.get("turn_id") or "")
    meta: dict[str, str] = {
        "host": _hook_host(payload),
        "cwd": str(payload.get("cwd") or "").strip(),
        "spawn_model": "",
        "spawn_effort": "",
        "why": "",
        "mix_receipt": "",
        "mix_native_model": "",
        "mix_native_effort": "",
    }

    def update(state: dict) -> None:
        pending_spawn = _pop_pending_native_spawn(state, norm_type, payload_tuid)
        if pending_spawn is not None:
            if meta["host"] == "unknown" and pending_spawn.get("host"):
                meta["host"] = str(pending_spawn["host"])
            if not meta["cwd"] and pending_spawn.get("cwd"):
                meta["cwd"] = str(pending_spawn["cwd"])
            meta["spawn_model"] = str(pending_spawn.get("model") or "").strip()
            meta["spawn_effort"] = str(pending_spawn.get("effort") or "").strip().lower()
            meta["why"] = str(pending_spawn.get("why") or "").strip()
            meta["mix_receipt"] = str(pending_spawn.get("mix_receipt") or "").strip()
            meta["mix_native_model"] = str(pending_spawn.get("native_model") or "").strip()
            meta["mix_native_effort"] = str(pending_spawn.get("native_effort") or "").strip().lower()

        assignments = state.get("mix_assignments")
        if meta["mix_receipt"] and isinstance(assignments, dict):
            rec = assignments.get(meta["mix_receipt"])
            if isinstance(rec, dict):
                rec["linked_agent_id"] = agent_id[:200]
                if not meta["mix_native_model"]:
                    meta["mix_native_model"] = str(rec.get("native_model") or "").strip()
                if not meta["mix_native_effort"]:
                    meta["mix_native_effort"] = str(rec.get("native_effort") or "").strip().lower()
        elif pending_spawn is None and isinstance(assignments, dict):
            matched_receipt, matched_rec = _pop_unlinked_consumed_mix_assignment(
                assignments, norm_type
            )
            if matched_receipt and matched_rec is not None:
                matched_rec["linked_agent_id"] = agent_id[:200]
                meta["mix_receipt"] = matched_receipt
                meta["mix_native_model"] = str(matched_rec.get("native_model") or "").strip()
                meta["mix_native_effort"] = str(matched_rec.get("native_effort") or "").strip().lower()
                if not meta["why"]:
                    meta["why"] = f"mix-assigned: {matched_receipt}"

        requested_model = meta["mix_native_model"] or payload_model or meta["spawn_model"]
        agents = state.setdefault("native_agents", {})
        agent_entry: dict[str, Any] = {
            "agent_id": agent_id,
            "agent_type": agent_type,
            "status": "started",
            "completed": False,
            "turn_id": turn_id,
            "start_turn_id": turn_id,
            "model": payload_model,
        }
        if meta["host"] != "unknown":
            agent_entry["host"] = meta["host"]
        if meta["mix_receipt"]:
            agent_entry["mix_receipt"] = meta["mix_receipt"]
        if requested_model:
            agent_entry["requested_model"] = requested_model
        agents[agent_id] = agent_entry

        started_map = state.setdefault("native_started_agents", {})
        started_map[agent_id] = {**agent_entry, "turn_reset": False}
        if len(started_map) > 100:
            for old_k in list(started_map.keys())[:-100]:
                started_map.pop(old_k, None)

        mode = native_flash_skip_mode()
        should_relieve = False
        if norm_type in NATIVE_CHEAP_AGENT_TYPES:
            if mode == "off":
                should_relieve = True
            elif state.get("pending_native_relief") is True:
                should_relieve = True
                state["pending_native_relief"] = False
            pending_auths = state.get("pending_native_auths")
            if isinstance(pending_auths, list) and pending_auths:
                match_idx = None
                if payload_tuid:
                    for idx, item in enumerate(pending_auths):
                        if isinstance(item, dict) and item.get("tool_use_id") == payload_tuid:
                            match_idx = idx
                            break
                if match_idx is None:
                    match_idx = 0
                auth_entry = pending_auths.pop(match_idx)
                if isinstance(auth_entry, dict):
                    start_ids = [agent_id]
                    extra_name = str(payload.get("agent_name") or payload.get("name") or "").strip()
                    if extra_name and extra_name not in start_ids:
                        start_ids.append(extra_name)
                    _bind_authorized_native_agent(
                        state, start_ids, auth_entry, primary_agent_id=agent_id
                    )

        if should_relieve:
            state["direct_labour_since_relief"] = 0
            state["direct_labour_block_counts"] = {}
            state["labour_relief_sequence"] = int(
                state.get("labour_relief_sequence") or 0
            ) + 1
            state.pop("relief_budget", None)
            state.pop("active_override_grant_id", None)

    _update_state(session_id, update)
    log_gate_decision(
        session_id, "SubagentStart", "-", None, "native-start",
        extra={"agent_id": agent_id, "agent_type": agent_type,
               "model": payload_model},
    )
    _record_ledger_native_start(
        session_id, agent_id, agent_type, payload_model, payload_effort, meta
    )
    return {}


def subagent_stop(payload: dict) -> dict:
    """Mark a native receipt complete from the host lifecycle event."""
    sweep_stale()
    session_id = str(payload.get("session_id") or "").strip()
    if os.environ.get("AGENT_BROKER_CHILD") == "1":
        # WP-SB8D item 3: never block, and never record a flagship-consultation
        # receipt, for a Switchboard child -- it cannot spawn/consult anything
        # (PreToolUse already denies that), so there is nothing here to credit.
        log_gate_decision(session_id, "SubagentStop", "-", None, "child-no-block")
        return {}
    agent_id = str(payload.get("agent_id") or "").strip()
    agent_type = str(payload.get("agent_type") or "").strip()
    if not session_id or not agent_id or not agent_type:
        return {}

    completion: dict[str, Any] = {
        "recorded": False,
        "mix_receipt": "",
        "requested_model": "",
        "host": "",
    }
    model_from_payload = str(payload.get("model") or "").strip()
    attested_model = ""
    if not model_from_payload:
        transcript_path = payload.get("agent_transcript_path")
        if transcript_path:
            attested_model = _attest_model_from_transcript(transcript_path)

    raw_last_msg = str(payload.get("last_assistant_message") or "")
    has_result = bool(raw_last_msg.strip())

    def update(state: dict) -> None:
        agents = state.setdefault("native_agents", {})
        started_map = state.get("native_started_agents")
        previous = agents.get(agent_id) if isinstance(agents.get(agent_id), dict) else {}
        from_started_map = False
        if previous.get("status") != "started" and isinstance(started_map, dict):
            fallback_prev = started_map.get(agent_id)
            if isinstance(fallback_prev, dict):
                previous = fallback_prev
                from_started_map = True
        if previous.get("status") != "started" and not from_started_map:
            return
        if _normalized_agent_type(previous.get("agent_type")) != _normalized_agent_type(agent_type):
            return
        if isinstance(started_map, dict):
            started_map.pop(agent_id, None)
        stop_turn_id = str(payload.get("turn_id") or "")
        start_turn_id = str(
            previous.get("start_turn_id")
            if "start_turn_id" in previous
            else (previous.get("turn_id") or "")
        )
        # Background subagents can complete in a later turn; mark them completed
        # regardless of turn, but restrict same-turn gate/decision credits.
        same_turn = (
            (not from_started_map)
            and (not previous.get("turn_reset"))
            and (start_turn_id == stop_turn_id)
        )
        completed_model = model_from_payload or attested_model or str(previous.get("model") or "")
        agents[agent_id] = {
            **previous,
            "agent_id": agent_id,
            "agent_type": agent_type,
            "status": "completed",
            "completed": True,
            "turn_id": stop_turn_id,
            "start_turn_id": start_turn_id,
            "same_turn": same_turn,
            "model": completed_model,
            "has_result": has_result,
        }
        completion["recorded"] = True
        completion["mix_receipt"] = str(previous.get("mix_receipt") or "")
        completion["requested_model"] = str(previous.get("requested_model") or "")
        completion["host"] = str(previous.get("host") or "")
        if same_turn and _is_native_flagship_model(completed_model):
            receipts = state.setdefault("decision_receipts", [])
            receipt = f"native:{agent_id}"
            if receipt not in receipts:
                receipts.append(receipt)
        # A worker can mutate without the parent directly calling an edit tool.
        if same_turn and _normalized_agent_type(agent_type) in {"worker", "economy-worker"}:
            state["mutated"] = True

    _update_state(session_id, update)
    if completion["recorded"]:
        completed_model_log = model_from_payload or attested_model or ""
        log_gate_decision(
            session_id, "SubagentStop", "-", None, "native-complete",
            extra={"agent_id": agent_id, "agent_type": agent_type,
                   "model": completed_model_log},
        )
        _record_ledger_native_stop(
            payload,
            agent_id,
            model_from_payload,
            attested_model,
            raw_last_msg,
            has_result,
            completion,
        )
    return {}


def sweep_stale(max_age_seconds: float = STATE_TTL_SECONDS) -> None:
    cutoff = time.time() - max_age_seconds
    for directory in (STATE_DIR, EVIDENCE_DIR):
        if not directory.exists():
            continue
        try:
            entries = list(directory.glob("*.json"))
        except OSError:
            continue
        for path in entries:
            try:
                if path.stat().st_mtime < cutoff:
                    path.unlink()
            except OSError:
                pass


def _is_mutating(tool_name: str, tool_input: dict) -> bool:
    name = normalize_tool_name(tool_name)
    if name in MUTATING_TOOL_NAMES:
        return True
    if name in SHELL_TOOL_NAMES or "shell" in name:
        command = str(
            (tool_input or {}).get("command")
            or (tool_input or {}).get("cmd")
            or (tool_input or {}).get("script")
            or ""
        )
        return any(pattern.search(command) for pattern in MUTATING_COMMAND_PATTERNS)
    return False


def _tool_input_text(tool_input: object) -> str:
    if not isinstance(tool_input, dict):
        return ""
    values = []
    for key in ("command", "cmd", "script", "path", "file_path", "filePath"):
        value = tool_input.get(key)
        if value is not None:
            values.append(str(value))
    return "\n".join(values)


def _shell_command_text(tool_input: object) -> str:
    if isinstance(tool_input, str):
        return tool_input
    if not isinstance(tool_input, dict):
        return ""
    return "\n".join(
        str(tool_input[key])
        for key in ("command", "cmd", "script")
        if tool_input.get(key) is not None
    )


DANGEROUS_SSH_OPTIONS = ("proxycommand", "localcommand", "permitlocalcommand")
REMOTE_COMMAND_START_RE = re.compile(r"^(?:ssh|scp|sftp|rsync)(?:\.exe)?(?:\s|$)", re.IGNORECASE)
GIT_COMMAND_START_RE = re.compile(r"^git(?:\.exe)?(?:\s|$)", re.IGNORECASE)
SAFE_GIT_SUBCOMMANDS = frozenset({"status", "log", "diff", "show", "add", "commit"})


def _unwrap_cmd_c(command: str) -> str:
    stripped = command.strip()
    m = re.match(r"^cmd(?:\.exe)?\s+/c\s+(.*)$", stripped, re.IGNORECASE | re.DOTALL)
    if not m:
        return stripped
    rest = m.group(1).strip()
    if not (rest.startswith('"') and rest.endswith('"') and len(rest) >= 2):
        return stripped
    i = 1
    end = len(rest) - 1
    while i < end:
        ch = rest[i]
        if ch == '\\' and i + 1 < end and rest[i + 1] == '"':
            i += 2
            continue
        if ch == '"':
            return stripped
        i += 1
    return rest[1:-1].strip()


def _is_single_path_token(text: str) -> bool:
    text = text.strip()
    if not text:
        return False
    if text.startswith(('"', "'")):
        q = text[0]
        i = 1
        m = len(text)
        closed_at = -1
        while i < m:
            if text[i] == '\\' and i + 1 < m and text[i + 1] == q:
                i += 2
                continue
            if text[i] == q:
                closed_at = i
                break
            i += 1
        if closed_at == -1:
            return False
        return text[closed_at + 1:].strip() == ""
    for forbidden in (";", "&", "|", "`", ">", "<", "$"):
        if forbidden in text:
            return False
    return len(text.split()) == 1


def _scan_shell_segment_syntax(
    cmd: str, *, allow_single_input_redir: bool = False
) -> tuple[bool, int]:
    """Validate balanced quotes and reject unquoted shell operators in one segment."""
    quote = None
    i = 0
    n = len(cmd)
    less_pos = -1
    while i < n:
        ch = cmd[i]
        if quote:
            if quote == '"' and ch == '\\' and i + 1 < n and cmd[i + 1] == '"':
                i += 2
                continue
            elif ch == quote:
                quote = None
            i += 1
        else:
            if ch in ('"', "'"):
                quote = ch
                i += 1
            elif ch in (";", "&", "|", "`", "\n", "\r", ">"):
                return False, -1
            elif ch == "$" and i + 1 < n and cmd[i + 1] == "(":
                return False, -1
            elif ch == "<":
                if not allow_single_input_redir or less_pos >= 0:
                    return False, -1
                less_pos = i
                i += 1
            else:
                i += 1
    if quote is not None:
        return False, -1
    return True, less_pos


def _split_shell_commands(raw_command: str) -> list[str] | None:
    """Split a shell command on ';', '&&', or newlines outside quotes; reject unsafe operators."""
    cmd = _unwrap_cmd_c(raw_command).strip()
    if not cmd:
        return None
    parts: list[str] = []
    buf: list[str] = []
    quote: str | None = None
    expect_cmd = False
    i = 0
    n = len(cmd)
    while i < n:
        ch = cmd[i]
        if quote:
            buf.append(ch)
            if quote == '"' and ch == '\\' and i + 1 < n and cmd[i + 1] == '"':
                buf.append(cmd[i + 1])
                i += 2
                continue
            if ch == quote:
                quote = None
            i += 1
            continue
        if ch in ('"', "'"):
            quote = ch
            buf.append(ch)
            i += 1
        elif ch == ";":
            seg = "".join(buf).strip()
            if not seg:
                return None
            parts.append(seg)
            buf.clear()
            expect_cmd = True
            i += 1
        elif ch == "&":
            if i + 1 < n and cmd[i + 1] == "&":
                seg = "".join(buf).strip()
                if not seg:
                    return None
                parts.append(seg)
                buf.clear()
                expect_cmd = True
                i += 2
            else:
                return None
        elif ch in ("\r", "\n"):
            seg = "".join(buf).strip()
            if seg:
                parts.append(seg)
                buf.clear()
                expect_cmd = False
            i += 1
        elif ch in ("|", "`", ">"):
            return None
        elif ch == "$" and i + 1 < n and cmd[i + 1] == "(":
            return None
        else:
            buf.append(ch)
            i += 1
    if quote is not None:
        return None
    seg = "".join(buf).strip()
    if seg:
        parts.append(seg)
        expect_cmd = False
    if expect_cmd or not parts:
        return None
    return parts


def _is_single_live_remote_command(raw_command: str) -> bool:
    try:
        cmd = _unwrap_cmd_c(raw_command)
        if not REMOTE_COMMAND_START_RE.match(cmd):
            return False
        ok, less_pos = _scan_shell_segment_syntax(cmd, allow_single_input_redir=True)
        if not ok:
            return False
        if less_pos >= 0:
            after_less = cmd[less_pos + 1:]
            if not _is_single_path_token(after_less):
                return False
            target_part = cmd[:less_pos]
        else:
            target_part = cmd
        tokens = shlex.split(target_part, posix=False)
        for idx, token in enumerate(tokens):
            tok = token.strip('"\'')
            tok_lower = tok.lower()
            if tok_lower == "-o":
                if idx + 1 < len(tokens):
                    next_tok = tokens[idx + 1].strip('"\'').lower()
                    if any(opt in next_tok for opt in DANGEROUS_SSH_OPTIONS):
                        return False
            elif tok_lower.startswith("-o"):
                opt_val = tok_lower[2:].lstrip("=")
                if any(opt in opt_val for opt in DANGEROUS_SSH_OPTIONS):
                    return False
        return True
    except Exception:
        return False


def _is_live_remote_command(raw_command: str) -> bool:
    try:
        parts = _split_shell_commands(raw_command)
        if not parts:
            return False
        return all(_is_single_live_remote_command(part) for part in parts)
    except Exception:
        return False


def _shlex_tokens(cmd: str) -> list[str]:
    try:
        return shlex.split(cmd, posix=False)
    except ValueError:
        return shlex.split(cmd, posix=True)


def _is_safe_git_command(raw_command: str) -> bool:
    try:
        cmd = _unwrap_cmd_c(raw_command)
        if not GIT_COMMAND_START_RE.match(cmd):
            return False
        ok, _ = _scan_shell_segment_syntax(cmd, allow_single_input_redir=False)
        if not ok:
            return False
        tokens = _shlex_tokens(cmd)
        if not tokens:
            return False
        if tokens[0].strip('"\'').lower() not in {"git", "git.exe"}:
            return False
        idx = 1
        while idx < len(tokens):
            tok = tokens[idx].strip('"\'')
            if tok == "--no-pager":
                idx += 1
            elif tok == "-C":
                if idx + 1 >= len(tokens) or not tokens[idx + 1].strip('"\''):
                    return False
                idx += 2
            elif tok.startswith("-C") and len(tok) > 2:
                idx += 1
            else:
                break
        if idx >= len(tokens):
            return False
        return tokens[idx].strip('"\'').lower() in SAFE_GIT_SUBCOMMANDS
    except Exception:
        return False


def _is_safe_git_or_remote_command(raw_command: str) -> bool:
    try:
        parts = _split_shell_commands(raw_command)
        if not parts:
            return False
        return all(
            _is_single_live_remote_command(part) or _is_safe_git_command(part)
            for part in parts
        )
    except Exception:
        return False


def _neutralize_quoted_separators(command: str) -> str:
    """Blank out command separators that sit INSIDE a quoted string.

    The invocation matcher keys off shell separators (`|`, `&`, `;`) to find where a
    command starts, but a regex has no idea what is quoted. So a perfectly innocent
    `Select-String -Pattern "foo|agy models"` reads as `... | agy models` — a piped
    invocation — and gets denied. That happened twice to read-only diagnostics in one
    session, and a security control that cries wolf is one that gets switched off.

    Only the separator CHARACTERS inside quotes are replaced (with spaces), never the
    quotes or any other content, so a genuinely quoted executable path such as
    `"C:\\tools\\agy.exe" --print x` still matches exactly as before."""
    out = []
    quote: str | None = None
    for ch in command:
        if quote:
            if ch == quote:
                quote = None
                out.append(ch)
            elif ch in "|&;":
                out.append(" ")
            else:
                out.append(ch)
        else:
            if ch in "\"'":
                quote = ch
            out.append(ch)
    return "".join(out)


def _is_direct_agy_shell_invocation(tool_name: object, tool_input: object) -> bool:
    name = normalize_tool_name(tool_name)
    if name not in SHELL_TOOL_NAMES and "shell" not in name:
        return False
    command = _neutralize_quoted_separators(_shell_command_text(tool_input))
    return bool(
        DIRECT_AGY_COMMAND_RE.search(command)
        or START_PROCESS_AGY_RE.search(command)
    )


# Owner rule approval is the owner's own act in their own terminal. An agent that ran
# the approval CLI, or wrote the rulebook file, would turn its own proposal into an
# active rule with no review, so the hook denies both. Like the agy matcher, the CLI
# patterns key off command position, so prose and searches that merely mention the
# command (Select-String -Pattern "rules confirm") are not denied.
_OWNER_RULE_ACTION = r"(?:confirm|reject|review|supersede|retire)\b"
_COMMAND_START = (
    r"(?:^|(?:&&|\|\||[;&|\r\n]))\s*(?:&\s*)?"
    r"(?:(?:command|exec|sudo|call)\s+)*"
    r"(?:cmd(?:\.exe)?\s+(?:/[a-z0-9:]+\s+)*?/[ck](?:\s+|(?=['\"]))|(?:powershell|pwsh)(?:\.exe)?\s+(?:-\w+\s+)*)?"
)


def _program(name: str) -> str:
    return (
        rf"(?:\"(?:[^\"\r\n]*[\\/])?{name}\"|'(?:[^'\r\n]*[\\/])?{name}'"
        rf"|[\"']?(?:[^\s\"';&|]*[\\/])?{name}[\"']?)"
    )


_SWITCHBOARD_EXE = _program(r"agent-switchboard(?:\.exe)?")
_PYTHON_EXE = _program(r"(?:python[0-9.]*|py)(?:\.exe)?")
OWNER_RULES_APPROVAL_RES = (
    re.compile(_COMMAND_START + _SWITCHBOARD_EXE + r"\s+rules\s+" + _OWNER_RULE_ACTION, re.I),
    re.compile(
        _COMMAND_START + r"start-process\s+(?:-filepath\s+)?" + _SWITCHBOARD_EXE
        + r"[^;&|\r\n]*?\brules\b[\s'\",]+" + _OWNER_RULE_ACTION,
        re.I,
    ),
    re.compile(
        _COMMAND_START + _PYTHON_EXE + r"[^;&|\r\n]*?"
        r"(?:agent_broker_entry\.py[\"']?\s+rules|-m\s+owner_rules|owner_rules\.py[\"']?)\s+"
        + _OWNER_RULE_ACTION,
        re.I,
    ),
    # In-process approval: python -c "import owner_rules; owner_rules.main([...])".
    re.compile(
        _COMMAND_START + _PYTHON_EXE + r"[^\r\n]*?\s-c\s[^\r\n]*\bowner_rules\b[^\r\n]*"
        r"(?:\bmain\b|\breview\b|_approve|_append|rule\.(?:confirmed|rejected|superseded|retired))",
        re.I,
    ),
)
RULEBOOK_PATH_RE = re.compile(r"(?:^|[\\/])rules[\\/]+rulebook\.jsonl[\"']?\s*$", re.I)


def _shell_write_patterns(target: str) -> tuple[re.Pattern[str], ...]:
    """Shell forms that write, replace or delete a file whose path matches target."""
    return (
        re.compile(rf">>?\s*[\"']?[^\s;&|]*{target}", re.I),
        re.compile(
            r"\b(?:add-content|set-content|out-file|clear-content|remove-item|new-item|tee-object"
            rf"|del|erase|rm|tee|truncate)\b[^;&|\r\n]*{target}",
            re.I,
        ),
        re.compile(
            rf"\b(?:copy-item|move-item|cp|mv|copy|move)\b[^;&|\r\n]*{target}[\"']?\s*$",
            re.I | re.M,
        ),
    )


RULEBOOK_SHELL_WRITE_RES = _shell_write_patterns(r"rulebook\.jsonl")
PATCH_FILE_LINE_RE = re.compile(r"^\*\*\* (?:Add|Update|Delete) File:\s*(.+?)\s*$", re.M)


def _tool_input_paths(tool_input: object) -> list[str]:
    """File paths a file tool call names, including apply_patch file headers."""
    paths: list[str] = []
    if isinstance(tool_input, dict):
        for key in ("file_path", "path", "notebook_path", "filePath"):
            value = tool_input.get(key)
            if isinstance(value, str):
                paths.append(value.strip())
        patch = tool_input.get("input") or tool_input.get("patch") or ""
        if isinstance(patch, str):
            paths.extend(PATCH_FILE_LINE_RE.findall(patch))
    elif isinstance(tool_input, str):
        paths.extend(PATCH_FILE_LINE_RE.findall(tool_input))
    return paths


def _shell_segments(tool_input: object) -> tuple[str, list[str]]:
    command = _neutralize_quoted_separators(_shell_command_text(tool_input))
    return command, re.split(r"&&|\|\||[;&|\r\n]", command)


def _is_shell_tool(name: str) -> bool:
    return name in SHELL_TOOL_NAMES or "shell" in name


def _owner_rules_self_approval(tool_name: object, tool_input: object) -> str | None:
    """Return the kind of owner-rule self-approval a tool call attempts, else None."""
    name = normalize_tool_name(tool_name)
    if name in MUTATING_TOOL_NAMES:
        if any(RULEBOOK_PATH_RE.search(path) for path in _tool_input_paths(tool_input)):
            return "rulebook_write"
        return None
    if not _is_shell_tool(name):
        return None
    command, segments = _shell_segments(tool_input)
    if any(pattern.search(command) for pattern in OWNER_RULES_APPROVAL_RES):
        return "rules_cli_approval"
    if any(pattern.search(segment) for segment in segments for pattern in RULEBOOK_SHELL_WRITE_RES):
        return "rulebook_write"
    return None


_DASHBOARD_PY = r"(?:(?:owner|settings|switchboard)_)?dashboard"
_CMD_START_PREFIX = (
    r"[\"']?start\b(?:\s+(?:"
    r"/(?:d|node|affinity|machine)\s+(?:\"[^\"\r\n]*\"|'[^'\r\n]*'|[^\s;&|\r\n]+)"
    r"|/[a-z]+\b"
    r"|\"[^\"\r\n]*\""
    r"|'[^'\r\n]*'"
    r"))*?\s+"
)
OWNER_SETTINGS_DASHBOARD_RES = (
    re.compile(_COMMAND_START + _SWITCHBOARD_EXE + r"\s+(?:dashboard|settings\s+dashboard)\b", re.I),
    re.compile(
        _COMMAND_START + r"start-process\s+(?:-filepath\s+)?" + _SWITCHBOARD_EXE
        + r"[^;&|\r\n]*?(?:\bdashboard\b|\bsettings\b[\s'\",]+dashboard\b)",
        re.I,
    ),
    re.compile(
        _COMMAND_START + _CMD_START_PREFIX + _SWITCHBOARD_EXE
        + r"[^;&|\r\n]*?(?:\bdashboard\b|\bsettings\b[\s'\",]+dashboard\b)",
        re.I,
    ),
    re.compile(
        _COMMAND_START + r"start-process\s+(?:-filepath\s+)?" + _PYTHON_EXE
        + rf"[^;&|\r\n]*?(?:agent_broker_entry(?:\.py)?[\s'\",]+dashboard\b|-m[\s'\",]+(?:agent_broker_entry[\s'\",]+dashboard|{_DASHBOARD_PY}|owner_settings[\s'\",]+dashboard)\b|{_DASHBOARD_PY}\.py\b)",
        re.I,
    ),
    re.compile(
        _COMMAND_START + _CMD_START_PREFIX + _PYTHON_EXE
        + rf"[^;&|\r\n]*?(?:agent_broker_entry(?:\.py)?[\s'\",]+dashboard\b|-m[\s'\",]+(?:agent_broker_entry[\s'\",]+dashboard|{_DASHBOARD_PY}|owner_settings[\s'\",]+dashboard)\b|{_DASHBOARD_PY}\.py\b)",
        re.I,
    ),
    re.compile(
        _COMMAND_START + _PYTHON_EXE + r"[^;&|\r\n]*?(?:"
        + rf"agent_broker_entry\.py[\"']?\s+(?:dashboard|settings\s+dashboard)\b"
        + rf"|-m\s+(?:agent_broker_entry\s+dashboard|{_DASHBOARD_PY}|owner_settings\s+dashboard)\b"
        + rf"|{_DASHBOARD_PY}\.py[\"']?(?:\s|$|[\"'`;&|])"
        + r")",
        re.I,
    ),
    re.compile(
        _COMMAND_START + _PYTHON_EXE + r"[^\r\n]*?\s-c\s[^\r\n]*"
        + rf"(?:\b{_DASHBOARD_PY}\b[^\r\n]*(?:\bmain\b|\brun\b|\blaunch\b|\bserve\b)"
        + r"|\bowner_settings\b[^\r\n]*(?:\bsave\b|\breset\b|_write|\bmain\b))",
        re.I,
    ),
)
_SETTINGS_TARGET = r"settings[\\/]+(?:owner_settings\.json|history\.jsonl|labour_mix\.sqlite)"
SETTINGS_FILE_PATH_RE = re.compile(
    r"(?:^|[\\/])settings[\\/]+(?:owner_settings\.json|history\.jsonl|labour_mix\.sqlite(?:-wal|-shm|-journal)?)[\"']?\s*$",
    re.I,
)
SETTINGS_FILE_SHELL_WRITE_RES = _shell_write_patterns(_SETTINGS_TARGET)


def _owner_settings_change(tool_name: object, tool_input: object) -> str | None:
    """Return the kind of owner-only dashboard launch or settings write a call attempts."""
    name = normalize_tool_name(tool_name)
    if name in MUTATING_TOOL_NAMES:
        if any(SETTINGS_FILE_PATH_RE.search(path) for path in _tool_input_paths(tool_input)):
            return "settings_file_write"
        return None
    if not _is_shell_tool(name):
        return None
    command, segments = _shell_segments(tool_input)
    if any(pattern.search(command) for pattern in OWNER_SETTINGS_DASHBOARD_RES):
        return "dashboard_launch"
    if any(pattern.search(segment) for segment in segments for pattern in SETTINGS_FILE_SHELL_WRITE_RES):
        return "settings_file_write"
    return None


OWNER_ONLY_DENIALS = {
    "rules_cli_approval": "owner_rules",
    "rulebook_write": "owner_rules",
    "dashboard_launch": "owner_settings",
    "settings_file_write": "owner_settings",
}
OWNER_ONLY_MESSAGES = {
    "owner_rules": (
        "Only the owner confirms, supersedes or retires owner rules, in "
        "their own terminal, and the rulebook file is never edited by an "
        "agent. Propose the rule with the owner_rules tool (op=propose) "
        "and ask the owner to run `agent-switchboard rules list --status "
        "pending` and `agent-switchboard rules confirm <id>`."
    ),
    "owner_settings": (
        "Only the owner changes Switchboard settings, in the dashboard they start themselves."
    ),
}


def _is_claude_consult_route(tool_name: object, tool_input: object) -> bool:
    """Identify only structured Switchboard routes that actually target Claude.

    Prompt prose is intentionally ignored. A user may mention Claude while routing a
    Flash package, and allowing that text to steer a hard circuit breaker would create
    an easy false positive. An explicit non-Claude target agent also wins over a model
    field because Antigravity can itself host Claude-branded models.
    """
    name = normalize_tool_name(tool_name)
    if name in CLAUDE_CONSULT_TOOL_NAMES:
        return True
    if name not in ROUTE_AGENT_TASK_TOOL_NAMES or not isinstance(tool_input, dict):
        return False
    agent = str(tool_input.get("target_agent") or tool_input.get("agent") or "").strip().lower()
    if agent:
        return agent in CLAUDE_AGENT_NAMES
    model = str(tool_input.get("target_model") or tool_input.get("model") or "").strip().lower()
    if not model:
        return False
    normalized_model = re.sub(r"[^a-z0-9]+", " ", model).strip()
    return "claude" in normalized_model.split() or any(
        alias in normalized_model.split() for alias in CLAUDE_MODEL_ALIASES
    )


def active_claude_unavailable_marker(session_id: str) -> dict | None:
    """Return the active Claude unavailable marker dict or None.

    Active only if it is a dict with a valid kind in CLAUDE_UNAVAILABLE_REASONS
    and time.time() < until. Legacy bare-string markers and malformed dicts are inactive.
    """
    if not session_id:
        return None
    marker = _read_state(session_id).get("claude_unavailable")
    if not isinstance(marker, dict):
        return None
    kind = marker.get("kind")
    if kind not in CLAUDE_UNAVAILABLE_REASONS:
        return None
    try:
        until = float(marker.get("until"))
    except (TypeError, ValueError):
        return None
    if time.time() >= until:
        return None
    return marker


def _model_matches(marker_model: str, requested_model: str) -> bool:
    """Check if requested_model matches marker_model.

    Matches if marker model is '*', or equal after normalization, or one
    contains the other (e.g. 'opus' vs 'claude-opus-5-5').
    """
    marker_m = str(marker_model or "").strip().lower() or "*"
    if marker_m == "*":
        return True
    req_m = str(requested_model or "").strip().lower()
    if not req_m:
        return False
    if req_m == "*":
        return True
    norm_marker = re.sub(r"[^a-z0-9]+", "", marker_m)
    norm_req = re.sub(r"[^a-z0-9]+", "", req_m)
    if norm_marker == norm_req:
        return True
    if norm_marker in norm_req or norm_req in norm_marker:
        return True
    return False


def _claude_unavailable_reason(session_id: str) -> str | None:
    marker = active_claude_unavailable_marker(session_id)
    return str(marker["kind"]) if marker else None


def _is_child_guarded_tool(tool_name: object) -> bool:
    """True for a tool a Switchboard child (AGENT_BROKER_CHILD=1) must never call:
    agent delegation (spawning its own child) or a Switchboard consult/route tool
    (starting another consultation). Bare names and both mcp__agent_switchboard__ /
    mcp__agent-switchboard__ spellings are matched, mirroring _direct_labour_category."""
    name = normalize_tool_name(tool_name)
    if not name:
        return False
    bare = _bare_collaboration_tool_name(name)
    if bare in DELEGATION_TOOL_NAMES:
        return True
    if name.startswith("mcp__agent_switchboard__") and any(
        name.endswith(suffix) for suffix in CHILD_GUARD_SWITCHBOARD_SUFFIXES
    ):
        return True
    return name in CHILD_GUARD_SWITCHBOARD_SUFFIXES


def _is_exempt_op(tool_input: object, exempt_ops: set[str]) -> bool:
    op = tool_input.get("op") if isinstance(tool_input, dict) else None
    op_str = str(op).strip().lower() if op is not None else ""
    return not op_str or op_str in exempt_ops


def _direct_labour_category(tool_name: object, tool_input: object) -> str | None:
    name = normalize_tool_name(tool_name)
    bare = _bare_collaboration_tool_name(name)
    if not name or bare in DELEGATION_TOOL_NAMES or bare in COORDINATION_TOOL_NAMES:
        return None
    # Opposite-vendor consultation is brain work, not same-vendor labour. The
    # broker independently rejects same-vendor labour unless native-unavailable
    # is documented, so consultation controls must remain usable at the gate.
    # Both the underscore (Codex) and hyphenated (Claude's live tool names)
    # Switchboard namespace spellings are exempt -- normalize_tool_name folds
    # them to the same canonical `mcp__agent_switchboard__` form.
    if name.startswith("mcp__agent_switchboard__") and any(
        name.endswith(suffix) for suffix in SWITCHBOARD_CONTROL_SUFFIXES
    ):
        return None
    # WP-SB8A item 3: broker probe/read/list tools are not labour either -- a
    # get_* / list_* lookup or an explicit exempt tool (evidence probe, shared
    # context retrieval, status/result polling, catalog compaction) is the gate
    # checking its own ledger, not the brain doing work.
    if name.startswith("mcp__agent_switchboard__"):
        tool_segment = name[len("mcp__agent_switchboard__"):]
        if (
            tool_segment in SWITCHBOARD_EVIDENCE_EXEMPT_TOOLS
            or tool_segment in OWNER_RULES_TOOLS
            or tool_segment.startswith("get_")
            or tool_segment.startswith("list_")
        ):
            return None
        if tool_segment in CODE_GRAPH_TOOLS and _is_exempt_op(tool_input, CODE_GRAPH_EXEMPT_OPS):
            return None
        if tool_segment in PROJECT_MAP_TOOLS:
            return None if _is_exempt_op(tool_input, PROJECT_MAP_EXEMPT_OPS) else "evidence"
    elif name in PROJECT_MAP_TOOLS:
        return None if _is_exempt_op(tool_input, PROJECT_MAP_EXEMPT_OPS) else "evidence"
    elif name in OWNER_RULES_TOOLS:
        return None
    if name in READ_TOOL_NAMES:
        return "reads"
    if name in SEARCH_TOOL_NAMES:
        return "searches"
    if name in WEB_RESEARCH_TOOL_NAMES or name.startswith("mcp__"):
        return "evidence"
    text = _tool_input_text(tool_input)
    if name in SHELL_TOOL_NAMES or "shell" in name:
        # WP-SB8A item 4: any routing-override invocation (including a bare
        # `--help`) is exempt; a shell separator neutralized here only inside a
        # quoted string, so a chained command after the invocation (`;`, `&&`,
        # `|`) still fails to match and gets no free pass.
        if ROUTING_OVERRIDE_COMMAND_RE.search(_neutralize_quoted_separators(text)):
            return None
        if _is_live_remote_command(text):
            return None
        if _is_safe_git_or_remote_command(text):
            return None
        return "tests" if TEST_COMMAND_RE.search(text) else "other"
    if name in MUTATING_TOOL_NAMES:
        return "docs" if DOC_PATH_RE.search(text) else "other"
    return None


def _atlas_display_name(entry: Any, project_id: str) -> str:
    """Resolve a human-readable, path-free Atlas display name for a project."""
    raw = None
    atlas = getattr(entry, "atlas", None)
    if isinstance(atlas, dict):
        raw = atlas.get("display_name")
    if not raw:
        raw = getattr(entry, "label", None)
    if not raw:
        raw = project_id
    cleaned = " ".join(str(raw).split()).strip()
    if not cleaned or "\\" in cleaned or ":/" in cleaned or cleaned.startswith("/"):
        cleaned = " ".join(str(project_id).split()).strip()
    return cleaned


def _format_atlas_pointer_line(entry: Any, project_id: str, max_chars: int = 120) -> str:
    """Format one bounded session-start Atlas pointer line; fail open on any error."""
    try:
        prefix = "Atlas: "
        suffix = " - call project_map op=brief once"
        room = max_chars - len(prefix) - len(suffix)
        if room < 4:
            return ""
        name = _atlas_display_name(entry, project_id)
        if not name:
            return ""
        if len(name) > room:
            name = name[: max(1, room - 3)].rstrip() + "..."
        return f"{prefix}{name}{suffix}"
    except Exception:  # noqa: BLE001
        return ""


ACTIVE_DECISIONS_COOLDOWN_SECONDS = 6 * 3600
_ACTIVE_PROJECT_TOOLS = CODE_GRAPH_TOOLS | PROJECT_MAP_TOOLS | {"project_brief", "project-brief"}


def _first_touch_decisions_extra(text: str) -> int:
    """Extra budget (<= 480) added to the 700-char pointer cap solely for Owner decisions."""
    marker = " Owner decisions: "
    idx = text.find(marker)
    if idx < 0:
        return 0
    end = len(text)
    for tail_marker in (" Avoid: ", " Brief: "):
        t_idx = text.find(tail_marker, idx + len(marker))
        if 0 <= t_idx < end:
            end = t_idx
    return min(480, max(0, end - idx))


def _project_context_pointer(
    session_id: str,
    prompt_text: str,
    cwd: Any = None,
    host_label: str = "unknown",
    *,
    now: float | None = None,
) -> str:
    """Resolve active project context and return a formatted pointer line.

    Fail-open: any exception, disabled env, missing/empty registry, or resolution
    miss returns an empty string without altering gate behavior.
    """
    try:
        if (
            os.environ.get("AGENT_BROKER_CHILD") == "1"
            or os.environ.get("AGENT_BROKER_PROJECT_CONTEXT") == "0"
            or not session_id
        ):
            return ""

        import project_notes
        import project_resolver

        registry = project_resolver.load_registry()
        if not registry:
            return ""

        now_ts = time.time() if now is None else float(now)

        outcome: dict[str, Any] = {
            "text": "",
            "res": None,
            "same_context": False,
        }

        def update_pc(st: dict) -> None:
            outcome["text"] = ""
            outcome["res"] = None
            outcome["same_context"] = False

            raw_prev = st.get("project_context")
            prev = list(raw_prev) if isinstance(raw_prev, list) else []
            atlas_emitted = (
                _validate_atlas_pointer_emitted_dict(st.get("atlas_pointer_emitted"))
                or {}
            )

            res = project_resolver.resolve(prompt_text, cwd, registry, active_ids=prev)
            if not res or not res.ids:
                raw_ap = st.get("active_project")
                if (
                    not isinstance(raw_ap, str)
                    or not PROJECT_ID_KEY_RE.fullmatch(raw_ap)
                    or raw_ap not in registry
                ):
                    return
                try:
                    decisions = project_notes.verified_decisions_summary(raw_ap)
                except Exception:
                    return
                dec_text = str((decisions or {}).get("text") or "").strip()
                if not dec_text:
                    return
                curr_ids = [
                    str(nid)
                    for nid in ((decisions or {}).get("note_ids") or [])
                    if isinstance(nid, str) and 1 <= len(nid) <= 64
                ]
                emitted_map = _validate_active_decisions_emitted_dict(
                    st.get("active_decisions_emitted")
                )
                if emitted_map is None:
                    emitted_map = {}
                prev_entry = emitted_map.get(raw_ap)
                if prev_entry is not None:
                    within_window = (
                        (now_ts - prev_entry["ts"]) < ACTIVE_DECISIONS_COOLDOWN_SECONDS
                    )
                    same_ids = set(curr_ids) == set(prev_entry["note_ids"])
                    if within_window and same_ids:
                        return
                emitted_map[raw_ap] = {
                    "ts": float(now_ts),
                    "note_ids": sorted(set(curr_ids))[:200],
                }
                if len(emitted_map) > 16:
                    oldest_key = min(emitted_map, key=lambda k: emitted_map[k]["ts"])
                    emitted_map.pop(oldest_key, None)
                st["active_decisions_emitted"] = emitted_map
                outcome["text"] = f"Active project: {raw_ap}. {dec_text}"
                return

            primary = res.ids[0]
            atlas_target = next(
                (pid for pid in res.ids if not atlas_emitted.get(pid)), None
            )
            same_context = set(res.ids) == set(prev)
            if same_context and not atlas_target:
                if PROJECT_ID_KEY_RE.fullmatch(primary) and st.get("active_project") != primary:
                    st["active_project"] = primary
                return

            sorted_ids = sorted(res.ids)[:8]
            atlas_line = ""
            if atlas_target:
                atlas_line = _format_atlas_pointer_line(
                    registry.get(atlas_target), atlas_target, max_chars=120
                )

            if same_context:
                if not atlas_line:
                    if PROJECT_ID_KEY_RE.fullmatch(primary) and st.get("active_project") != primary:
                        st["active_project"] = primary
                    return
                text = atlas_line
                emitted_id = atlas_target
            else:
                cached_touch = None
                try:
                    cached_touch = project_notes.read_cached_first_touch(primary)
                except Exception:
                    cached_touch = None

                text = cached_touch or project_resolver.format_pointer(
                    res, registry, max_chars=300
                )
                pointer_cap = 700 + _first_touch_decisions_extra(text)

                # Reserve room for the Atlas pointer line before appending extra matches so
                # long matched text cannot silently crowd out the Atlas line.
                reserve = (1 + len(atlas_line)) if atlas_line else 0
                if len(res.ids) > 1:
                    other_ids = ", ".join(res.ids[1:])
                    addition = (
                        f" Also matched: {other_ids} "
                        "(project_brief op=get project=<id>)."
                    )
                    if len(text) + len(addition) <= pointer_cap - reserve:
                        text += addition

                emitted_id = None
                if atlas_line:
                    if len(text) + 1 + len(atlas_line) <= pointer_cap:
                        text = f"{text}\n{atlas_line}"
                        emitted_id = atlas_target
                    else:
                        atlas_budget = pointer_cap - len(text) - 1
                        compact_atlas = _format_atlas_pointer_line(
                            registry.get(atlas_target),
                            atlas_target,
                            max_chars=min(120, atlas_budget),
                        )
                        if compact_atlas and len(text) + 1 + len(compact_atlas) <= pointer_cap:
                            text = f"{text}\n{compact_atlas}"
                            emitted_id = atlas_target

            st["project_context"] = sorted_ids
            if PROJECT_ID_KEY_RE.fullmatch(primary):
                st["active_project"] = primary
            if emitted_id:
                atlas_emitted[emitted_id] = True
                st["atlas_pointer_emitted"] = atlas_emitted
            outcome["text"] = text
            outcome["res"] = res
            outcome["same_context"] = same_context

        updated = _update_state(session_id, update_pc)
        if updated is None or not outcome["text"]:
            return ""

        res = outcome["res"]
        if res is not None and not outcome["same_context"]:
            log_gate_decision(
                session_id,
                "UserPromptSubmit",
                "-",
                None,
                "project-context",
                extra={"ids": sorted(res.ids), "reasons": res.reasons},
            )

            for pid in res.ids:
                try:
                    project_notes.record_activity(pid, host_label, "touch")
                except Exception:
                    pass

        return outcome["text"]
    except Exception:  # noqa: BLE001
        return ""


def user_prompt_submit(payload: dict) -> dict:
    sweep_stale()
    session_id = str(payload.get("session_id") or "").strip()
    reset_turn_state(session_id)
    if os.environ.get("AGENT_BROKER_CHILD") == "1":
        # WP-SB8D item 3: never inject the brain's delegation/routing policy
        # into a Switchboard child -- it cannot delegate (PreToolUse denies
        # that) and re-injecting "you have a standing request to delegate"
        # into a depth-1 worker is exactly the recursive-consult defect this
        # fixes. One short reminder of its own role instead.
        log_gate_decision(session_id, "UserPromptSubmit", "-", None, "child-context")
        return {
            "hookSpecificOutput": {
                "hookEventName": "UserPromptSubmit",
                "additionalContext": (
                    "You are a Switchboard child: answer the request; do not delegate or consult."
                ),
            }
        }
    explicit_kind = str(payload.get("task_kind") or payload.get("work_kind") or "").strip().lower()
    prompt_text = " ".join(
        str(payload.get(key) or "") for key in ("prompt", "user_prompt", "message")
    )
    requires_decision = bool(
        payload.get("requires_decision_receipt") is True
        or explicit_kind in {"architecture", "critical", "hard_diagnosis", "hard-diagnosis"}
        or IMPORTANT_DECISION_RE.search(prompt_text)
    )
    if session_id and requires_decision:
        def require_decision(state: dict) -> None:
            state["decision_receipt_required"] = True
            state["decision_requirement_source"] = (
                f"task_kind:{explicit_kind}" if explicit_kind else "prompt-classifier"
            )

        _update_state(session_id, require_decision)
        log_gate_decision(
            session_id, "UserPromptSubmit", "-", None, "decision-required",
            extra={"source": f"task_kind:{explicit_kind}" if explicit_kind else "prompt-classifier"},
        )
    cwd = payload.get("cwd")
    pointer = _project_context_pointer(
        session_id, prompt_text, cwd, host_label=_hook_host(payload)
    )
    claude_notice = ""
    if session_id:
        state = _read_state(session_id)
        existing_marker = state.get("claude_unavailable")
        if existing_marker is not None:
            active_marker = active_claude_unavailable_marker(session_id)
            if active_marker is None:
                until_str = "earlier"
                if isinstance(existing_marker, dict):
                    try:
                        until_str = availability_reset.fmt_utc(float(existing_marker["until"]))
                    except (TypeError, ValueError):
                        until_str = "earlier"
                def clear_marker(st: dict) -> None:
                    st.pop("claude_unavailable", None)
                _update_state(session_id, clear_marker)
                log_gate_decision(
                    session_id,
                    "UserPromptSubmit",
                    "-",
                    None,
                    "claude-circuit-expired",
                )
                claude_notice = (
                    f"Claude availability window has passed ({until_str}); the normal "
                    "hierarchy applies again - route Claude work as usual."
                )
            elif USER_CLAUDE_OVERRIDE_RE.search(prompt_text):
                since_str = "earlier"
                try:
                    since_str = availability_reset.fmt_utc(float(active_marker["since"]))
                except (TypeError, ValueError):
                    since_str = "earlier"
                def clear_marker(st: dict) -> None:
                    st.pop("claude_unavailable", None)
                _update_state(session_id, clear_marker)
                log_gate_decision(
                    session_id,
                    "UserPromptSubmit",
                    "-",
                    None,
                    "claude-circuit-user-override",
                )
                claude_notice = (
                    "The user explicitly asked for Claude: attempt it now (retry_unavailable=true "
                    f"where supported) and report the real outcome; the earlier failure at {since_str} "
                    "is not proof it is unavailable now."
                )
    context = _standing_policy_context(session_id)
    if context and requires_decision:
        context += (
            " This turn is classified as important diagnosis/architecture work; before the final "
            "response, record a completed native flagship or consult_decision receipt."
        )
    if claude_notice:
        context = f"{context} {claude_notice}" if context else claude_notice
    if pointer:
        if context:
            sep = "\n" if pointer.startswith("Active project: ") else " "
            context = f"{context}{sep}{pointer}"
        else:
            context = pointer
    if not context:
        return {}
    return {
        "hookSpecificOutput": {
            "hookEventName": "UserPromptSubmit",
            "additionalContext": context,
        }
    }


def _standing_policy_context(session_id: str) -> str:
    """A fixed, field-validated status line injected each turn.

    Why this exists: a harness-level system instruction on some hosts says "do not call
    the AgentTool unless the user requested it", which outranks a policy file and left
    the brain doing everything itself. This states the owner's standing request as
    user-owned configuration, so the harness condition is satisfied rather than fought.

    Everything interpolated below is a validated int/enum/semver produced by this
    module. No free-form ids, error text, tool names, or user-derived strings — an
    injected status line must never become a channel for prompt content."""
    try:
        limit = int(effective_direct_labour_limit())
        mode = "warn" if gate_mode() == "warn" else "enforce"
        used = 0
        if session_id:
            session_state = _read_state(session_id)
            used = int(session_state.get("direct_labour_since_relief") or 0)
            marker = active_claude_unavailable_marker(session_id)
            claude_circuit_open = marker is not None
            claude_circuit_text = format_claude_circuit_context(marker) if marker else ""
        else:
            claude_circuit_open = False
            claude_circuit_text = ""
        remaining = max(0, limit - used)
        version = str(BROKER_VERSION)
        if not re.fullmatch(r"\d+\.\d+\.\d+", version):
            version = "unknown"
        relaxed = " | POLICY RELAXED (weaker than shipped default)" if policy_is_relaxed() else ""
        # Carried per-turn rather than left to the instruction file, because a session
        # loads its instructions ONCE at start: a policy change reaches new sessions
        # only, while every conversation already in flight keeps obeying the old rule
        # (and keeps imitating its own prior turns). This line reaches all of them on
        # the very next turn.
        audit_line = (
            "Do NOT write a routing audit into your reply -- the broker records every lane "
            "automatically. Only produce one if the user asks, by running "
            "`agent-switchboard.exe routing-report --table` and returning its output. "
            if audit_mode() == "on-demand"
            else "A routing audit IS required in your final message this turn. "
        )
        return (
            f"[routing] delegation-policy: active | gate: {mode} | "
            f"direct-labour budget: {remaining}/{limit} remaining | switchboard {version}{relaxed}. "
            f"{audit_line}"
            "The owner has a STANDING REQUEST to delegate eligible labour: dispatching one "
            "bounded package to the Flash workhorse (route_agent_task, target_agent='antigravity', "
            "surface='cli', target_model='hydrogen', effort='high'; 'xhigh' for heavier packages) or to a managed native "
            "subagent is pre-authorized and does not need fresh permission this turn. Flash is the "
            "default lane for bounded reading, search, extraction, summarising and drafting/writing; "
            "use a native role when the package needs host-only tools or session state, and say why. "
            "For factual investigation, route task_kind='research' with 1-3 exact research_questions; "
            "every request must demand full-scope coverage beyond the first match, primary evidence, "
            "a competing-explanation check, and NOT FOUND with searched boundaries instead of inference."
            + (f" {claude_circuit_text}" if claude_circuit_open else "")
        )
    except Exception:  # noqa: BLE001
        return ""


def register_brain_override(
    session_id: str,
    package_id: str,
    reason: str,
    budget: int | None = None,
    out: dict | None = None,
) -> bool:
    session_id = str(session_id or "").strip()
    package_id = str(package_id or "").strip()
    reason = " ".join(str(reason or "").split())
    if (
        not session_id
        or not re.fullmatch(r"WP[A-Za-z0-9_.-]+", package_id, re.IGNORECASE)
        or len(reason) < 12
    ):
        if out is not None:
            effective_budget = (
                _clamp_override_budget(budget)
                if budget is not None
                else effective_direct_labour_limit()
            )
            out.update({
                "registered": False,
                "package": package_id,
                "budget": effective_budget,
            })
        return False

    clamped_budget = _clamp_override_budget(budget)
    requested = (
        clamped_budget
        if clamped_budget is not None
        else effective_direct_labour_limit()
    )

    cap_mode = override_cap_mode()
    cap = override_hourly_budget()

    result = {
        "ok": False,
        "granted": 0,
        "refused": False,
        "refusal_reason": "",
        "warn": False,
    }

    def update(state: dict) -> None:
        now = time.time()
        valid_grants = _valid_override_grants(state.get("override_grants"), now)
        used = sum(_grant_used_calls(g) for g in valid_grants)
        available = max(0, cap - used)

        if cap_mode == "off":
            granted = requested
        else:
            granted = min(requested, available)

        if cap_mode != "off" and (used >= cap or granted == 0):
            refusal_text = _override_cap_refusal_text(used, cap, valid_grants, now)
            if cap_mode == "warn":
                granted = requested
                result["warn"] = True
                result["refusal_reason"] = refusal_text
            else:
                state["override_grants"] = valid_grants
                result["refused"] = True
                result["refusal_reason"] = refusal_text
                return

        grant_id = uuid.uuid4().hex
        valid_grants.append({"id": grant_id, "ts": now, "budget": granted, "used": 0})
        state["override_grants"] = valid_grants
        state["active_override_grant_id"] = grant_id

        overrides = state.setdefault("brain_overrides", {})
        entry = {
            "package_id": package_id,
            "reason": reason,
            "registered_at": now,
            "budget": granted,
        }
        overrides[package_id.lower()] = entry

        if clamped_budget is not None or granted < effective_direct_labour_limit():
            state["relief_budget"] = granted
        else:
            state.pop("relief_budget", None)

        state["direct_labour_since_relief"] = 0
        state["direct_labour_block_counts"] = {}
        state["labour_relief_sequence"] = (
            int(state.get("labour_relief_sequence") or 0) + 1
        )
        result["ok"] = True
        result["granted"] = granted

    state_after = _update_state(session_id, update)
    if state_after is None:
        if out is not None:
            out.update({
                "registered": False,
                "package": package_id,
                "budget": requested,
            })
        return False

    if result["refused"]:
        log_gate_decision(
            session_id,
            "Override",
            "-",
            None,
            "refused",
            extra={
                "work_package_id": package_id,
                "reason": reason,
                "refusal_reason": result["refusal_reason"],
                "budget": 0,
            },
        )
        if out is not None:
            out.update({
                "registered": False,
                "package": package_id,
                "reason": result["refusal_reason"],
            })
        return False

    if result["ok"]:
        granted_budget = result["granted"]
        if result["warn"]:
            log_gate_decision(
                session_id,
                "Override",
                "-",
                None,
                "override-cap-would-refuse",
                extra={
                    "work_package_id": package_id,
                    "reason": reason,
                    "budget": granted_budget,
                    "warning": result["refusal_reason"],
                },
            )
            if out is not None:
                out.update({
                    "registered": True,
                    "package": package_id,
                    "budget": granted_budget,
                    "warning": result["refusal_reason"],
                })
        else:
            log_gate_decision(
                session_id,
                "Override",
                "-",
                None,
                "override",
                extra={
                    "work_package_id": package_id,
                    "reason": reason,
                    "budget": granted_budget,
                },
            )
            if out is not None:
                out.update({
                    "registered": True,
                    "package": package_id,
                    "budget": granted_budget,
                })
        return True

    if out is not None:
        out.update({
            "registered": False,
            "package": package_id,
            "budget": requested,
        })
    return False


def routing_override_cli(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="agent-switchboard routing-override")
    parser.add_argument("--session", required=True)
    parser.add_argument("--package", required=True)
    parser.add_argument("--reason", required=True)
    parser.add_argument("--budget", type=int, default=None)
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return int(exc.code or 2)
    out: dict = {}
    ok = register_brain_override(
        args.session, args.package, args.reason, budget=args.budget, out=out
    )
    sys.stdout.write(json.dumps(out))
    return 0 if ok else 2


def _report_state_files_by_mtime(limit: int) -> list[Path]:
    try:
        files = list(STATE_DIR.glob("*.json"))
    except OSError:
        return []
    try:
        files.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    except OSError:
        pass
    return files[: max(0, limit)]


def resolve_current_session_identity(
    environ: dict[str, str] | None = None,
) -> dict[str, str | None]:
    """Resolve one unambiguous current Codex session without historical guesses."""
    env = os.environ if environ is None else environ
    session_id = str(env.get("CODEX_SESSION_ID") or "").strip()
    thread_id = str(env.get("CODEX_THREAD_ID") or "").strip()
    if session_id and thread_id and session_id != thread_id:
        return {
            "session_id": None,
            "source": None,
            "diagnostic": (
                "CODEX_SESSION_ID and CODEX_THREAD_ID disagree; "
                "current-session evidence is not trusted."
            ),
        }
    resolved = session_id or thread_id
    return {
        "session_id": resolved or None,
        "source": (
            "CODEX_SESSION_ID/CODEX_THREAD_ID" if session_id and thread_id
            else ("CODEX_SESSION_ID" if session_id else ("CODEX_THREAD_ID" if thread_id else None))
        ),
        "diagnostic": None,
    }


def _resolve_report_sessions(args: argparse.Namespace) -> tuple[list[tuple[str, Path]], str | None]:
    """Resolve report scope without guessing a session from unrelated state files.

    ``--last`` is deliberately the only path which selects historical files by
    mtime. The no-flag path binds to the current Codex identity, if one is
    available, so a report invoked from one session cannot silently display a
    prior smoke session.
    """
    if args.session:
        return [(args.session, _session_path(args.session))], None
    if args.last is not None:
        limit = args.last if args.last > 0 else 1
        return [(path.stem, path) for path in _report_state_files_by_mtime(limit)], None

    resolution = resolve_current_session_identity()
    if resolution["diagnostic"]:
        return [], (
            "Routing report: conflicting current session identities: "
            f"{resolution['diagnostic']} Use --session or --last\n"
        )
    current_id = resolution["session_id"]
    if current_id:
        return [(current_id, _session_path(current_id))], None
    return [], (
        "Routing report: no current session identity "
        "(CODEX_SESSION_ID or CODEX_THREAD_ID); use --session or --last\n"
    )


def _read_session_log(log_path: Path) -> list[dict]:
    records: list[dict] = []
    if not log_path.exists():
        return records
    try:
        text = log_path.read_text(encoding="utf-8")
    except Exception:  # noqa: BLE001
        return records
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            record = json.loads(line)
        except Exception:  # noqa: BLE001
            continue
        if isinstance(record, dict):
            records.append(record)
    return records


def _read_session_broker_events(session_id: str, limit: int = 1000) -> list[dict]:
    """Read bounded broker events explicitly linked to this session.

    The LIKE predicate is only a prefilter. Every candidate is JSON-decoded and
    must carry the exact session id, so a prefix/suffix match cannot leak an
    unrelated consultation into the report.
    """
    if not session_id or not DB_PATH.exists():
        return []
    records: list[dict] = []
    try:
        conn = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True, timeout=2.0)
        conn.row_factory = sqlite3.Row
        try:
            rows = conn.execute(
                """
                SELECT id, event_type, summary, details, created_at
                FROM agent_events
                WHERE event_type IN ('flagship_consultation', 'flagship_consultation_terminal')
                  AND details LIKE ?
                ORDER BY id ASC
                LIMIT ?
                """,
                (f"%{session_id}%", max(1, min(int(limit), 5000))),
            ).fetchall()
        finally:
            conn.close()
    except (sqlite3.Error, OSError, ValueError):
        return []
    for row in rows:
        try:
            details = json.loads(row["details"] or "{}")
        except (json.JSONDecodeError, TypeError):
            continue
        if not isinstance(details, dict) or str(details.get("session_id") or "") != session_id:
            continue
        records.append({
            "id": row["id"],
            "event_type": row["event_type"],
            "summary": row["summary"],
            "details": details,
            "created_at": row["created_at"],
        })
    return records


def _flash_telemetry_line(log_records: list[dict]) -> str:
    """One summary line of Flash dispatches and terminal outcomes, from telemetry fields.

    Counts only the generic per-call PostToolUse record (allow/deny) so a credited
    call is not counted twice. Empty when the log carries no telemetry."""
    try:
        dispatched = 0
        async_started = 0
        terminal: dict[str, int] = {}
        seen_terminal: set[str] = set()
        for record in log_records:
            if str(record.get("event") or "") != "PostToolUse":
                continue
            if str(record.get("decision") or "") not in {"allow", "deny"}:
                continue
            tool = str(record.get("tool") or "")
            if tool.endswith("route_agent_task") and str(record.get("target_agent") or "") == "antigravity":
                dispatched += 1
                if record.get("async_status"):
                    async_started += 1
            elif tool.endswith("request_result") and record.get("outcome"):
                request_id = str(record.get("request_id") or "")
                if request_id:
                    if request_id in seen_terminal:
                        continue
                    seen_terminal.add(request_id)
                key = str(record.get("outcome"))
                terminal[key] = terminal.get(key, 0) + 1
        if not dispatched and not terminal:
            return ""
        outcomes = ", ".join(f"{k}={v}" for k, v in sorted(terminal.items())) or "(none)"
        return f"flash: dispatched {dispatched} (async {async_started}), terminal outcomes: {outcomes}"
    except Exception:  # noqa: BLE001
        return ""


def _short_tool(tool: str) -> str:
    return str(tool or "").rsplit("__", 1)[-1] or "unknown"


def _session_log_tallies(log_records: list[dict]) -> dict:
    """Whole-session counts, computed only from the append-only decision log."""
    counts = {name: 0 for name in DIRECT_BRAIN_LABOUR_CATEGORIES}
    overrides: list[tuple[str, str]] = []
    gate_blocks: list[str] = []
    held_back: list[str] = []
    credited = 0
    uncredited: dict[str, int] = {}
    native_started = 0
    native_completed = 0
    for record in log_records:
        decision = str(record.get("decision") or "")
        event = str(record.get("event") or "")
        tool = str(record.get("tool") or "")
        if event == "PreToolUse" and decision in {"reserve", "allow", "warn"}:
            category = record.get("category")
            if category in counts:
                counts[category] += 1
        if event == "PreToolUse" and decision == "deny":
            gate_blocks.append(_short_tool(tool))
        elif event == "PostToolUse" and decision == "deny":
            held_back.append(_short_tool(tool))
        if decision == "override":
            overrides.append((
                str(record.get("work_package_id") or "WP-unknown"),
                str(record.get("reason") or ""),
            ))
        elif decision == "credit" and "route_agent_task" in tool:
            credited += 1
        elif decision == "no-credit" and "route_agent_task" in tool:
            outcome = str(record.get("outcome") or record.get("reason") or "rejected")
            uncredited[outcome] = uncredited.get(outcome, 0) + 1
        elif decision == "native-start":
            native_started += 1
        elif decision == "native-complete":
            native_completed += 1
    return {
        "counts": counts,
        "direct_total": sum(counts.values()),
        "overrides": overrides,
        "gate_blocks": gate_blocks,
        "held_back": held_back,
        "credited": credited,
        "uncredited": uncredited,
        "native_started": native_started,
        "native_completed": native_completed,
    }


def _tool_list_suffix(names: list[str]) -> str:
    if not names:
        return ""
    unique = list(dict.fromkeys(names))
    return " (" + ", ".join(unique) + ")"


def _format_routing_report(label: str, state: dict, log_records: list[dict]) -> str:
    tallies = _session_log_tallies(log_records)
    lines = [f"Routing report: {label}", "Whole session (decision log):"]
    nonzero = [f"{n}={c}" for n, c in tallies["counts"].items() if c]
    lines.append(
        f"  Direct labour: {tallies['direct_total']}"
        + (f" ({', '.join(nonzero)})" if nonzero else " (none)")
    )
    lines.append(f"  Brain overrides: {len(tallies['overrides'])}")
    for package_id, reason in tallies["overrides"]:
        lines.append(f"    {package_id}: {reason}")
    dispatch = f"credited={tallies['credited']}"
    for outcome, count in sorted(tallies["uncredited"].items()):
        dispatch += f", {outcome}={count}"
    lines.append(f"  Switchboard dispatches: {dispatch}")
    flash_line = _flash_telemetry_line(log_records)
    if flash_line:
        lines.append(f"  {flash_line}")
    lines.append(
        f"  Native agents: started={tallies['native_started']} "
        f"completed={tallies['native_completed']}"
    )
    lines.append(
        f"  Gate blocks (before a call): {len(tallies['gate_blocks'])}"
        + _tool_list_suffix(tallies["gate_blocks"])
    )
    lines.append(
        f"  Results held back after a call: {len(tallies['held_back'])}"
        + _tool_list_suffix(tallies["held_back"])
    )

    # reset_turn_state clears every one of these keys on each UserPromptSubmit.
    lines.append("This turn (session state, resets at each new prompt):")
    counts = state.get("direct_labour_counts") or {}
    turn_nonzero = [
        f"{name}={int(counts.get(name) or 0)}"
        for name in DIRECT_BRAIN_LABOUR_CATEGORIES
        if int(counts.get(name) or 0)
    ]
    lines.append(
        f"  Direct labour: {int(state.get('direct_labour_count') or 0)}"
        + (f" ({', '.join(turn_nonzero)})" if turn_nonzero else " (none)")
    )
    lines.append(
        f"  Direct labour since last relief: {int(state.get('direct_labour_since_relief') or 0)}"
    )
    lines.append(f"  Relief sequence: {int(state.get('labour_relief_sequence') or 0)}")
    lines.append(f"  Gate blocks: {int(state.get('labour_gate_denials') or 0)}")
    overrides = state.get("brain_overrides") or {}
    lines.append(f"  Brain overrides: {len(overrides)}")
    for package_id, override in overrides.items():
        if isinstance(override, dict):
            lines.append(f"    {package_id}: {override.get('reason')}")
    agents = state.get("native_agents") or {}
    started = [a for a in agents.values() if isinstance(a, dict)]
    completed = [a for a in started if a.get("completed")]
    lines.append(f"  Native agents: started={len(started)} completed={len(completed)}")
    for agent_id, agent in agents.items():
        if isinstance(agent, dict):
            lines.append(
                f"    {agent_id}: type={agent.get('agent_type')} status={agent.get('status')}"
            )
    return "\n".join(lines)


_AGENT_LANES = {
    "explore": "reader",
    "explorer": "reader",
    "economy-worker": "workhorse",
    "worker": "workhorse",
    "plan": "workhorse",
    "general-purpose": "brain-priced",
}


def _format_routing_audit_table(
    label: str,
    log_records: list[dict],
    broker_events: list[dict] | None = None,
    dispatch_facts: dict | None = None,
) -> str:
    """Render the routing audit FROM THE LEDGER, as a markdown table.

    Built from the append-only decision log rather than session state, because
    state is reset every turn: anything read from state loses packages from
    earlier in the session and silently under-reports. This is the whole point of
    having the backend render it -- one source of truth, one format, no drift
    between turns, and no cost to the model at all."""
    rows: list[tuple[str, str, str, str, str]] = []
    tallies = _session_log_tallies(log_records)
    counts = tallies["counts"]
    facts = dispatch_facts if isinstance(dispatch_facts, dict) else {}

    for record in log_records:
        decision = str(record.get("decision") or "")
        if decision == "override":
            package = str(record.get("work_package_id") or "WP-unknown")
            reason = str(record.get("reason") or "")
            rows.append((package, "brain", "direct", "-",
                         f"override: brain - {package}: {reason}"))
        elif decision == "native-start":
            agent_id = str(record.get("agent_id") or "")
            agent_type = str(record.get("agent_type") or "")
            lane = _AGENT_LANES.get(agent_type.lower(), "workhorse")
            model = str(record.get("model") or "") or "configured (runtime unverified)"
            rows.append((f"native:{agent_type}", lane, f"native {agent_type}", model,
                         f"native:{agent_id}"))
        elif decision == "native-complete":
            agent_id = str(record.get("agent_id") or "")
            agent_type = str(record.get("agent_type") or "")
            lane = _AGENT_LANES.get(agent_type.lower(), "workhorse")
            model = str(record.get("model") or "") or "configured (runtime unverified)"
            rows.append((f"native:{agent_type}", lane, f"native {agent_type}", model,
                         f"native-complete:{agent_id}"))
        elif decision == "credit":
            package = str(record.get("work_package_id") or "WP-unknown")
            receipt = str(record.get("receipt") or "")
            request_id = str(record.get("request_id") or "")
            fact = facts.get(request_id)
            if not isinstance(fact, dict) and receipt.startswith("broker:"):
                fact = facts.get(receipt[len("broker:"):])
            fact = fact if isinstance(fact, dict) else {}
            attested = str(fact.get("attested_model") or "")
            requested = str(record.get("model") or "")
            if attested:
                model = f"{attested} (attested)"
            elif requested:
                model = f"{requested} (requested)"
            else:
                model = "unknown"
            rows.append((package, "workhorse", "switchboard", model, receipt))
        elif decision == "no-credit" and "route_agent_task" in str(record.get("tool") or ""):
            package = str(record.get("work_package_id") or "WP-unknown")
            outcome = str(record.get("outcome") or record.get("reason") or "rejected")
            receipt = str(record.get("receipt") or "")
            model = str(record.get("model") or "unknown")
            handoff = record.get("native_handoff")
            mechanism = "switchboard"
            details = [receipt, f"outcome={outcome}"]
            quarantine = str(record.get("quarantine_path") or "")
            if quarantine:
                details.append(f"quarantine={quarantine}")
            if isinstance(handoff, dict):
                native = handoff.get("native") if isinstance(handoff.get("native"), dict) else {}
                native_role = str(native.get("role") or "native")
                native_model = str(native.get("model") or "unverified")
                mechanism = "switchboard -> native handoff"
                details.append(f"fallback={native_role}:{native_model}")
            rows.append((package, "workhorse", mechanism, model, "; ".join(x for x in details if x)))

    # Broker decision events carry provider consultations that never pass through
    # a host tool lifecycle hook. Merge initial+terminal events by their immutable
    # parent ref so one consultation appears exactly once in the unified report.
    consultations: dict[str, dict] = {}
    order: list[str] = []
    for event_record in broker_events or []:
        event_type = str(event_record.get("event_type") or "")
        details = event_record.get("details") if isinstance(event_record.get("details"), dict) else {}
        event_id = str(event_record.get("id") or "")
        if event_type == "flagship_consultation":
            parent_ref = f"event:{event_id}"
            if parent_ref not in consultations:
                order.append(parent_ref)
            consultations[parent_ref] = {**details, "parent_ref": parent_ref,
                                         "summary": event_record.get("summary")}
        elif event_type == "flagship_consultation_terminal":
            parent_ref = str(
                details.get("parent_ledger_ref")
                or (f"event:{details.get('parent_event_id')}" if details.get("parent_event_id") else "")
            )
            if not parent_ref:
                continue
            if parent_ref not in consultations:
                order.append(parent_ref)
            consultations[parent_ref] = {
                **consultations.get(parent_ref, {}),
                **details,
                "parent_ref": parent_ref,
                "terminal_ref": f"event:{event_id}",
            }
    for parent_ref in order:
        details = consultations[parent_ref]
        summary = str(details.get("summary") or "")
        package = str(details.get("work_package_id") or summary.split(":", 1)[0] or "WP-decision")
        targets = details.get("targets") if isinstance(details.get("targets"), list) else []
        models = [str(item.get("resolved_model") or item.get("target") or "")
                  for item in targets if isinstance(item, dict)]
        status = str(
            details.get("terminal_overall_status")
            or details.get("terminal_status")
            or details.get("status")
            or "recorded"
        )
        receipt_parts = [parent_ref, f"status={status}"]
        if details.get("terminal_ref"):
            receipt_parts.append(f"terminal={details['terminal_ref']}")
        notices = details.get("handoff_notices") if isinstance(details.get("handoff_notices"), list) else []
        if notices:
            receipt_parts.append("handoff=" + " / ".join(str(item)[:240] for item in notices[:4]))
        rows.append((package, "brain", "flagship consultation",
                     ", ".join(x for x in models if x) or "flagship", "; ".join(receipt_parts)))

    lines = [f"## Routing audit — {label}", "", f"packages: {len(rows)}", ""]
    if rows:
        lines.append("| Package | Lane | Mechanism | Model | Receipt |")
        lines.append("|---|---|---|---|---|")
        for row in rows:
            lines.append("| " + " | ".join(cell.replace("|", "/") for cell in row) + " |")
    else:
        lines.append("_No packages recorded for this session._")
    lines.append("")
    lines.append(
        "direct-brain-labour: "
        + " | ".join(f"{name}={counts[name]}" for name in DIRECT_BRAIN_LABOUR_CATEGORIES)
    )
    lines.append(
        f"gate blocks: {len(tallies['gate_blocks'])} | "
        f"results held back after a call: {len(tallies['held_back'])}"
    )
    return "\n".join(lines)


def _read_dispatch_facts(request_ids) -> dict:
    """request_id -> {"attested_model"} from the broker DB, read-only.

    Never raises: anything missing or malformed is skipped."""
    ids: list[str] = []
    for item in request_ids or []:
        text = str(item or "")
        if text and text not in ids:
            ids.append(text)
        if len(ids) >= 200:
            break
    facts: dict = {}
    if not ids:
        return facts
    try:
        if not DB_PATH.exists():
            return facts
        conn = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True, timeout=2.0)
    except (sqlite3.Error, OSError, ValueError):
        return facts
    try:
        marks = ",".join("?" for _ in ids)
        try:
            rows = conn.execute(
                f"SELECT request_id, receipt_meta FROM consultations WHERE request_id IN ({marks})",
                ids,
            ).fetchall()
        except sqlite3.Error:
            rows = []
        for request_id, raw in rows:
            try:
                meta = json.loads(raw or "{}")
            except (json.JSONDecodeError, TypeError):
                continue
            model = meta.get("attested_model") if isinstance(meta, dict) else None
            if isinstance(model, str) and model:
                facts.setdefault(str(request_id), {})["attested_model"] = model
    except Exception:  # noqa: BLE001 - a report must never fail
        pass
    finally:
        try:
            conn.close()
        except Exception:  # noqa: BLE001
            pass
    return facts


def routing_report_cli(argv: list[str]) -> int:
    """Print a compact human summary of session gate state + decision log.

    A report never fails a session: any lookup/parse problem falls back to
    an empty/"no sessions found" report rather than raising or exiting
    non-zero.
    """
    parser = argparse.ArgumentParser(prog="agent-switchboard routing-report")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--session")
    group.add_argument("--last", type=int)
    parser.add_argument(
        "--table", action="store_true",
        help="render the routing audit as a markdown table from the ledger",
    )
    try:
        args = parser.parse_args(argv)
    except SystemExit:
        return 0
    try:
        sessions, diagnostic = _resolve_report_sessions(args)
        if diagnostic:
            sys.stdout.write(diagnostic)
            return 0
        if not sessions:
            sys.stdout.write("Routing report: no sessions found\n")
            return 0
        reports = []
        for label, state_path in sessions:
            try:
                state = (
                    json.loads(state_path.read_text(encoding="utf-8"))
                    if state_path.exists()
                    else {}
                )
            except Exception:  # noqa: BLE001
                state = {}
            log_path = state_path.with_name(state_path.stem + ".log.jsonl")
            records = _read_session_log(log_path)
            broker_events = _read_session_broker_events(label)
            if args.table:
                request_ids = [
                    str(r.get("request_id") or "")
                    for r in records
                    if str(r.get("decision") or "") == "credit" and r.get("request_id")
                ]
                facts = _read_dispatch_facts(request_ids)
                reports.append(
                    _format_routing_audit_table(label, records, broker_events, facts)
                )
            else:
                reports.append(_format_routing_report(label, state, records))
        sys.stdout.write("\n\n".join(reports) + "\n")
    except Exception:  # noqa: BLE001 - a report must never fail a session
        sys.stdout.write("Routing report: unavailable\n")
    return 0


def _read_code_graph_usage_events(days: int = 7) -> list[dict]:
    if not DB_PATH.exists():
        return []
    records: list[dict] = []
    from datetime import datetime, timezone, timedelta
    cutoff = datetime.now(timezone.utc) - timedelta(days=max(0, days))
    cutoff_iso = cutoff.strftime("%Y-%m-%dT%H:%M:%SZ")
    try:
        conn = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True, timeout=2.0)
        conn.row_factory = sqlite3.Row
        try:
            rows = conn.execute(
                """
                SELECT id, event_type, summary, details, created_at
                FROM agent_events
                WHERE event_type = 'code_graph'
                ORDER BY id ASC
                """
            ).fetchall()
        finally:
            conn.close()
    except (sqlite3.Error, OSError, ValueError):
        return []
    for row in rows:
        try:
            details = json.loads(row["details"] or "{}")
        except (json.JSONDecodeError, TypeError):
            continue
        if not isinstance(details, dict):
            continue
        ts_str = str(details.get("ts") or row["created_at"] or "")
        if ts_str:
            try:
                dt = datetime.fromisoformat(ts_str.replace("Z", "+00:00"))
                if dt < cutoff:
                    continue
            except Exception:
                if ts_str < cutoff_iso:
                    continue
        records.append(details)
    return records


def format_code_graph_usage_report(records: list[dict], days: int = 7) -> str:
    lines = [f"Code graph usage report (last {days} days):", ""]
    total = len(records)
    lines.append(f"Total calls: {total}")

    # Counts by host
    host_counts: dict[str, int] = {}
    for r in records:
        h = str(r.get("host") or "unknown")
        host_counts[h] = host_counts.get(h, 0) + 1
    lines.append("Counts by host: " + (", ".join(f"{k}={v}" for k, v in sorted(host_counts.items())) if host_counts else "(none)"))

    # Counts by op
    op_counts: dict[str, int] = {}
    for r in records:
        o = str(r.get("op") or "unknown")
        op_counts[o] = op_counts.get(o, 0) + 1
    lines.append("Counts by op: " + (", ".join(f"{k}={v}" for k, v in sorted(op_counts.items())) if op_counts else "(none)"))

    # Counts by host and op
    host_op_counts: dict[tuple[str, str], int] = {}
    for r in records:
        pair = (str(r.get("host") or "unknown"), str(r.get("op") or "unknown"))
        host_op_counts[pair] = host_op_counts.get(pair, 0) + 1
    if host_op_counts:
        lines.append("Counts by host and op: " + ", ".join(f"{h}/{o}={v}" for (h, o), v in sorted(host_op_counts.items())))

    # Rates
    if total > 0:
        ok_count = sum(1 for r in records if r.get("ok"))
        zero_hit_count = sum(1 for r in records if int(r.get("hits") or 0) == 0)
        stale_count = sum(1 for r in records if r.get("stale"))
        trunc_count = sum(1 for r in records if r.get("truncated"))
        ms_list = [float(r.get("ms") or 0) for r in records]
        import statistics
        med_ms = statistics.median(ms_list) if ms_list else 0.0
        lines.append(f"OK rate: {ok_count / total * 100:.1f}% ({ok_count}/{total})")
        lines.append(f"Zero-hit rate: {zero_hit_count / total * 100:.1f}% ({zero_hit_count}/{total})")
        lines.append(f"Stale rate: {stale_count / total * 100:.1f}% ({stale_count}/{total})")
        lines.append(f"Truncated rate: {trunc_count / total * 100:.1f}% ({trunc_count}/{total})")
        lines.append(f"Median ms: {med_ms:.1f}")
    else:
        lines.append("OK rate: 0.0%")
        lines.append("Zero-hit rate: 0.0%")
        lines.append("Stale rate: 0.0%")
        lines.append("Truncated rate: 0.0%")
        lines.append("Median ms: 0.0")

    # Session comparison
    session_cg: dict[str, int] = {}
    for r in records:
        sid = str(r.get("session") or "").strip()
        if sid and sid != "unknown":
            session_cg[sid] = session_cg.get(sid, 0) + 1

    session_lines: list[str] = []
    for sid, cg_count in sorted(session_cg.items()):
        state_path = _session_path(sid)
        log_path = _session_log_path(sid)
        if not state_path.exists() and not log_path.exists():
            continue
        state = _read_state(sid)
        counts = state.get("direct_labour_counts") or {}
        reads = int(counts.get("reads") or 0)
        searches = int(counts.get("searches") or 0)
        if not reads and not searches and log_path.exists():
            log_records = _read_session_log(log_path)
            reads = sum(
                1
                for rec in log_records
                if rec.get("event") == "PreToolUse"
                and rec.get("category") == "reads"
                and rec.get("decision") != "deny"
            )
            searches = sum(
                1
                for rec in log_records
                if rec.get("event") == "PreToolUse"
                and rec.get("category") == "searches"
                and rec.get("decision") != "deny"
            )
        read_grep = reads + searches
        session_lines.append(f"  {sid}: code_graph={cg_count} vs Read/Grep={read_grep}")

    lines.append("")
    lines.append("Sessions (code_graph vs Read/Grep direct labour):")
    if session_lines:
        lines.extend(session_lines)
    else:
        lines.append("  (none)")

    lines.append("")
    lines.append("Descriptive only: Read/Grep counts include required primary-evidence reads, so this does not prove the graph displaced reading.")
    return "\n".join(lines)


def code_graph_usage_cli(argv: list[str]) -> int:
    """Print code graph usage events and session Read/Grep direct labour comparison."""
    parser = argparse.ArgumentParser(prog="agent-switchboard code-graph-usage")
    parser.add_argument("--days", type=int, default=7, help="Days to look back (default 7)")
    try:
        args = parser.parse_args(argv)
    except SystemExit:
        return 0
    try:
        events = _read_code_graph_usage_events(days=args.days)
        report = format_code_graph_usage_report(events, days=args.days)
        sys.stdout.write(report + "\n")
    except Exception:
        sys.stdout.write("Code graph usage report: unavailable\n\n")
        sys.stdout.write(
            "Descriptive only: Read/Grep counts include required primary-evidence reads, "
            "so this does not prove the graph displaced reading.\n"
        )
    return 0


def _routing_override_command(session_id: str) -> str:
    if getattr(sys, "frozen", False):
        argv = [sys.executable, "routing-override"]
    else:
        argv = [
            sys.executable,
            str(Path(__file__).with_name("agent_broker_entry.py")),
            "routing-override",
        ]
    prefix = subprocess.list2cmdline(argv) if os.name == "nt" else shlex.join(argv)
    return (
        f'{prefix} --session {shlex.quote(session_id)} --package WP-ID '
        '--reason "specific reason at least 12 characters"'
    )


_RESEARCH_CATEGORIES = {"reads", "searches", "evidence"}


def _suggested_dispatch_snippet(category: str) -> str:
    """A copy-pasteable route_agent_task call, shaped to the pending work.

    WP-SB8A item 5: a research-shaped block (reads/searches/evidence) should
    never suggest task_kind='quick_check' -- that lane skips the mandatory
    research_questions coverage/depth contract. tests/docs/other map to the
    implementation or quick_check lane instead.
    """
    if category in _RESEARCH_CATEGORIES:
        return (
            "route_agent_task {target_agent:'antigravity', surface:'cli', "
            "target_model:'hydrogen', effort:'high', mode:'plan', task_kind:'research', "
            "research_questions:['<1-3 exact questions>'], work_package_id:'WP-<id>', "
            "prompt:'<one bounded package>'}"
        )
    kind = "implementation" if category in {"tests", "docs"} else "quick_check"
    return (
        "route_agent_task {target_agent:'antigravity', surface:'cli', "
        f"target_model:'hydrogen', effort:'high', mode:'plan', task_kind:'{kind}', "
        "work_package_id:'WP-<id>', prompt:'<one bounded package>'}\n"
        "   (add mode:'accept-edits' + allowed_files + acceptance_criteria to implement; "
        "if the package needs the repo's tests, resend it with stage_repo=true)"
    )


def _labour_counts_text(counts: dict, limit: int) -> str:
    return ", ".join(
        f"{name}={int(counts.get(name) or 0)}"
        for name in DIRECT_BRAIN_LABOUR_CATEGORIES
        if int(counts.get(name) or 0) > 0
    ) or f"total={limit}"


def pre_tool_use(payload: dict) -> dict:
    """Deny the next direct labour call after the threshold until delegation.

    Agent/Task creation is never labour-classified, so the model always retains
    an escape path. Claude identifies cheap subagent calls; Codex is exempt
    while a cheap role is active because it does not document per-tool agent ids.
    """
    sweep_stale()
    host = str(payload.get("_switchboard_host") or "").strip().lower()
    session_id = str(payload.get("session_id") or "").strip()
    normalized_tool = normalize_tool_name(payload.get("tool_name"))
    # WP-SB6: a Switchboard child (a codex/claude CLI subprocess the broker itself
    # launched -- AGENT_BROKER_CHILD=1 in its env) is a depth-1 adviser/worker, never a
    # brain: it must not spawn its own agents or open another consultation. Checked first
    # and independent of session/warn-mode state; without the env var this is a no-op.
    if os.environ.get("AGENT_BROKER_CHILD") == "1":
        # WP-SB8D item 3: a Switchboard child loads the owner's config and
        # therefore this hook, but it is a depth-1 adviser/worker on exactly one
        # bounded package -- never a brain. It gets ONLY this guard: deny an
        # agent-spawn/consult/route/queue attempt, allow everything else with no
        # further checks. Brain-only mechanisms (the direct-labour counter/gate,
        # the flagship prompt-budget cap, the Claude-unavailable circuit breaker,
        # the direct-agy-shell block) never apply to a child -- they exist to
        # keep the BRAIN from over-delegating or over-spending, which is
        # meaningless for a worker that cannot delegate at all once guarded.
        if _is_child_guarded_tool(payload.get("tool_name")):
            log_gate_decision(
                session_id, "PreToolUse", normalized_tool, None, "deny",
                extra={"reason": "switchboard_child_guard"},
            )
            return {
                "hookSpecificOutput": {
                    "hookEventName": "PreToolUse",
                    "permissionDecision": "deny",
                    "permissionDecisionReason": (
                        "Switchboard children may not spawn agents or start consultations"
                    ),
                }
            }
        log_gate_decision(
            session_id, "PreToolUse", normalized_tool, None, "allow",
            extra={"child": True},
        )
        return {}
    marker = active_claude_unavailable_marker(session_id)
    tool_input = payload.get("tool_input") or {}
    if session_id and (
        normalized_tool == "consult_decision"
        or normalized_tool.endswith("__consult_decision")
        or normalized_tool.endswith("__consult-decision")
        or normalized_tool in {"consult_decision", "consult-decision"}
    ):
        _update_state(
            session_id, lambda st: st.__setitem__("last_consult_decision_ts", time.time())
        )
    if marker and _is_claude_consult_route(payload.get("tool_name"), tool_input):
        req_model = str(tool_input.get("target_model") or tool_input.get("model") or "").strip().lower()
        if _model_matches(marker.get("model", "*"), req_model):
            deny_reason = format_claude_circuit_context(marker)
            log_gate_decision(
                session_id,
                "PreToolUse",
                normalized_tool,
                None,
                "deny",
                extra={
                    "reason": "claude_session_unavailable",
                    "kind": marker.get("kind"),
                    "model": marker.get("model"),
                    "until": marker.get("until"),
                },
            )
            return {
                "hookSpecificOutput": {
                    "hookEventName": "PreToolUse",
                    "permissionDecision": "deny",
                    "permissionDecisionReason": deny_reason,
                }
            }
    # Host-independent on purpose. This used to require host in {codex, claude}, which
    # meant a hook invoked without its host argument silently stopped enforcing a
    # security boundary. Nothing legitimate needs the SENDER to run agy itself: the
    # Switchboard backend runs it out of process, well outside this hook.
    if _is_direct_agy_shell_invocation(
        payload.get("tool_name"), payload.get("tool_input") or {}
    ):
        log_gate_decision(
            session_id, "PreToolUse", normalized_tool, None, "deny",
            extra={"reason": "direct_agy_shell"},
        )
        return {
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "permissionDecision": "deny",
                "permissionDecisionReason": (
                    "Direct Antigravity CLI invocation is blocked. Call Agent "
                    "Switchboard's MCP route_agent_task with "
                    'target_agent="antigravity" and surface="cli". The Switchboard '
                    "backend may invoke agy after it validates the work-package and "
                    "JSON-schema contract; the sending Codex/Claude agent may not run "
                    "agy directly."
                ),
            }
        }
    owner_only = (
        _owner_rules_self_approval(payload.get("tool_name"), payload.get("tool_input") or {})
        or _owner_settings_change(payload.get("tool_name"), payload.get("tool_input") or {})
    )
    if owner_only:
        area = OWNER_ONLY_DENIALS[owner_only]
        log_gate_decision(
            session_id, "PreToolUse", normalized_tool, None, "deny",
            extra={"reason": f"{area}_{owner_only}"},
        )
        return {
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "permissionDecision": "deny",
                "permissionDecisionReason": OWNER_ONLY_MESSAGES[area],
            }
        }
    bare_tool = _bare_collaboration_tool_name(normalized_tool)
    if bare_tool in {"send_message", "sendmessage", "send-message"}:
        if session_id:
            state_snapshot = _read_state(session_id)
            matched_auth = _find_authorized_native_agent(state_snapshot, tool_input)
            if matched_auth:
                auth_id, auth_entry = matched_auth
                log_gate_decision(
                    session_id,
                    "PreToolUse",
                    normalized_tool,
                    None,
                    "followup-authorized-allow",
                    extra={
                        "agent_id": auth_id,
                        "work_package_id": auth_entry.get("work_package_id"),
                    },
                )
                return {}
    if bare_tool in DELEGATION_TOOL_NAMES:
        tool_input = payload.get("tool_input") or {}
        skip_mode = native_flash_skip_mode()
        raw_agent_type = tool_input.get("agent_type") or tool_input.get("subagent_type")
        agent_type = _normalized_agent_type(raw_agent_type)
        spawn_model = tool_input.get("model")
        spawn_effort = tool_input.get("effort")
        check_effort = (bare_tool in {"agent", "task"}) and (host in {"", "claude"})
        is_flagship = _is_flagship_agent_model(spawn_model)
        is_cheap_role = agent_type in NATIVE_CHEAP_AGENT_TYPES
        is_followup = (bare_tool == "followup_task")

        if is_followup and session_id:
            state_snapshot = _read_state(session_id)
            matched_auth = _find_authorized_native_agent(state_snapshot, tool_input)
            if matched_auth:
                auth_id, auth_entry = matched_auth
                log_gate_decision(
                    session_id,
                    "PreToolUse",
                    normalized_tool,
                    None,
                    "followup-authorized-allow",
                    extra={
                        "agent_id": auth_id,
                        "work_package_id": auth_entry.get("work_package_id"),
                    },
                )
                return {}

        has_text_field, combined_text = _extract_delegation_texts(tool_input)
        mix_has_native_model = False
        if (
            skip_mode != "off"
            and not is_followup
            and session_id
            and is_cheap_role
            and is_flagship
            and has_text_field
        ):
            mix_has_native_model = _unconsumed_mix_native_model(
                _read_state(session_id), combined_text, is_cheap_role=is_cheap_role
            )

        # Step 4: Flagship and default spawns
        if skip_mode != "off" and not is_followup and not mix_has_native_model:
            is_empty_or_default = agent_type in {"", "default"}
            step4_candidate = False
            if is_empty_or_default or is_flagship:
                if host == "claude":
                    if is_empty_or_default:
                        step4_candidate = True
                    elif (
                        agent_type in ({"general-purpose", "general"} | NATIVE_CHEAP_AGENT_TYPES)
                        and is_flagship
                    ):
                        step4_candidate = True
                else:
                    step4_candidate = True

            if step4_candidate:
                state_snapshot = _read_state(session_id) if session_id else {}
                last_consult = float(state_snapshot.get("last_consult_decision_ts") or 0.0)
                now = time.time()
                consult_recent = (last_consult > 0.0 and (now - last_consult) <= 900.0)
                if not consult_recent:
                    reason = (
                        "Routing gate: flagship and default spawns require a recent consult_decision within 900 seconds. "
                        "Labour goes to Flash or a managed explorer/worker with flash_skip, and decisions go through consult_decision first."
                    )
                    if session_id:
                        _update_state(session_id, lambda st: st.__setitem__("pending_native_relief", False))
                    if skip_mode == "warn":
                        if session_id and not is_followup:
                            _update_state(
                                session_id,
                                lambda st: _append_pending_native_spawn(
                                    st,
                                    payload,
                                    tool_input,
                                    host=host,
                                    agent_type=agent_type,
                                    why=_extract_flash_skip_why(combined_text),
                                ),
                            )
                        log_gate_decision(session_id, "PreToolUse", normalized_tool, None, "flash-skip-would-deny")
                        return {
                            "hookSpecificOutput": {
                                "hookEventName": "PreToolUse",
                                "permissionDecision": "allow",
                                "additionalContext": reason,
                            }
                        }
                    log_gate_decision(
                        session_id, "PreToolUse", normalized_tool, None, "deny",
                        extra={"reason": "flagship_or_default_without_consult_decision"},
                    )
                    return {
                        "hookSpecificOutput": {
                            "hookEventName": "PreToolUse",
                            "permissionDecision": "deny",
                            "permissionDecisionReason": reason,
                        }
                    }

        # Original flagship prompt byte caps
        extended_allow_response: dict | None = None
        if is_flagship:
            prompt_text = _delegation_prompt_text(tool_input)
            prompt_bytes = len(prompt_text.encode("utf-8"))
            if prompt_bytes > FLAGSHIP_PROMPT_EXTENDED_MAX_BYTES:
                log_gate_decision(
                    session_id, "PreToolUse", normalized_tool, None, "deny",
                    extra={"reason": "flagship_prompt_oversize", "bytes": prompt_bytes},
                )
                return {
                    "hookSpecificOutput": {
                        "hookEventName": "PreToolUse",
                        "permissionDecision": "deny",
                        "permissionDecisionReason": (
                            f"Prompt exceeds the flagship bounded-request cap "
                            f"({prompt_bytes}/{FLAGSHIP_PROMPT_EXTENDED_MAX_BYTES} UTF-8 bytes; "
                            f"standard cap {FLAGSHIP_PROMPT_MAX_BYTES}, extended cap "
                            f"{FLAGSHIP_PROMPT_EXTENDED_MAX_BYTES}). Send a bounded brief plus file "
                            "paths instead (the agent can read files itself), or use consult_decision "
                            "for a full flagship decision consultation."
                        ),
                    }
                }
            if prompt_bytes > FLAGSHIP_PROMPT_MAX_BYTES:
                log_gate_decision(
                    session_id, "PreToolUse", normalized_tool, None, "flagship_prompt_extended",
                    extra={"reason": "flagship_prompt_extended", "bytes": prompt_bytes},
                )
                extended_allow_response = {
                    "hookSpecificOutput": {
                        "hookEventName": "PreToolUse",
                        "permissionDecision": "allow",
                        "permissionDecisionReason": (
                            f"Flagship prompt used the extended budget ({prompt_bytes}/"
                            f"{FLAGSHIP_PROMPT_EXTENDED_MAX_BYTES} UTF-8 bytes; standard cap "
                            f"{FLAGSHIP_PROMPT_MAX_BYTES})."
                        ),
                    }
                }

        # Step 3: Cheap-role spawns and followup_task
        if skip_mode != "off" and (is_cheap_role or is_followup):
            if not has_text_field:
                if session_id:
                    def mark_unknown_shape(st: dict) -> None:
                        st["pending_native_relief"] = False
                        if not is_followup:
                            _append_pending_native_spawn(
                                st,
                                payload,
                                tool_input,
                                host=host,
                                agent_type=agent_type,
                                why=_extract_flash_skip_why(combined_text),
                            )

                    _update_state(session_id, mark_unknown_shape)
                log_gate_decision(session_id, "PreToolUse", normalized_tool, None, "flash-skip-unknown-shape")
                return extended_allow_response or {}

            outcome_box: dict = {
                "is_valid": False,
                "skip_kind": None,
                "skip_evidence": None,
                "detail": {},
            }
            if session_id:
                def update_skip(st: dict) -> None:
                    now_ts = time.time()
                    ok, kind, ev, det = _validate_flash_skip_detailed(
                        st,
                        combined_text,
                        now=now_ts,
                        agent_type=agent_type,
                        model=spawn_model,
                        effort=spawn_effort,
                        check_effort=check_effort,
                    )
                    outcome_box["is_valid"] = ok
                    outcome_box["skip_kind"] = kind
                    outcome_box["skip_evidence"] = ev
                    outcome_box["detail"] = det
                    if ok and kind:
                        counts = st.setdefault("flash_skip_counts", {})
                        counts[kind] = int(counts.get(kind) or 0) + 1
                        st["pending_native_relief"] = True
                        mix_rec_key = ""
                        mix_nat_model = ""
                        mix_nat_effort = ""
                        if kind in {"flash-failed", "mix-assigned"}:
                            rec_key = det.get("record_key")
                            store_key = (
                                "flash_receipt_records"
                                if kind == "flash-failed"
                                else "mix_assignments"
                            )
                            records = st.get(store_key)
                            if (
                                isinstance(records, dict)
                                and rec_key in records
                                and isinstance(records[rec_key], dict)
                            ):
                                rec = records[rec_key]
                                rec["consumed"] = True
                                rec["consumed_ts"] = now_ts
                                if kind == "mix-assigned":
                                    mix_rec_key = str(rec_key)
                                    mix_nat_model = str(rec.get("native_model") or "")
                                    mix_nat_effort = str(rec.get("native_effort") or "")
                                wp_id = str(rec.get("work_package_id") or "")
                                _record_consumed_native_auth(
                                    st, str(rec_key), wp_id, tool_input, payload, now_ts
                                )
                        if not is_followup:
                            _append_pending_native_spawn(
                                st,
                                payload,
                                tool_input,
                                host=host,
                                agent_type=agent_type,
                                why=f"{kind}: {ev}" if ev else None,
                                mix_receipt=mix_rec_key,
                                native_model=mix_nat_model,
                                native_effort=mix_nat_effort,
                                now_ts=now_ts,
                            )
                    else:
                        st["pending_native_relief"] = False
                        if skip_mode == "warn" and not is_followup:
                            _append_pending_native_spawn(
                                st,
                                payload,
                                tool_input,
                                host=host,
                                agent_type=agent_type,
                                why=_extract_flash_skip_why(combined_text),
                                now_ts=now_ts,
                            )

                if _update_state(session_id, update_skip) is None:
                    log_gate_decision(
                        session_id, "PreToolUse", normalized_tool, None, "allow",
                        extra={"fail_open": True},
                    )
                    return extended_allow_response or {}
            else:
                ok, kind, ev, det = _validate_flash_skip_detailed(
                    {},
                    combined_text,
                    now=time.time(),
                    agent_type=agent_type,
                    model=spawn_model,
                    effort=spawn_effort,
                    check_effort=check_effort,
                )
                outcome_box["is_valid"] = ok
                outcome_box["skip_kind"] = kind
                outcome_box["skip_evidence"] = ev
                outcome_box["detail"] = det

            is_valid = outcome_box["is_valid"]
            skip_kind = outcome_box["skip_kind"]
            detail = outcome_box["detail"] or {}
            if is_valid and skip_kind:
                log_gate_decision(
                    session_id, "PreToolUse", normalized_tool, None, "flash-skip-allow",
                    extra={"skip_kind": skip_kind},
                )
                return extended_allow_response or {}

            reason_prefix = detail.get("message") or (
                "Routing gate: native cheap-role delegation requires a valid flash_skip reason."
            )
            deny_reason = f"{reason_prefix} {FLASH_SKIP_HINT}"
            if skip_mode == "warn":
                log_gate_decision(session_id, "PreToolUse", normalized_tool, None, "flash-skip-would-deny")
                return {
                    "hookSpecificOutput": {
                        "hookEventName": "PreToolUse",
                        "permissionDecision": "allow",
                        "additionalContext": deny_reason,
                    }
                }
            log_gate_decision(
                session_id, "PreToolUse", normalized_tool, None, "deny",
                extra={"reason": detail.get("reason_code") or "flash_skip_missing_or_invalid"},
            )
            return {
                "hookSpecificOutput": {
                    "hookEventName": "PreToolUse",
                    "permissionDecision": "deny",
                    "permissionDecisionReason": deny_reason,
                }
            }

        if session_id and not is_followup:
            _update_state(
                session_id,
                lambda st: _append_pending_native_spawn(
                    st,
                    payload,
                    tool_input,
                    host=host,
                    agent_type=agent_type,
                    why=_extract_flash_skip_why(combined_text),
                ),
            )
        if extended_allow_response is not None:
            return extended_allow_response
        log_gate_decision(session_id, "PreToolUse", normalized_tool, None, "allow")
        return {}
    category = _direct_labour_category(
        payload.get("tool_name"), payload.get("tool_input") or {}
    )
    if not session_id or not category:
        if (
            session_id
            and (normalized_tool in SHELL_TOOL_NAMES or "shell" in normalized_tool)
            and _is_live_remote_command(_shell_command_text(payload.get("tool_input") or {}))
        ):
            log_gate_decision(session_id, "PreToolUse", normalized_tool, None, "live-remote")
        else:
            log_gate_decision(session_id, "PreToolUse", normalized_tool, category, "allow")
        return {}
    if normalized_tool in READ_TOOL_NAMES or normalized_tool in SEARCH_TOOL_NAMES:
        tool_input = payload.get("tool_input")
        raw_target = None
        if isinstance(tool_input, dict):
            raw_target = (
                tool_input.get("file_path")
                or tool_input.get("path")
                or tool_input.get("notebook_path")
                or tool_input.get("filePath")
            )
        elif isinstance(tool_input, str):
            raw_target = tool_input
        if raw_target:
            target_norm = _normalize_target_path(str(raw_target))
            state_snapshot = _read_state(session_id)
            cited_list = state_snapshot.get("cited_paths")
            if isinstance(cited_list, list):
                for tail in cited_list:
                    if isinstance(tail, str) and (
                        target_norm == tail or target_norm.endswith("/" + tail)
                    ):
                        log_gate_decision(
                            session_id,
                            "PreToolUse",
                            normalized_tool,
                            category,
                            "verification-read",
                            extra={"category": category},
                        )
                        return {}
    reserve_info: dict[str, Any] = {}
    reserved = reserve_direct_labour(
        session_id,
        category,
        str(payload.get("tool_use_id") or ""),
        host,
        _payload_is_cheap_native_call(payload)
        or _payload_is_uncharged_native_call(payload),
        decision_out=reserve_info,
    )
    if reserved is None:
        log_gate_decision(
            session_id, "PreToolUse", normalized_tool, category, "allow",
            extra={"fail_open": True},
        )
        return {}
    allowed, state = reserved
    if allowed:
        if reserve_info.get("override_cap_warn"):
            log_gate_decision(
                session_id,
                "PreToolUse",
                normalized_tool,
                category,
                "override-cap-would-refuse",
                extra={"warning": reserve_info.get("refusal_reason")},
            )
            return {
                "hookSpecificOutput": {
                    "hookEventName": "PreToolUse",
                    "permissionDecision": "allow",
                    "additionalContext": reserve_info.get("refusal_reason", ""),
                }
            }
        log_gate_decision(session_id, "PreToolUse", normalized_tool, category, "reserve")
        return {}
    if reserve_info.get("override_cap_refused"):
        if gate_mode() == "warn":
            log_gate_decision(
                session_id, "PreToolUse", normalized_tool, category, "warn",
                extra={"would_deny": True, "reason": "override_hourly_cap"},
            )
            return {}
        log_gate_decision(
            session_id, "PreToolUse", normalized_tool, category, "deny",
            extra={"reason": "override_hourly_cap"},
        )
        return {
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "permissionDecision": "deny",
                "permissionDecisionReason": reserve_info.get("refusal_reason", ""),
            }
        }
    limit = state.get("relief_budget") or effective_direct_labour_limit()
    block_counts = state.get("direct_labour_block_counts") or {}
    since_relief = int(state.get("direct_labour_since_relief") or 0)
    block_observed = _labour_counts_text(block_counts, limit)
    session_counts = state.get("direct_labour_counts") or {}
    session_observed = _labour_counts_text(session_counts, limit)
    # Lead with the cheapest lane and give it as a copy-pasteable call. The old message
    # named only the native roles and the override syntax, so a blocked brain reached
    # for a native subagent (or an override) and never discovered the workhorse that is
    # a tenth of the price -- the gate was quietly teaching the expensive habit.
    # WP-SB8A item 5: the primary count is THIS block (resets on every relief); the
    # session-wide total is shown too but labelled, so it is never mistaken for the
    # current block. The suggested dispatch is shaped to the category that was
    # actually blocked, so research work is never pointed at the quick_check lane.
    reason = (
        f"Routing gate: {since_relief} direct labour calls in this block ({block_observed}); "
        f"the allowance is {limit}. Session total since start: {session_observed}. The next "
        f"{category} call is blocked. Pick a lane:\n"
        "1. DEFAULT — dispatch the bounded package to the Flash workhorse (~1/10 the cost of "
        "the native workhorse, several times faster):\n"
        f"   {_suggested_dispatch_snippet(category)}\n"
        "2. Native cheap role (Agent/Task) when the package needs host-only tools or session "
        "state Flash cannot see — then state the flash_skip reason in the audit.\n"
        "3. Brain-retained package — register it exactly:\n"
        f"   {_routing_override_command(session_id)}\n"
        "Delegation tools are never blocked. High-risk judgment and final approval stay with "
        "the brain; the deterministic evidence, test, documentation, or mechanical remainder "
        "does not. Any registered override must appear verbatim in the completion audit. "
        f"For a live investigation, register one override with --budget N (max {override_max_budget()}) "
        "instead of many; reading lines cited by a delegated result is free."
    )
    if gate_mode() == "warn":
        # Shakedown mode: record exactly what WOULD have been denied, then allow it.
        log_gate_decision(
            session_id, "PreToolUse", normalized_tool, category, "warn",
            extra={"would_deny": True},
        )
        return {}
    log_gate_decision(session_id, "PreToolUse", normalized_tool, category, "deny")
    return {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": reason,
        }
    }


def _serialized_tool_response(response: object) -> str:
    if isinstance(response, str):
        return response
    return json.dumps(response, ensure_ascii=False, separators=(",", ":"))


def _is_mcp_tool(tool_name: object) -> bool:
    return str(tool_name or "").strip().lower().startswith("mcp__")


def _json_container(value: object) -> object | None:
    if isinstance(value, (dict, list)):
        return value
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text.startswith(("{", "[")):
        return None
    try:
        parsed = json.loads(text)
    except (json.JSONDecodeError, TypeError):
        return None
    return parsed if isinstance(parsed, (dict, list)) else None


def _unwrap_switchboard_response(value: object, depth: int = 0) -> dict | None:
    """Return a structured result through common MCP response wrappers."""
    if depth > 5:
        return None
    parsed = _json_container(value)
    if parsed is None:
        return None
    if isinstance(parsed, list):
        for item in parsed:
            candidate = _unwrap_switchboard_response(item, depth + 1)
            if candidate is not None:
                return candidate
        return None
    if any(key in parsed for key in ("status", "outcome", "error")):
        return parsed
    for key in ("result", "data", "output", "content", "text"):
        if key in parsed:
            candidate = _unwrap_switchboard_response(parsed.get(key), depth + 1)
            if candidate is not None:
                return candidate
    if any(key in parsed for key in ("isError", "ok", "success")):
        return parsed
    return None


def _failure_text(result: dict) -> str:
    """Extract provider failure fields for classification, with a strict size cap."""
    pieces: list[str] = []

    def collect(value: object, depth: int = 0) -> None:
        if depth > 4 or sum(len(item) for item in pieces) >= 32_000:
            return
        if isinstance(value, str):
            pieces.append(value[:8_000])
        elif isinstance(value, list):
            for item in value[:20]:
                collect(item, depth + 1)
        elif isinstance(value, dict):
            for key in (
                "error", "message", "reason", "response", "detail", "details",
                "stderr", "note", "content", "text",
            ):
                if key in value:
                    collect(value.get(key), depth + 1)

    collect(result)
    normalized = " ".join(" ".join(pieces).lower().split())
    return re.sub(r"[_-]+", " ", normalized)[:32_000]


def _claude_failure_reason(payload: dict) -> str | None:
    """Classify explicit, session-terminal Claude availability failures.

    The returned value is a fixed enum. Provider text is examined transiently but is
    never copied into state, logs, hook feedback, or standing context.
    """
    if not _is_claude_consult_route(
        payload.get("tool_name"), payload.get("tool_input") or {}
    ):
        return None
    result = _unwrap_switchboard_response(payload.get("tool_response"))
    if not isinstance(result, dict):
        return None
    status = str(result.get("status") or result.get("outcome") or "").strip().lower()
    if status in {"ok", "success", "succeeded", "completed", "queued", "pending"}:
        return None
    explicit_failure = (
        status in {"error", "failed", "failure", "unavailable", "not_available", "disabled"}
        or result.get("isError") is True
        or result.get("ok") is False
        or result.get("success") is False
        or bool(result.get("error"))
    )
    if not explicit_failure:
        return None
    text = _failure_text(result)
    if not text:
        return None

    if re.search(
        r"\bclaude(?:\s+code)?\s+cli\s+(?:was\s+|is\s+)?not\s+found\b|"
        r"\bclaude\s+(?:cli\s+)?executable\s+(?:was\s+|is\s+)?not\s+found\b|"
        r"\bcannot\s+find\b.{0,40}\bclaude(?:\s+code)?\s+cli\b",
        text,
    ):
        return "cli_missing"
    if re.search(
        r"\b(?:quota|usage\s+limit)\b.{0,50}\b(?:exceeded|exhausted|depleted|reached|hit|used\s+up)\b|"
        r"\b(?:exceeded|exhausted|depleted|reached|hit)\b.{0,35}\b(?:quota|usage\s+limit)\b|"
        r"\byou(?:'ve|\s+have)\s+hit\s+your\s+(?:usage\s+)?limit\b|"
        r"\b(?:daily|weekly|monthly)\s+(?:usage\s+)?limit\s+(?:was\s+|is\s+)?(?:reached|exceeded)\b|"
        r"\b(?:five\s+hour|5\s+hour|weekly|seven\s+day|7\s+day)\s+(?:usage\s+)?limit\b|"
        r"\brate\s+limit\b.{0,50}\b(?:exceeded|reached|rejected|hit)\b|"
        r"\b(?:exceeded|reached|rejected|hit)\b.{0,50}\brate\s+limit\b|"
        r"\blimit\b.{0,40}\brejected\b|"
        r"\brejected\b.{0,40}\blimit\b",
        text,
    ):
        return "quota"
    if re.search(
        r"\bsubscription\b.{0,50}\b(?:disabled|inactive|suspended|deactivated|cancelled|"
        r"not\s+active|not\s+enabled|required)\b|"
        r"\b(?:disabled|inactive|suspended|deactivated|cancelled)\b.{0,35}\bsubscription\b",
        text,
    ):
        return "subscription_disabled"
    if re.search(
        r"\b(?:organization|organisation|org)\b.{0,50}\b(?:disabled|suspended|deactivated|"
        r"not\s+active|not\s+enabled)\b|"
        r"\b(?:disabled|suspended|deactivated)\b.{0,35}\b(?:organization|organisation|org)\b",
        text,
    ):
        return "organization_disabled"
    if re.search(
        r"\b(?:claude|provider|service)\b.{0,50}\b(?:unavailable|not\s+available|unreachable)\b|"
        r"\b(?:unavailable|not\s+available|unreachable)\b.{0,50}\b(?:claude|provider|service)\b",
        text,
    ):
        return "provider_unavailable"

    explicit_family_access = bool(
        re.search(
            r"\bno\s+(?:available\s+)?claude\s+models?\b|"
            r"\ball\s+claude\s+models?\b.{0,40}\b(?:unavailable|not\s+available|inaccessible)\b|"
            r"\b(?:account|organization|organisation|org|workspace|user|team|plan)\b.{0,80}"
            r"\b(?:not\s+entitled|does\s+not\s+have|has\s+no|lacks)\b.{0,80}\b(?:claude|models?)\b|"
            r"\b(?:not\s+entitled|no\s+access|access\s+(?:is\s+)?(?:denied|disabled))\b"
            r".{0,80}\bclaude\b|"
            r"\bclaude\b.{0,80}\b(?:not\s+available|unavailable|disabled|not\s+enabled)\b"
            r".{0,50}\b(?:account|organization|organisation|org|workspace|subscription|plan)\b",
            text,
        )
    )
    attempted = result.get("attempted_models")
    attempted_family = isinstance(attempted, list) and len(
        {str(item).strip().lower() for item in attempted if str(item).strip()}
    ) >= 2
    entitlement_failure = bool(
        re.search(
            r"\b(?:not\s+entitled|no\s+access|access\s+(?:denied|disabled)|"
            r"not\s+available\s+for\s+(?:your|this)\s+(?:account|organization|organisation|org|plan|subscription))\b",
            text,
        )
    )
    if explicit_family_access or (attempted_family and entitlement_failure):
        return "family_access_unavailable"
    return None


def _record_claude_unavailable(payload: dict) -> dict | None:
    session_id = str(payload.get("session_id") or "").strip()
    reason = _claude_failure_reason(payload)
    if not session_id or reason not in CLAUDE_UNAVAILABLE_REASONS:
        return None

    tool_input = payload.get("tool_input") or {}
    raw_model = str(tool_input.get("target_model") or tool_input.get("model") or "").strip().lower()
    requested_model = raw_model if raw_model else "*"

    result = _unwrap_switchboard_response(payload.get("tool_response"))
    text = _failure_text(result) if isinstance(result, dict) else ""

    now_epoch = time.time()
    until_epoch = availability_reset.latch_until(reason, text, now=now_epoch)

    marker = {
        "kind": reason,
        "model": requested_model,
        "since": now_epoch,
        "until": until_epoch,
    }

    def update(state: dict) -> None:
        state["claude_unavailable"] = marker

    if _update_state(session_id, update) is None:
        return None
    log_gate_decision(
        session_id,
        "PostToolUse",
        normalize_tool_name(payload.get("tool_name")),
        None,
        "claude-circuit-open",
        extra={"kind": reason, "model": requested_model, "until": until_epoch},
    )
    return marker


def _merge_post_tool_context(result: dict | None, context: str | None) -> dict:
    """Add sanitized guidance without replacing ingress/credit feedback."""
    if not context:
        return result or {}
    if result is None:
        return {
            "hookSpecificOutput": {
                "hookEventName": "PostToolUse",
                "additionalContext": context,
            }
        }
    output = result.get("hookSpecificOutput")
    if isinstance(output, dict):
        existing = str(output.get("additionalContext") or "").strip()
        output["additionalContext"] = f"{existing} {context}".strip()
    elif result.get("decision") == "block":
        existing = str(result.get("reason") or "").strip()
        result["reason"] = f"{existing} {context}".strip()
    else:
        result["hookSpecificOutput"] = {
            "hookEventName": "PostToolUse",
            "additionalContext": context,
        }
    return result


def _store_context_evidence(payload: dict, serialized_response: str) -> Path | None:
    """Persist oversized evidence outside model context with its query/provenance.

    The local file is intentionally short-lived and user-readable only where the
    platform supports POSIX modes. On any write failure the hook fails open so it
    never destroys the only copy of a tool result.
    """
    now = time.time()
    identity = "|".join(
        str(payload.get(key) or "")
        for key in ("session_id", "turn_id", "tool_use_id", "tool_name")
    )
    digest = hashlib.sha256(f"{identity}|{time.time_ns()}".encode("utf-8")).hexdigest()[:20]
    safe_tool = re.sub(r"[^A-Za-z0-9_.-]", "_", str(payload.get("tool_name") or "mcp"))[:80]
    path = EVIDENCE_DIR / f"{int(now)}-{safe_tool}-{digest}.json"
    truncated = len(serialized_response) > CONTEXT_EVIDENCE_MAX_CHARS
    record = {
        "schema": "agent-switchboard.context-evidence.v1",
        "created_at_epoch": now,
        "host": str(payload.get("_switchboard_host") or "unknown"),
        "session_id": str(payload.get("session_id") or ""),
        "turn_id": str(payload.get("turn_id") or ""),
        "tool_name": str(payload.get("tool_name") or ""),
        "tool_use_id": str(payload.get("tool_use_id") or ""),
        "tool_input": payload.get("tool_input"),
        "response_chars": len(serialized_response),
        "response_truncated_on_disk": truncated,
        "tool_response_serialized": serialized_response[:CONTEXT_EVIDENCE_MAX_CHARS],
    }
    try:
        atomic_io.atomic_write_text(path, json.dumps(record, ensure_ascii=False, indent=2))
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
        return path
    except Exception:  # noqa: BLE001 - preserve the original tool result on failure
        return None


INGRESS_PROJECTION_MAX_CHARS = 1_500
_INGRESS_PROJECTION_SCALAR_FIELDS = (
    "status", "outcome", "accepted", "credit_eligible", "worker_status", "disposition",
    "receipt", "work_package_id", "attested_model", "attestation", "response_ref",
    "elapsed_seconds",
)


def _ingress_projection(payload: dict) -> str:
    """A compact scalar projection of a quarantined MCP response, for the notice.

    WP-SB8A item 2: the brain loses the whole body to quarantine, but a handful of
    top-level scalars (status/outcome/receipt/... ) are cheap and often enough to
    decide the next step without opening the file. Reuses `_extract_dispatch_result`
    (itself built on `_coerce_json_dict`) so a JSON body nested inside a text-content
    envelope is still read. Returns "" when nothing parses -- the notice degrades to
    its plain-text form."""
    parsed = _extract_dispatch_result(payload)
    if not isinstance(parsed, dict):
        parsed = _coerce_json_dict(payload.get("tool_response"))
    if not isinstance(parsed, dict):
        return ""
    parts = []
    for field in _INGRESS_PROJECTION_SCALAR_FIELDS:
        if field in parsed and not isinstance(parsed[field], (dict, list)):
            parts.append(f"{field}={parsed[field]}")
    structured = parsed.get("structured_output")
    if isinstance(structured, dict):
        for field in ("summary", "next_action"):
            value = structured.get(field)
            if value is not None:
                parts.append(f"structured_output.{field}={str(value)[:300]}")
    if not parts:
        return ""
    return ("projection: " + " | ".join(parts))[:INGRESS_PROJECTION_MAX_CHARS]


def _context_ingress_feedback(payload: dict) -> dict | None:
    if not _is_mcp_tool(payload.get("tool_name")) or "tool_response" not in payload:
        return None
    try:
        serialized = _serialized_tool_response(payload.get("tool_response"))
    except Exception:  # noqa: BLE001
        return None
    if len(serialized) <= CONTEXT_INGRESS_MAX_CHARS:
        return None
    evidence_path = _store_context_evidence(payload, serialized)
    if evidence_path is None:
        return None
    # WP-SB8A item 2: shortened from the original wording (kept the same instructions,
    # dropped the restatement) to make room for the projection below.
    feedback = (
        f"Brain-context ingress gate replaced an oversized MCP response "
        f"({len(serialized)} chars; limit {CONTEXT_INGRESS_MAX_CHARS}). Raw evidence quarantined "
        f"at {evidence_path}. Do not read the whole file; delegate extraction or re-run with a "
        "field projection and output cap. For a decision premise, first state: premise | what "
        "changes if false | bounded primary evidence."
    )
    projection = _ingress_projection(payload)
    if projection:
        feedback += f" {projection}"
    if str(payload.get("_switchboard_host") or "").strip().lower() == "claude":
        return {
            "hookSpecificOutput": {
                "hookEventName": "PostToolUse",
                "updatedToolOutput": feedback,
            }
        }
    return {"decision": "block", "reason": feedback}


def _hook_output_text(result: dict | None) -> str:
    """Pull the human-facing text out of a hook result dict, for merging."""
    if not isinstance(result, dict):
        return ""
    output = result.get("hookSpecificOutput")
    if isinstance(output, dict):
        text = output.get("additionalContext") or output.get("updatedToolOutput")
        return str(text or "")
    if result.get("decision") == "block":
        return str(result.get("reason") or "")
    return ""


def _canonical_project_id(name: object = None, cwd: object = None) -> str | None:
    """Resolve a project argument or cwd to a registered project ID; fail-open to None."""
    try:
        import project_resolver

        if isinstance(name, str) and name.strip():
            res = project_resolver.canonical_project(name.strip(), cwd=cwd)
        elif cwd:
            res = project_resolver.canonical_project(cwd=cwd)
        else:
            return None
        return res[0] if res else None
    except Exception:
        return None


def _tool_response_succeeded(payload: dict) -> bool:
    """Return False only when the PostToolUse payload indicates a tool error."""
    if payload.get("is_error") is True or payload.get("isError") is True:
        return False
    top_err = payload.get("error")
    if top_err is True or isinstance(top_err, dict) or (isinstance(top_err, str) and top_err.strip()):
        return False
    if "tool_response" not in payload or payload.get("tool_response") is None:
        return True
    raw = payload.get("tool_response")
    if isinstance(raw, dict):
        if (
            raw.get("isError") is True
            or raw.get("is_error") is True
            or raw.get("ok") is False
            or raw.get("success") is False
            or bool(raw.get("error"))
        ):
            return False
    result = _unwrap_switchboard_response(raw)
    if isinstance(result, dict):
        status = str(result.get("status") or result.get("outcome") or "").strip().lower()
        if status in {"error", "failed", "failure", "unavailable", "not_available", "disabled"}:
            return False
        if (
            result.get("isError") is True
            or result.get("is_error") is True
            or result.get("ok") is False
            or result.get("success") is False
            or bool(result.get("error"))
        ):
            return False
    elif isinstance(raw, str) and raw.strip().lower().startswith("error"):
        return False
    return True


def post_tool_use(payload: dict) -> dict:
    sweep_stale()
    session_id = str(payload.get("session_id") or "").strip()
    tool_input = payload.get("tool_input") or {}
    normalized_tool = normalize_tool_name(payload.get("tool_name"))
    if os.environ.get("AGENT_BROKER_CHILD") == "1":
        # WP-SB8D item 3: a Switchboard child keeps ONLY the ingress quarantine
        # (context protection against an oversized tool result) -- no labour
        # checkpoint notice and no credit/decision-receipt bookkeeping, both of
        # which exist only for the brain's own delegation/spend accounting.
        ingress_feedback = _context_ingress_feedback(payload)
        log_gate_decision(
            session_id, "PostToolUse", normalized_tool, None,
            "deny" if ingress_feedback is not None else "allow",
            extra={"child": True},
        )
        if ingress_feedback is not None:
            return _merge_post_tool_context(ingress_feedback, None)
        return {}
    mutated = _is_mutating(payload.get("tool_name"), tool_input)
    if session_id and mutated and not _payload_is_cheap_native_call(payload):
        mark_mutated(session_id)

    # WP-PB-I4: project edit tracking and note marking
    host_label = _hook_host(payload)
    if mutated and normalized_tool not in SHELL_TOOL_NAMES and "shell" not in normalized_tool:
        candidate_paths: list[str] = []
        if isinstance(tool_input, dict):
            for k in ("file_path", "path", "notebook_path", "filePath"):
                v = tool_input.get(k)
                if isinstance(v, str) and v.strip():
                    candidate_paths.append(v.strip())
            if "patch" in normalized_tool:
                for text_k in ("patch", "input", "patch_text", "content", "diff"):
                    txt = tool_input.get(text_k)
                    if isinstance(txt, str) and txt:
                        for m in re.finditer(r"^\*\*\* (?:Update|Add|Delete) File: (.+)$", txt, re.MULTILINE):
                            candidate_paths.append(m.group(1).strip())
        elif isinstance(tool_input, str):
            if "patch" in normalized_tool:
                for m in re.finditer(r"^\*\*\* (?:Update|Add|Delete) File: (.+)$", tool_input, re.MULTILINE):
                    candidate_paths.append(m.group(1).strip())

        payload_cwd = payload.get("cwd")
        for raw_path in dict.fromkeys(candidate_paths):
            p = raw_path
            if payload_cwd:
                try:
                    p_obj = Path(p)
                    if not p_obj.is_absolute():
                        p = str(Path(payload_cwd) / p_obj)
                except Exception:
                    pass
            cid = _canonical_project_id(p)

            if cid:
                if session_id:
                    def inc_edit(st: dict, _cid=cid) -> None:
                        edits = st.get("project_edits")
                        if not isinstance(edits, dict):
                            edits = {}
                            st["project_edits"] = edits
                        curr = edits.get(_cid, 0)
                        if not isinstance(curr, int) or curr < 0:
                            curr = 0
                        edits[_cid] = min(curr + 1, 10000)

                    _update_state(session_id, inc_edit)
                try:
                    import project_notes
                    project_notes.record_activity(cid, host_label, "edit")
                except Exception:
                    pass

    # When the tool is the Switchboard record_work_memory or project_brief
    if normalized_tool in {
        "record_work_memory",
        "mcp__agent_switchboard__record_work_memory",
        "project_brief",
        "mcp__agent_switchboard__project_brief",
    }:
        op = str(tool_input.get("op") or "").strip().lower() if isinstance(tool_input, dict) else ""
        is_brief_add = (
            normalized_tool in {"project_brief", "mcp__agent_switchboard__project_brief"}
            and op == "add"
        )
        is_work_memory = normalized_tool in {
            "record_work_memory",
            "mcp__agent_switchboard__record_work_memory",
        }
        if is_brief_add or is_work_memory:
            proj_arg = tool_input.get("project") if isinstance(tool_input, dict) else None
            cid = _canonical_project_id(proj_arg, cwd=payload.get("cwd"))

            if cid and session_id:
                def mark_noted(st: dict, _cid=cid) -> None:
                    edits = st.get("project_edits")
                    count = edits.get(_cid, 0) if isinstance(edits, dict) else 0
                    if not isinstance(count, int) or count < 0:
                        count = 0
                    noted = st.get("project_noted")
                    if not isinstance(noted, dict):
                        noted = {}
                        st["project_noted"] = noted
                    noted[_cid] = count

                _update_state(session_id, mark_noted)

    tool_segment = (
        normalized_tool[len("mcp__agent_switchboard__"):]
        if normalized_tool.startswith("mcp__agent_switchboard__")
        else normalized_tool
    )
    if session_id and tool_segment in _ACTIVE_PROJECT_TOOLS and isinstance(tool_input, dict):
        proj_arg = tool_input.get("project")
        if (
            isinstance(proj_arg, str)
            and proj_arg.strip()
            and _tool_response_succeeded(payload)
        ):
            ap_cid = _canonical_project_id(proj_arg.strip(), cwd=payload.get("cwd"))
            if ap_cid and PROJECT_ID_KEY_RE.fullmatch(ap_cid):
                def set_active_project(st: dict, _cid: str = ap_cid) -> None:
                    st["active_project"] = _cid

                _update_state(session_id, set_active_project)
    claude_marker = _record_claude_unavailable(payload)
    claude_context = format_claude_circuit_context(claude_marker) if claude_marker else None

    if session_id and _is_switchboard_result_or_route_tool(normalized_tool):
        try:
            dispatch_result = _extract_dispatch_result(payload)
            if isinstance(dispatch_result, dict):
                cited = _collect_cited_paths(dispatch_result)
                if cited:
                    _record_cited_paths(session_id, cited)
        except Exception:
            pass

    if session_id and _is_switchboard_result_or_route_tool(normalized_tool):
        try:
            _record_flash_receipts(session_id, payload)
            _record_mix_assignment(session_id, payload)
        except Exception:
            pass

    if session_id and _bare_collaboration_tool_name(normalized_tool) in {"agent", "task", "spawn_agent"}:
        try:
            _record_spawned_native_agent(session_id, payload)
        except Exception:
            pass

    # WP-SB8A item 1: credit/decision-receipt must be computed from the ORIGINAL
    # payload BEFORE any ingress replacement is considered. The old order returned
    # on ingress_feedback first, so a completed Flash dispatch whose own response
    # was over the ingress cap never reached _credit_switchboard_dispatch at all --
    # the quarantine ate the relief. Both credit paths are read-only lookups keyed
    # off a server-issued receipt/ledger ref, so computing them unconditionally is
    # safe and idempotent (each is single-use via its own dedup check).
    decision_receipt = _credit_decision_consultation(session_id, normalized_tool, payload)
    credit = _credit_switchboard_dispatch(session_id, normalized_tool, payload)
    relief_text = " ".join(
        text for text in (_hook_output_text(decision_receipt), _hook_output_text(credit)) if text
    ).strip() or None

    ingress_feedback = _context_ingress_feedback(payload)
    log_gate_decision(
        session_id,
        "PostToolUse",
        normalized_tool,
        None,
        "deny" if ingress_feedback is not None else "allow",
        extra={
            "mutated": bool(mutated),
            **({"credited": True} if relief_text else {}),
            **_gate_telemetry(normalized_tool, payload),
        },
    )
    if ingress_feedback is not None:
        # The replacement text still must carry any credit/receipt notice earned
        # from the original (pre-replacement) payload above -- otherwise the
        # relief happened but the brain is never told its block just reopened.
        merged_context = " ".join(x for x in (claude_context, relief_text) if x) or None
        return _merge_post_tool_context(ingress_feedback, merged_context)
    if decision_receipt is not None:
        return _merge_post_tool_context(decision_receipt, claude_context)
    if credit is not None:
        return _merge_post_tool_context(credit, claude_context)
    if session_id:
        notify = {"value": False}

        def update(state: dict) -> None:
            sequence = int(state.get("labour_relief_sequence") or 0)
            checkpoint_sequence = state.get("labour_checkpoint_sequence")
            checkpoint_sequence = (
                -1 if checkpoint_sequence is None else int(checkpoint_sequence)
            )
            limit = state.get("relief_budget") or effective_direct_labour_limit()
            if (
                int(state.get("direct_labour_since_relief") or 0)
                == limit
                and checkpoint_sequence != sequence
            ):
                state["labour_checkpoint_sequence"] = sequence
                notify["value"] = True

        state = _update_state(session_id, update)
        if state and notify["value"]:
            limit = state.get("relief_budget") or effective_direct_labour_limit()
            block_observed = _labour_counts_text(
                state.get("direct_labour_block_counts") or {}, limit
            )
            checkpoint = {
                "hookSpecificOutput": {
                    "hookEventName": "PostToolUse",
                    "additionalContext": (
                        f"Routing checkpoint: {limit} direct labour "
                        f"calls in this block ({block_observed}). The next eligible labour call "
                        "will be denied. Cheapest next move: dispatch the bounded package with "
                        "route_agent_task (target_agent='antigravity', surface='cli', "
                        "target_model='hydrogen', effort='high', mode='plan'; xhigh for heavier packages); use "
                        "task_kind='research' with 1-3 research_questions for reads/searches/"
                        "evidence, or task_kind='implementation'/'quick_check' for tests/other. "
                        "If the package needs the repo's tests, resend it with stage_repo=true. "
                        f"For a live investigation, register one override with --budget N (max {override_max_budget()}) "
                        "instead of many; reading lines cited by a delegated result is free."
                    ),
                }
            }
            return _merge_post_tool_context(checkpoint, claude_context)
    return _merge_post_tool_context(None, claude_context)


CREDITABLE_DISPATCH_TOOL = "mcp__agent_switchboard__route_agent_task"
CREDITABLE_OUTCOME = "completed_verified"
# completed_with_gaps: a read-only package answered from its own files and listed only
# outside files in scope_gaps. It earns the same relief; brain verification still applies.
CREDITABLE_OUTCOMES = (CREDITABLE_OUTCOME, "completed_with_gaps")


def _coerce_json_dict(value: object) -> dict | None:
    if isinstance(value, dict):
        return value
    if isinstance(value, str):
        text = value.strip()
        if not text.startswith("{"):
            return None
        try:
            parsed = json.loads(text)
        except (json.JSONDecodeError, TypeError):
            return None
        return parsed if isinstance(parsed, dict) else None
    return None


def _extract_dispatch_result(payload: dict) -> dict | None:
    """Pull the router's result dict out of a PostToolUse payload.

    Hosts disagree about the shape of `tool_response` for an MCP tool: it may be the
    result object, a list of content blocks, a dict wrapping `content`, or a bare JSON
    string. This tried only two of those, so in practice it silently returned None and
    the credit path never ran -- with no log line to say so, which is how a broken
    incentive stayed invisible while looking healthy.

    Whatever is found here is only ever used to look up a server-issued receipt in the
    ledger; it is never trusted as authority in itself."""
    response = payload.get("tool_response")

    direct = _coerce_json_dict(response)
    if direct is not None and "content" not in direct:
        return direct

    # A list of content blocks, or a dict wrapping one.
    blocks: list = []
    if isinstance(response, list):
        blocks = response
    elif isinstance(direct, dict):
        raw = direct.get("content")
        if isinstance(raw, list):
            blocks = raw
        elif isinstance(raw, (str, dict)):
            blocks = [raw]

    for block in blocks:
        candidate = block
        if isinstance(block, dict):
            candidate = block.get("text", block)
        parsed = _coerce_json_dict(candidate)
        if parsed is not None:
            return parsed

    if direct is not None:
        return direct
    return None


def _is_switchboard_result_or_route_tool(tool_name: object) -> bool:
    norm = normalize_tool_name(str(tool_name or ""))
    return norm in {
        "request_result",
        "request-result",
        "route_agent_task",
        "route-agent-task",
        "mcp__agent_switchboard__request_result",
        "mcp__agent_switchboard__request-result",
        "mcp__agent_switchboard__route_agent_task",
        "mcp__agent_switchboard__route-agent-task",
    }


def _normalize_cited_tail(raw_path: str) -> str | None:
    p = str(raw_path or "").strip().replace("\\", "/")
    if not p:
        return None
    if os.name == "nt":
        p = p.lower()
    while p.startswith("./"):
        p = p[2:]
    if not p:
        return None
    is_abs = False
    if len(p) >= 2 and p[1] == ":" and p[0].isalpha():
        is_abs = True
        p = p[2:]
    elif p.startswith("/"):
        is_abs = True
    parts = [part for part in p.split("/") if part and part != "."]
    if is_abs and len(parts) > 3:
        parts = parts[-3:]
    # Only files can be verified line-by-line: a cited directory must never make a broad
    # Grep/Glob over that directory free, so the last component needs a file extension.
    if not parts or not re.fullmatch(r"[^/]*[^./][^/]*\.[A-Za-z0-9]{1,8}", parts[-1]):
        return None
    p = "/".join(parts)
    if not p or len(p) > 260:
        return None
    return p


def _normalize_target_path(path_str: str) -> str:
    p = str(path_str or "").strip().replace("\\", "/")
    if os.name == "nt":
        p = p.lower()
    while p.startswith("./"):
        p = p[2:]
    return p


def _collect_cited_paths(result: dict) -> list[str]:
    raw_paths: list[str] = []
    structured = result.get("structured_output")
    if isinstance(structured, str):
        structured = _coerce_json_dict(structured)

    candidates = []
    if isinstance(structured, dict):
        candidates.append(structured)
    if candidates and candidates[0] is not result:
        candidates.append(result)
    elif not candidates:
        candidates.append(result)

    for src in candidates:
        rc = src.get("research_coverage")
        if isinstance(rc, list):
            for item in rc:
                if isinstance(item, dict):
                    ev_list = item.get("evidence")
                    if isinstance(ev_list, list):
                        for ev in ev_list:
                            if isinstance(ev, dict):
                                loc = ev.get("location")
                                if isinstance(loc, str) and loc.strip():
                                    raw_paths.append(loc.strip())

        ev_items = src.get("evidence")
        if isinstance(ev_items, list):
            for ev in ev_items:
                if isinstance(ev, dict):
                    p = ev.get("path")
                    if isinstance(p, str) and p.strip():
                        raw_paths.append(p.strip())

        claims = src.get("claims")
        if isinstance(claims, list):
            for cl in claims:
                if isinstance(cl, dict):
                    ev_list = cl.get("evidence")
                    if isinstance(ev_list, list):
                        for ev in ev_list:
                            if isinstance(ev, str) and ev.strip():
                                s = ev.strip()
                                m = re.search(r":(?:[0-9]+|L[0-9A-Za-z_.:-]*)$", s)
                                if m:
                                    file_part = s[:m.start()].strip()
                                    if file_part:
                                        raw_paths.append(file_part)

        af = src.get("applied_files")
        if isinstance(af, list):
            for item in af:
                if isinstance(item, str) and item.strip():
                    raw_paths.append(item.strip())
                elif isinstance(item, dict) and "path" in item:
                    p = str(item["path"]).strip()
                    if p:
                        raw_paths.append(p)

    normalized: list[str] = []
    for raw in raw_paths:
        norm = _normalize_cited_tail(raw)
        if norm and norm not in normalized:
            normalized.append(norm)
    return normalized


def _record_cited_paths(session_id: str, paths: list[str]) -> None:
    if not session_id or not paths:
        return

    def update(state: dict) -> None:
        raw_list = state.get("cited_paths")
        cited: list[str] = list(raw_list) if isinstance(raw_list, list) else []
        for p in paths:
            if not isinstance(p, str) or not p or len(p) > 260:
                continue
            if p not in cited:
                cited.append(p)
        if len(cited) > 200:
            cited = cited[-200:]
        state["cited_paths"] = cited

    _update_state(session_id, update)



def _decision_event_resolves(session_id: str, ledger_ref: str) -> bool:
    match = re.fullmatch(r"event:(\d+)", str(ledger_ref or "").strip())
    if not session_id or not match or not DB_PATH.exists():
        return False
    try:
        conn = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True, timeout=2.0)
        conn.row_factory = sqlite3.Row
        try:
            row = conn.execute(
                "SELECT event_type, details FROM agent_events WHERE id = ? LIMIT 1",
                (int(match.group(1)),),
            ).fetchone()
        finally:
            conn.close()
    except sqlite3.Error:
        return False
    if not row or row["event_type"] not in {
        "flagship_consultation", "flagship_consultation_terminal"
    }:
        return False
    try:
        details = json.loads(row["details"] or "{}")
    except (json.JSONDecodeError, TypeError):
        return False
    return isinstance(details, dict) and str(details.get("session_id") or "") == session_id


def _is_consult_decision_tool(normalized_tool: str) -> bool:
    return (
        normalized_tool == "mcp__agent_switchboard__consult_decision"
        or normalized_tool.endswith("__consult_decision")
        or normalized_tool.endswith("__consult-decision")
        or normalized_tool in {"consult_decision", "consult-decision"}
    )


def _credit_decision_consultation(
    session_id: str, normalized_tool: str, payload: dict
) -> dict | None:
    """Record a terminal flagship receipt for the read-only completion gate."""
    if not session_id:
        return None
    is_consult = _is_consult_decision_tool(normalized_tool)
    is_result = _is_request_result_tool(normalized_tool)
    if not is_consult and not is_result:
        return None
    result = _extract_dispatch_result(payload)
    if not isinstance(result, dict):
        return None
    candidate_refs: list[str] = []
    status = ""
    if is_consult:
        ref = str(result.get("ledger_ref") or "").strip()
        if ref:
            candidate_refs.append(ref)
        status = str(result.get("status") or "").strip().lower()
    else:
        update = result.get("decision_update")
        if not isinstance(update, dict):
            return None
        for key in ("parent_ledger_ref", "terminal_ledger_ref"):
            ref = str(update.get(key) or "").strip()
            if ref and ref not in candidate_refs:
                candidate_refs.append(ref)
        status = str(update.get("terminal_overall_status") or "").strip().lower()
    if status not in {"complete", "partial", "unavailable", "failed"}:
        return None
    ledger_ref = next(
        (ref for ref in candidate_refs if _decision_event_resolves(session_id, ref)),
        "",
    )
    if not ledger_ref:
        log_gate_decision(
            session_id, "PostToolUse", normalized_tool, None, "decision-no-credit",
            extra={"reason": "decision ledger ref does not resolve for current session"},
        )
        return None

    credited = {"value": False}

    def update_state(state: dict) -> None:
        receipts = state.setdefault("decision_receipts", [])
        if ledger_ref not in receipts:
            receipts.append(ledger_ref)
            credited["value"] = True

    _update_state(session_id, update_state)
    if not credited["value"]:
        return None
    log_gate_decision(
        session_id, "PostToolUse", normalized_tool, None, "decision-receipt",
        extra={"receipt": ledger_ref, "status": status},
    )
    return {
        "hookSpecificOutput": {
            "hookEventName": "PostToolUse",
            "additionalContext": (
                f"Important-decision completion receipt recorded: {ledger_ref} ({status})."
            ),
        }
    }


def _receipt_resolves(receipt: str) -> bool:
    """True when the receipt names a real consultation row.

    This is the whole point of a server-issued receipt: without the ledger lookup a
    sender could mint `broker:<any-uuid>` and claim credit for a dispatch it never made.

    Fails CLOSED, unlike the rest of the gate. That is safe here rather than merely
    strict: a genuine receipt can only have been issued by a server new enough to have
    the `request_id` column, and that same server creates the column on startup. So an
    unreadable or unmigrated ledger cannot be hiding a real receipt — it can only be
    hiding a fabricated one. The cost of a false negative is one override or native
    package; the cost of a false positive is that the receipt means nothing at all."""
    request_id = str(receipt or "").split(":", 1)[-1].strip()
    if not request_id:
        return False
    try:
        conn = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True, timeout=2.0)
        try:
            row = conn.execute(
                "SELECT 1 FROM consultations WHERE request_id = ? LIMIT 1", (request_id,)
            ).fetchone()
        finally:
            # sqlite3.Connection's context manager commits/rolls back but does not
            # close the handle.  An explicit close prevents persistent Windows file
            # locks in short-lived hook processes and their in-process tests.
            conn.close()
        return bool(row)
    except sqlite3.Error:
        return False


def _async_flash_started(result: dict) -> str | None:
    """request_id of an async Flash package that was SUCCESSFULLY started, else None.

    The started signal is exactly: status queued/running, async_worker.started true, and
    a request_id present. A failed start (started false, or no id) earns nothing."""
    request_id = str(result.get("request_id") or "").strip()
    worker = result.get("async_worker")
    if not request_id or not isinstance(worker, dict) or worker.get("started") is not True:
        return None
    if str(result.get("status") or "").strip().lower() not in {"queued", "running"}:
        return None
    return request_id


def _flash_request_resolves(request_id: str) -> bool:
    """True when the id names a real queued Flash request row (fails CLOSED like
    _receipt_resolves: a fabricated id must never buy relief)."""
    if not request_id:
        return False
    try:
        conn = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True, timeout=2.0)
        try:
            row = conn.execute(
                "SELECT 1 FROM flash_requests WHERE id = ? LIMIT 1", (request_id,)
            ).fetchone()
        finally:
            conn.close()
        return bool(row)
    except sqlite3.Error:
        return False


def _grant_async_dispatch_credit(
    session_id: str,
    normalized_tool: str,
    result: dict,
    request_id: str,
    details: dict,
    dispatch_extra: dict,
    additional_context: str,
) -> dict | None:
    """Apply one-time bounded-block relief for a started async dispatch, deduped by request_id."""
    receipt = str(details.get("receipt") or f"broker:{request_id}")
    work_package = str(details.get("work_package_id") or "unnamed-package")
    granted = {"value": False}

    def update(state: dict) -> None:
        credited = state.setdefault("credited_receipts", [])
        if receipt in credited:
            return
        credited.append(receipt)
        state["direct_labour_since_relief"] = 0
        state["direct_labour_block_counts"] = {}
        state["labour_relief_sequence"] = int(state.get("labour_relief_sequence") or 0) + 1
        state.pop("relief_budget", None)
        state.pop("active_override_grant_id", None)
        dispatches = state.setdefault("switchboard_dispatches", [])
        dispatches.append({
            "receipt": receipt,
            "work_package_id": work_package,
            "outcome": "async_started",
            "request_id": request_id,
            **dispatch_extra,
        })
        granted["value"] = True

    _update_state(session_id, update)
    if not granted["value"]:
        log_gate_decision(
            session_id, "PostToolUse", normalized_tool, None, "no-credit",
            extra={"reason": "request already credited", **details},
        )
        return None
    log_gate_decision(
        session_id, "PostToolUse", normalized_tool, None, "credit",
        extra={
            "async": True,
            **details,
            **_gate_telemetry(normalized_tool, {"tool_response": result, "tool_input": {}}),
        },
    )
    return {
        "hookSpecificOutput": {
            "hookEventName": "PostToolUse",
            "additionalContext": additional_context,
        }
    }


def _credit_async_flash_start(
    session_id: str, normalized_tool: str, result: dict, request_id: str
) -> dict | None:
    """ONE relief for a successfully started async Flash package, deduped by request_id.

    The credit key is the request's own broker receipt (broker:<request_id>), so any later
    credit path that sees the same request (a completed_verified result) is a replay and
    buys nothing."""
    receipt = f"broker:{request_id}"
    work_package = str(result.get("work_package_id") or "") or "unnamed-package"
    details = {"receipt": receipt, "request_id": request_id[:200], "work_package_id": work_package[:200]}
    if not BROKER_RECEIPT_RE.search(receipt) or not _flash_request_resolves(request_id):
        log_gate_decision(session_id, "PostToolUse", normalized_tool, None, "no-credit",
                          extra={"reason": "async request does not resolve in the ledger", **details})
        return None
    context = (
        f"Routing credit: {work_package} started on the async Flash workhorse lane "
        f"({receipt}); the next bounded block is open. Collect the result with "
        f"request_result(request_id=\"{request_id}\", wait_seconds=180). The result is EVIDENCE, "
        "not acceptance: check cited lines, the actual diff, and check output first."
    )
    return _grant_async_dispatch_credit(
        session_id, normalized_tool, result, request_id, details, {}, context
    )


_ASYNC_FAILURE_WORDS = {
    "error",
    "failed",
    "failure",
    "blocked",
    "rejected",
    "unavailable",
    "not_available",
    "disabled",
    "cancelled",
    "canceled",
    "timeout",
    "timed_out",
    "quota",
    "quota_exceeded",
    "rate_limit",
    "rate_limited",
    "needs_model_selection",
    "skipped",
    "skipped_unavailable",
    "skipped_quota",
}


def _route_target_vendor(tool_input: object, result: dict) -> str | None:
    """Determine the target agent vendor ('codex', 'claude', or 'antigravity') from a route result."""
    in_dict = tool_input if isinstance(tool_input, dict) else {}
    resolution = result.get("model_resolution")
    res_dict = resolution if isinstance(resolution, dict) else {}

    for raw in (
        result.get("target_agent"),
        res_dict.get("target_agent"),
        in_dict.get("target_agent"),
        in_dict.get("agent"),
    ):
        agent = str(raw or "").strip().lower()
        if not agent:
            continue
        if "antigravity" in agent or agent in {"flash", "gemini", "gemini_cli"}:
            return "antigravity"
        if agent.startswith("codex"):
            return "codex"
        if agent in CLAUDE_AGENT_NAMES or agent.startswith("claude"):
            return "claude"

    route = str(result.get("route") or "").strip().lower()
    if route in {"antigravity", "antigravity_cli"}:
        return "antigravity"
    if route.startswith("codex"):
        return "codex"
    if route.startswith("claude"):
        return "claude"

    kind = str(result.get("kind") or result.get("request_kind") or "").strip().lower()
    if kind in {"codex", "claude"}:
        return kind
    if kind in {"flash", "antigravity"}:
        return "antigravity"

    model_str = str(
        result.get("model")
        or res_dict.get("target_model")
        or in_dict.get("target_model")
        or in_dict.get("model")
        or ""
    ).strip().lower()
    if model_str.startswith("codex:"):
        return "codex"
    if model_str.startswith("claude:"):
        return "claude"
    tokens = re.sub(r"[^a-z0-9]+", " ", model_str).split()
    if any(tok in {"codex", "astra", "sol", "luna"} for tok in tokens):
        return "codex"
    if any(tok in {"claude", *CLAUDE_MODEL_ALIASES} for tok in tokens):
        return "claude"
    return None


def _async_codex_or_claude_started(
    tool_input: object, result: dict
) -> tuple[str, str] | None:
    """Return (vendor, request_id) for a started async codex/claude route_agent_task, else None."""
    vendor = _route_target_vendor(tool_input, result)
    if vendor not in {"codex", "claude"}:
        return None
    request_id = str(result.get("request_id") or "").strip()
    if not request_id:
        return None
    if (
        result.get("isError") is True
        or result.get("ok") is False
        or result.get("success") is False
        or bool(result.get("error"))
    ):
        return None
    status = str(result.get("status") or "").strip().lower()
    state = str(result.get("state") or "").strip().lower()
    outcome = str(result.get("outcome") or "").strip().lower()
    for token in (status, state, outcome):
        if token in _ASYNC_FAILURE_WORDS or _is_flash_availability_outcome(token):
            return None
    if outcome and outcome not in {"async_started", "async_queued", "pending", "running", "queued"}:
        if _is_flash_non_creditable_outcome(outcome):
            return None

    worker = result.get("async_worker")
    if isinstance(worker, dict):
        if worker.get("started") is False:
            return None
        if worker.get("started") is True:
            return vendor, request_id
    if status in {"pending", "running"}:
        return vendor, request_id
    return None


def _credit_async_codex_or_claude_start(
    session_id: str,
    normalized_tool: str,
    vendor: str,
    result: dict,
    request_id: str,
) -> dict | None:
    """Grant one bounded-block relief for a started async codex/claude route_agent_task, deduped by request_id."""
    receipt = f"broker:{request_id}"
    work_package = str(result.get("work_package_id") or "") or "unnamed-package"
    details = {
        "receipt": receipt[:200],
        "request_id": request_id[:200],
        "work_package_id": work_package[:200],
        "target_agent": vendor,
    }
    context = (
        f"Routing credit: {work_package} started on the async {vendor} lane "
        f"({receipt}); the next bounded block is open. Collect the result with "
        f"request_result(request_id=\"{request_id}\", wait_seconds=180)."
    )
    return _grant_async_dispatch_credit(
        session_id, normalized_tool, result, request_id, details, {"target_agent": vendor}, context
    )


def _credit_switchboard_dispatch(session_id: str, normalized_tool: str, payload: dict) -> dict | None:
    """Grant one bounded block for a dispatch that actually completed.

    Only `completed_verified` and `completed_with_gaps` earn relief. A blocked, rejected, failed, or
    unavailable dispatch earns nothing: otherwise a sender could farm credit by
    repeatedly firing a route it knows is broken, which is strictly cheaper than
    doing the work and would make the gate an incentive to spam a dead lane."""
    if not session_id or not _is_route_agent_task_tool(normalized_tool):
        return None
    result = _extract_dispatch_result(payload)
    if not isinstance(result, dict):
        # Never fail silently here again: an unreadable response means the whole
        # Flash-relieves-the-gate incentive quietly stops working while every other
        # signal still looks healthy.
        log_gate_decision(
            session_id, "PostToolUse", normalized_tool, None, "no-credit",
            extra={"reason": "tool_response not parseable",
                   "response_type": type(payload.get("tool_response")).__name__},
        )
        return None
    async_codex_claude = _async_codex_or_claude_started(payload.get("tool_input"), result)
    if async_codex_claude is not None:
        vendor, async_request_id = async_codex_claude
        return _credit_async_codex_or_claude_start(
            session_id, normalized_tool, vendor, result, async_request_id
        )
    async_request_id = _async_flash_started(result)
    if async_request_id:
        return _credit_async_flash_start(session_id, normalized_tool, result, async_request_id)
    receipt = str(result.get("receipt") or "")
    outcome = str(result.get("outcome") or "")
    work_package = str(result.get("work_package_id") or "") or "unnamed-package"
    outcome_details = {
        "receipt": receipt[:200],
        "outcome": outcome[:100],
        "work_package_id": work_package[:200],
        "model": str(result.get("model") or result.get("actual_model") or "")[:200],
        "quarantine_path": str(result.get("quarantine_path") or "")[:1000],
        "native_handoff": result.get("native_handoff")
        if isinstance(result.get("native_handoff"), dict) else None,
    }
    if not BROKER_RECEIPT_RE.search(receipt):
        log_gate_decision(session_id, "PostToolUse", normalized_tool, None, "no-credit",
                          extra={"reason": "missing or malformed receipt", **outcome_details})
        return None
    if outcome not in CREDITABLE_OUTCOMES:
        log_gate_decision(session_id, "PostToolUse", normalized_tool, None, "no-credit",
                          extra={"reason": f"outcome={outcome or 'unknown'}", **outcome_details})
        return None
    if not _receipt_resolves(receipt):
        log_gate_decision(session_id, "PostToolUse", normalized_tool, None, "no-credit",
                          extra={"reason": "receipt does not resolve in the ledger", **outcome_details})
        return None

    granted = {"value": False}

    def update(state: dict) -> None:
        credited = state.setdefault("credited_receipts", [])
        if receipt in credited:
            return  # one-use: a replayed receipt buys nothing
        credited.append(receipt)
        state["direct_labour_since_relief"] = 0
        state["direct_labour_block_counts"] = {}
        state["labour_relief_sequence"] = int(state.get("labour_relief_sequence") or 0) + 1
        state.pop("relief_budget", None)
        state.pop("active_override_grant_id", None)
        dispatches = state.setdefault("switchboard_dispatches", [])
        dispatches.append({"receipt": receipt, "work_package_id": work_package, "outcome": outcome})
        granted["value"] = True

    _update_state(session_id, update)
    if not granted["value"]:
        log_gate_decision(session_id, "PostToolUse", normalized_tool, None, "no-credit",
                          extra={"reason": "receipt already credited", "receipt": receipt})
        return None
    log_gate_decision(session_id, "PostToolUse", normalized_tool, None, "credit",
                      extra={"receipt": receipt, "work_package_id": work_package,
                             **_gate_telemetry(normalized_tool, {"tool_response": result, "tool_input": {}})})
    return {
        "hookSpecificOutput": {
            "hookEventName": "PostToolUse",
            "additionalContext": (
                f"Routing credit: {work_package} completed on the Flash workhorse lane "
                f"({receipt}); the next bounded block is open. The result is EVIDENCE, not "
                "acceptance — check the cited lines, the actual diff, and any check output "
                "before accepting it or dispatching the next package, and cite this receipt "
                "in the routing audit."
            ),
        }
    }


def _ledger_reachable(timeout: float = 1.5) -> bool:
    if not DB_PATH.exists():
        return False
    try:
        conn = sqlite3.connect(str(DB_PATH), timeout=timeout)
        try:
            conn.execute("SELECT 1").fetchone()
        finally:
            conn.close()
        return True
    except Exception:  # noqa: BLE001
        return False


def _receipt_valid(
    request_id: str,
    caller_host: str = "",
    allow_same_vendor: bool = False,
) -> bool | None:
    """Return True/False for a reachable ledger, or None when validation itself
    is unavailable. Stop hooks must fail open for the None case."""
    try:
        import agent_broker_mcp  # local import: avoid import cost/side effects when unused
        result = agent_broker_mcp.request_status(request_id)
    except Exception:  # noqa: BLE001
        return None
    if not isinstance(result, dict) or not result.get("found"):
        return False
    if not result.get("answered"):
        return False
    if str(result.get("state") or "").strip().lower() != "completed":
        return False
    if result.get("model_attested") is not True:
        return False
    responder_model = str(result.get("responder_model") or "").strip().lower()
    if not responder_model.startswith(VALID_RESPONDER_PREFIXES):
        return False
    if "unverified" in responder_model:
        return False
    responder_vendor = responder_model.split(":", 1)[0]
    normalized_host = str(caller_host or "").strip().lower()
    if (
        normalized_host in {"codex", "claude"}
        and responder_vendor == normalized_host
        and not allow_same_vendor
    ):
        return False
    return True


def _native_receipt_valid(session_id: str, agent_id: str) -> bool:
    state = _read_state(session_id)
    agents = state.get("native_agents") or {}
    item = agents.get(agent_id)
    return bool(
        isinstance(item, dict)
        and (item.get("completed") is True or item.get("status") == "completed")
        and item.get("same_turn", True) is True
        and _normalized_agent_type(item.get("agent_type")) in NATIVE_CHEAP_AGENT_TYPES
    )


def _lookup_routing_audit_valid(
    last_message: str, session_id: str, caller_host: str = ""
) -> bool | None:
    """Validate explicit broker/native/per-package receipts in the final audit.

    Broker UUIDs are checked against the ledger. Native ids are checked against
    host lifecycle events captured for this session. A structured brain override
    is deliberately package-scoped; a bare global override is not a receipt.
    """
    section = ROUTING_AUDIT_SECTION_RE.search(last_message or "")
    if not section:
        return False
    body = section.group(1)
    direct_labour = DIRECT_BRAIN_LABOUR_RE.search(body)
    if not direct_labour:
        return False
    session_state = _read_state(session_id)
    observed_counts = (session_state.get("direct_labour_counts") or {})
    for category, raw_count in zip(
        DIRECT_BRAIN_LABOUR_CATEGORIES, direct_labour.groups()
    ):
        if int(raw_count) < int(observed_counts.get(category) or 0):
            return False
    package_count_match = AUDIT_PACKAGE_COUNT_RE.search(body)
    if not package_count_match:
        return False
    package_count = int(package_count_match.group(1))
    rows = []
    for line in body.splitlines():
        match = AUDIT_ROW_RE.match(line)
        if match:
            rows.append((match.group(1), match.group(2)))
    if package_count < 1 or len(rows) != package_count:
        return False
    for category, raw_count in zip(
        DIRECT_BRAIN_LABOUR_CATEGORIES, direct_labour.groups()
    ):
        if int(raw_count) > 0 and not any(
            re.search(
                rf"\bdirect\s*=\s*[^|\n]*\b{re.escape(category)}\b",
                row_body,
                re.IGNORECASE,
            )
            for _, row_body in rows
        ):
            return False
    seen_ids: set[str] = set()
    seen_override_ids: set[str] = set()
    for row_id, row_body in rows:
        normalized_row_id = row_id.lower()
        if normalized_row_id in seen_ids:
            return False
        seen_ids.add(normalized_row_id)
        broker_ids = BROKER_RECEIPT_RE.findall(row_body)
        native_ids = NATIVE_RECEIPT_RE.findall(row_body)
        overrides = STRUCTURED_OVERRIDE_RE.findall(row_body)
        if len(broker_ids) + len(native_ids) + len(overrides) != 1:
            return False
        if overrides and overrides[0][0].lower() != normalized_row_id:
            return False
        if overrides:
            override_id, override_reason = overrides[0]
            override_id = override_id.lower()
            seen_override_ids.add(override_id)
            registered = (session_state.get("brain_overrides") or {}).get(override_id)
            if registered and str(registered.get("reason") or "").lower() not in str(
                override_reason
            ).lower():
                return False
        if native_ids and not _native_receipt_valid(session_id, native_ids[0]):
            return False
        if broker_ids:
            broker_valid = _receipt_valid(
                broker_ids[0],
                caller_host,
                allow_same_vendor=bool(NATIVE_UNAVAILABLE_RE.search(row_body)),
            )
            if broker_valid is None:
                return None
            if not broker_valid:
                return False
    if not set((session_state.get("brain_overrides") or {}).keys()).issubset(
        seen_override_ids
    ):
        return False
    return True


AUDIT_MODE_ENV = "AGENT_BROKER_AUDIT_MODE"


def audit_mode() -> str:
    """`on-demand` (default) or `require`.

    The Stop gate used to demand that the model retype, in prose, a summary of work
    the hooks had already recorded. That was worth doing when the hooks saw only some
    tool calls and the model's declaration was the only record. It is not worth doing
    now: PreToolUse/PostToolUse intercept every call, so the append-only decision log
    is strictly MORE reliable than the model's account of itself -- prose can
    misreport, the log cannot. Requiring it bought nothing and cost a great deal:
    ~700-900 output tokens on every mutating turn, format-only rejections that
    discarded and regenerated whole messages, and an observer effect where a session
    had to spend a labour call reading its own gate state in order to describe it.

    So the default is now silent-but-recorded. Enforcement is untouched -- the
    allowance, the credit rules and the denials all still apply. Only the demand for
    a model-written summary is gone. Ask for it with `routing-report` and the backend
    renders it from the ledger, correctly and identically every time.

    `require` restores the old attestation behaviour for anyone who wants the model
    to sign its own work."""
    mode = str(os.environ.get(AUDIT_MODE_ENV, "on-demand")).strip().lower()
    return "require" if mode in {"require", "required", "strict", "always"} else "on-demand"


def stop(payload: dict) -> dict:
    sweep_stale()
    session_id = str(payload.get("session_id") or "").strip()
    if os.environ.get("AGENT_BROKER_CHILD") == "1":
        # WP-SB8D item 3: a Switchboard child never needs a flagship-consultation
        # receipt or a routing audit before it can finish -- that requirement is
        # recursive (it would demand the child itself spawn/consult another
        # agent, which the PreToolUse guard just denied). Never block a child.
        log_gate_decision(session_id, "Stop", "-", None, "child-no-block")
        return {}
    if not session_id:
        return {}
    if payload.get("stop_hook_active"):
        return {}
    state = _read_state(session_id)
    if state.get("decision_receipt_required") and not state.get("decision_receipts"):
        if _decision_already_blocked(session_id):
            return {}
        _mark_decision_blocked(session_id)
        log_gate_decision(
            session_id, "Stop", "-", None, "decision-block",
            extra={"mutated": bool(state.get("mutated")),
                   "source": state.get("decision_requirement_source")},
        )
        return {
            "decision": "block",
            "reason": (
                "This important diagnosis/architecture turn has no completed flagship decision "
                "receipt. Complete the required native Astra/Fable consultation and/or "
                "consult_decision flow, collect any async request_result, and then finish with "
                "the recorded handoff notices. The gate is read-only aware: no file mutation is "
                "required for this check."
            ),
        }
    if os.environ.get("AGENT_BROKER_PROJECT_NOTE_REMINDER") != "0":
        edits = state.get("project_edits")
        if isinstance(edits, dict):
            noted = state.get("project_noted")
            if not isinstance(noted, dict):
                noted = {}
            reminded = state.get("project_reminded")
            if not isinstance(reminded, dict):
                reminded = {}
            due = sorted(
                pid
                for pid, count in edits.items()
                if isinstance(count, int)
                and count > int(noted.get(pid, 0) or 0)
                and not reminded.get(pid)
            )
            if due:
                def mark_reminded(st: dict) -> None:
                    r = st.get("project_reminded")
                    if not isinstance(r, dict):
                        r = {}
                        st["project_reminded"] = r
                    for pid in due:
                        r[pid] = True

                _update_state(session_id, mark_reminded)
                log_gate_decision(
                    session_id,
                    "Stop",
                    "-",
                    None,
                    "project-note-reminder",
                    extra={"ids": due},
                )
                return {
                    "decision": "block",
                    "reason": (
                        f"Before finishing: you changed files in {', '.join(due)} this session. "
                        "So other sessions (Codex, Claude, Gemini) do not repeat or undo this work, "
                        "record what worked, what failed, or what was decided: "
                        "project_brief op=add project=<id> kind=worked|failed|decision|pitfall "
                        "text=<one sentence> evidence=<file:line, test or command>. "
                        "Record only facts you verified; notes stay pending until reviewed. "
                        "If nothing is worth recording, say so and finish."
                    ),
                }
    if not has_mutation(session_id):
        return {}
    if audit_mode() == "on-demand":
        # Recorded, not recited. Everything the audit would have said is already in
        # the decision log and the consultation ledger.
        log_gate_decision(session_id, "Stop", "-", None, "recorded", extra={"mutated": True})
        return {}
    last_message = str(payload.get("last_assistant_message") or "")
    if not ROUTING_AUDIT_SECTION_RE.search(last_message) and not _ledger_reachable():
        return {}
    audit_valid = _lookup_routing_audit_valid(
        last_message, session_id, str(payload.get("_switchboard_host") or "")
    )
    if audit_valid is None:
        return {}
    if audit_valid:
        return {}
    if already_blocked(session_id):
        return {}
    mark_blocked(session_id)
    return {
        "decision": "block",
        "reason": (
            "This turn mutated files/ran a mutating command without a verified routing audit. "
            "Include a 'Routing audit' section using broker:<uuid> for Switchboard work, "
            "native:<agent-id> for a completed managed native worker/explorer, or "
            "'override: brain - <WP-ID>: <specific reason>' for a package retained by the "
            "brain. Also include `direct-brain-labour: reads=N | searches=N | evidence=N | "
            "tests=N | docs=N | other=N`, counting planned and unplanned direct labour; map "
            "each nonzero category on a package row as `direct=reads,searches,...`. Reported "
            "counts cannot be lower than the host-observed pre-delegation floor. "
            "Bare/global overrides are invalid; then stop again."
        ),
    }


# --- hook merge (shared by setup.py install/uninstall) --------------------
def is_owned_hook_entry(entry: dict) -> bool:
    command = str((entry or {}).get("command") or "")
    args = (entry or {}).get("args") or []
    if not isinstance(args, list):
        args = []
    invocation = " ".join([command, *(str(arg) for arg in args)])
    return "agent-switchboard" in invocation and "routing-hook" in invocation


def merge_hook_entry(existing_hooks_for_event: list, our_command: str) -> list:
    """Return a new hooks-for-event list with exactly one owned entry (ours),
    all pre-existing non-owned entries preserved verbatim and in order."""
    kept = [h for h in (existing_hooks_for_event or []) if not is_owned_hook_entry(h)]
    kept.append({"type": "command", "command": our_command})
    return kept


def remove_owned_hook_entries(existing_hooks_for_event: list) -> list:
    return [h for h in (existing_hooks_for_event or []) if not is_owned_hook_entry(h)]


# --- CLI entry point --------------------------------------------------------
def main(argv: list[str]) -> int:
    if not argv:
        sys.stdout.write(json.dumps({}))
        return 0
    event = argv[0]
    if event == "code-graph-usage":
        return code_graph_usage_cli(argv[1:])
    if event == "routing-report":
        return routing_report_cli(argv[1:])
    if event == "routing-override":
        return routing_override_cli(argv[1:])
    try:
        raw = sys.stdin.read()
        payload = json.loads(raw) if raw.strip() else {}
    except Exception:  # noqa: BLE001
        payload = {}
    try:
        if len(argv) > 2 and str(argv[2]).strip().lower() in {"codex", "claude"}:
            payload["_switchboard_host"] = str(argv[2]).strip().lower()
        if event == "UserPromptSubmit":
            result = user_prompt_submit(payload)
        elif event == "PreToolUse":
            result = pre_tool_use(payload)
        elif event == "SubagentStart":
            result = subagent_start(payload)
        elif event == "SubagentStop":
            result = subagent_stop(payload)
        elif event == "PostToolUse":
            result = post_tool_use(payload)
        elif event == "Stop":
            result = stop(payload)
        else:
            result = {}
    except Exception:  # noqa: BLE001 - fail open, always emit valid JSON
        result = {}
    sys.stdout.write(json.dumps(result))
    return 0


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "code-graph-usage":
        sys.exit(code_graph_usage_cli(sys.argv[2:]))
    elif len(sys.argv) > 1 and sys.argv[1] == "routing-report":
        sys.exit(routing_report_cli(sys.argv[2:]))
    elif len(sys.argv) > 1 and sys.argv[1] == "routing-override":
        sys.exit(routing_override_cli(sys.argv[2:]))
    else:
        sys.exit(main(sys.argv[1:]))

