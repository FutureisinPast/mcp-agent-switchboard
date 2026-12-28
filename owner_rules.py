"""Local owner rulebook. Only the CLI can authorize changes to active rules."""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import tempfile
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from atomic_io import _replace_with_retry
from broker_layout import _acquire_lock, _release_lock, broker_home
from project_atlas_registry import load_registry, registry_path
from project_notes import PROJECT_ID_REGEX


RULEBOOK = "rules/rulebook.jsonl"
HOSTS = ("all", "claude", "codex", "gemini")
CATEGORIES = ("routing", "output", "privacy", "workflow", "project")
STATES = ("active", "pending", "all")
RULE_FIELDS = ("id", "text", "host", "project", "category", "evidence", "supersedes")
EVENT_ACTORS = {
    "rule.proposed": {"agent", "memory-import"},
    "rule.confirmed": {"owner"},
    "rule.rejected": {"owner"},
    "rule.superseded": {"owner"},
    "rule.retired": {"owner"},
}


def _read_log(home: Path) -> str:
    try:
        return (home / RULEBOOK).read_bytes().decode("utf-8")
    except FileNotFoundError:
        return ""


@contextmanager
def write_lock(home: Path):
    directory = (home / RULEBOOK).parent
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    lock_path = directory / ".rulebook.lock"
    deadline = time.monotonic() + 10
    while (fd := _acquire_lock(lock_path)) is None:
        if time.monotonic() >= deadline:
            raise TimeoutError("Timed out waiting for the owner rulebook lock")
        time.sleep(0.05)
    try:
        yield
    finally:
        _release_lock(fd)


def _validate_scope(host: str, project: str) -> None:
    if host not in HOSTS:
        raise ValueError("host must be all, claude, codex or gemini")
    if not isinstance(project, str) or not PROJECT_ID_REGEX.fullmatch(project):
        raise ValueError("project must be global or a registered project id")


def _validate_text(text: str) -> None:
    if not isinstance(text, str) or not text.strip():
        raise ValueError("rule text must be nonempty")


def _valid_id(value: object) -> bool:
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{32}", value) is not None


def _event(kind: str, actor: str, rule: dict) -> dict:
    return {
        "event": kind,
        **{field: rule[field] for field in RULE_FIELDS},
        "actor": actor,
        "time": datetime.now(timezone.utc).isoformat(),
    }


def _rule(text: str, host: str, project: str, category: str, evidence: str,
          supersedes: str | None = None) -> dict:
    _validate_text(text)
    _validate_scope(host, project)
    if category not in CATEGORIES:
        raise ValueError("category must be routing, output, privacy, workflow or project")
    if not isinstance(evidence, str):
        raise ValueError("evidence must be a string")
    return dict(id=uuid4().hex, text=text, host=host, project=project, category=category,
                evidence=evidence, supersedes=supersedes)


