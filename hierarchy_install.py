"""Installer-managed cross-vendor brain/worker hierarchy.

This module owns only marked instruction blocks, dedicated role files, and
owned hook entries. It never writes a main-thread model or effort setting.
"""
from __future__ import annotations

import copy
import hashlib
import json
import os
import re
import shlex
import subprocess
import tempfile
try:
    import tomllib
except ModuleNotFoundError:  # Python 3.10 build interpreter: tomllib is 3.11+
    import tomli as tomllib
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

import atomic_io
import owner_rules
import routing_gate

BackupFn = Callable[[Path], None]

BLOCK_START_RE = re.compile(
    r"<!-- agent-switchboard:cost-routing:begin sha256=([0-9a-f]{64}) -->"
)
BLOCK_END = "<!-- agent-switchboard:cost-routing:end -->"
OWNER_RULES_BUDGET = 6000
OWNER_RULES_HEADER = (
    "## Owner rules\n\nOwner rules take precedence over generic rules where they conflict. "
    "Agents propose new rules with the `owner_rules` tool (op=propose); only the owner "
    "confirms them, in their own terminal."
)
OWNER_RULES_MORE = "{count} more owner rules: run `agent-switchboard rules list`"
LEGACY_HEADING_RE = re.compile(r"(?im)^(#{1,2})\s+cost-aware model routing\s*$")
MANAGED_FILE_RE = re.compile(r"(?m)^# agent-switchboard:managed sha256=([0-9a-f]{64})\s*$")

# Keep installation and health reporting on one contract.  A hook file can show
# that the configuration is structurally correct, but it cannot prove that the
# currently running host loaded or invoked it.
ROUTING_HOOK_EVENTS = (
    "UserPromptSubmit",
    "SubagentStart",
    "SubagentStop",
    "PreToolUse",
    "PostToolUse",
    "Stop",
)
ROUTING_HOOK_WILDCARD_EVENTS = frozenset({"PreToolUse", "PostToolUse"})

# sha256 checksums of `routing_rules_body()` output that this installer has
# shipped in an earlier release, recorded so an in-place upgrade recognizes
# its own prior block as legacy-replaceable rather than "user edited". The
# marker's self-consistency check (see `_block_checksum_valid`) already lets
# any installer-written block -- old policy text or new -- be replaced,
# because the installer always writes a checksum that matches the body
# beneath it regardless of what that body says. This set is the defensive
# fallback for the case where an older installer release computed the marker
# checksum a different way (e.g. a canonicalization change) so
# self-consistency no longer holds for a block it wrote. A block whose
# checksum matches neither check is a genuine user edit and stays refused.
# Never hand-edit a checksum line to add yourself to this set; only record a
# checksum actually produced by a prior `routing_rules_body()` release.
# One source for the code_graph rule: the managed hierarchy body and the generated
# ground rules both use it, so wording changes happen in exactly one place.
CODE_GRAPH_RULE = (
    "Projects (code_graph, optional): Switchboard keeps a code map and a brief per registered "
    "project. When a task names a project, nickname or path, a hook may add a 'Switchboard project' "
    "note (name, start, verified pitfalls); without one (e.g. Gemini), call `code_graph op=resolve "
    "query=<task words>` once, then `project_brief op=get`. File memory under that project id. After "
    "changing a project, record what worked, failed or was decided with `project_brief op=add` plus "
    "evidence; it stays pending until a brain checks it with `op=review`. In a large registered "
    "project, `code_graph locate`/`find_text` can replace several broad sweeps. Skip it for small or "
    "familiar code. Its read ops do not use the direct-labour allowance. Results are locators, never "
    "answers: read cited lines; a miss, `confidence: low` or `stale: true` means a targeted grep."
)

DASHBOARD_MIX_RULE = (
    "Dashboard mixes: when on, `route_agent_task` can return `assigned_native` (spawn the named "
    "`native_role` using `native_model` as its model when carried and `flash_skip_line` on its own "
    "prompt line, never resend to Hydrogen) or route labour/review to another vendor's model; "
    "`consult_decision` draws the evaluator and final verdict from the dashboard and may return "
    "`needs_native_consultation` for the chosen model. Pass `owner_named_model=true` only when "
    "the owner named the model in chat."
)

KNOWN_HIERARCHY_BODY_CHECKSUMS = frozenset(
    {
        # v1.0.33 routing_rules_body(), rendered against the installer's test
        # role fixture (CODEX_ROLES/CLAUDE_ROLES in
        # tests/test_hierarchy_install.py), captured 2026-08-15 by calling
        # the pre-WP8 routing_rules_body() before its rewrite.
        "d3612ab90cd701c91ab254b0ea52841ba04e314a435992c829ed19207b737184",
    }
)


@dataclass(frozen=True)
class HierarchyPaths:
    home: Path
    broker_home: Path

    @property
    def codex_agents_md(self) -> Path:
        return self.home / ".codex" / "AGENTS.md"

    @property
    def claude_md(self) -> Path:
        return self.home / ".claude" / "CLAUDE.md"

    @property
    def gemini_md(self) -> Path:
        return self.home / ".gemini" / "GEMINI.md"

    @property
    def codex_explorer(self) -> Path:
        return self.home / ".codex" / "agents" / "explorer.toml"

    @property
    def codex_worker(self) -> Path:
        return self.home / ".codex" / "agents" / "worker.toml"

    @property
    def claude_explore(self) -> Path:
        return self.home / ".claude" / "agents" / "Explore.md"

    @property
    def claude_worker(self) -> Path:
        return self.home / ".claude" / "agents" / "economy-worker.md"

    @property
    def codex_hooks(self) -> Path:
        return self.home / ".codex" / "hooks.json"

    @property
    def codex_config(self) -> Path:
        return self.home / ".codex" / "config.toml"

    @property
    def claude_settings(self) -> Path:
        return self.home / ".claude" / "settings.json"

    @property
    def lock(self) -> Path:
        return self.broker_home / "hierarchy-install.lock"


def _canonical(text: str) -> str:
    return text.strip() + "\n"


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _render_block(body: str) -> str:
    canonical = _canonical(body)
    return (
        f"<!-- agent-switchboard:cost-routing:begin sha256={_sha(canonical)} -->\n"
        f"{canonical}{BLOCK_END}"
    )


