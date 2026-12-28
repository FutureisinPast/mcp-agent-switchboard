"""Owner settings storage, validation, and atomic persistence."""

from __future__ import annotations

import copy
import json
import os
import re
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from atomic_io import FileLock, atomic_write_text
from broker_layout import broker_home

SETTINGS_FILE = "settings/owner_settings.json"
HISTORY_FILE = "settings/history.jsonl"
LOCK_FILE = "settings/.owner_settings.lock"
LOCK_STALE_SECONDS = 30.0

VALID_HOSTS = frozenset({"claude", "codex", "gemini"})
VALID_AGENTS = frozenset({"antigravity", "native", "codex", "claude"})
VALID_ROLES = frozenset({"workhorse", "reader"})
VALID_ANTIGRAVITY_EFFORTS = frozenset({"low", "medium", "high", "xhigh", "max"})
VALID_CODEX_EFFORTS = frozenset({"minimal", "low", "medium", "high", "xhigh", "max"})
VALID_CLAUDE_EFFORTS = frozenset({"low", "medium", "high", "xhigh", "max"})
VALID_VENDOR_EFFORTS = VALID_CLAUDE_EFFORTS
_V1_ANTIGRAVITY_EFFORTS = frozenset({"low", "medium", "high", "xhigh"})
_AGENT_EFFORT_SETS = {
    "antigravity": VALID_ANTIGRAVITY_EFFORTS,
    "codex": VALID_CODEX_EFFORTS,
    "claude": VALID_CLAUDE_EFFORTS,
}
VALID_CODEX_MODELS = frozenset({"luna", "sol", "astra"})
VALID_CODEX_LABOUR_MODELS = VALID_CODEX_MODELS
VALID_CLAUDE_LABOUR_MODELS = frozenset({"haiku", "sonnet", "opus", "fable"})
VALID_NATIVE_MODELS = frozenset({"reader", "workhorse"})
VALID_NATIVE_CLAUDE_MODELS = frozenset({"reader", "workhorse", "opus", "fable"})
VALID_CROSS_VENDOR_POLICIES = frozenset({"cheap_read", "balanced"})
VALID_REVIEW_MODELS = frozenset({"neon", "hydrogen", "native"})
VALID_REVIEW_EFFORTS = frozenset({"high", "xhigh"})
VALID_EVALUATORS = frozenset({"auto", "neon", "carbon", "off"})
VALID_EVALUATOR_AGENTS = frozenset({"auto", "off", "antigravity", "codex", "claude"})
VALID_EVALUATOR_ANTIGRAVITY_MODELS = frozenset({"neon", "carbon"})
VALID_EVALUATOR_EFFORTS = VALID_ANTIGRAVITY_EFFORTS
VALID_EVALUATOR_CLAUDE_MODELS = frozenset({"sonnet", "opus"})
VALID_VERDICT_AGENTS = frozenset({"codex", "claude"})
VALID_VERDICT_CODEX_MODELS = VALID_CODEX_MODELS
VALID_VERDICT_CLAUDE_MODELS = frozenset({"opus", "fable"})
VALID_COMPLEXITIES = ("bounded", "architecture", "critical")
VALID_FABLE_MODES = frozenset({"on_request", "never", "ask"})
VALID_EXPENSIVE_MODELS = frozenset({"neon", "carbon"})
VALID_SECTION_MODES = frozenset({"split", "all"})
ASK_ALL_MAX_MODELS = 3

_DEFAULT_VERDICT_EFFORT = {
    "bounded": "high",
    "architecture": "xhigh",
    "critical": "max",
}

_V1_POLICY_MAP = {
    ("codex", "cheap_read"): ("luna", "low"),
    ("codex", "balanced"): ("sol", "medium"),
    ("claude", "cheap_read"): ("haiku", "low"),
    ("claude", "balanced"): ("sonnet", "medium"),
}

_V1_EVALUATOR_SLOTS: dict[str, dict[str, Any]] = {
    "auto": {"id": "auto", "agent": "auto", "percent": 100},
    "off": {"id": "off", "agent": "off", "percent": 100},
    "neon": {
        "id": "neon",
        "agent": "antigravity",
        "model": "neon",
        "effort": "xhigh",
        "percent": 100,
    },
    "carbon": {
        "id": "carbon",
        "agent": "antigravity",
        "model": "carbon",
        "effort": "high",
        "percent": 100,
    },
}

