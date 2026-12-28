"""project_atlas_claims.py

Typed claim schema, validation, outcome-evidence checks, and supersession helpers
for Project Atlas. Stdlib-only plus ``project_map_events``.
"""

from __future__ import annotations

from datetime import datetime
import hashlib
import re
import secrets
import time
from typing import Any, Mapping

import project_map_events as pme

CLAIM_KINDS: frozenset[str] = frozenset(
    {
        "wanted",
        "discussed",
        "decision",
        "hold",
        "regression",
        "improvement",
        "process",
    }
)

WORKFLOW_STATES: frozenset[str] = frozenset(
    {
        "proposed",
        "active",
        "on_hold",
        "done",
        "dropped",
    }
)

VERIFICATION_STATES: frozenset[str] = frozenset(
    {
        "pending",
        "verified",
        "disputed",
        "superseded",
    }
)

EVIDENCE_REQUIRED_KINDS: frozenset[str] = frozenset({"regression", "improvement"})

REQUIRED_CLAIM_FIELDS: frozenset[str] = frozenset(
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
    }
)

OPTIONAL_CLAIM_FIELDS: frozenset[str] = frozenset({"supersedes", "evidence"})

CLAIM_ID_REGEX = re.compile(r"[A-Za-z0-9_.:-]{1,120}")
_ANCHOR_ALLOWED_KEYS = frozenset({"path", "heading", "row"})

has_outcome_evidence = pme._has_outcome_evidence


def _normalize_anchor_path(path: str) -> str:
    cleaned = path.strip().replace("\\", "/")
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    return cleaned


def normalize_anchor(anchor: Any) -> dict[str, Any]:
    """Validate and normalize a claim anchor carrying path plus heading or row."""
    if isinstance(anchor, str):
        raw = anchor.strip()
        if not raw or "#" not in raw:
            raise ValueError("anchor string must contain '#' separating path and heading or row")
        path_part, loc_part = raw.split("#", 1)
        norm_path = _normalize_anchor_path(path_part)
        loc = loc_part.strip()
        if not norm_path or not loc:
            raise ValueError("anchor must include non-empty path and heading or row")
        if loc.lower().startswith("row:"):
            row_val = loc[4:].strip()
            if not row_val:
                raise ValueError("anchor row must be non-empty")
            return {"path": norm_path, "row": row_val}
        return {"path": norm_path, "heading": loc}

    if not isinstance(anchor, Mapping):
        raise ValueError(f"anchor must be a dict or 'path#heading' string, got {type(anchor).__name__}")

    unknown = set(anchor.keys()) - _ANCHOR_ALLOWED_KEYS
    if unknown:
        raise ValueError(f"anchor has unsupported keys: {sorted(unknown)}")

    raw_path = anchor.get("path")
    if not isinstance(raw_path, str) or not raw_path.strip():
        raise ValueError("anchor.path must be a non-empty string")
    norm_path = _normalize_anchor_path(raw_path)
    if not norm_path:
        raise ValueError("anchor.path must be a non-empty string")

    out: dict[str, Any] = {"path": norm_path}

    heading = anchor.get("heading")
    if heading is not None:
        if not isinstance(heading, str) or not heading.strip():
            raise ValueError("anchor.heading must be a non-empty string when provided")
        out["heading"] = heading.strip()

    row = anchor.get("row")
    if row is not None:
        if isinstance(row, bool):
            raise ValueError("anchor.row must be a non-empty string or non-negative integer")
        if isinstance(row, int):
            if row < 0:
                raise ValueError("anchor.row must be non-negative")
            out["row"] = row
        elif isinstance(row, str) and row.strip():
            out["row"] = row.strip()
        else:
            raise ValueError("anchor.row must be a non-empty string or non-negative integer")

    if "heading" not in out and "row" not in out:
        raise ValueError("anchor must include 'heading' or 'row' alongside 'path'")
    return out


def anchor_key(anchor: Any) -> str:
    """Return a stable string key for a normalized anchor."""
    norm = normalize_anchor(anchor)
    parts = [norm["path"]]
    if "heading" in norm:
        parts.append(str(norm["heading"]))
    if "row" in norm:
        parts.append(f"row:{norm['row']}")
    return "#".join([parts[0], ":".join(parts[1:])])