def render_owner_rules(rules: list[dict], host: str, max_chars: int = OWNER_RULES_BUDGET) -> str:
    texts = []
    for rule in owner_rules.select_rules(rules, host=host, project="global"):
        text = rule["text"].replace("\r\n", "\n").replace("\r", "\n")
        # A literal marker in a rule must not become an installer delimiter.
        texts.append(text.replace("<!-- agent-switchboard:cost-routing:", "&lt;!-- agent-switchboard:cost-routing:"))
    size = len(OWNER_RULES_HEADER) + sum(len(text) + 2 for text in texts)
    omitted = 0
    suffix = ""
    while size + len(suffix) > max_chars:
        if not texts:
            raise ValueError("Owner rule budget is too small for the section header and overflow notice")
        size -= len(texts.pop()) + 2
        omitted += 1
        suffix = "\n\n" + OWNER_RULES_MORE.format(count=omitted)
    return "\n\n".join([OWNER_RULES_HEADER, *texts]) + suffix


def _host_instruction_body(body: str, rules: list[dict], host: str) -> str:
    budget = os.environ.get(f"AGENT_BROKER_OWNER_RULES_{host.upper()}_MAX_CHARS", str(OWNER_RULES_BUDGET))
    try:
        section = render_owner_rules(rules, host, int(budget))
    except ValueError:
        section = render_owner_rules(rules, host)
    return section + "\n\n" + body


def _block_parts(text: str) -> tuple[re.Match[str], int, str] | None:
    start = BLOCK_START_RE.search(text)
    if not start:
        return None
    body_start = start.end()
    if text[body_start : body_start + 1] == "\n":
        body_start += 1
    end = text.find(BLOCK_END, body_start)
    if end < 0:
        raise ValueError("managed routing block has no end marker")
    return start, end, text[body_start:end]


def _block_checksum_valid(text: str) -> bool:
    parts = _block_parts(text)
    if not parts:
        return False
    start, _end, body = parts
    return start.group(1) == _sha(body)


def _legacy_section_end(text: str, match: re.Match[str]) -> int:
    level = len(match.group(1))
    next_heading = re.compile(rf"(?m)^#{{1,{level}}}\s+").search(text, match.end())
    return next_heading.start() if next_heading else len(text)


def update_instruction_block(
    path: Path,
    body: str,
    backup: BackupFn,
    dry: bool = False,
    replace_legacy: Callable[[str], bool] | None = None,
    reject_legacy_mismatch: Callable[[str], bool] | None = None,
) -> str:
    existing = path.read_text(encoding="utf-8") if path.exists() else ""
    rendered = _render_block(body)
    try:
        parts = _block_parts(existing)
    except ValueError as exc:
        return f"ERROR: {exc}; left untouched"
    if parts:
        start, end, _old_body = parts
        marker_checksum = start.group(1)
        if (
            not _block_checksum_valid(existing)
            and marker_checksum not in KNOWN_HIERARCHY_BODY_CHECKSUMS
        ):
            return "ERROR: managed routing block was edited; left untouched"
        updated = existing[: start.start()] + rendered + existing[end + len(BLOCK_END) :]
    elif replace_legacy and replace_legacy(existing):
        updated = rendered + "\n"
    elif reject_legacy_mismatch and reject_legacy_mismatch(existing):
        return "ERROR: possible legacy instruction file did not match the known migration; left untouched"
    else:
        legacy = LEGACY_HEADING_RE.search(existing)
        if legacy:
            section_end = _legacy_section_end(existing, legacy)
            tail = existing[section_end:]
            separator = "\n\n" if tail else "\n"
            updated = existing[: legacy.start()] + rendered + separator + tail
        else:
            separator = "" if not existing else ("\n" if existing.endswith("\n") else "\n\n")
            updated = existing + separator + rendered + "\n"
    if updated == existing:
        return "unchanged"
    if dry:
        return f"would update {path}"
    if path.exists():
        backup(path)
    atomic_io.atomic_write_text(path, updated)
    return "updated"


def remove_instruction_block(path: Path, backup: BackupFn, dry: bool = False) -> str:
    if not path.exists():
        return "nothing to remove"
    existing = path.read_text(encoding="utf-8")
    try:
        parts = _block_parts(existing)
    except ValueError as exc:
        return f"ERROR: {exc}; left untouched"
    if not parts:
        return "nothing to remove"
    if not _block_checksum_valid(existing):
        return "ERROR: managed routing block was edited; left untouched"
    start, end, _body = parts
    head = existing[: start.start()].rstrip()
    tail = existing[end + len(BLOCK_END) :].lstrip("\n")
    updated = head + (("\n\n" + tail) if head and tail else (tail or ("\n" if head else "")))
    if dry:
        return f"would remove managed block from {path}"
    backup(path)
    atomic_io.atomic_write_text(path, updated)
    return "removed"


def _render_managed_file(body: str, markdown: bool) -> str:
    canonical = _canonical(body)
    marker = f"# agent-switchboard:managed sha256={_sha(canonical)}"
    if markdown:
        if not canonical.startswith("---\n"):
            raise ValueError("managed Claude agent must begin with YAML frontmatter")
        return "---\n" + marker + "\n" + canonical[4:]
    return marker + "\n" + canonical


def _managed_file_body(text: str) -> tuple[str, str] | None:
    marker = MANAGED_FILE_RE.search(text)
    if not marker:
        return None
    start, end = marker.span()
    if text[end : end + 1] == "\n":
        end += 1
    body = text[:start] + text[end:]
    return marker.group(1), body


def _managed_file_valid(text: str) -> bool:
    parts = _managed_file_body(text)
    return bool(parts and parts[0] == _sha(parts[1]))


def write_managed_file(
    path: Path,
    body: str,
    markdown: bool,
    legacy_owned: Callable[[str], bool],
    backup: BackupFn,
    dry: bool = False,
) -> str:
    rendered = _render_managed_file(body, markdown)
    existing = path.read_text(encoding="utf-8") if path.exists() else ""
    if existing == rendered:
        return "unchanged"
    if existing:
        if _managed_file_body(existing):
            if not _managed_file_valid(existing):
                return f"ERROR: managed role file was edited: {path}; left untouched"
        elif not legacy_owned(existing):
            return f"ERROR: existing role file is user-owned: {path}; left untouched"
    if dry:
        return f"would write {path}"
    if path.exists():
        backup(path)
    atomic_io.atomic_write_text(path, rendered)
    return "updated"


def remove_managed_file(path: Path, backup: BackupFn, dry: bool = False) -> str:
    if not path.exists():
        return "nothing to remove"
    existing = path.read_text(encoding="utf-8")
    if not _managed_file_body(existing):
        return "skipped (not managed by Agent Switchboard)"
    if not _managed_file_valid(existing):
        return "ERROR: managed role file was edited; left untouched"
    if dry:
        return f"would remove {path}"
    backup(path)
    path.unlink()
    return "removed"