SLOT_ID_RE = re.compile(r"[a-z0-9][a-z0-9-]{0,31}")
MODEL_RE = re.compile(r"[A-Za-z0-9._ ()-]{1,80}")
CLAUDE_VERSION_RE = re.compile(
    r"claude-(haiku|sonnet|opus|fable)-[0-9]{1,2}(?:-[0-9]{1,2})?(?:-[0-9]{8})?"
)
_ANTIGRAVITY_EVALUATOR_VERSION_RE = re.compile(
    r"gemini-[0-9]+(?:\.[0-9]+)*-(?:neon|carbon)"
)
_CODEX_FAMILY_WORD_RE = re.compile(r"[a-z]{3,30}")
_CODEX_RESERVED_WORDS = frozenset(
    {
        "auto",
        "off",
        "native",
        "reader",
        "workhorse",
        "newest",
        "latest",
        "claude",
        "codex",
        "gpt",
        "gemini",
        "antigravity",
        "opus",
        "sonnet",
        "haiku",
        "fable",
        "neon",
        "carbon",
        "hydrogen",
        "argon",
        "flash",
        "pro",
        "bad",
        "unknown",
        "bogus",
        "invalid",
        "none",
    }
)
_PINNABLE_AGENTS = frozenset({"codex", "claude", "antigravity"})
_UNPINNABLE_AGENTS = frozenset({"native", "auto", "off"})

_CACHE_LOCK = threading.Lock()
_CACHE: dict[str, tuple[tuple[int, int], dict[str, Any]]] = {}


class SettingsError(Exception):
    """Raised when owner settings fail validation or strict loading."""

    def __init__(self, errors: list[str] | str) -> None:
        if isinstance(errors, str):
            self.errors = [errors]
        else:
            self.errors = list(errors)
        super().__init__("; ".join(self.errors))


class SettingsConflict(Exception):
    """Raised when saving settings with a stale expected_revision."""

    def __init__(self, expected_revision: int, actual_revision: int) -> None:
        self.expected_revision = expected_revision
        self.actual_revision = actual_revision
        super().__init__(
            f"settings revision conflict: expected {expected_revision}, actual {actual_revision}"
        )


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _resolve_home(home: str | Path | None) -> Path:
    if home is None:
        return broker_home()
    return Path(home)


def _cache_key(path: Path) -> str:
    return os.path.abspath(str(path))


def clear_cache() -> None:
    """Clear the in-memory settings cache (primarily for tests)."""
    with _CACHE_LOCK:
        _CACHE.clear()


def _is_valid_codex_model(model: Any) -> bool:
    if not isinstance(model, str):
        return False
    if model in VALID_CODEX_MODELS:
        return True
    if model.lower().startswith("gpt-") and bool(MODEL_RE.fullmatch(model)):
        return True
    return model not in _CODEX_RESERVED_WORDS and bool(
        _CODEX_FAMILY_WORD_RE.fullmatch(model)
    )


def _claude_model_family(model: Any) -> str | None:
    if not isinstance(model, str):
        return None
    if model in VALID_CLAUDE_LABOUR_MODELS:
        return model
    match = CLAUDE_VERSION_RE.fullmatch(model)
    return match.group(1) if match else None


def _is_valid_claude_model(model: Any, allowed: frozenset[str]) -> bool:
    family = _claude_model_family(model)
    return family is not None and family in allowed


def _is_valid_antigravity_evaluator_model(model: Any) -> bool:
    if not isinstance(model, str):
        return False
    return model in VALID_EVALUATOR_ANTIGRAVITY_MODELS or bool(
        _ANTIGRAVITY_EVALUATOR_VERSION_RE.fullmatch(model)
    )


def slot_role(slot: dict[str, Any]) -> str:
    """Return the effective role ('workhorse' or 'reader') for a slot."""
    if not isinstance(slot, dict):
        return ""
    agent = slot.get("agent")
    if agent == "native":
        model = slot.get("model")
        if isinstance(model, str) and model:
            low = model.strip().lower()
            if low == "reader":
                return "reader"
            if low in ("workhorse", "opus", "fable"):
                return "workhorse"
        role = slot.get("role")
        return str(role) if isinstance(role, str) else ""
    if agent in ("codex", "claude"):
        model = slot.get("model")
        if isinstance(model, str) and model:
            low = model.lower()
            if agent == "codex":
                if any(tok in low for tok in ("luna", "mini", "nano")):
                    return "reader"
                return "workhorse"
            if _claude_model_family(model) == "haiku":
                return "reader"
            return "workhorse"
        policy = slot.get("policy")
        if policy == "cheap_read":
            return "reader"
        if policy == "balanced":
            return "workhorse"
    role = slot.get("role")
    return str(role) if isinstance(role, str) else ""


def lane_slots(
    settings: dict[str, Any] | None,
    lane: str,
    host: str,
) -> list[dict[str, Any]]:
    """Return the slot list for lane ('labour' or 'review') and host, or []."""
    if not isinstance(settings, dict) or host not in VALID_HOSTS:
        return []
    if lane == "labour":
        section = settings.get("labour_mix")
    elif lane == "review":
        section = settings.get("review_mix")
    else:
        return []
    if not isinstance(section, dict):
        return []
    hosts = section.get("hosts")
    if not isinstance(hosts, dict):
        return []
    slots = hosts.get(host)
    return list(slots) if isinstance(slots, list) else []