def make_claim_id(prefix: str = "clm", *parts: Any) -> str:
    """Return a valid claim identifier, deterministic when ``parts`` are supplied."""
    clean_prefix = re.sub(r"[^A-Za-z0-9_.-]", "-", (prefix or "clm").strip()) or "clm"
    if parts:
        raw = "\x1f".join("" if p is None else str(p) for p in parts)
        digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]
        return f"{clean_prefix[:40]}-{digest}"
    ms = time.time_ns() // 1_000_000
    return f"{clean_prefix[:40]}-{ms:013x}{secrets.token_hex(4)}"


def claim_has_outcome_evidence(
    claim: Mapping[str, Any],
    *,
    extra_reason: str | None = None,
    extra_evidence: str | None = None,
) -> bool:
    """Return True if a claim (or correction context) cites outcome evidence."""
    return pme._has_outcome_evidence(
        extra_evidence,
        claim.get("evidence") if isinstance(claim.get("evidence"), str) else None,
        extra_reason,
        claim.get("reason") if isinstance(claim.get("reason"), str) else None,
        claim.get("subject") if isinstance(claim.get("subject"), str) else None,
    )


def validate_claim(
    claim: Mapping[str, Any],
    *,
    allow_owner: bool = False,
    _owner_token: object | None = None,
) -> dict[str, Any]:
    """Validate and normalize a claim dict according to the Atlas claim schema."""
    if not isinstance(claim, Mapping):
        raise ValueError("claim must be a mapping")

    missing = REQUIRED_CLAIM_FIELDS - claim.keys()
    if missing:
        raise ValueError(f"claim is missing required fields: {sorted(missing)}")

    allowed = REQUIRED_CLAIM_FIELDS | OPTIONAL_CLAIM_FIELDS
    unknown = set(claim.keys()) - allowed
    if unknown:
        raise ValueError(f"claim has unsupported fields: {sorted(unknown)}")

    claim_id = claim["id"]
    if not isinstance(claim_id, str) or not CLAIM_ID_REGEX.fullmatch(claim_id.strip()):
        raise ValueError(f"Invalid claim id: {claim_id!r}")
    clean_id = claim_id.strip()

    subject = claim["subject"]
    if not isinstance(subject, str) or not subject.strip():
        raise ValueError("claim.subject must be a non-empty string")
    clean_subject = subject.strip()

    kind = claim["kind"]
    if not isinstance(kind, str) or kind not in CLAIM_KINDS:
        raise ValueError(f"Invalid claim.kind: {kind!r}")

    workflow_state = claim["workflow_state"]
    if not isinstance(workflow_state, str) or workflow_state not in WORKFLOW_STATES:
        raise ValueError(f"Invalid claim.workflow_state: {workflow_state!r}")

    verification_state = claim["verification_state"]
    if not isinstance(verification_state, str) or verification_state not in VERIFICATION_STATES:
        raise ValueError(f"Invalid claim.verification_state: {verification_state!r}")

    actor = claim["actor"]
    if not isinstance(actor, str) or not actor.strip():
        raise ValueError("claim.actor must be a non-empty string")
    clean_actor = actor.strip()
    owner_ok = allow_owner or (_owner_token is pme._OWNER_TOKEN)
    if pme._is_owner_actor_value(clean_actor) and not owner_ok:
        raise ValueError("actor 'owner' is restricted to the local atlas CLI")

    clean_time = pme._validate_and_format_ts(claim["time"])

    source_revision = claim["source_revision"]
    if not isinstance(source_revision, str) or not source_revision.strip():
        raise ValueError("claim.source_revision must be a non-empty string")
    clean_rev = source_revision.strip()

    clean_anchor = normalize_anchor(claim["anchor"])

    reason = claim["reason"]
    if not isinstance(reason, str):
        raise ValueError("claim.reason must be a string")
    clean_reason = reason.strip()

    supersedes = claim.get("supersedes")
    clean_supersedes: str | None = None
    if supersedes is not None:
        if not isinstance(supersedes, str) or not CLAIM_ID_REGEX.fullmatch(supersedes.strip()):
            raise ValueError(f"Invalid claim.supersedes: {supersedes!r}")
        clean_supersedes = supersedes.strip()
        if clean_supersedes == clean_id:
            raise ValueError("claim.supersedes must not equal claim.id")

    if kind == "hold" and not clean_reason:
        raise ValueError("hold claims require a non-empty reason")
    if clean_supersedes is not None and not clean_reason:
        raise ValueError("superseding claims require a non-empty reason")

    evidence = claim.get("evidence")
    clean_evidence: str | None = None
    if evidence is not None:
        if not isinstance(evidence, str):
            raise ValueError("claim.evidence must be a string when provided")
        if evidence.strip():
            clean_evidence = evidence.strip()

    out: dict[str, Any] = {
        "id": clean_id,
        "subject": clean_subject,
        "kind": kind,
        "workflow_state": workflow_state,
        "verification_state": verification_state,
        "actor": clean_actor,
        "time": clean_time,
        "source_revision": clean_rev,
        "anchor": clean_anchor,
        "reason": clean_reason,
    }
    if clean_supersedes is not None:
        out["supersedes"] = clean_supersedes
    if clean_evidence is not None:
        out["evidence"] = clean_evidence

    if kind in EVIDENCE_REQUIRED_KINDS and verification_state == "verified":
        if not claim_has_outcome_evidence(out):
            raise ValueError(
                f"{kind} claims can be marked verified only when referencing outcome evidence"
            )

    return out