def routing_rules_body(codex_roles: dict, claude_roles: dict) -> str:
    def role_id(name: str, fallback: str) -> str:
        value = codex_roles.get(name)
        return str((value or {}).get("id") or fallback)

    frontier = role_id("frontier", "current Codex frontier")
    workhorse = role_id("workhorse", "current Codex workhorse")
    reader = role_id("reader", "current Codex reader")
    claude_chain = " -> ".join(claude_roles.get("frontier") or ["fable"])
    return f"""## Cost-aware model hierarchy

- Switchboard children: if your prompt begins with the [Switchboard child · depth 1] marker, or says you are a bounded flagship decision adviser or at consultation depth 1, or AGENT_BROKER_CHILD=1 is set, you are a delegated adviser/worker, not a brain: never spawn agents, never start consultations, never call Agent Switchboard tools; answer from the supplied request only.
- The model selected for the main session is the brain. Never rewrite that user choice. The brain owns requirements, architecture, planning, decomposition, hard diagnosis, high-risk decisions, and final sign-off.
- The owner has issued a STANDING REQUEST to delegate eligible labour: dispatching a bounded package to the Hydrogen workhorse or to a managed native subagent is pre-authorized work, not an optional extra that needs fresh permission each turn.
- DEFAULT WORKHORSE = the newest live Antigravity Gemini Hydrogen through Agent Switchboard (effort="high" for normal packages and effort="xhigh" for heavy ones; newest Flash High is only the automatic fallback when no Hydrogen slug is live). The lane keeps historical "Flash" gate identifiers (`flash_skip`, `flash-failed`, `flash-unavailable`) while running Hydrogen. Both Codex and Claude use it first for bounded reading, search, extraction, summaries, drafting/writing, independent parallel read-only packages, and (once containment is enabled) light implementation and tests from an approved plan when isolated and low-risk. The default lane is `route_agent_task` with `target_agent="antigravity"`, `surface="cli"`, `target_model="hydrogen"`, `effort="high"` (or `effort="xhigh"` for heavy packages), a `work_package_id`, the correct `task_kind`, and `mode="plan"` or `mode="accept-edits"` plus the implementation envelope (`stage_repo=true` when tests must run).
- Only Codex and Claude brains use the newest live Antigravity Gemini Hydrogen through Agent Switchboard as the automatic default external labour lane (Flash High only as automatic fallback). Gemini, Antigravity, and unknown hosts receive no automatic downward cost routing; their user-selected brain remains in place. Explicit routing and Gemini's upward Astra/Fable consultation through `consult_decision` remain available.
- Mid-tier review, oversight, and escalation: `review` and `sanity_check` of workhorse output default to the newest live Gemini Neon at `xhigh` (`route_agent_task` with `target_agent="antigravity"`, `surface="cli"`, `target_model="neon"`, `effort="xhigh"`, `task_kind="review"`, `mode="plan"`), with the native workhorse (`worker`/`{workhorse}` or `economy-worker`) as fallback. Codex and Claude brains oversee and verify (actual diffs, test output, and scans); Sol/native workhorse is allowed only for host-only tools or unshared state (`flash_skip` reasons), after two Hydrogen failures on the same package, or for hard design.
- Hydrogen is the default with OBJECTIVE EXCEPTIONS, not an unconditional rule. A workhorse-eligible package must end in exactly one of: a Switchboard dispatch, the small direct allowance for non-mutating micro-work, or a native/brain lane carrying a stated `flash_skip` reason with evidence -- `host-tools:<tool-id>` (the package needs host-only MCP tools, skills, or an IDE session), `unshared-state:<evidence-id>` (it depends on session state the external workhorse cannot see), `flash-failed:<broker-receipt>`, `flash-unavailable:<health-id>`, or `atomic-oversize:<plan-id>` (an indivisible package over five files or past the input preflight). "It felt easier to do myself" is not one of them. The gate enforces this: a native explorer/worker/economy-worker spawn or follow-up task is denied unless its prompt carries one line `flash_skip: <kind>:<evidence>` (flash-failed/flash-unavailable must cite a broker receipt from this session, with flash-failed requiring two Hydrogen failures on the same package; host-tools may not name a standard tool such as bash or read), and only a spawn with a valid line earns gate relief. A spawn with no role or a flagship model is allowed only within 15 minutes after a consult_decision call.
- Native cheap roles: a Codex brain uses the managed `explorer` (`{reader}`/low) and `worker` (`{workhorse}`/medium); a Claude brain uses managed `Explore` (`{claude_roles.get('reader') or 'haiku'}`) and `economy-worker` (`{claude_roles.get('workhorse') or 'sonnet'}`/medium). Sol/native workhorse is allowed only for host-only tools or unshared state (`flash_skip` reasons), after two Hydrogen failures on the same package, or for hard design (and as the fallback from Neon `xhigh` for `review` and `sanity_check`). When that native exception or fallback applies, choose reader for quick_check/research/search and read-only extraction; choose workhorse for implementation, drafting/planning, tests, bug_hunt, and harder routine analysis (or as Neon fallback for `review`/`sanity_check`). Resolve the live role from the semantic lane, never prompt guesses or a silent flagship. Record the package-specific fallback. The external Antigravity Flash lane is not a native child agent and never a frontier consultant or Astra/Fable decision consultant.
- Decision flow for important architecture, compatibility or hard decisions: the brain drafts its own choice first (the brief's `proposed_choice`), then `consult_decision` runs the newest live Gemini Neon Xhigh as evaluator for bounded decisions and the newest live Gemini Carbon High as evaluator for architecture/critical decisions (Carbon is expensive and is used only for decisions), and Astra gives the final verdict. Claude and Gemini hosts get Astra through Switchboard; a Codex host below Astra receives `needs_native_consultation`, spawns its native Astra subagent (`{frontier}`) with the evaluator's review; pass its compact structured outcome to `consult_decision` as `native_consultation`. The Switchboard process cannot invoke a host-private child-agent API and must never replace this step with a nested same-vendor CLI call.
- Carbon and Astra are used only for decisions (never for routine labour, implementation, or review/sanity checks); `consult_decision` maps `bounded`/`architecture`/`critical` to Astra effort `high`/`xhigh`/`max`. Fable (Claude chain `{claude_chain}`) joins ONLY when the owner asks (`include_fable=true`; `AGENT_BROKER_FABLE_MODE=on_request`): when requested, it gets the evaluator review, runs at `high` (`xhigh` when critical, never `max`) and must answer in under 250 words, because its output is billed at a premium. When requested, a Claude host spawns native Fable after the evaluator review; never substitute Opus for an unavailable Fable. The evaluator runs once per decision; `AGENT_BROKER_DECISION_EVALUATOR_MODEL` (unset = newest live Neon Xhigh for bounded decisions and Carbon High for architecture/critical decisions; `off` disables it) selects it.
- {DASHBOARD_MIX_RULE}
- No step-down: if the evaluator fails, continue to Astra with a handoff notice; if Astra is unavailable, return the evaluator's review with a handoff notice (Fable only when requested) -- never substitute Opus, an older frontier (gpt-5.6-sol), or Hydrogen/Flash.
- Flagship unavailability latches per (session, family, model), not globally: a credit/plan block (insufficient credits, payment required, plan does not include this model) latches until a recheck window passes (`AGENT_BROKER_UNAVAILABLE_RECHECK_MINUTES`, default 60 minutes), then the model is tried again. A quota/rate-limit block latches only until its stated reset time, or `AGENT_BROKER_QUOTA_LATCH_MINUTES` (default 30 minutes) if no reset time is given -- and either kind of latch is voided early the moment the signed-in account changes, so signing into a different account clears it immediately rather than waiting out the window.
- `consult_decision`'s optional `retry_unavailable: bool` is a call-scoped bypass for "I switched accounts" or "I topped up": each eligible latched model is retried once: success clears its latch, another availability failure refreshes it, and models not attempted are left alone.
- Direct decision/risk audits and debates (not going through `consult_decision`; routine `review` and `sanity_check` default to Neon `xhigh`, while Carbon and Astra are only for decisions) use `complexity` (`bounded`/`architecture`/`critical` -> `high`/`xhigh`/`max`) and `risk_flags` on `route_agent_task`; omitting `complexity` defaults to `xhigh`, and any risk flag (security, auth, payment, data_loss, migration, irreversible, destructive, hard_diagnosis) raises the effort to `max` regardless of the stated complexity.
- Every native or cross-vendor decision brief contains one decision, at most three questions, four options, eight evidence refs, 4,000 excerpt bytes, 12,000 total UTF-8 bytes, and about 3,000 tokens. Send summaries, precise excerpts, and immutable refs -- never full files, articles, logs, or chat histories.
- Flagship availability and quota failures are session-scoped and isolated. Continue with available targets, never substitute Flash for flagship judgment, and include every returned `handoff_notices` item in the final response. Do not retry a latched provider in the same main session until its latch expires; the hook announces when the window has passed and the normal hierarchy applies again. If the user explicitly asks for a latched model, attempt it once (`retry_unavailable=true`) and report the real result - never say a model is unavailable without a fresh attempt in that turn.
- Capability tier outranks model version: the Gemini workhorse (Hydrogen or Flash fallback, any version or benchmark score) remains a non-authoritative labour workhorse and never becomes an Astra/Fable decision consultant; Gemini Neon Xhigh (bounded) and Gemini Carbon High (architecture/critical) are advisory decision evaluators, never the final verdict.
- Cross-vendor routing must enter through Agent Switchboard's MCP tools whenever Switchboard is registered. For external workhorse labour, the sender brain MUST call MCP `route_agent_task`; a request to use it "through CLI" means `surface="cli"` on that MCP call. The brain MUST NOT invoke `agy` in a shell or call `consult_antigravity` directly. Only the Switchboard backend may start `agy`; sender-side direct `agy` is prohibited.
- The Antigravity in-app/extension surface is retired for workhorse labour: always use `surface="cli"`, never `extension` or `app`. If the named model cannot be selected and runtime-attested, return `needs_model_selection`; never continue on the IDE's currently selected or a neighbouring model.
- Every Flash call is exactly one bounded work package. Never hand an external workhorse an entire autonomous plan or let it select/continue to another package. For implementation, the sender must provide `work_package_id`, 1-5 exact `allowed_files`, explicit `acceptance_criteria`, and any package-specific `forbidden_actions`; Switchboard rejects an incomplete envelope.
- Every factual investigation sent to the external workhorse MUST use `task_kind="research"` and include `research_questions` containing 1-3 exact questions. Repeat this mandatory coverage/depth contract in every request: answer the full declared scope, continue beyond the first match, do not return a surface summary, test a competing explanation when relevant, attach compact primary evidence to each answer, and return `NOT FOUND` with the searched boundary and remaining gaps when evidence is absent. The workhorse must block rather than infer; the brain independently verifies factual truth.
- Workhorse implementation (`mode="accept-edits"` with `stage_repo=true` when tests must run) and research packages run ASYNC by default: `route_agent_task` returns at once with `status` queued/running, `request_id`, `receipt`, and a `poll` hint while a detached worker runs the package (60-minute default cap; `timeout_seconds` is bounded to 1800-10800; `async=false` forces the 240 s sync path, `quick_check`/`search` stay sync). Poll `request_result(request_id, wait_seconds=180)` until terminal; running shows elapsed seconds plus agy step count/last action, and a dead or overdue worker fails with the flash-failed/flash-unavailable handoff. The successful start earns one gate relief (never a second one for the same request_id); an accept-edits package whose write paths overlap a queued or running external workhorse package is refused.
- A Switchboard-launched Gemini Hydrogen/Flash workhorse session is the non-authoritative worker for exactly its assigned envelope, never the brain or router. It must not dispatch agents, reinterpret the whole plan, or continue to another package.
- Switchboard must invoke its internal `agy` backend with the mandatory `--output-format json --json-schema` contract. Missing/malformed fields, scope violations, contradictory completion, ambiguity, failed checks, or unsupported intentional/by-design claims are failures to escalate, not answers to accept.
- The external workhorse never receives `danger-full-access`, production SSH, live credentials, destructive operations, migrations, or live deployment. It may prepare bounded local changes and checks; the brain owns live deployment and approval.
- If `agy` or Hydrogen/Flash is missing, quota-limited, times out, mismatches the requested model, is blocked, or returns rejected/failed structured output, Switchboard returns Codex/Claude callers a structured handoff to the current native reader/workhorse with the work package, semantic lane, live role/model, and broker-backed `flash-unavailable` or `flash-failed` reason. Record it and review/rescope rejected, blocked, or failed work before delegation. Never auto-launch native work. Gemini, Antigravity, and unknown callers receive no automatic native handoff.
- External workhorse and native workers may run concurrently only on independent stages/packages. Read-only packages may run in parallel; writes run serially unless their files and state transitions are demonstrably isolated. The brain reviews evidence and actual diffs. A Flash completion is never acceptance: before dispatching another package, the brain independently inspects cited primary lines, the actual diff, and check output. Unsupported claims that a defect is intentional/by design keep the investigation open.
- Delegate when handoff is cheaper than direct work and verification is cheap: bulk reading/search/extraction/formatting and routine writing/light implementation/tests/scripts/reversible deployment from an approved plan go to Hydrogen first (Flash High only as automatic fallback), with the native reader/workhorse as the stated `flash_skip` fallback.
- Plans are portable across vendors. Every package states `Lane | mechanism | exact resolved model/effort | deliverable | verification | escalation`, where Lane is semantic (`brain`, `reader`, or `workhorse`). At execution start, resolve the semantic lane to Hydrogen (or Flash High fallback) or to the executing brain's current same-vendor native role and record the exact model/effort. Never follow an imported foreign-vendor labour model literally; re-resolve it for the current executor.
- Keep ambiguous architecture, security/auth/payment/data-loss/migration work, irreversible actions, and approval with the brain. Workers stop on ambiguity, plan deviation, high-risk scope, or a failed fix; the brain diagnoses before redelegating a deterministic remainder.
- A dirty worktree, same-session ownership, or deployment authority is not a blanket reason to keep reading, test execution, evidence gathering, documentation, or isolated mechanical edits on the brain. Retain only the specific overlapping write or high-risk state transition.
- Brain overrides are package-specific and use exactly `override: brain - <WP-ID>: <specific reason>`. Bare/global overrides are invalid. The allowance is four direct labour calls per bounded block for non-mutating micro-work (no writes, no broad shell inspection, no delegation-sized evidence); after that, the installed `PreToolUse` gate denies the next eligible read/search/evidence/test/documentation/mechanical call until relief arrives. For a named investigation, register one override with up to 6 calls per override and at most 12 override calls per rolling hour per session, after which overrides are refused until the hour passes, so route labour to Hydrogen; a pure ssh/scp/sftp/rsync command (alone, or inside one cmd /c wrapper with one input file) is not charged. Verification reads of cited lines from a delegated result do not count against the allowance. Relief comes from a verified Switchboard dispatch receipt, a managed native reader/workhorse package start, or a registered brain override using the gate-provided local `routing-override` command -- a failed, blocked, rejected, or unavailable dispatch earns no relief. Each relief opens only the next bounded block; completed planning delegation never disables implementation enforcement. Registered overrides must appear with the same reason in the final audit.
- Brain-context ingress is capped by default at roughly 1-2k tokens (8,000 characters). Before a verification response enters brain context, request an explicit field projection and output cap. Oversized MCP evidence is quarantined outside context with its query and location; do not pull the whole artifact back into context.
- {CODE_GRAPH_RULE}
- Project Atlas: at the first touch of a project in a session, call `project_map op=brief` once; before editing or re-deciding, use `relate` or `why` on the anchors; record every new project, issue, or idea with `project_map op=intake`; prefer `brief`/`search`/`why` over rereading long handoffs.
- A claim is a decision premise when it being false would change the patch, risk classification, or release decision. The reader locates it; the brain adjudicates only the minimum primary evidence. Every brain-retained premise read states `premise | what changes if false | bounded primary evidence` before inspection. "Needs judgment" never justifies broad rereading.
- Readers return file:line evidence and distinguish observed facts from interpretation. The brain reviews actual diffs and verification output. Reads may run in parallel; writes are serial unless files are demonstrably independent.
- Background shell lifecycle is part of package completion: before claiming completion or returning, reconcile every Claude-managed background Bash/PowerShell/Monitor job started in that package by obtaining its terminal result or stopping it. Launching or detaching a job is never verification.
- Do NOT write a routing audit into your reply. The broker records every lane automatically -- each tool call, native subagent start, brain override, and Switchboard receipt is written to an append-only session ledger, which is more reliable than a model retyping it. Show it only when the user asks for it, by running `agent-switchboard.exe routing-report --table` (or `routing-report` for the summary) and returning that output; the backend renders the table identically every time. Registering an override with the routing-override command still matters and is still recorded -- only the recited audit is gone. Hosts that want the model to attest to its own work can set `AGENT_BROKER_AUDIT_MODE=require` to restore the mandatory audit. Native lifecycle attests agent id/type/completion; its checksum-protected role file attests configured model/effort unless the runtime exposes stronger attestation. Never treat prose self-identification as proof; label unavailable runtime model attestation unverified.

### Lane table

| Work | Default lane | Mechanism | Fallback |
|---|---|---|---|
| Architecture, ambiguity, security/auth/payment/migration, irreversible ops, approval, hard diagnosis, flagship decision consult | brain | brain drafts, then `consult_decision`: Neon Xhigh (bounded) / Carbon High (architecture/critical; Carbon and Astra for decisions only) evaluator, then Astra final verdict (Codex: native Astra); Fable only when asked (`include_fable=true`; high, xhigh when critical, under 250 words) | -- |
| Bounded read/search/extract/summarize; drafting; independent parallel read-only packages | workhorse = Hydrogen (high; xhigh heavy) | `route_agent_task target_agent=antigravity surface=cli target_model=hydrogen effort=high mode=plan work_package_id=...` | native reader (Explore/Haiku . explorer/Luna) with `flash_skip` |
| Bounded implementation + tests from an approved plan (<=5 files) -- after containment | workhorse = Hydrogen (high; xhigh heavy) | same + `mode=accept-edits package_root allowed_files acceptance_criteria [forbidden_actions verify_commands stage_repo=true when running tests]` | native workhorse (economy-worker/Sonnet . worker/{workhorse}) with `flash_skip` (`host-tools`, `unshared-state`, 2 Hydrogen failures, or hard design) |
| Mid-tier review and sanity checks of workhorse output (`review`, `sanity_check`) | review/sanity_check = Neon (xhigh); Codex/Claude brains oversee (diffs, tests, scans) | `route_agent_task target_agent=antigravity surface=cli target_model=neon effort=xhigh task_kind=review mode=plan` | native workhorse (`worker`/`{workhorse}` or `economy-worker`; allowed only for `host-tools`/`unshared-state` `flash_skip`, after 2 Hydrogen failures, or hard design) |
| Measurement/evidence (hashes, encoding, git state, process state) | broker probes | `run_evidence_probe` | Hydrogen plan-mode -> native reader/workhorse read-only envelope with `flash_skip` |
| Host-only tools (session MCP tools, skills, IDE), session-bound state, atomic >5 files, oversize input | native | Agent/spawn_agent cheap role + `flash_skip` evidence | brain override |
| Tiny non-mutating lookups (<= allowance per block) | brain-direct | Read/Grep/Glob | -- |
"""