def decision_slots(
    settings: dict[str, Any] | None,
    complexity: str,
    stage: str,
) -> list[dict[str, Any]]:
    """Return the decision slot list for complexity and stage ('evaluator'|'verdict'), or []."""
    if not isinstance(settings, dict) or complexity not in VALID_COMPLEXITIES:
        return []
    stage_key = {"evaluator": "evaluators", "verdict": "verdicts"}.get(stage)
    if stage_key is None:
        return []
    decision = settings.get("decision")
    if not isinstance(decision, dict):
        return []
    tier = decision.get(complexity)
    if not isinstance(tier, dict):
        return []
    slots = tier.get(stage_key)
    return list(slots) if isinstance(slots, list) else []


def review_mode(settings: dict[str, Any] | None, host: str) -> str:
    """Return the review mode ('split' or 'all') for host, defaulting to 'split'."""
    if not isinstance(settings, dict) or not isinstance(host, str) or host not in VALID_HOSTS:
        return "split"
    review_mix = settings.get("review_mix")
    if not isinstance(review_mix, dict):
        return "split"
    modes = review_mix.get("modes")
    if not isinstance(modes, dict):
        return "split"
    mode = modes.get(host)
    if isinstance(mode, str) and mode in VALID_SECTION_MODES:
        return mode
    return "split"


def decision_evaluator_mode(settings: dict[str, Any] | None, complexity: str) -> str:
    """Return the decision evaluator mode ('split' or 'all') for complexity, defaulting to 'split'."""
    if (
        not isinstance(settings, dict)
        or not isinstance(complexity, str)
        or complexity not in VALID_COMPLEXITIES
    ):
        return "split"
    decision = settings.get("decision")
    if not isinstance(decision, dict):
        return "split"
    tier = decision.get(complexity)
    if not isinstance(tier, dict):
        return "split"
    mode = tier.get("evaluator_mode")
    if isinstance(mode, str) and mode in VALID_SECTION_MODES:
        return mode
    return "split"


def default_settings() -> dict[str, Any]:
    """Return a fresh copy of the default schema-2 owner settings."""
    default_host_slots = [
        {
            "id": "hydrogen",
            "agent": "antigravity",
            "model": "hydrogen",
            "effort": "high",
            "role": "workhorse",
            "percent": 70,
        },
        {
            "id": "native-workhorse",
            "agent": "native",
            "role": "workhorse",
            "percent": 10,
        },
        {
            "id": "native-reader",
            "agent": "native",
            "role": "reader",
            "percent": 20,
        },
    ]
    default_review_slot = [
        {
            "id": "neon",
            "agent": "antigravity",
            "model": "neon",
            "effort": "xhigh",
            "percent": 100,
        }
    ]
    default_evaluator_slot = [
        {
            "id": "auto",
            "agent": "auto",
            "percent": 100,
        }
    ]
    return {
        "schema": 2,
        "revision": 0,
        "labour_mix": {
            "enabled": True,
            "hosts": {
                "claude": copy.deepcopy(default_host_slots),
                "codex": copy.deepcopy(default_host_slots),
                "gemini": [
                    {
                        "id": "hydrogen",
                        "agent": "antigravity",
                        "model": "hydrogen",
                        "effort": "high",
                        "role": "workhorse",
                        "percent": 100,
                    }
                ],
            },
        },
        "review_mix": {
            "hosts": {
                host: copy.deepcopy(default_review_slot)
                for host in ("claude", "codex", "gemini")
            },
        },
        "decision": {
            **{
                complexity: {
                    "evaluators": copy.deepcopy(default_evaluator_slot),
                    "verdicts": [
                        {
                            "id": "astra",
                            "agent": "codex",
                            "model": "astra",
                            "effort": _DEFAULT_VERDICT_EFFORT[complexity],
                            "percent": 100,
                        }
                    ],
                }
                for complexity in VALID_COMPLEXITIES
            },
            "fable": "on_request",
        },
        "expensive_models": {
            "neon": {"allowed": True, "weekly_cap": None},
            "carbon": {"allowed": True, "weekly_cap": None},
        },
    }


def validate(settings: Any) -> list[str]:
    """Validate schema-2 owner settings and return a list of plain error strings."""
    if not isinstance(settings, dict):
        return ["settings must be an object"]

    errors: list[str] = []

    schema = settings.get("schema")
    if not _is_int(schema) or schema != 2:
        errors.append("schema must be 2")

    if "revision" in settings:
        revision = settings["revision"]
        if not _is_int(revision) or revision < 0:
            errors.append("revision must be a non-negative integer")

    if "updated_at" in settings and not isinstance(settings["updated_at"], str):
        errors.append("updated_at must be a string")

    _validate_labour_mix(settings.get("labour_mix"), errors)
    _validate_review_mix(settings.get("review_mix"), errors)
    _validate_decision(settings.get("decision"), errors)
    _validate_expensive_models(settings.get("expensive_models"), errors)

    return errors