def build_claim(
    *,
    subject: str,
    kind: str,
    anchor: dict[str, Any] | str,
    source_revision: str,
    actor: str,
    workflow_state: str = "proposed",
    verification_state: str = "pending",
    reason: str = "",
    time: str | datetime | None = None,
    claim_id: str | None = None,
    supersedes: str | None = None,
    evidence: str | None = None,
    _owner_token: object | None = None,
) -> dict[str, Any]:
    """Construct and validate a typed Atlas claim."""
    resolved_id = claim_id if claim_id is not None else make_claim_id()
    resolved_time = pme._validate_and_format_ts(time)
    payload: dict[str, Any] = {
        "id": resolved_id,
        "subject": subject,
        "kind": kind,
        "workflow_state": workflow_state,
        "verification_state": verification_state,
        "actor": actor,
        "time": resolved_time,
        "source_revision": source_revision,
        "anchor": anchor,
        "reason": reason,
    }
    if supersedes is not None:
        payload["supersedes"] = supersedes
    if evidence is not None:
        payload["evidence"] = evidence
    return validate_claim(payload, _owner_token=_owner_token)


def supersede_claim(
    old_claim: Mapping[str, Any],
    *,
    reason: str,
    actor: str,
    workflow_state: str | None = None,
    verification_state: str | None = None,
    subject: str | None = None,
    source_revision: str | None = None,
    anchor: dict[str, Any] | str | None = None,
    time: str | datetime | None = None,
    new_claim_id: str | None = None,
    evidence: str | None = None,
    _owner_token: object | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Build ``(claim.superseded payload, replacement claim)`` preserving history."""
    validated_old = validate_claim(old_claim, allow_owner=True)
    if validated_old["verification_state"] == "superseded":
        raise ValueError(f"Claim {validated_old['id']} is already superseded")

    if not isinstance(reason, str) or not reason.strip():
        raise ValueError("Superseding a claim requires a non-empty reason")
    clean_reason = reason.strip()

    if not isinstance(actor, str) or not actor.strip():
        raise ValueError("actor must be a non-empty string")
    clean_actor = actor.strip()
    if pme._is_owner_actor_value(clean_actor) and _owner_token is not pme._OWNER_TOKEN:
        raise ValueError("actor 'owner' is restricted to the local atlas CLI")

    resolved_time = pme._validate_and_format_ts(time)
    resolved_new_id = new_claim_id if new_claim_id is not None else make_claim_id()
    resolved_workflow = workflow_state if workflow_state is not None else validated_old["workflow_state"]
    resolved_verification = (
        verification_state if verification_state is not None else "pending"
    )
    resolved_subject = subject if subject is not None else validated_old["subject"]
    resolved_revision = (
        source_revision if source_revision is not None else validated_old["source_revision"]
    )
    resolved_anchor = anchor if anchor is not None else validated_old["anchor"]
    resolved_evidence = evidence if evidence is not None else validated_old.get("evidence")

    new_claim = build_claim(
        claim_id=resolved_new_id,
        subject=resolved_subject,
        kind=validated_old["kind"],
        workflow_state=resolved_workflow,
        verification_state=resolved_verification,
        actor=clean_actor,
        time=resolved_time,
        source_revision=resolved_revision,
        anchor=resolved_anchor,
        reason=clean_reason,
        supersedes=validated_old["id"],
        evidence=resolved_evidence,
        _owner_token=_owner_token,
    )

    superseded_payload: dict[str, Any] = {
        "claim_id": validated_old["id"],
        "superseded_by": new_claim["id"],
        "reason": clean_reason,
        "actor": clean_actor,
        "time": resolved_time,
        "verification_state": "superseded",
        "anchor": validated_old["anchor"],
    }
    return superseded_payload, new_claim