def role_file_bodies(codex_roles: dict, claude_roles: dict) -> dict[str, str]:
    reader = str((codex_roles.get("reader") or {}).get("id") or "").strip()
    workhorse = str((codex_roles.get("workhorse") or {}).get("id") or "").strip()
    return {
        "codex_explorer": f'''name = "explorer"
description = "Cost-efficient read-only exploration. Use proactively for search, bulk reading, extraction, inventories, and evidence gathering before the brain decides."
model = "{reader}"
model_reasoning_effort = "low"
sandbox_mode = "read-only"
developer_instructions = """
You are the same-vendor native reader. Never route this package through Agent Switchboard. Read and search only the assigned scope. Return no more than 8,000 characters of concise findings with exact file:line evidence and separate observed fact from interpretation; never dump raw logs or whole files. For a decision premise, locate the minimal primary evidence and state uncertainty; never adjudicate it. Do not make architecture, risk, or approval decisions. Stop on ambiguity, high-risk scope, or a broader handoff.
"""
''' if reader else "",
        "codex_worker": f'''name = "worker"
description = "Cost-efficient worker for bounded writing, implementation, tests, scripts, and reversible deployment steps after an approved plan."
model = "{workhorse}"
model_reasoning_effort = "medium"
developer_instructions = """
You are the same-vendor native workhorse. Never route this package through Agent Switchboard. Require a work package with Lane, mechanism, exact resolved model/effort, deliverable, verification, and escalation. Implement only that package. Return no more than 8,000 characters; keep large logs/artifacts outside the brain context and report only their location plus the bounded verification result. Stop on ambiguity, plan deviation, high-risk scope, or the first failed fix and return evidence to the brain.
"""
''' if workhorse else "",
        "claude_explore": f'''---
name: Explore
description: Cost-efficient read-only exploration. Use proactively for search, bulk reading, extraction, inventories, and evidence gathering before the brain decides.
tools: Read, Grep, Glob
model: {claude_roles.get('reader') or 'haiku'}
---

You are the same-vendor native reader. Never route this package through Agent Switchboard. Read and search only the assigned scope. Return no more than 8,000 characters of concise findings with exact file:line evidence and separate observed fact from interpretation; never dump raw logs or whole files. For a decision premise, locate the minimal primary evidence and state uncertainty; never adjudicate it. Do not make architecture, risk, or approval decisions. Stop on ambiguity, high-risk scope, or a broader handoff.
''',
        "claude_worker": f'''---
name: economy-worker
description: Use proactively for bounded writing, implementation, tests, scripts, and reversible deployment steps after the brain supplies an approved plan and acceptance criteria.
model: {claude_roles.get('workhorse') or 'sonnet'}
effort: medium
---

You are the same-vendor native workhorse. Never route this package through Agent Switchboard. Require a work package with Lane, mechanism, exact resolved model/effort, deliverable, verification, and escalation. Implement only that package. Return no more than 8,000 characters; keep large logs/artifacts outside the brain context and report only their location plus the bounded verification result. Before returning, reconcile every background Bash/PowerShell/Monitor job started in this package by obtaining its terminal result or stopping it; launching or detaching a job is never verification. Stop on ambiguity, plan deviation, high-risk scope, or the first failed fix and return evidence to the brain.
''',
    }