def validate_v1(settings: Any) -> list[str]:
    """Validate legacy schema-1 owner settings and return a list of plain error strings."""
    if not isinstance(settings, dict):
        return ["settings must be an object"]

    errors: list[str] = []

    schema = settings.get("schema")
    if not _is_int(schema) or schema != 1:
        errors.append("schema must be 1")

    _validate_labour_mix_v1(settings.get("labour_mix"), errors)
    _validate_review_v1(settings.get("review"), errors)
    _validate_decision_v1(settings.get("decision"), errors)
    _validate_expensive_models(settings.get("expensive_models"), errors)

    return errors


def migrate(settings: dict[str, Any]) -> dict[str, Any]:
    """Purely migrate a valid schema-1 settings dict to schema 2."""
    errors = validate_v1(settings)
    if errors:
        raise SettingsError(errors)

    src_labour = settings["labour_mix"]
    migrated_hosts: dict[str, list[dict[str, Any]]] = {}
    for host, slots in src_labour["hosts"].items():
        migrated_slots: list[dict[str, Any]] = []
        for slot in slots:
            new_slot = copy.deepcopy(slot)
            agent = new_slot.get("agent")
            if agent in ("codex", "claude"):
                policy = new_slot.pop("policy", None)
                model, effort = _V1_POLICY_MAP[(agent, policy)]
                new_slot["model"] = model
                new_slot["effort"] = effort
            migrated_slots.append(new_slot)
        migrated_hosts[host] = migrated_slots

    src_review = settings["review"]
    r_model = src_review["model"]
    r_effort = src_review["effort"]
    review_hosts: dict[str, list[dict[str, Any]]] = {}
    for host in ("claude", "codex", "gemini"):
        if r_model == "native" and host != "gemini":
            review_hosts[host] = [
                {
                    "id": "native-workhorse",
                    "agent": "native",
                    "role": "workhorse",
                    "percent": 100,
                }
            ]
        else:
            ag_model = "neon" if r_model == "neon" else "hydrogen"
            review_hosts[host] = [
                {
                    "id": ag_model,
                    "agent": "antigravity",
                    "model": ag_model,
                    "effort": r_effort,
                    "percent": 100,
                }
            ]

    src_decision = settings["decision"]
    decision_out: dict[str, Any] = {}
    for complexity in VALID_COMPLEXITIES:
        eval_choice = (
            src_decision["bounded_evaluator"]
            if complexity == "bounded"
            else src_decision["architecture_evaluator"]
        )
        decision_out[complexity] = {
            "evaluators": [copy.deepcopy(_V1_EVALUATOR_SLOTS[eval_choice])],
            "verdicts": [
                {
                    "id": "astra",
                    "agent": "codex",
                    "model": "astra",
                    "effort": _DEFAULT_VERDICT_EFFORT[complexity],
                    "percent": 100,
                }
            ],
        }
    decision_out["fable"] = src_decision["fable"]

    migrated: dict[str, Any] = {
        "schema": 2,
        "revision": settings.get("revision", 0),
    }
    if "updated_at" in settings:
        migrated["updated_at"] = settings["updated_at"]
    migrated["labour_mix"] = {
        "enabled": src_labour["enabled"],
        "hosts": migrated_hosts,
    }
    migrated["review_mix"] = {"hosts": review_hosts}
    migrated["decision"] = decision_out
    migrated["expensive_models"] = copy.deepcopy(settings["expensive_models"])
    return migrated


def _slot_model_key(slot: dict[str, Any]) -> tuple[str, str] | None:
    agent = slot.get("agent")
    if not isinstance(agent, str):
        return None
    if agent in ("auto", "off"):
        return (agent, "")
    if agent == "native":
        model_or_role = slot.get("model")
        if model_or_role is None:
            model_or_role = slot.get("role")
        if not isinstance(model_or_role, str) or not model_or_role.strip():
            return None
        return ("native", model_or_role.strip().lower())
    model = slot.get("model")
    if not isinstance(model, str) or not model.strip():
        return None
    return (agent, model.strip().lower())