def replay(content: str) -> tuple[dict[str, dict], list[dict]]:
    """Return current rule records and the validated event history."""
    rules = {}
    events = []
    if content and not content.endswith("\n"):
        raise ValueError("Owner rulebook has an incomplete final event")
    for number, line in enumerate(content.split("\n")[:-1], 1):
        try:
            event = json.loads(line)
            if not isinstance(event, dict) or set(event) != {*RULE_FIELDS, "event", "actor", "time"}:
                raise ValueError("unexpected fields")
            kind, rule_id, supersedes = event["event"], event["id"], event["supersedes"]
            if event["actor"] not in EVENT_ACTORS.get(kind, ()) or not _valid_id(rule_id):
                raise ValueError("invalid event, actor or id")
            if not isinstance(event["time"], str) or datetime.fromisoformat(event["time"]).tzinfo is None:
                raise ValueError("time must include a time zone")
            _validate_text(event["text"])
            _validate_scope(event["host"], event["project"])
            if event["category"] not in CATEGORIES or not isinstance(event["evidence"], str):
                raise ValueError("invalid category or evidence")

            current = rules.get(rule_id)
            if kind == "rule.proposed":
                if current or supersedes is not None:
                    raise ValueError("proposal must introduce a new rule")
                status = "pending"
            elif kind == "rule.superseded":
                old = rules.get(supersedes) if _valid_id(supersedes) else None
                if current or not old or old["status"] != "active":
                    raise ValueError("supersession must replace an active rule with a new rule")
                old["status"] = "superseded"
                status = "active"
            else:
                required = "pending" if kind in {"rule.confirmed", "rule.rejected"} else "active"
                if (not current or current["status"] != required
                        or any(current[field] != event[field] for field in RULE_FIELDS)):
                    raise ValueError(f"{kind} requires the existing {required} rule")
                status = {
                    "rule.confirmed": "active",
                    "rule.rejected": "rejected",
                    "rule.retired": "retired",
                }[kind]
        except (TypeError, ValueError) as exc:
            # JSONDecodeError text contains just location information, never the source line.
            raise ValueError(f"Invalid owner rulebook event at line {number}: {exc}") from None
        rules[rule_id] = {**event, "status": status}
        events.append(event)
    return rules, events