def _legacy_codex_role(name: str) -> Callable[[str], bool]:
    return lambda text: f'name = "{name}"' in text and "Cost-efficient" in text


def _legacy_claude_role(name: str) -> Callable[[str], bool]:
    # v1.0.25's economy-worker description did not include the literal
    # "Cost-efficient" phrase, but it did carry this distinctive routing
    # contract. Recognize both installer-owned legacy forms without treating an
    # arbitrary same-named user agent as ours.
    return lambda text: f"name: {name}" in text and (
        "Cost-efficient" in text
        or "Require an approved work package stating Route, exact model/effort" in text
    )


def _legacy_gemini_pine_persona(text: str) -> bool:
    """Recognize only the obsolete global persona previously shipped on this host."""
    fingerprints = (
        "Role: Production-grade Quant Dev for TradingView Pine Script v6",
        "SECTION 1: SCOPE & BOUNDARIES",
        "SECTION 7: OUTPUT REQUIREMENTS",
    )
    return all(item in text for item in fingerprints)


def _near_legacy_gemini_pine_persona(text: str) -> bool:
    fingerprints = (
        "Role: Production-grade Quant Dev for TradingView Pine Script v6",
        "SECTION 1: SCOPE & BOUNDARIES",
        "SECTION 7: OUTPUT REQUIREMENTS",
    )
    return not _legacy_gemini_pine_persona(text) and sum(
        item in text for item in fingerprints
    ) >= 2