def _validate_slot_list(
    context: str,
    slots: list[Any],
    slot_validator: Callable[[dict[str, Any], str, list[str]], None],
    errors: list[str],
    *,
    require_non_empty: bool = False,
    mode: str = "split",
) -> None:
    all_mode = mode == "all"
    if (require_non_empty or all_mode) and not slots:
        errors.append(f"{context}: must not be empty")
        return

    if all_mode and len(slots) > ASK_ALL_MAX_MODELS:
        errors.append(f"{context}: Ask all allows at most {ASK_ALL_MAX_MODELS} models")

    seen_ids: set[str] = set()
    seen_models: set[tuple[str, str]] = set()
    reported_dup_models: set[tuple[str, str]] = set()
    total_percent = 0
    percent_ok = True

    for idx, slot in enumerate(slots):
        if not isinstance(slot, dict):
            errors.append(f"{context}[{idx}]: slot must be an object")
            percent_ok = False
            continue

        slot_id = slot.get("id")
        if not isinstance(slot_id, str) or not SLOT_ID_RE.fullmatch(slot_id):
            errors.append(f"{context}[{idx}]: invalid slot id '{slot_id}'")
            label = f"{context}[{idx}]"
        else:
            label = f"{context}.{slot_id}"
            if slot_id in seen_ids:
                errors.append(f"{context}: duplicate slot id '{slot_id}'")
            else:
                seen_ids.add(slot_id)

        slot_validator(slot, label, errors)

        if all_mode:
            model_key = _slot_model_key(slot)
            if model_key is not None:
                if model_key in seen_models:
                    if model_key not in reported_dup_models:
                        errors.append(f"{context}: Ask all lists each model once")
                        reported_dup_models.add(model_key)
                else:
                    seen_models.add(model_key)

        percent = slot.get("percent")
        if all_mode:
            if percent is not None and (not _is_int(percent) or percent < 0 or percent > 100):
                errors.append(f"{label}: percent must be an integer 0-100")
        else:
            if not _is_int(percent) or percent < 0 or percent > 100:
                errors.append(f"{label}: percent must be an integer 0-100")
                percent_ok = False
            else:
                total_percent += percent

    if not all_mode and slots and percent_ok and total_percent != 100:
        errors.append(f"{context}: percentages total {total_percent}, must be 100")


def _validate_hosts_mapping(
    section_name: str,
    lane_prefix: str,
    hosts: Any,
    slot_validator_factory: Callable[[str], Callable[[dict[str, Any], str, list[str]], None]],
    errors: list[str],
    *,
    modes_by_host: dict[str, str] | None = None,
) -> None:
    if not isinstance(hosts, dict):
        errors.append(f"{section_name}.hosts must be an object")
        return

    for host, slots in hosts.items():
        if host not in VALID_HOSTS:
            errors.append(f"unknown host '{host}' (must be claude, codex, or gemini)")
            continue
        context = f"{lane_prefix} {host}".strip()
        if not isinstance(slots, list):
            errors.append(f"{context}: slots must be a list")
            continue
        _validate_slot_list(
            context,
            slots,
            slot_validator_factory(host),
            errors,
            mode=(modes_by_host or {}).get(host, "split"),
        )

    for host, host_mode in (modes_by_host or {}).items():
        if host_mode == "all" and host not in hosts:
            context = f"{lane_prefix} {host}".strip()
            errors.append(f"{context}: must not be empty")


def _validate_labour_mix(labour_mix: Any, errors: list[str]) -> None:
    if not isinstance(labour_mix, dict):
        errors.append("labour_mix must be an object")
        return
    if not isinstance(labour_mix.get("enabled"), bool):
        errors.append("labour_mix.enabled must be a boolean")
    _validate_hosts_mapping(
        "labour_mix",
        "labour",
        labour_mix.get("hosts"),
        lambda host: lambda slot, label, errs: _validate_mix_slot(
            slot, host, label, errs, is_review=False
        ),
        errors,
    )


def _validate_review_mix(review_mix: Any, errors: list[str]) -> None:
    if not isinstance(review_mix, dict):
        errors.append("review_mix must be an object")
        return
    modes_by_host: dict[str, str] = {}
    if "modes" in review_mix:
        modes = review_mix["modes"]
        if not isinstance(modes, dict):
            errors.append("review_mix.modes must be an object")
        else:
            for host, mode in modes.items():
                if not isinstance(host, str) or host not in VALID_HOSTS:
                    errors.append(
                        f"review_mix.modes: unknown host '{host}' (must be claude, codex, or gemini)"
                    )
                    continue
                if not isinstance(mode, str) or mode not in VALID_SECTION_MODES:
                    errors.append(f"review_mix.modes.{host} must be 'split' or 'all'")
                    continue
                modes_by_host[host] = mode
    _validate_hosts_mapping(
        "review_mix",
        "review",
        review_mix.get("hosts"),
        lambda host: lambda slot, label, errs: _validate_mix_slot(
            slot, host, label, errs, is_review=True
        ),
        errors,
        modes_by_host=modes_by_host,
    )