def _append(home: Path, content: str, events: list[dict]) -> None:
    """Atomically extend the existing byte prefix while the write lock is held."""
    if not events:
        return
    path = home / RULEBOOK
    suffix = "".join(json.dumps(event, ensure_ascii=False) + "\n" for event in events)
    fd, temporary = tempfile.mkstemp(prefix=".rulebook-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write((content + suffix).encode("utf-8"))
            stream.flush()
            os.fsync(stream.fileno())
        _replace_with_retry(Path(temporary), path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def propose(home: Path, text: str, host: str = "all", project: str = "global",
            category: str = "workflow", evidence: str = "") -> dict:
    rule = _rule(text, host, project, category, evidence)
    if project != "global":
        registry = registry_path() if (os.environ.get("AGENT_BROKER_CODE_GRAPH_HOME")
                                       or os.environ.get("AGENT_BROKER_CODE_GRAPH_PROJECTS")) else (
            home / "code-graph" / "projects.json"
        )
        if project not in load_registry(registry):
            raise ValueError("project must be global or a registered project id")
    event = _event("rule.proposed", "agent", rule)
    with write_lock(home):
        content = _read_log(home)
        replay(content)
        _append(home, content, [event])
    return {**event, "status": "pending"}


def select_rules(rules, status: str = "active", host: str | None = None,
                 project: str | None = None) -> list[dict]:
    if status not in STATES:
        raise ValueError("status must be active, pending or all")
    _validate_scope("all" if host is None else host, "global" if project is None else project)
    return sorted(
        (rule for rule in rules if (status == "all" or rule["status"] == status)
         and (host is None or rule["host"] in {"all", host})
         and (project is None or rule["project"] == project)),
        key=lambda rule: (rule["category"], rule["id"]),
    )


def list_rules(home: Path, status: str = "active", host: str | None = None,
               project: str | None = None) -> list[dict]:
    rules, _ = replay(_read_log(home))
    return select_rules(rules.values(), status, host, project)


def show(home: Path, rule_id: str) -> dict:
    rules, events = replay(_read_log(home))
    if not _valid_id(rule_id) or rule_id not in rules:
        raise ValueError("Unknown owner rule id")
    return {
        "rule": rules[rule_id],
        "events": [event for event in events if rule_id in (event["id"], event["supersedes"])],
    }


FEEDBACK_HEADER = re.compile(r"\A---[ \t]*\n(?P<head>.*?)^---[ \t]*\n", re.M | re.S)
FEEDBACK_TYPE = re.compile(r"^[ \t]*type:[ \t]*(?:feedback|'feedback'|\"feedback\")[ \t]*$", re.M)
WHY_LINE = re.compile(r"^[ \t]*(?:Why:|\*\*Why:\*\*|\*\*Why\*\*:)[^\n]*", re.M | re.I)
SENTENCE_END = re.compile(r"[.!?](?:[\"'”’)]*)(?=\s|$)")


def import_memory(home: Path, directory: Path) -> list[dict]:
    candidates = []
    for path in sorted(directory.iterdir()):
        if path.is_symlink() or path.suffix.lower() != ".md" or not path.is_file():
            continue
        content = path.read_text(encoding="utf-8-sig")
        header = FEEDBACK_HEADER.match(content)
        if not header or not FEEDBACK_TYPE.search(header["head"]):
            continue
        body = content[header.end():].strip()
        why = WHY_LINE.search(body)
        rule_body = (body[:why.start()] if why else body).strip()
        if not rule_body:
            continue
        sentence = SENTENCE_END.search(rule_body)
        text = rule_body[:sentence.end()] if sentence else rule_body.split("\n\n", 1)[0]
        if why:
            text += "\n" + why[0]
        candidates.append((text, path.name))

    if not candidates:
        return []
    with write_lock(home):
        content = _read_log(home)
        _, history = replay(content)
        seen = {(event["text"], event["evidence"]) for event in history
                if event["event"] == "rule.proposed" and event["actor"] == "memory-import"}
        events = [_event("rule.proposed", "memory-import", _rule(text, "all", "global", "workflow", name))
                  for text, name in candidates if (text, name) not in seen]
        _append(home, content, events)
    return [{**event, "status": "pending"} for event in events]


def mcp_dispatch(home: Path, arguments: dict) -> dict:
    operations = {
        "propose": (propose, {"text", "host", "project", "category", "evidence"}, "rule"),
        "list": (list_rules, {"status", "host", "project"}, "rules"),
        "show": (show, {"rule_id"}, None),
    }
    if not isinstance(arguments, dict):
        raise ValueError("arguments must be an object")
    op = arguments.get("op")
    if not isinstance(op, str) or op not in operations:
        raise ValueError("owner_rules supports propose, list and show. Use the local CLI for approvals")
    function, allowed, key = operations[op]
    params = {name: value for name, value in arguments.items() if name != "op"}
    if (params.keys() - allowed or (op == "propose" and "text" not in params)
            or (op == "show" and "rule_id" not in params)):
        raise ValueError(f"Invalid arguments for owner_rules {op}")
    result = function(home, **params)
    return {"ok": True, **({key: result} if key else result)}


def _print_review(label: str, rule: dict) -> None:
    print(f"{label} {rule['id']} [{rule['host']}, {rule['project']}, {rule['category']}]")
    text = rule["text"]
    # Show control characters as escapes so proposals cannot spoof the prompt.
    print("".join(character if character.isprintable() or character == "\n" else
                  character.encode("unicode_escape").decode("ascii") for character in text))


def _apply_owner_events(home: Path, expected: list[dict], events: list[dict]) -> None:
    if not events:
        return
    with write_lock(home):
        content = _read_log(home)
        latest, _ = replay(content)
        if any(latest.get(rule["id"]) != rule for rule in expected):
            raise ValueError("A reviewed rule changed. Run the command again to review the current rule")
        _append(home, content, events)


def _approve(args: argparse.Namespace, home: Path) -> int:
    rules, _ = replay(_read_log(home))
    if args.action == "confirm" and args.all_pending:
        reviewed = select_rules(rules.values(), "pending")
        if not reviewed:
            print("No pending rules.")
            return 0
    else:
        current = rules.get(args.rule_id)
        required = "pending" if args.action in {"confirm", "reject"} else "active"
        if not current or current["status"] != required:
            if args.action == "reject":
                print("Owner rules: reject requires a pending rule id", file=sys.stderr)
                return 2
            raise ValueError(f"{args.action} requires a {required} rule id")
        reviewed = [current]

    if args.action == "supersede":
        replacement = _rule(args.text, current["host"], current["project"], current["category"],
                            current["evidence"], current["id"])
        _print_review("Replace", current)
        _print_review("With", replacement)
        kind, event_rules = "rule.superseded", [replacement]
    else:
        kind = {
            "confirm": "rule.confirmed",
            "reject": "rule.rejected",
            "retire": "rule.retired",
        }[args.action]
        for rule in reviewed:
            _print_review(args.action.capitalize(), rule)
        event_rules = reviewed

    if not args.yes:
        try:
            answer = input("Proceed? [y/N] ")
        except EOFError:
            answer = ""
        if answer.strip().lower() not in {"y", "yes"}:
            print("Cancelled.")
            return 1
    _apply_owner_events(home, reviewed, [_event(kind, "owner", rule) for rule in event_rules])
    print(f"Updated {len(event_rules)} owner rule(s).")
    return 0


def _parse_review_selection(raw: str, total: int, available: set[int], keyword: str) -> list[int] | None:
    text = raw.strip().lower()
    if not text:
        return None
    if text == "none":
        return []
    if text == keyword:
        return sorted(available)
    chosen: set[int] = set()
    for token in re.split(r"[\s,]+", text):
        if not token:
            continue
        match = re.fullmatch(r"(\d+)-(\d+)", token)
        if match:
            start, end = int(match.group(1)), int(match.group(2))
            if start < 1 or end < start or end > total:
                return None
            indices = range(start, end + 1)
        elif re.fullmatch(r"\d+", token):
            idx = int(token)
            if idx < 1 or idx > total:
                return None
            indices = (idx,)
        else:
            return None
        for idx in indices:
            if idx not in available:
                return None
            chosen.add(idx)
    if not chosen:
        return None
    return sorted(chosen)


def _prompt_selection(prompt: str, total: int, available: set[int], keyword: str,
                      input_fn, stream) -> list[int] | None:
    for attempt in range(4):
        try:
            raw = input_fn(prompt)
        except EOFError:
            raw = ""
        parsed = _parse_review_selection(raw, total, available, keyword)
        if parsed is not None:
            return parsed
        if attempt < 3:
            print(f"Invalid selection. Enter 1-{total}, {keyword}, or none.", file=stream)
    print("Too many invalid entries. Cancelled.", file=stream)
    return None


def stdin_is_console() -> bool:
    """True only for an interactive console; Windows reports the NUL device as a TTY."""
    stream = sys.stdin
    try:
        if stream is None or not stream.isatty():
            return False
        if sys.platform != "win32":
            return True
        import ctypes
        import msvcrt
        handle = msvcrt.get_osfhandle(stream.fileno())
        mode = ctypes.c_uint32()
        return bool(ctypes.windll.kernel32.GetConsoleMode(ctypes.c_void_p(handle), ctypes.byref(mode)))
    except Exception:
        return False


def review(home: Path, input_fn=input, out=None, isatty=None) -> int:
    tty = (isatty() if callable(isatty) else bool(isatty)) if isatty is not None else stdin_is_console()
    if not tty:
        print("rules review needs an interactive terminal", file=sys.stderr)
        return 2
    stream = sys.stdout if out is None else out
    rules, _ = replay(_read_log(home))
    pending = [rule for rule in rules.values() if rule["status"] == "pending"]
    if not pending:
        print("No pending rules.", file=stream)
        return 0

    for idx, rule in enumerate(pending, 1):
        scope = rule["host"] if rule["project"] == "global" else f"{rule['host']}/{rule['project']}"
        collapsed = " ".join(rule["text"].split())
        if len(collapsed) > 150:
            collapsed = collapsed[:150] + "..."
        print(f"{idx:>3}. [{rule['category']}/{scope}] {collapsed}", file=stream)

    total = len(pending)
    available = set(range(1, total + 1))
    confirm_idx = _prompt_selection(
        "Confirm which? (e.g. 1-5,7 | all | none): ", total, available, "all", input_fn, stream
    )
    if confirm_idx is None:
        return 1
    remaining = available - set(confirm_idx)
    if remaining:
        reject_idx = _prompt_selection(
            "Reject which of the others? (e.g. 8,9 | rest | none): ", total, remaining, "rest", input_fn, stream
        )
        if reject_idx is None:
            return 1
    else:
        reject_idx = []

    try:
        apply_answer = input_fn(f"Confirm {len(confirm_idx)}, reject {len(reject_idx)}. Apply? [y/N]: ")
    except EOFError:
        apply_answer = ""
    if apply_answer.strip().lower() not in {"y", "yes"}:
        print("Cancelled.", file=stream)
        return 1

    confirm_set = set(confirm_idx)
    reject_set = set(reject_idx)
    selected: list[dict] = []
    events: list[dict] = []
    outcomes: list[str] = []
    for idx, rule in enumerate(pending, 1):
        if idx in confirm_set:
            selected.append(rule)
            events.append(_event("rule.confirmed", "owner", rule))
            outcomes.append(f"confirmed {rule['id'][:8]}")
        elif idx in reject_set:
            selected.append(rule)
            events.append(_event("rule.rejected", "owner", rule))
            outcomes.append(f"rejected {rule['id'][:8]}")

    _apply_owner_events(home, selected, events)
    for line in outcomes:
        print(line, file=stream)
    return 0


def main(argv: list[str], *, home: Path | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            try:
                reconfigure(errors="backslashreplace")
            except Exception:
                pass
    parser = argparse.ArgumentParser(prog="agent-switchboard rules", description="Review local owner rules")
    actions = parser.add_subparsers(dest="action", required=True)
    listing = actions.add_parser("list", help="list active, pending or all rules")
    listing.add_argument("--status", choices=STATES, default="active")
    listing.add_argument("--host", choices=HOSTS, help="include rules that apply to this host")
    listing.add_argument("--project", help="filter by global or a registered project id")
    actions.add_parser("show", help="show a rule and its event history").add_argument("rule_id")
    confirm = actions.add_parser("confirm", help="activate one or all reviewed pending rules")
    target = confirm.add_mutually_exclusive_group(required=True)
    target.add_argument("rule_id", nargs="?")
    target.add_argument("--all-pending", action="store_true")
    reject = actions.add_parser("reject", help="reject a pending rule")
    reject.add_argument("rule_id")
    actions.add_parser("review", help="interactively confirm or reject pending rules")
    supersede = actions.add_parser("supersede", help="replace an active rule, retaining its scope")
    supersede.add_argument("rule_id", metavar="old-id")
    supersede.add_argument("--text", required=True)
    retire = actions.add_parser("retire", help="retire an active rule")
    retire.add_argument("rule_id")
    for action in (confirm, reject, supersede, retire):
        action.add_argument("--yes", action="store_true", help="apply without an interactive prompt")
    migration = actions.add_parser("import-memory", help="propose rules from Claude feedback memory")
    migration.add_argument("directory", type=Path, metavar="claude-memory-dir")
    args = parser.parse_args(argv)

    if os.environ.get("AGENT_BROKER_CHILD") == "1":
        print("Owner rulebook CLI is unavailable to delegated children.", file=sys.stderr)
        return 1
    home = broker_home() if home is None else home
    try:
        if args.action == "list":
            result = list_rules(home, args.status, args.host, args.project)
        elif args.action == "show":
            result = show(home, args.rule_id)
        elif args.action == "import-memory":
            result = import_memory(home, args.directory)
        elif args.action == "review":
            return review(home)
        else:
            return _approve(args, home)
        print(json.dumps(result, ensure_ascii=True, indent=2))
        sys.stdout.flush()
        return 0
    except (ValueError, OSError) as exc:
        print(f"Owner rules: {exc}", file=sys.stderr)
        return 1