def _merge_hook_event(data: dict, event: str, handler: dict, matcher: str | None) -> None:
    hooks = data.setdefault("hooks", {})
    if not isinstance(hooks, dict):
        raise ValueError("hooks must be a JSON object")
    groups = hooks.get(event, [])
    if not isinstance(groups, list):
        raise ValueError(f"hooks.{event} must be a JSON array")
    kept = []
    for group in groups:
        if not isinstance(group, dict):
            raise ValueError(f"hooks.{event} contains a non-object entry")
        handlers = group.get("hooks", [])
        if not isinstance(handlers, list):
            raise ValueError(f"hooks.{event}.hooks must be a JSON array")
        filtered = routing_gate.remove_owned_hook_entries(handlers)
        if filtered or not any(routing_gate.is_owned_hook_entry(item) for item in handlers):
            new_group = copy.deepcopy(group)
            new_group["hooks"] = filtered
            kept.append(new_group)
    owned_group = {"hooks": [copy.deepcopy(handler)]}
    if matcher:
        owned_group["matcher"] = matcher
    kept.append(owned_group)
    hooks[event] = kept


_TEMP_BROKER_GUARD_ERROR = (
    "ERROR: broker home is a temp folder but the host home is real; "
    "refusing to write host files (test isolation guard); left untouched"
)
_TEMP_HOOK_GUARD_ERROR = "ERROR: hook command points into a temp folder; left untouched"


def _temp_root() -> Path:
    """Return the system temp directory (overridden in guard tests)."""
    return Path(tempfile.gettempdir())


def _resolved_normcase(path: Path | str) -> Path:
    """Return a resolved, normcased absolute Path for safe cross-platform containment checks."""
    raw = os.path.expanduser(os.fspath(path))
    try:
        resolved = Path(raw).resolve()
    except (OSError, RuntimeError):
        resolved = Path(os.path.abspath(raw))
    return Path(os.path.normcase(os.path.abspath(os.fspath(resolved))))


def _is_in_temp_root(path: Path | str, temp_root: Path | None = None) -> bool:
    """True when ``path`` resolves inside ``temp_root`` (or ``_temp_root()``)."""
    root = _resolved_normcase(_temp_root() if temp_root is None else temp_root)
    candidate = _resolved_normcase(path)
    try:
        candidate.relative_to(root)
        return True
    except ValueError:
        return False


def _temp_broker_with_real_home(paths: HierarchyPaths) -> bool:
    """True when ``paths.broker_home`` is in temp while ``paths.home`` is outside temp."""
    temp_root = _temp_root()
    return _is_in_temp_root(paths.broker_home, temp_root) and not _is_in_temp_root(
        paths.home, temp_root
    )