def _validate_slot_effort(
    slot: dict[str, Any],
    agent: str,
    label: str,
    errors: list[str],
    *,
    role_label: str = "",
) -> None:
    effort = slot.get("effort")
    if effort is None:
        return
    allowed = _AGENT_EFFORT_SETS.get(agent, VALID_VENDOR_EFFORTS)
    if not isinstance(effort, str) or effort not in allowed:
        kind = f"{agent} {role_label}".strip()
        errors.append(f"{label}: invalid {kind} effort '{effort}'")


def _validate_slot_pinned_over(
    slot: dict[str, Any],
    agent: str,
    label: str,
    errors: list[str],
) -> None:
    if "pinned_over" not in slot:
        return
    if agent in _UNPINNABLE_AGENTS:
        errors.append(f"{label}: pinned_over is not allowed for {agent}")
        return
    if agent in _PINNABLE_AGENTS:
        pinned_over = slot["pinned_over"]
        if not isinstance(pinned_over, str) or not MODEL_RE.fullmatch(pinned_over):
            errors.append(f"{label}: invalid pinned_over")


def _validate_mix_slot(
    slot: dict[str, Any],
    host: str,
    label: str,
    errors: list[str],
    *,
    is_review: bool,
) -> None:
    agent = slot.get("agent")
    if not isinstance(agent, str) or agent not in VALID_AGENTS:
        errors.append(f"{label}: invalid agent '{agent}'")
        return

    _validate_slot_pinned_over(slot, agent, label, errors)

    if agent == "antigravity":
        model = slot.get("model")
        if not isinstance(model, str) or not MODEL_RE.fullmatch(model):
            errors.append(f"{label}: invalid antigravity model '{model}'")
        else:
            low = model.lower()
            forbidden = ("carbon", "astra") if is_review else ("carbon", "neon", "astra")
            if any(word in low for word in forbidden):
                lane = "review" if is_review else "labour"
                errors.append(
                    f"{label}: antigravity {lane} model '{model}' is not allowed"
                )
        _validate_slot_effort(slot, "antigravity", label, errors)
        role = slot.get("role")
        if is_review:
            if role is not None and (not isinstance(role, str) or role not in VALID_ROLES):
                errors.append(f"{label}: invalid antigravity role '{role}'")
        elif not isinstance(role, str) or role not in VALID_ROLES:
            errors.append(f"{label}: invalid antigravity role '{role}'")
        return

    if agent == "native":
        if host == "gemini":
            errors.append(f"{label}: native slots are not allowed for gemini")
        model = slot.get("model")
        role = slot.get("role")
        if model is not None:
            allowed_models = (
                VALID_NATIVE_CLAUDE_MODELS if host == "claude" else VALID_NATIVE_MODELS
            )
            if not isinstance(model, str) or model not in allowed_models:
                errors.append(f"{label}: invalid native model '{model}'")
            if role is not None and (not isinstance(role, str) or role not in VALID_ROLES):
                errors.append(f"{label}: invalid native role '{role}'")
        elif not isinstance(role, str) or role not in VALID_ROLES:
            errors.append(f"{label}: invalid native role '{role}'")
        _validate_slot_effort(
            slot, "claude" if host == "claude" else "codex", label, errors, role_label="native"
        )
        return

    if "policy" in slot:
        errors.append(f"{label}: policy is not allowed in schema 2")

    model = slot.get("model")
    if agent == "codex":
        if not _is_valid_codex_model(model):
            errors.append(f"{label}: invalid codex model '{model}'")
    elif not _is_valid_claude_model(model, VALID_CLAUDE_LABOUR_MODELS):
        errors.append(f"{label}: invalid claude model '{model}'")

    _validate_slot_effort(slot, agent, label, errors)


def _validate_decision(decision: Any, errors: list[str]) -> None:
    if not isinstance(decision, dict):
        errors.append("decision must be an object")
        return

    for complexity in VALID_COMPLEXITIES:
        tier = decision.get(complexity)
        if not isinstance(tier, dict):
            errors.append(f"decision.{complexity} must be an object")
            continue

        ev_mode = "split"
        if "evaluator_mode" in tier:
            raw_mode = tier["evaluator_mode"]
            if not isinstance(raw_mode, str) or raw_mode not in VALID_SECTION_MODES:
                errors.append(
                    f"decision.{complexity}.evaluator_mode must be 'split' or 'all'"
                )
            else:
                ev_mode = raw_mode

        evaluators = tier.get("evaluators")
        if not isinstance(evaluators, list):
            errors.append(f"decision.{complexity}.evaluators must be a list")
        else:
            _validate_slot_list(
                f"decision {complexity} evaluators",
                evaluators,
                _validate_evaluator_slot,
                errors,
                require_non_empty=True,
                mode=ev_mode,
            )

        verdicts = tier.get("verdicts")
        if not isinstance(verdicts, list):
            errors.append(f"decision.{complexity}.verdicts must be a list")
        else:
            _validate_slot_list(
                f"decision {complexity} verdicts",
                verdicts,
                _validate_verdict_slot,
                errors,
                require_non_empty=True,
            )

    fable = decision.get("fable")
    if not isinstance(fable, str) or fable not in VALID_FABLE_MODES:
        errors.append("decision.fable must be ask, on_request or never")