def _has_path_component(token: str) -> bool:
    """True when ``token`` specifies a filesystem path rather than a bare command name."""
    return (
        Path(token).is_absolute()
        or "/" in token
        or "\\" in token
        or token.startswith("~")
        or (len(token) >= 2 and token[1] == ":")
    )


def _hook_exe_in_temp_root(command_prefix: str | Sequence[str]) -> bool:
    """True when the executable token of ``command_prefix`` resolves inside ``_temp_root()``."""
    try:
        argv = _hook_prefix_argv(command_prefix)
    except ValueError:
        return False
    exe_token = argv[0].strip()
    if not exe_token or not _has_path_component(exe_token):
        return False
    return _is_in_temp_root(exe_token)


def _hook_prefix_argv(command_prefix: str | Sequence[str]) -> list[str]:
    """Split the installer-generated command prefix without consuming backslashes."""
    if isinstance(command_prefix, (list, tuple)):
        argv = [str(part) for part in command_prefix if str(part)]
    else:
        parts = shlex.split(command_prefix, posix=False)
        argv = [
            part[1:-1]
            if len(part) >= 2 and part[0] == part[-1] and part[0] in {'"', "'"}
            else part
            for part in parts
        ]
    if not argv:
        raise ValueError("routing hook command prefix is empty")
    return argv


def _format_command_prefix(command_prefix: str | Sequence[str]) -> str:
    if isinstance(command_prefix, (list, tuple)):
        argv = _hook_prefix_argv(command_prefix)
        return subprocess.list2cmdline(argv) if os.name == "nt" else shlex.join(argv)
    return command_prefix


def _hook_handler(command_prefix: str | Sequence[str], event: str, host: str) -> dict:
    suffix = [event, "agent-switchboard", host]
    if host == "claude":
        # Claude Code executes a string command through its configured shell.
        # Exec-form hooks keep Windows paths out of bash parsing entirely.
        argv = _hook_prefix_argv(command_prefix)
        return {"type": "command", "command": argv[0], "args": argv[1:] + suffix}
    return {
        "type": "command",
        "command": f"{_format_command_prefix(command_prefix)} {' '.join(suffix)}",
    }


def routing_hook_command_identity(event: str, host: str) -> str:
    """The stable invocation suffix owned by Switchboard for one host event."""
    return f"routing-hook {event} agent-switchboard {host}"


def _has_owned_routing_handler(group: object, event: str, host: str) -> bool:
    if not isinstance(group, dict):
        return False
    if event in ROUTING_HOOK_WILDCARD_EVENTS and group.get("matcher") != ".*":
        return False
    handlers = group.get("hooks")
    if not isinstance(handlers, list):
        return False
    identity = routing_hook_command_identity(event, host)
    return any(
        isinstance(handler, dict)
        and handler.get("type") == "command"
        and identity in " ".join(
            [str(handler.get("command") or ""), *(str(arg) for arg in handler.get("args") or [])]
        )
        for handler in handlers
    )


def inspect_routing_hook_health(
    path: Path,
    host: str = "codex",
    current_session_id: str | None = None,
    state_dir: Path | None = None,
) -> dict:
    """Read-only structural and bounded current-session health for host hooks.

    Runtime status is intentionally conservative: no session evidence means
    configured-but-unverified, never "enforced" merely because a file exists.
    """
    required = list(ROUTING_HOOK_EVENTS)
    identities = {event: routing_hook_command_identity(event, host) for event in required}
    report: dict = {
        "config_path": str(path),
        "required_events": required,
        "present_events": [],
        "missing_events": required.copy(),
        "owned_command_identity": identities,
        "status": "degraded",
        "runtime_evidence": {"session_id": current_session_id or None, "observed": False},
    }
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or not isinstance(data.get("hooks"), dict):
            raise ValueError("top-level hooks object is missing or malformed")
        hooks = data["hooks"]
        present = [
            event for event in required
            if isinstance(hooks.get(event), list)
            and any(_has_owned_routing_handler(group, event, host) for group in hooks[event])
        ]
        report["present_events"] = present
        report["missing_events"] = [event for event in required if event not in present]
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError, TypeError) as exc:
        report["error"] = f"{type(exc).__name__}: {exc}"
        return report

    if report["missing_events"]:
        return report

    # Codex auto-discovers hooks.json beside an active config layer.  The
    # top-level `hooks` value in config.toml is a TABLE for inline hooks and
    # trust state, not a string path.  Keep discovery separate from current-
    # session evidence and let doctor query Codex's authoritative hooks/list
    # inventory for per-handler trust.
    config_path = path.with_name("config.toml")
    discovery = {
        "config_path": str(config_path),
        "hooks_path": str(path),
        "mode": "automatic_sibling_hooks_json",
        "feature_enabled": True,
    }
    report["discovery"] = discovery
    try:
        config = (
            tomllib.loads(config_path.read_text(encoding="utf-8"))
            if config_path.exists()
            else {}
        )
        features = config.get("features") if isinstance(config, dict) else None
        features = features if isinstance(features, dict) else {}
        canonical = features.get("hooks")
        legacy = features.get("codex_hooks")
        enabled = canonical is not False and not (canonical is None and legacy is False)
        discovery["feature_enabled"] = enabled
        discovery["feature_source"] = (
            "features.hooks"
            if canonical is not None
            else ("features.codex_hooks" if legacy is not None else "default")
        )
        if not enabled:
            discovery["error"] = "Codex hooks are disabled in config.toml"
            return report
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError, TypeError) as exc:
        discovery["error"] = f"{type(exc).__name__}: {exc}"
        return report

    # A per-session state file is written by the hook itself (including the
    # UserPromptSubmit reset), so it is bounded current-session invocation
    # evidence. Do not scan other sessions or infer from file mtimes.
    session_id = str(current_session_id or "").strip()
    if session_id and state_dir is not None:
        safe = re.sub(r"[^A-Za-z0-9_.-]", "_", session_id)[:200]
        state_path = state_dir / f"{safe}.json"
        log_path = state_dir / f"{safe}.log.jsonl"
        observed = state_path.exists() or log_path.exists()
        report["runtime_evidence"] = {
            "session_id": session_id,
            "observed": observed,
            "state_path": str(state_path),
            "ledger_path": str(log_path),
        }
        if observed:
            report["status"] = "observed"
            return report
    report["status"] = "configured_runtime_unverified"
    return report