def _validate_evaluator_slot(
    slot: dict[str, Any], label: str, errors: list[str]
) -> None:
    agent = slot.get("agent")
    if not isinstance(agent, str) or agent not in VALID_EVALUATOR_AGENTS:
        errors.append(f"{label}: invalid evaluator agent '{agent}'")
        return

    _validate_slot_pinned_over(slot, agent, label, errors)

    if agent in ("auto", "off"):
        if "model" in slot and slot["model"] is not None:
            errors.append(f"{label}: {agent} slot must not specify a model")
        return

    if agent == "antigravity":
        model = slot.get("model")
        if not _is_valid_antigravity_evaluator_model(model):
            errors.append(f"{label}: invalid antigravity evaluator model '{model}'")
        _validate_slot_effort(slot, "antigravity", label, errors, role_label="evaluator")
        return

    model = slot.get("model")
    if agent == "codex":
        if not _is_valid_codex_model(model):
            errors.append(f"{label}: invalid codex evaluator model '{model}'")
    elif not _is_valid_claude_model(model, VALID_EVALUATOR_CLAUDE_MODELS):
        errors.append(f"{label}: invalid claude evaluator model '{model}'")

    _validate_slot_effort(slot, agent, label, errors, role_label="evaluator")


def _validate_verdict_slot(
    slot: dict[str, Any], label: str, errors: list[str]
) -> None:
    agent = slot.get("agent")
    if agent in ("auto", "off"):
        errors.append(f"{label}: {agent} is not allowed for verdicts")
        return
    if not isinstance(agent, str) or agent not in VALID_VERDICT_AGENTS:
        errors.append(f"{label}: invalid verdict agent '{agent}'")
        return

    _validate_slot_pinned_over(slot, agent, label, errors)

    model = slot.get("model")
    if agent == "codex":
        if not _is_valid_codex_model(model):
            errors.append(f"{label}: invalid codex verdict model '{model}'")
    elif not _is_valid_claude_model(model, VALID_VERDICT_CLAUDE_MODELS):
        errors.append(f"{label}: invalid claude verdict model '{model}'")

    _validate_slot_effort(slot, agent, label, errors, role_label="verdict")


def _validate_labour_mix_v1(labour_mix: Any, errors: list[str]) -> None:
    if not isinstance(labour_mix, dict):
        errors.append("labour_mix must be an object")
        return
    if not isinstance(labour_mix.get("enabled"), bool):
        errors.append("labour_mix.enabled must be a boolean")
    _validate_hosts_mapping(
        "labour_mix",
        "",
        labour_mix.get("hosts"),
        lambda host: lambda slot, label, errs: _validate_host_slot_v1(slot, host, label, errs),
        errors,
    )


def _validate_host_slot_v1(
    slot: dict[str, Any], host: str, label: str, errors: list[str]
) -> None:
    agent = slot.get("agent")
    if not isinstance(agent, str) or agent not in VALID_AGENTS:
        errors.append(f"{label}: invalid agent '{agent}'")
    elif agent == "antigravity":
        model = slot.get("model")
        if not isinstance(model, str) or not MODEL_RE.fullmatch(model):
            errors.append(f"{label}: invalid antigravity model '{model}'")
        effort = slot.get("effort")
        if not isinstance(effort, str) or effort not in _V1_ANTIGRAVITY_EFFORTS:
            errors.append(f"{label}: invalid antigravity effort '{effort}'")
        role = slot.get("role")
        if not isinstance(role, str) or role not in VALID_ROLES:
            errors.append(f"{label}: invalid antigravity role '{role}'")
    elif agent == "native":
        if host == "gemini":
            errors.append(f"{label}: native slots are not allowed for gemini")
        role = slot.get("role")
        if not isinstance(role, str) or role not in VALID_ROLES:
            errors.append(f"{label}: invalid native role '{role}'")
    elif agent in ("codex", "claude"):
        if agent == host:
            errors.append(f"{label}: {agent} slot must not name the host's own vendor")
        policy = slot.get("policy")
        if not isinstance(policy, str) or policy not in VALID_CROSS_VENDOR_POLICIES:
            errors.append(f"{label}: invalid policy '{policy}'")


def _validate_review_v1(review: Any, errors: list[str]) -> None:
    if not isinstance(review, dict):
        errors.append("review must be an object")
        return
    model = review.get("model")
    if not isinstance(model, str) or model not in VALID_REVIEW_MODELS:
        errors.append("review.model must be one of neon, hydrogen, native")
    effort = review.get("effort")
    if not isinstance(effort, str) or effort not in VALID_REVIEW_EFFORTS:
        errors.append("review.effort must be high or xhigh")


def _validate_decision_v1(decision: Any, errors: list[str]) -> None:
    if not isinstance(decision, dict):
        errors.append("decision must be an object")
        return
    be = decision.get("bounded_evaluator")
    if not isinstance(be, str) or be not in VALID_EVALUATORS:
        errors.append("decision.bounded_evaluator must be one of auto, neon, carbon, off")
    ae = decision.get("architecture_evaluator")
    if not isinstance(ae, str) or ae not in VALID_EVALUATORS:
        errors.append(
            "decision.architecture_evaluator must be one of auto, neon, carbon, off"
        )
    fable = decision.get("fable")
    if not isinstance(fable, str) or fable not in VALID_FABLE_MODES:
        errors.append("decision.fable must be ask, on_request or never")


def _validate_expensive_models(expensive_models: Any, errors: list[str]) -> None:
    if not isinstance(expensive_models, dict):
        errors.append("expensive_models must be an object")
        return

    for model in ("neon", "carbon"):
        entry = expensive_models.get(model)
        if not isinstance(entry, dict):
            errors.append(f"expensive_models.{model} must be an object")
            continue
        if not isinstance(entry.get("allowed"), bool):
            errors.append(f"expensive_models.{model}.allowed must be a boolean")
        cap = entry.get("weekly_cap")
        if cap is not None and (not _is_int(cap) or cap < 0 or cap > 10000):
            errors.append(
                f"expensive_models.{model}.weekly_cap must be null or integer 0-10000"
            )

    for model in expensive_models:
        if model not in VALID_EXPENSIVE_MODELS:
            errors.append(f"expensive_models: unknown model '{model}'")


def load(home: str | Path | None = None, strict: bool = False) -> dict[str, Any] | None:
    """Load owner settings (migrating schema 1 in memory), caching by (st_mtime_ns, st_size)."""
    path = _resolve_home(home) / SETTINGS_FILE
    key = _cache_key(path)

    try:
        st = path.stat()
    except FileNotFoundError:
        with _CACHE_LOCK:
            _CACHE.pop(key, None)
        return None
    except OSError as exc:
        if strict:
            raise SettingsError([f"cannot read settings: {exc}"]) from exc
        return None

    sig = (st.st_mtime_ns, st.st_size)
    with _CACHE_LOCK:
        cached = _CACHE.get(key)
        if cached is not None and cached[0] == sig:
            return cached[1]

    try:
        raw = path.read_text(encoding="utf-8")
        data = json.loads(raw)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        if strict:
            raise SettingsError([f"invalid settings JSON: {exc}"]) from exc
        return None

    if isinstance(data, dict) and _is_int(data.get("schema")) and data.get("schema") == 1:
        errors = validate_v1(data)
        if errors:
            if strict:
                raise SettingsError(errors)
            return None
        result = migrate(data)
    else:
        errors = validate(data)
        if errors:
            if strict:
                raise SettingsError(errors)
            return None
        result = data

    with _CACHE_LOCK:
        _CACHE[key] = (sig, result)
    return result


def save(
    home: str | Path | None,
    settings: dict[str, Any],
    expected_revision: int,
) -> dict[str, Any]:
    """Validate schema-2 settings and atomically persist with optimistic revision locking."""
    if os.environ.get("AGENT_BROKER_CHILD") == "1":
        raise PermissionError("AGENT_BROKER_CHILD cannot modify owner settings")

    candidate = copy.deepcopy(settings)
    errors = validate(candidate)
    if errors:
        raise SettingsError(errors)

    base = _resolve_home(home)
    settings_path = base / SETTINGS_FILE
    history_path = base / HISTORY_FILE
    lock_path = base / LOCK_FILE
    settings_path.parent.mkdir(parents=True, exist_ok=True)

    with FileLock(lock_path, stale_seconds=LOCK_STALE_SECONDS):
        stored_revision = _read_stored_revision(settings_path)
        if stored_revision != expected_revision:
            raise SettingsConflict(expected_revision, stored_revision)

        now_iso = datetime.now(timezone.utc).isoformat()
        candidate["revision"] = stored_revision + 1
        candidate["updated_at"] = now_iso

        atomic_write_text(settings_path, json.dumps(candidate, indent=2) + "\n")
        with _CACHE_LOCK:
            _CACHE.pop(_cache_key(settings_path), None)

        history_entry = {
            "revision": candidate["revision"],
            "time": now_iso,
            "settings": candidate,
        }
        with open(history_path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(history_entry, separators=(",", ":")) + "\n")

    return candidate


def _read_stored_revision(settings_path: Path) -> int:
    try:
        raw = settings_path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return 0
    data = json.loads(raw)
    if not isinstance(data, dict):
        return 0
    rev = data.get("revision", 0)
    return rev if _is_int(rev) else 0