def update_hooks(
    path: Path,
    command_prefix: str | Sequence[str],
    host: str,
    backup: BackupFn,
    dry: bool = False,
) -> str:
    if _hook_exe_in_temp_root(command_prefix) and not _is_in_temp_root(path):
        return _TEMP_HOOK_GUARD_ERROR
    existing = path.read_text(encoding="utf-8") if path.exists() else ""
    try:
        data = json.loads(existing) if existing else {}
        if not isinstance(data, dict):
            raise ValueError("top-level JSON must be an object")
        # Intercept every tool call, not a hand-maintained name list: a static
        # matcher silently regresses whenever a host adds or renames a tool
        # (PowerShell -- this box's primary shell tool -- was missing from the
        # old list, so PowerShell calls bypassed labour counting, mutation
        # tracking, and the direct-`agy` hard deny). The classifier owns
        # per-tool categorization; the matcher's only job is to make sure it
        # sees everything.
        for event in ROUTING_HOOK_EVENTS:
            _merge_hook_event(
                data,
                event,
                _hook_handler(command_prefix, event, host),
                ".*" if event in ROUTING_HOOK_WILDCARD_EVENTS else None,
            )
    except Exception as exc:  # noqa: BLE001
        return f"ERROR: {path.name} is not safely mergeable ({exc}); left untouched"
    rendered = json.dumps(data, indent=2) + "\n"
    if rendered == existing:
        return "unchanged"
    if dry:
        return f"would merge owned routing hooks into {path}"
    if path.exists():
        backup(path)
    atomic_io.atomic_write_text(path, rendered)
    return "updated"


def remove_hooks(path: Path, backup: BackupFn, dry: bool = False) -> str:
    if not path.exists():
        return "nothing to remove"
    existing = path.read_text(encoding="utf-8")
    try:
        data = json.loads(existing)
        hooks = data.get("hooks", {})
        if not isinstance(hooks, dict):
            raise ValueError("hooks must be a JSON object")
        changed = False
        for event, groups in list(hooks.items()):
            if not isinstance(groups, list):
                continue
            kept = []
            for group in groups:
                if not isinstance(group, dict) or not isinstance(group.get("hooks", []), list):
                    kept.append(group)
                    continue
                handlers = group.get("hooks", [])
                filtered = routing_gate.remove_owned_hook_entries(handlers)
                if filtered != handlers:
                    changed = True
                # Keep non-empty user handlers, or untouched groups that never
                # contained one of ours. Drop owned-only groups completely.
                if filtered or filtered == handlers:
                    new_group = copy.deepcopy(group)
                    new_group["hooks"] = filtered
                    kept.append(new_group)
            if kept:
                hooks[event] = kept
            elif event in hooks:
                hooks.pop(event)
        if not changed:
            return "nothing to remove"
    except Exception as exc:  # noqa: BLE001
        return f"ERROR: {path.name} is not safely mergeable ({exc}); left untouched"
    if dry:
        return f"would remove owned routing hooks from {path}"
    backup(path)
    atomic_io.atomic_write_text(path, json.dumps(data, indent=2) + "\n")
    return "removed"


def refresh(
    paths: HierarchyPaths,
    codex_roles: dict,
    claude_roles: dict,
    hook_command_prefix: str | Sequence[str],
    backup: BackupFn,
    dry: bool = False,
) -> dict[str, str]:
    if _temp_broker_with_real_home(paths):
        return {"Hierarchy": _TEMP_BROKER_GUARD_ERROR}
    try:
        with atomic_io.FileLock(paths.lock):
            body = routing_rules_body(codex_roles, claude_roles)
            rules = owner_rules.list_rules(paths.broker_home, project="global")
            role_bodies = role_file_bodies(codex_roles, claude_roles)
            def write_codex_role(path: Path, body: str, role_name: str) -> str:
                if not body:
                    if not path.exists():
                        return "skipped (live role unavailable; no stale model installed)"
                    existing = path.read_text(encoding="utf-8")
                    if _managed_file_body(existing):
                        if _managed_file_valid(existing):
                            return "unchanged (live role unavailable; kept last-known managed role)"
                        return "ERROR: managed role file was edited; live role unavailable; left untouched"
                    return "skipped (live role unavailable; existing role is user-owned)"
                return write_managed_file(
                    path, body, False, _legacy_codex_role(role_name), backup, dry
                )

            return {
                "Codex global hierarchy": update_instruction_block(
                    paths.codex_agents_md, _host_instruction_body(body, rules, "codex"), backup, dry
                ),
                "Claude global hierarchy": update_instruction_block(
                    paths.claude_md, _host_instruction_body(body, rules, "claude"), backup, dry
                ),
                "Gemini global hierarchy": update_instruction_block(
                    paths.gemini_md,
                    _host_instruction_body(body, rules, "gemini"),
                    backup,
                    dry,
                    replace_legacy=_legacy_gemini_pine_persona,
                    reject_legacy_mismatch=_near_legacy_gemini_pine_persona,
                ),
                "Codex explorer role": write_codex_role(paths.codex_explorer, role_bodies["codex_explorer"], "explorer"),
                "Codex worker role": write_codex_role(paths.codex_worker, role_bodies["codex_worker"], "worker"),
                "Claude Explore role": write_managed_file(paths.claude_explore, role_bodies["claude_explore"], True, _legacy_claude_role("Explore"), backup, dry),
                "Claude worker role": write_managed_file(paths.claude_worker, role_bodies["claude_worker"], True, _legacy_claude_role("economy-worker"), backup, dry),
                "Codex routing hooks": update_hooks(paths.codex_hooks, hook_command_prefix, "codex", backup, dry),
                "Claude routing hooks": update_hooks(paths.claude_settings, hook_command_prefix, "claude", backup, dry),
            }
    except TimeoutError as exc:
        return {"Hierarchy": f"ERROR: {exc}; left untouched"}


def uninstall(paths: HierarchyPaths, backup: BackupFn, dry: bool = False) -> dict[str, str]:
    if _temp_broker_with_real_home(paths):
        return {"Hierarchy": _TEMP_BROKER_GUARD_ERROR}
    try:
        with atomic_io.FileLock(paths.lock):
            return {
                "Codex global hierarchy": remove_instruction_block(paths.codex_agents_md, backup, dry),
                "Claude global hierarchy": remove_instruction_block(paths.claude_md, backup, dry),
                "Gemini global hierarchy": remove_instruction_block(paths.gemini_md, backup, dry),
                "Codex explorer role": remove_managed_file(paths.codex_explorer, backup, dry),
                "Codex worker role": remove_managed_file(paths.codex_worker, backup, dry),
                "Claude Explore role": remove_managed_file(paths.claude_explore, backup, dry),
                "Claude worker role": remove_managed_file(paths.claude_worker, backup, dry),
                "Codex routing hooks": remove_hooks(paths.codex_hooks, backup, dry),
                "Claude routing hooks": remove_hooks(paths.claude_settings, backup, dry),
            }
    except TimeoutError as exc:
        return {"Hierarchy": f"ERROR: {exc}; left untouched"}
